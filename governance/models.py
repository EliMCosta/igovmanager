from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify

from core.identity import ImmutableIdentityModel
from core.models import CapabilityCode, OrganizationUnit, TimeStampedUUIDModel
from core.permissions import has_action_capability


def default_alert_days() -> list[int]:
    return [180, 120, 90, 60, 30]


def normalize_cnpj(value: str) -> str:
    return re.sub(r"\D", "", value or "")


def validate_cnpj(value: str) -> None:
    digits = normalize_cnpj(value)
    if len(digits) != 14 or len(set(digits)) == 1:
        raise ValidationError("Informe um CNPJ válido com 14 dígitos.")

    def check_digit(base: str, weights: list[int]) -> str:
        total = sum(int(number) * weight for number, weight in zip(base, weights, strict=True))
        remainder = total % 11
        return "0" if remainder < 2 else str(11 - remainder)

    first = check_digit(digits[:12], [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])
    second = check_digit(digits[:12] + first, [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])
    if digits[-2:] != first + second:
        raise ValidationError("O dígito verificador do CNPJ é inválido.")


class ServiceType(models.TextChoices):
    BUSINESS = "BUSINESS", "Serviço de negócio"
    TECHNICAL = "TECHNICAL", "Serviço técnico"


class Criticality(models.TextChoices):
    LOW = "LOW", "Baixa"
    MEDIUM = "MEDIUM", "Média"
    HIGH = "HIGH", "Alta"
    CRITICAL = "CRITICAL", "Crítica"


class Lifecycle(models.TextChoices):
    PLANNED = "PLANNED", "Planejado"
    ACTIVE = "ACTIVE", "Ativo"
    SUSPENDED = "SUSPENDED", "Suspenso"
    RETIRING = "RETIRING", "Em retirada"
    RETIRED = "RETIRED", "Retirado"


class ReferenceValueKind(models.TextChoices):
    SERVICE_CATEGORY = "SERVICE_CATEGORY", "Categoria de serviço"
    PROCESS_CATEGORY = "PROCESS_CATEGORY", "Categoria de processo"
    BUSINESS_CAPABILITY = "BUSINESS_CAPABILITY", "Capacidade de negócio"
    SUPPLIER_CATEGORY = "SUPPLIER_CATEGORY", "Categoria de fornecedor"
    RISK_CATEGORY = "RISK_CATEGORY", "Categoria de risco"
    CHANGE_TYPE = "CHANGE_TYPE", "Tipo de mudança"
    INDICATOR_UNIT = "INDICATOR_UNIT", "Unidade de medida"
    CONTINUITY_STRATEGY = "CONTINUITY_STRATEGY", "Estratégia de continuidade"
    EXERCISE_TYPE = "EXERCISE_TYPE", "Tipo de exercício"
    OBLIGATION_FREQUENCY = "OBLIGATION_FREQUENCY", "Periodicidade de obrigação"


class ReferenceValue(TimeStampedUUIDModel):
    kind = models.CharField(max_length=32, choices=ReferenceValueKind.choices, db_index=True)
    code = models.CharField(max_length=60)
    label = models.CharField(max_length=180)
    description = models.TextField(blank=True)
    sort_order = models.PositiveSmallIntegerField(default=100)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["kind", "sort_order", "label"]
        constraints = [models.UniqueConstraint(fields=["kind", "code"], name="uniq_reference_kind_code")]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        previous = ReferenceValue.objects.filter(pk=self.pk).only("kind", "code").first()
        if previous and (previous.kind != self.kind or previous.code != self.code):
            raise ValidationError("A lista e o código são identificadores estáveis; altere apenas o rótulo.")

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        self.clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.label


class Service(TimeStampedUUIDModel):
    name = models.CharField(max_length=180)
    slug = models.SlugField(max_length=200, unique=True, blank=True)
    service_type = models.CharField(max_length=16, choices=ServiceType.choices)
    description = models.TextField()
    unit = models.ForeignKey(OrganizationUnit, on_delete=models.PROTECT, related_name="services")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="owned_services",
    )
    category = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="categorized_services",
        limit_choices_to={"kind": ReferenceValueKind.SERVICE_CATEGORY},
    )
    business_capability = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="capability_services",
        limit_choices_to={"kind": ReferenceValueKind.BUSINESS_CAPABILITY},
    )
    criticality = models.CharField(max_length=12, choices=Criticality.choices, default=Criticality.MEDIUM)
    lifecycle = models.CharField(max_length=12, choices=Lifecycle.choices, default=Lifecycle.ACTIVE)
    audience = models.CharField(max_length=300, blank=True)
    request_instructions = models.TextField(blank=True)
    request_url = models.URLField(blank=True)
    service_hours = models.CharField(max_length=180, blank=True)
    availability_target = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text="Percentual divulgável de disponibilidade.",
    )
    rto_hours = models.PositiveIntegerField(null=True, blank=True)
    rpo_hours = models.PositiveIntegerField(null=True, blank=True)
    support_contact = models.CharField(max_length=300, blank=True)

    def clean(self) -> None:
        if self.service_type not in ServiceType.values:
            raise ValidationError({"service_type": "Selecione um serviço de negócio ou técnico."})
        if self.category_id and self.category.kind != ReferenceValueKind.SERVICE_CATEGORY:
            raise ValidationError({"category": "Selecione uma categoria de serviço."})
        if (
            self.business_capability_id
            and self.business_capability.kind != ReferenceValueKind.BUSINESS_CAPABILITY
        ):
            raise ValidationError({"business_capability": "Selecione uma capacidade de negócio."})

    class Meta:
        ordering = ["name"]
        indexes = [models.Index(fields=["unit", "lifecycle"], name="service_unit_life_idx")]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(service_type__in=["BUSINESS", "TECHNICAL"]),
                name="service_business_or_technical",
            )
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.clean()
        if not self.slug:
            base = slugify(self.name)[:180] or "servico"
            candidate = base
            suffix = 1
            while Service.objects.exclude(pk=self.pk).filter(slug=candidate).exists():
                suffix += 1
                candidate = f"{base[: 190 - len(str(suffix))]}-{suffix}"
            self.slug = candidate
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name


class TechnicalRecord(TimeStampedUUIDModel):
    name = models.CharField(max_length=180)
    slug = models.SlugField(max_length=200, unique=True, blank=True)
    description = models.TextField()
    unit = models.ForeignKey(OrganizationUnit, on_delete=models.PROTECT, related_name="%(class)ss")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="owned_%(class)ss",
    )
    category = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="categorized_%(class)ss",
        limit_choices_to={"kind": ReferenceValueKind.SERVICE_CATEGORY},
    )
    business_capability = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="capability_%(class)ss",
        limit_choices_to={"kind": ReferenceValueKind.BUSINESS_CAPABILITY},
    )
    criticality = models.CharField(max_length=12, choices=Criticality.choices, default=Criticality.MEDIUM)
    lifecycle = models.CharField(max_length=12, choices=Lifecycle.choices, default=Lifecycle.ACTIVE)
    audience = models.CharField(max_length=300, blank=True)
    request_instructions = models.TextField(blank=True)
    request_url = models.URLField(blank=True)
    service_hours = models.CharField(max_length=180, blank=True)
    availability_target = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text="Percentual divulgável de disponibilidade.",
    )
    rto_hours = models.PositiveIntegerField(null=True, blank=True)
    rpo_hours = models.PositiveIntegerField(null=True, blank=True)
    support_contact = models.CharField(max_length=300, blank=True)

    def clean(self) -> None:
        if self.category_id and self.category.kind != ReferenceValueKind.SERVICE_CATEGORY:
            raise ValidationError({"category": "Selecione uma categoria de serviço."})
        if (
            self.business_capability_id
            and self.business_capability.kind != ReferenceValueKind.BUSINESS_CAPABILITY
        ):
            raise ValidationError({"business_capability": "Selecione uma capacidade de negócio."})

    class Meta:
        ordering = ["name"]
        abstract = True

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self.slug:
            base = slugify(self.name)[:180] or "componente"
            candidate = base
            suffix = 1
            while type(self).objects.exclude(pk=self.pk).filter(slug=candidate).exists():
                suffix += 1
                candidate = f"{base[: 190 - len(str(suffix))]}-{suffix}"
            self.slug = candidate
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name


class Application(TechnicalRecord):
    class Meta(TechnicalRecord.Meta):
        abstract = False
        verbose_name = "aplicação"
        verbose_name_plural = "aplicações"


class ConfigurationItem(TechnicalRecord):
    class Meta(TechnicalRecord.Meta):
        abstract = False
        verbose_name = "item de configuração"
        verbose_name_plural = "itens de configuração"


class Product(TimeStampedUUIDModel):
    name = models.CharField("Nome", max_length=180)
    description = models.TextField("Descrição")
    purpose = models.TextField("Propósito")
    audience = models.CharField("Público", max_length=300, blank=True)
    unit = models.ForeignKey(
        OrganizationUnit, on_delete=models.PROTECT, related_name="products", verbose_name="Unidade"
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_products",
        verbose_name="Responsável",
    )
    criticality = models.CharField(
        "Criticidade", max_length=12, choices=Criticality.choices, default=Criticality.MEDIUM
    )
    lifecycle = models.CharField(
        "Ciclo de vida", max_length=12, choices=Lifecycle.choices, default=Lifecycle.PLANNED
    )
    expected_results = models.TextField("Resultados esperados")

    class Meta:
        ordering = ["name"]
        verbose_name = "produto"
        verbose_name_plural = "produtos"

    def clean(self):
        if self.owner_id and not self.owner.is_active:
            raise ValidationError({"owner": "Selecione um responsável ativo."})

    def __str__(self):
        return self.name


class ITProcess(TimeStampedUUIDModel):
    code = models.CharField(max_length=40)
    name = models.CharField(max_length=180)
    slug = models.SlugField(max_length=220, unique=True, blank=True)
    description = models.TextField()
    purpose = models.TextField()
    category = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        related_name="it_processes",
        limit_choices_to={"kind": ReferenceValueKind.PROCESS_CATEGORY},
    )
    unit = models.ForeignKey(OrganizationUnit, on_delete=models.PROTECT, related_name="it_processes")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_it_processes",
    )
    parent = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="subprocesses",
    )
    criticality = models.CharField(max_length=12, choices=Criticality.choices, default=Criticality.MEDIUM)
    lifecycle = models.CharField(max_length=12, choices=Lifecycle.choices, default=Lifecycle.ACTIVE)
    inputs = models.TextField()
    outputs = models.TextField()
    document_url = models.URLField(blank=True)
    last_review = models.DateField(null=True, blank=True)
    next_review = models.DateField()
    rto_hours = models.PositiveIntegerField(null=True, blank=True)
    rpo_hours = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        verbose_name = "processo de TI"
        verbose_name_plural = "processos de TI"
        ordering = ["code", "name"]
        constraints = [
            models.UniqueConstraint(fields=["unit", "code"], name="uniq_it_process_unit_code"),
            models.CheckConstraint(
                condition=models.Q(parent__isnull=True) | ~models.Q(parent=models.F("id")),
                name="it_process_not_own_parent",
            ),
            models.CheckConstraint(
                condition=models.Q(last_review__isnull=True)
                | models.Q(next_review__gt=models.F("last_review")),
                name="it_process_review_order",
            ),
        ]
        indexes = [
            models.Index(fields=["unit", "lifecycle"], name="process_unit_life_idx"),
            models.Index(fields=["unit", "next_review"], name="process_unit_review_idx"),
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        _validate_reference(
            self.category if self.category_id else None,
            ReferenceValueKind.PROCESS_CATEGORY,
            "category",
        )
        if self.parent_id:
            if self.parent_id == self.pk:
                raise ValidationError({"parent": "Um processo não pode ser pai de si mesmo."})
            if self.parent.unit_id != self.unit_id:
                raise ValidationError(
                    {"parent": "O processo pai e o subprocesso devem pertencer à mesma unidade."}
                )
            ancestor = self.parent
            visited = {self.pk}
            while ancestor is not None:
                if ancestor.pk in visited:
                    raise ValidationError({"parent": "A hierarquia de processos não pode conter ciclos."})
                visited.add(ancestor.pk)
                ancestor = ancestor.parent
        if self.pk:
            previous_unit_id = ITProcess.objects.filter(pk=self.pk).values_list("unit_id", flat=True).first()
            if previous_unit_id and previous_unit_id != self.unit_id:
                incompatible_relations = [
                    ("subprocessos", self.subprocesses.exclude(unit_id=self.unit_id)),
                    ("indicadores", self.indicators.exclude(unit_id=self.unit_id)),
                    (
                        "planos de continuidade",
                        self.continuity_plans.exclude(unit_id=self.unit_id),
                    ),
                ]
                blockers = [label for label, queryset in incompatible_relations if queryset.exists()]
                if blockers:
                    raise ValidationError(
                        {
                            "unit": (
                                "A unidade não pode ser alterada enquanto houver vínculos incompatíveis: "
                                + ", ".join(blockers)
                                + "."
                            )
                        }
                    )
        if self.last_review and self.next_review and self.next_review <= self.last_review:
            raise ValidationError({"next_review": "A próxima revisão deve ser posterior à última."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if not self.slug:
            base = slugify(f"{self.code}-{self.name}")[:200] or "processo"
            candidate = base
            suffix = 1
            while ITProcess.objects.exclude(pk=self.pk).filter(slug=candidate).exists():
                suffix += 1
                candidate = f"{base[: 210 - len(str(suffix))]}-{suffix}"
            self.slug = candidate
        super().save(*args, **kwargs)

    @property
    def review_overdue(self) -> bool:
        return self.lifecycle != Lifecycle.RETIRED and self.next_review < timezone.localdate()

    def __str__(self) -> str:
        return f"{self.code} — {self.name}"


class InstitutionalPage(TimeStampedUUIDModel):
    title = models.CharField(max_length=255)
    slug = models.SlugField(max_length=220, unique=True)
    summary = models.CharField(max_length=500, blank=True)
    body = models.TextField()
    navigation_order = models.PositiveSmallIntegerField(default=100)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["navigation_order", "title"]

    def __str__(self) -> str:
        return self.title


class SupplierStatus(models.TextChoices):
    ACTIVE = "ACTIVE", "Ativo"
    INACTIVE = "INACTIVE", "Inativo"
    BLOCKED = "BLOCKED", "Impedido"


class Supplier(TimeStampedUUIDModel):
    legal_name = models.CharField(max_length=255)
    trade_name = models.CharField(max_length=255, blank=True)
    cnpj = models.CharField(max_length=14, blank=True, validators=[validate_cnpj])
    status = models.CharField(max_length=12, choices=SupplierStatus.choices, default=SupplierStatus.ACTIVE)
    category = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="categorized_suppliers",
        limit_choices_to={"kind": ReferenceValueKind.SUPPLIER_CATEGORY},
    )
    service_contact = models.TextField(blank=True)
    escalation_contact = models.TextField(blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["legal_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["cnpj"],
                condition=~models.Q(cnpj=""),
                name="uniq_supplier_nonempty_cnpj",
            )
        ]

    def clean(self) -> None:
        self.cnpj = normalize_cnpj(self.cnpj)
        if self.cnpj:
            validate_cnpj(self.cnpj)
        if self.category_id and self.category.kind != ReferenceValueKind.SUPPLIER_CATEGORY:
            raise ValidationError({"category": "Selecione uma categoria de fornecedor."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.cnpj = normalize_cnpj(self.cnpj)
        super().save(*args, **kwargs)

    @property
    def formatted_cnpj(self) -> str:
        if len(self.cnpj) != 14:
            return self.cnpj
        return f"{self.cnpj[:2]}.{self.cnpj[2:5]}.{self.cnpj[5:8]}/{self.cnpj[8:12]}-{self.cnpj[12:]}"

    def __str__(self) -> str:
        return self.legal_name


class ContractStatus(models.TextChoices):
    NORMAL = "NORMAL", "Andamento normal"
    RENEWING = "RENEWING", "Em renovação"
    NEW_PROCUREMENT = "NEW_PROCUREMENT", "Nova contratação"
    WILL_NOT_RENEW = "WILL_NOT_RENEW", "Não irá renovar"
    CLOSED = "CLOSED", "Encerrado"
    SUSPENDED = "SUSPENDED", "Suspenso"


class ContractPhase(models.TextChoices):
    PLANNING = "PLANNING", "Planejamento"
    PROCUREMENT = "PROCUREMENT", "Contratação"
    EXECUTION = "EXECUTION", "Execução"
    CLOSED = "CLOSED", "Concluído"


class RenewalState(models.TextChoices):
    ON_TRACK = "ON_TRACK", "Em dia"
    START = "START", "Iniciar renovação"
    URGENT = "URGENT", "Renovação urgente"
    RENEWING = "RENEWING", "Em renovação"
    EXPIRED = "EXPIRED", "Vencido"
    NO_DATE = "NO_DATE", "Sem data"
    NO_RENEWAL = "NO_RENEWAL", "Sem renovação"


class Contract(TimeStampedUUIDModel):
    number = models.CharField(max_length=60)
    year = models.PositiveSmallIntegerField(validators=[MinValueValidator(1900), MaxValueValidator(2200)])
    object = models.TextField()
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name="contracts")
    unit = models.ForeignKey(OrganizationUnit, on_delete=models.PROTECT, related_name="contracts")
    status = models.CharField(max_length=20, choices=ContractStatus.choices, default=ContractStatus.NORMAL)
    phase = models.CharField(max_length=20, choices=ContractPhase.choices, default=ContractPhase.EXECUTION)
    procurement_process = models.CharField(max_length=80, blank=True)
    payment_process = models.CharField(max_length=80, blank=True)
    sei_url = models.URLField(blank=True)
    renewal_started_at = models.DateField(null=True, blank=True)
    current_value = models.DecimalField(
        max_digits=18, decimal_places=2, null=True, blank=True, editable=False
    )
    current_end_date = models.DateField(null=True, blank=True, editable=False, db_index=True)
    active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["current_end_date", "number", "year"]
        constraints = [
            models.UniqueConstraint(
                fields=["number", "year"],
                condition=~models.Q(number__iexact="SEM"),
                name="uniq_contract_number_year",
            )
        ]
        indexes = [
            models.Index(fields=["unit", "current_end_date"], name="contract_unit_end_idx"),
            models.Index(fields=["status", "current_end_date"], name="contract_status_end_idx"),
        ]

    @property
    def display_number(self) -> str:
        return f"{self.number}/{self.year}"

    @property
    def days_to_expiry(self) -> int | None:
        if not self.current_end_date:
            return None
        return (self.current_end_date - timezone.localdate()).days

    @property
    def renewal_state(self) -> RenewalState:
        if self.status in {ContractStatus.WILL_NOT_RENEW, ContractStatus.CLOSED}:
            return RenewalState.NO_RENEWAL
        if not self.current_end_date:
            return RenewalState.NO_DATE
        if self.current_end_date < timezone.localdate():
            return RenewalState.EXPIRED
        if self.status == ContractStatus.RENEWING or self.renewal_started_at:
            return RenewalState.RENEWING
        days = self.days_to_expiry
        if days is not None and days <= GovernanceSettings.load().urgent_renewal_days:
            return RenewalState.URGENT
        if days is not None and days <= GovernanceSettings.load().start_renewal_days:
            return RenewalState.START
        return RenewalState.ON_TRACK

    @property
    def value_at_risk(self) -> Decimal:
        if self.renewal_state in {
            RenewalState.START,
            RenewalState.URGENT,
            RenewalState.EXPIRED,
            RenewalState.NO_DATE,
        }:
            return self.current_value or Decimal("0")
        return Decimal("0")

    @property
    def committed_amount(self) -> Decimal:
        return sum(
            self.financial_entries.filter(entry_type=FinancialEntryType.COMMITMENT).values_list(
                "amount", flat=True
            ),
            Decimal("0"),
        )

    @property
    def settled_amount(self) -> Decimal:
        return sum(
            self.financial_entries.filter(entry_type=FinancialEntryType.SETTLEMENT).values_list(
                "amount", flat=True
            ),
            Decimal("0"),
        )

    @property
    def paid_amount(self) -> Decimal:
        return sum(
            self.financial_entries.filter(entry_type=FinancialEntryType.PAYMENT).values_list(
                "amount", flat=True
            ),
            Decimal("0"),
        )

    @property
    def available_balance(self) -> Decimal | None:
        if self.current_value is None:
            return None
        adjustments = sum(
            self.financial_entries.filter(entry_type=FinancialEntryType.ADJUSTMENT).values_list(
                "amount", flat=True
            ),
            Decimal("0"),
        )
        return self.current_value + adjustments - self.committed_amount

    def quality_issues(self) -> list[str]:
        issues: list[str] = []
        if not self.number or self.number.upper() in {"SEM", "S/N", "SEM NÚMERO"}:
            issues.append("número do contrato")
        if not self.supplier_id or not self.supplier.cnpj:
            issues.append("empresa/CNPJ")
        if not self.unit_id:
            issues.append("unidade")
        if not self.procurement_process:
            issues.append("processo de contratação")
        if not self.current_end_date:
            issues.append("vigência")
        if self.current_value is None:
            issues.append("valor")
        prefetched_assignments = getattr(self, "_prefetched_objects_cache", {}).get("assignments")
        roles = (
            {assignment.role for assignment in prefetched_assignments}
            if prefetched_assignments is not None
            else set(self.assignments.values_list("role", flat=True))
        )
        if ContractAssignmentRole.MANAGER not in roles:
            issues.append("gestor")
        if ContractAssignmentRole.INSPECTOR not in roles:
            issues.append("fiscal técnico")
        if ContractAssignmentRole.ADMINISTRATIVE_INSPECTOR not in roles:
            issues.append("fiscal administrativo")
        return issues

    def recalculate(self) -> None:
        instruments = list(self.instruments.all())
        valued = [item for item in instruments if item.value is not None]
        dated = [
            item for item in instruments if item.end_date and item.instrument_type != InstrumentType.APOSTILLE
        ]
        latest_valued = max(
            valued,
            key=lambda item: (
                item.signed_at or item.start_date or date.min,
                item.created_at,
                item.sequence,
            ),
            default=None,
        )
        self.current_value = latest_valued.value if latest_valued else None
        latest_dated = max(
            dated,
            key=lambda item: (
                item.instrument_type == InstrumentType.ADDENDUM,
                item.sequence,
                item.signed_at or item.start_date or date.min,
                item.created_at,
            ),
            default=None,
        )
        self.current_end_date = latest_dated.end_date if latest_dated else None
        self.save(update_fields=["current_value", "current_end_date", "updated_at"])

    def __str__(self) -> str:
        return f"{self.display_number} — {self.supplier.legal_name}"


class ContractAssignmentRole(models.TextChoices):
    MANAGER = "MANAGER", "Gestor"
    INSPECTOR = "INSPECTOR", "Fiscal técnico"
    ADMINISTRATIVE_INSPECTOR = "ADMINISTRATIVE_INSPECTOR", "Fiscal administrativo"
    SUBSTITUTE_INSPECTOR = "SUBSTITUTE_INSPECTOR", "Fiscal substituto"


class ContractAssignment(TimeStampedUUIDModel):
    contract = models.ForeignKey(Contract, on_delete=models.CASCADE, related_name="assignments")
    role = models.CharField(max_length=24, choices=ContractAssignmentRole.choices)
    name = models.CharField(max_length=180)
    registration = models.CharField(max_length=80, blank=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="contract_assignments",
    )
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["contract", "role", "name"]
        constraints = [
            models.UniqueConstraint(fields=["contract", "role", "name"], name="uniq_contract_role_person")
        ]


class InstrumentType(models.TextChoices):
    ORIGINAL = "ORIGINAL", "Contrato original"
    ADDENDUM = "ADDENDUM", "Termo aditivo"
    APOSTILLE = "APOSTILLE", "Apostilamento"


class ContractInstrument(TimeStampedUUIDModel):
    contract = models.ForeignKey(Contract, on_delete=models.CASCADE, related_name="instruments")
    instrument_type = models.CharField(max_length=12, choices=InstrumentType.choices)
    sequence = models.PositiveSmallIntegerField(default=0)
    identifier = models.CharField(max_length=100, blank=True)
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    value = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    signed_at = models.DateField(null=True, blank=True)
    sei_url = models.URLField(blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["contract", "sequence", "signed_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["contract", "instrument_type", "sequence"], name="uniq_contract_instrument_seq"
            )
        ]

    def clean(self) -> None:
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValidationError({"end_date": "A data final não pode anteceder a data inicial."})
        if self.instrument_type == InstrumentType.ORIGINAL and self.sequence != 0:
            raise ValidationError({"sequence": "O contrato original deve ter sequência zero."})

    def __str__(self) -> str:
        return f"{self.contract.display_number} — {self.get_instrument_type_display()} {self.sequence or ''}".strip()


class FinancialEntryType(models.TextChoices):
    COMMITMENT = "COMMITMENT", "Empenho"
    SETTLEMENT = "SETTLEMENT", "Liquidação"
    PAYMENT = "PAYMENT", "Pagamento"
    ADJUSTMENT = "ADJUSTMENT", "Ajuste"


class FinancialEntry(TimeStampedUUIDModel):
    contract = models.ForeignKey(Contract, on_delete=models.PROTECT, related_name="financial_entries")
    entry_type = models.CharField(max_length=12, choices=FinancialEntryType.choices)
    reference = models.CharField(max_length=100)
    occurred_on = models.DateField()
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    fiscal_year = models.PositiveSmallIntegerField()
    process_reference = models.CharField(max_length=100, blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-occurred_on", "reference"]
        constraints = [
            models.UniqueConstraint(
                fields=["contract", "entry_type", "reference"], name="uniq_financial_reference"
            )
        ]


class GovernanceSettings(ImmutableIdentityModel):
    singleton = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    organization_name = models.CharField(max_length=255, default="Organização Pública")
    institutional_description = models.TextField(blank=True)
    start_renewal_days = models.PositiveSmallIntegerField(default=180)
    urgent_renewal_days = models.PositiveSmallIntegerField(default=120)
    alert_days = models.JSONField(default=default_alert_days)
    updated_at = models.DateTimeField(auto_now=True)

    def clean(self) -> None:
        if self.urgent_renewal_days > self.start_renewal_days:
            raise ValidationError("O prazo urgente deve ser menor ou igual ao início recomendado.")
        if not isinstance(self.alert_days, list) or not all(
            isinstance(value, int) and value > 0 for value in self.alert_days
        ):
            raise ValidationError({"alert_days": "Informe uma lista de dias inteiros positivos."})

    @classmethod
    def load(cls) -> GovernanceSettings:
        instance, _ = cls.objects.get_or_create(singleton=1)
        return instance


class GovernanceBody(TimeStampedUUIDModel):
    code = models.CharField(max_length=60)
    name = models.CharField(max_length=220)
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="governance_bodies",
    )
    mandate = models.TextField()
    chair = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="chaired_governance_bodies",
    )
    members = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="governance_bodies",
    )
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["unit__code", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["code"],
                condition=models.Q(unit__isnull=True),
                name="uniq_global_governance_body_code",
            ),
            models.UniqueConstraint(
                fields=["unit", "code"],
                condition=models.Q(unit__isnull=False),
                name="uniq_unit_governance_body_code",
            ),
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if not self._state.adding and self.unit_id is not None:
            previous_unit_id = type(self).objects.filter(pk=self.pk).values_list("unit_id", flat=True).first()
            if previous_unit_id != self.unit_id:
                if self.governance_decisions.exclude(unit_id=self.unit_id).exists():
                    raise ValidationError(
                        {"unit": "A unidade não pode mudar enquanto houver decisões de outro escopo."}
                    )
                if self.approved_guiding_document_revisions.exclude(document__unit_id=self.unit_id).exists():
                    raise ValidationError(
                        {
                            "unit": (
                                "A unidade não pode mudar enquanto houver revisões de documentos "
                                "de outro escopo."
                            )
                        }
                    )
        if self.chair_id and not self.chair.is_active:
            raise ValidationError({"chair": "A presidência deve ser atribuída a uma pessoa ativa."})
        if self.chair_id and not has_action_capability(
            self.chair,
            CapabilityCode.GOVERNANCE_MANAGE,
            "create" if self._state.adding else "update",
            unit_id=str(self.unit_id or ""),
        ):
            raise ValidationError({"chair": "A presidência deve atuar no escopo da instância."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        self.clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.name}"


def _validate_reference(value: ReferenceValue | None, kind: str, field: str) -> None:
    if value is not None and value.kind != kind:
        raise ValidationError({field: f"Selecione um valor do tipo {ReferenceValueKind(kind).label}."})


class ObjectiveStatus(models.TextChoices):
    PLANNED = "PLANNED", "Planejado"
    ACTIVE = "ACTIVE", "Em execução"
    AT_RISK = "AT_RISK", "Em risco"
    ACHIEVED = "ACHIEVED", "Alcançado"
    CANCELLED = "CANCELLED", "Cancelado"


class ICTStrategicObjective(TimeStampedUUIDModel):
    code = models.CharField(max_length=60)
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="ict_strategic_objectives",
    )
    status = models.CharField(max_length=12, choices=ObjectiveStatus.choices, default=ObjectiveStatus.PLANNED)
    progress_percent = models.PositiveSmallIntegerField(
        default=0, validators=[MinValueValidator(0), MaxValueValidator(100)]
    )
    last_monitoring_period = models.ForeignKey(
        "PlanningMonitoringPeriod",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="consolidated_objectives",
        editable=False,
    )

    class Meta:
        ordering = ["status", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["unit", "code"],
                condition=models.Q(unit__isnull=False),
                name="uniq_ict_objective_unit_code",
            ),
            models.UniqueConstraint(
                fields=["code"],
                condition=models.Q(unit__isnull=True),
                name="uniq_global_ict_objective_code",
            ),
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.status == ObjectiveStatus.ACHIEVED and self.progress_percent != 100:
            raise ValidationError({"progress_percent": "Um objetivo alcançado deve estar em 100%."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if not self._state.adding:
            previous = type(self).objects.only("code", "unit_id").get(pk=self.pk)
            if previous.code != self.code or previous.unit_id != self.unit_id:
                raise ValidationError("O código e o escopo do objetivo são imutáveis.")
        self.full_clean()
        super().save(*args, **kwargs)

    def _resolved_definition(self):
        if getattr(self, "_definition_resolved", False):
            return getattr(self, "resolved_definition", None)
        today = timezone.localdate()
        definitions = self.versions.select_related("owner", "plan_revision__plan__cycle").prefetch_related(
            "services", "processes"
        )
        active = (
            definitions.filter(
                plan_revision__state__in=["APPROVED", "SUPERSEDED"],
                start_date__lte=today,
                target_date__gte=today,
            )
            .order_by("-start_date", "-plan_revision__approved_at")
            .first()
        )
        if active:
            return active
        ended = (
            definitions.filter(
                plan_revision__state__in=["APPROVED", "SUPERSEDED"],
                target_date__lt=today,
            )
            .order_by("-target_date", "-plan_revision__approved_at")
            .first()
        )
        if ended:
            return ended
        return (
            definitions.filter(
                plan_revision__state="APPROVED",
                start_date__gt=today,
            )
            .order_by("start_date", "plan_revision__approved_at")
            .first()
        )

    @property
    def title(self) -> str:
        definition = self._resolved_definition()
        return definition.title if definition else self.code

    @property
    def description(self) -> str:
        definition = self._resolved_definition()
        return definition.description if definition else ""

    @property
    def target_description(self) -> str:
        definition = self._resolved_definition()
        return definition.target_description if definition else ""

    @property
    def start_date(self):
        definition = self._resolved_definition()
        return definition.start_date if definition else None

    @property
    def target_date(self):
        definition = self._resolved_definition()
        return definition.target_date if definition else None

    @property
    def owner(self):
        definition = self._resolved_definition()
        return definition.owner if definition else None

    @property
    def owner_id(self):
        definition = self._resolved_definition()
        return definition.owner_id if definition else None

    @property
    def is_overdue(self) -> bool:
        return bool(
            self.target_date
            and self.status not in {ObjectiveStatus.ACHIEVED, ObjectiveStatus.CANCELLED}
            and self.target_date < timezone.localdate()
        )

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class DecisionStatus(models.TextChoices):
    OPEN = "OPEN", "Pendente"
    IN_PROGRESS = "IN_PROGRESS", "Em implementação"
    IMPLEMENTED = "IMPLEMENTED", "Implementada"
    CANCELLED = "CANCELLED", "Cancelada"


class GovernanceDecision(TimeStampedUUIDModel):
    reference = models.CharField(max_length=60)
    title = models.CharField(max_length=220)
    unit = models.ForeignKey(OrganizationUnit, on_delete=models.PROTECT, related_name="decisions")
    decision_body = models.ForeignKey(
        GovernanceBody,
        on_delete=models.PROTECT,
        related_name="governance_decisions",
    )
    decided_on = models.DateField()
    decision = models.TextField()
    rationale = models.TextField()
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_governance_decisions",
    )
    due_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=16, choices=DecisionStatus.choices, default=DecisionStatus.OPEN)
    objective = models.ForeignKey(
        ICTStrategicObjective,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="governance_decisions",
    )
    evidence_url = models.URLField(blank=True)

    class Meta:
        ordering = ["-decided_on", "reference"]
        constraints = [
            models.UniqueConstraint(fields=["unit", "reference"], name="uniq_decision_unit_reference")
        ]

    def clean(self) -> None:
        self.reference = self.reference.strip().upper()
        if self.decision_body_id:
            if not self.decision_body.active:
                previous_body_id = (
                    type(self).objects.filter(pk=self.pk).values_list("decision_body_id", flat=True).first()
                    if not self._state.adding
                    else None
                )
                if previous_body_id != self.decision_body_id:
                    raise ValidationError({"decision_body": "Selecione uma instância decisória ativa."})
            if self.decision_body.unit_id not in {None, self.unit_id}:
                raise ValidationError(
                    {"decision_body": ("A instância decisória deve ser institucional ou da mesma unidade.")}
                )
        if self.objective_id and self.objective.unit_id not in {None, self.unit_id}:
            raise ValidationError(
                {
                    "objective": "A decisão e o objetivo devem pertencer à mesma unidade ou ao escopo institucional."
                }
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.reference = self.reference.strip().upper()
        super().save(*args, **kwargs)

    @property
    def is_overdue(self) -> bool:
        return bool(
            self.due_date
            and self.due_date < timezone.localdate()
            and self.status not in {DecisionStatus.IMPLEMENTED, DecisionStatus.CANCELLED}
        )

    def __str__(self) -> str:
        return f"{self.reference} — {self.title}"


class PlanningMode(models.TextChoices):
    SEPARATE = "SEPARATE", "PETI e PDTI separados"
    CONSOLIDATED = "CONSOLIDATED", "PETI/PDTI consolidado"


class PlanningScope(models.TextChoices):
    INSTITUTIONAL = "INSTITUTIONAL", "Institucional"
    SELECTED_UNITS = "SELECTED_UNITS", "Unidades selecionadas"


class MonitoringCadence(models.TextChoices):
    MONTHLY = "MONTHLY", "Mensal"
    BIMONTHLY = "BIMONTHLY", "Bimestral"
    QUARTERLY = "QUARTERLY", "Trimestral"
    SEMIANNUAL = "SEMIANNUAL", "Semestral"
    ANNUAL = "ANNUAL", "Anual"


class PlanningVisibility(models.TextChoices):
    PUBLIC = "PUBLIC", "Público"
    INTERNAL = "INTERNAL", "Interno"
    RESTRICTED = "RESTRICTED", "Restrito"


class ICTPlanKind(models.TextChoices):
    PETI = "PETI", "PETI"
    PDTI = "PDTI", "PDTI"
    CONSOLIDATED = "CONSOLIDATED", "PETI/PDTI consolidado"


class PlanningTemplate(TimeStampedUUIDModel):
    code = models.CharField(max_length=40, unique=True)
    name = models.CharField(max_length=180)
    description = models.TextField(blank=True)
    active = models.BooleanField(default=True)
    is_default = models.BooleanField(default=False)
    minimum_pdti_months = models.PositiveSmallIntegerField(default=24)
    maximum_review_interval_months = models.PositiveSmallIntegerField(default=12)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["is_default"],
                condition=models.Q(is_default=True),
                name="uniq_default_planning_template",
            )
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if not self.minimum_pdti_months:
            raise ValidationError({"minimum_pdti_months": "A vigência mínima deve ser positiva."})
        if not self.maximum_review_interval_months:
            raise ValidationError(
                {"maximum_review_interval_months": "O intervalo de revisão deve ser positivo."}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.name}"


class PlanningTemplateSection(TimeStampedUUIDModel):
    template = models.ForeignKey(PlanningTemplate, on_delete=models.CASCADE, related_name="optional_sections")
    code = models.CharField(max_length=60)
    title = models.CharField(max_length=220)
    applies_to = models.CharField(
        max_length=16,
        choices=ICTPlanKind.choices,
        null=True,
        blank=True,
        help_text="Vazio aplica a seção à base comum do ciclo.",
    )
    phase = models.CharField(
        max_length=16,
        choices=[
            ("PREPARATION", "Preparação"),
            ("DIAGNOSIS", "Diagnóstico"),
            ("STRATEGY", "Estratégia"),
            ("PLANNING", "Planejamento"),
        ],
    )
    sort_order = models.PositiveSmallIntegerField(default=100)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["sort_order", "title"]
        constraints = [
            models.UniqueConstraint(fields=["template", "code"], name="uniq_planning_template_section_code")
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.title


class PlanningTeamRole(models.TextChoices):
    COORDINATOR = "COORDINATOR", "Coordenação"
    MEMBER = "MEMBER", "Integrante"
    COLLABORATOR = "COLLABORATOR", "Colaborador"


class PlanningCycle(TimeStampedUUIDModel):
    external_decisions = models.BooleanField("Deliberações externas documentadas pela TI", default=False)
    code = models.CharField(max_length=40, unique=True)
    title = models.CharField(max_length=220)
    slug = models.SlugField(max_length=220, unique=True, blank=True)
    mode = models.CharField(max_length=16, choices=PlanningMode.choices)
    scope = models.CharField(max_length=20, choices=PlanningScope.choices)
    template = models.ForeignKey(PlanningTemplate, on_delete=models.PROTECT, related_name="planning_cycles")
    covered_units = models.ManyToManyField(OrganizationUnit, blank=True, related_name="planning_cycles")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_planning_cycles",
    )
    team = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        through="PlanningTeamMember",
        related_name="planning_cycles",
    )
    preparation_body = models.ForeignKey(
        GovernanceBody,
        on_delete=models.PROTECT,
        related_name="planning_preparation_cycles",
    )
    inventory_body = models.ForeignKey(
        GovernanceBody,
        on_delete=models.PROTECT,
        related_name="planning_inventory_cycles",
    )
    final_body = models.ForeignKey(
        GovernanceBody,
        on_delete=models.PROTECT,
        related_name="planning_final_cycles",
    )
    monitoring_cadence = models.CharField(
        max_length=12, choices=MonitoringCadence.choices, default=MonitoringCadence.QUARTERLY
    )
    active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_planning_cycles",
    )
    current_foundation = models.ForeignKey(
        "PlanningFoundationRevision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="current_for_cycles",
    )

    class Meta:
        ordering = ["-active", "code"]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            if (
                previous
                and self.plans.exists()
                and (
                    previous.mode != self.mode
                    or previous.scope != self.scope
                    or previous.template_id != self.template_id
                )
            ):
                raise ValidationError(
                    "Modalidade, abrangência e template são imutáveis após inicializar os planos."
                )
        if self.current_foundation_id and self.current_foundation.cycle_id != self.pk:
            raise ValidationError({"current_foundation": "A base atual deve pertencer ao mesmo ciclo."})
        if self.owner_id and not self.owner.is_active:
            raise ValidationError({"owner": "O responsável pelo ciclo deve estar ativo."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if not self.slug:
            base = slugify(f"{self.code}-{self.title}")[:200] or "planejamento"
            candidate = base
            suffix = 1
            while type(self).objects.exclude(pk=self.pk).filter(slug=candidate).exists():
                suffix += 1
                candidate = f"{base[: 210 - len(str(suffix))]}-{suffix}"
            self.slug = candidate
        self.clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class PlanningTeamMember(TimeStampedUUIDModel):
    cycle = models.ForeignKey(PlanningCycle, on_delete=models.CASCADE, related_name="team_memberships")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="planning_team_memberships",
    )
    role = models.CharField(max_length=16, choices=PlanningTeamRole.choices)
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="planning_team_memberships",
    )
    active = models.BooleanField(default=True)
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
    )

    class Meta:
        ordering = ["cycle", "role", "user__username"]
        constraints = [
            models.UniqueConstraint(fields=["cycle", "user"], name="uniq_planning_cycle_team_user")
        ]

    def clean(self) -> None:
        if self.user_id and not self.user.is_active:
            raise ValidationError({"user": "A pessoa integrante deve estar ativa."})
        if self.unit_id and self.cycle.scope == PlanningScope.SELECTED_UNITS:
            if not self.cycle.covered_units.filter(pk=self.unit_id).exists():
                raise ValidationError({"unit": "A unidade deve estar coberta pelo ciclo."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        foundation = (
            self.cycle.foundation_revisions.exclude(state=PlanningFoundationState.READY)
            .order_by("-revision")
            .first()
        )
        if foundation is None:
            foundation = self.cycle.current_foundation
        if foundation and foundation.state not in {
            PlanningFoundationState.PREPARATION_DRAFT,
            PlanningFoundationState.PREPARATION_RETURNED,
        }:
            previous = type(self).objects.filter(pk=self.pk).first() if self.pk else None
            document_fields = ("user_id", "role", "unit_id", "active", "visibility")
            if previous is None or any(
                getattr(previous, field) != getattr(self, field) for field in document_fields
            ):
                raise ValidationError("A equipe só pode mudar durante a preparação de uma revisão.")
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.cycle.code} · {self.user} · {self.get_role_display()}"


class PlanningFoundationState(models.TextChoices):
    PREPARATION_DRAFT = "PREPARATION_DRAFT", "Preparação em elaboração"
    PREPARATION_REVIEW = "PREPARATION_REVIEW", "Plano de trabalho em deliberação"
    PREPARATION_RETURNED = "PREPARATION_RETURNED", "Plano de trabalho devolvido"
    DIAGNOSIS_DRAFT = "DIAGNOSIS_DRAFT", "Diagnóstico em elaboração"
    INVENTORY_REVIEW = "INVENTORY_REVIEW", "Inventário em deliberação"
    INVENTORY_RETURNED = "INVENTORY_RETURNED", "Inventário devolvido"
    READY = "READY", "Base aprovada"


class PlanningFoundationRevision(TimeStampedUUIDModel):
    PREPARATION_FIELDS = (
        "methodology",
        "organizational_strategies",
        "work_plan",
        "preparation_visibility",
        "work_start",
        "work_end",
    )
    DIAGNOSIS_FIELDS = (
        "previous_plan_results",
        "ict_organization",
        "execution_capacity",
        "diagnosis_visibility",
    )
    cycle = models.ForeignKey(PlanningCycle, on_delete=models.PROTECT, related_name="foundation_revisions")
    revision = models.PositiveIntegerField()
    predecessor = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="successors",
    )
    state = models.CharField(
        max_length=24,
        choices=PlanningFoundationState.choices,
        default=PlanningFoundationState.PREPARATION_DRAFT,
    )
    methodology = models.TextField()
    organizational_strategies = models.TextField()
    work_plan = models.TextField()
    preparation_visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
    )
    work_start = models.DateField()
    work_end = models.DateField()
    previous_plan_results = models.TextField(blank=True)
    ict_organization = models.TextField(blank=True)
    execution_capacity = models.TextField(blank=True)
    diagnosis_visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
    )
    preparation_hash = models.CharField(max_length=64, blank=True, editable=False)
    diagnosis_hash = models.CharField(max_length=64, blank=True, editable=False)
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_planning_foundations",
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    decision_recorder = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="planning_foundation_decisions",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_planning_foundations",
    )
    preparation_carried_from = models.ForeignKey(
        "PlanningDecision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="carried_preparation_foundations",
    )
    inventory_carried_from = models.ForeignKey(
        "PlanningDecision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="carried_inventory_foundations",
    )

    class Meta:
        ordering = ["cycle", "-revision"]
        constraints = [
            models.UniqueConstraint(fields=["cycle", "revision"], name="uniq_planning_foundation_revision"),
            models.UniqueConstraint(
                fields=["cycle"],
                condition=models.Q(
                    state__in=[
                        PlanningFoundationState.PREPARATION_DRAFT,
                        PlanningFoundationState.PREPARATION_REVIEW,
                        PlanningFoundationState.PREPARATION_RETURNED,
                        PlanningFoundationState.DIAGNOSIS_DRAFT,
                        PlanningFoundationState.INVENTORY_REVIEW,
                        PlanningFoundationState.INVENTORY_RETURNED,
                    ]
                ),
                name="uniq_open_planning_foundation",
            ),
        ]

    def clean(self) -> None:
        if self.work_end and self.work_start and self.work_end < self.work_start:
            raise ValidationError({"work_end": "O fim do trabalho não pode anteceder o início."})
        if self.predecessor_id:
            if self.predecessor.cycle_id != self.cycle_id:
                raise ValidationError({"predecessor": "A versão anterior deve pertencer ao ciclo."})
            if self.predecessor.revision >= self.revision:
                raise ValidationError({"predecessor": "A versão anterior deve ter número menor."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            if previous and previous.state == PlanningFoundationState.READY:
                raise ValidationError("Bases aprovadas são imutáveis.")
            if previous and previous.state in {
                PlanningFoundationState.PREPARATION_REVIEW,
                PlanningFoundationState.INVENTORY_REVIEW,
            }:
                frozen = self.PREPARATION_FIELDS + self.DIAGNOSIS_FIELDS
                if any(getattr(previous, field) != getattr(self, field) for field in frozen):
                    raise ValidationError("O conteúdo submetido é imutável durante a deliberação.")
            if (
                previous
                and previous.state
                in {
                    PlanningFoundationState.DIAGNOSIS_DRAFT,
                    PlanningFoundationState.INVENTORY_RETURNED,
                }
                and any(getattr(previous, field) != getattr(self, field) for field in self.PREPARATION_FIELDS)
            ):
                raise ValidationError("A preparação aprovada é imutável.")
        self.full_clean(exclude=["preparation_carried_from", "inventory_carried_from"])
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.state == PlanningFoundationState.READY:
            raise ValidationError("Bases aprovadas não podem ser excluídas.")
        return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.cycle.code} · base {self.revision}"


class FoundationItemPhase(models.TextChoices):
    PREPARATION = "PREPARATION", "Preparação"
    DIAGNOSIS = "DIAGNOSIS", "Diagnóstico"


class PlanningFoundationContent(TimeStampedUUIDModel):
    content_phase = FoundationItemPhase.PREPARATION

    foundation = models.ForeignKey(
        PlanningFoundationRevision,
        on_delete=models.CASCADE,
        related_name="%(class)ss",
    )
    phase = models.CharField(max_length=12, choices=FoundationItemPhase.choices, editable=False)
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
    )
    sort_order = models.PositiveSmallIntegerField(default=100)

    class Meta:
        abstract = True
        ordering = ["sort_order", "created_at"]

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.phase = self.content_phase
        foundation_state = PlanningFoundationRevision.objects.values_list("state", flat=True).get(
            pk=self.foundation_id
        )
        blocked = {
            PlanningFoundationState.PREPARATION_REVIEW,
            PlanningFoundationState.INVENTORY_REVIEW,
            PlanningFoundationState.READY,
        }
        if foundation_state in blocked:
            raise ValidationError("O conteúdo não pode mudar durante ou após a deliberação.")
        if self.content_phase == FoundationItemPhase.PREPARATION and foundation_state in {
            PlanningFoundationState.DIAGNOSIS_DRAFT,
            PlanningFoundationState.INVENTORY_RETURNED,
        }:
            raise ValidationError("A preparação já foi aprovada e não pode ser alterada.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        foundation_state = PlanningFoundationRevision.objects.values_list("state", flat=True).get(
            pk=self.foundation_id
        )
        if foundation_state not in {
            PlanningFoundationState.PREPARATION_DRAFT,
            PlanningFoundationState.PREPARATION_RETURNED,
            PlanningFoundationState.DIAGNOSIS_DRAFT,
            PlanningFoundationState.INVENTORY_RETURNED,
        }:
            raise ValidationError("O conteúdo não pode ser excluído neste estado.")
        phase = self.phase or self.content_phase
        if phase == FoundationItemPhase.PREPARATION and foundation_state in {
            PlanningFoundationState.DIAGNOSIS_DRAFT,
            PlanningFoundationState.INVENTORY_RETURNED,
        }:
            raise ValidationError("A preparação já foi aprovada e não pode ser excluída.")
        return super().delete(*args, **kwargs)


class PlanningReferenceDocument(PlanningFoundationContent):
    code = models.CharField(max_length=60)
    title = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    url = models.URLField(blank=True)

    class Meta(PlanningFoundationContent.Meta):
        constraints = [
            models.UniqueConstraint(fields=["foundation", "code"], name="uniq_planning_reference_code")
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class PlanningGuidingDocument(PlanningFoundationContent):
    """Exact approved institutional-plan revision selected as planning context."""

    document_revision = models.ForeignKey(
        "GuidingDocumentRevision",
        on_delete=models.PROTECT,
        related_name="planning_sources",
    )

    class Meta(PlanningFoundationContent.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["foundation", "document_revision"],
                name="uniq_planning_guiding_document",
            )
        ]

    def clean(self) -> None:
        revision = self.document_revision
        if revision.document.kind != GuidingDocumentKind.INSTITUTIONAL_PLAN:
            raise ValidationError({"document_revision": "Selecione uma revisão de plano institucional."})
        if revision.state != GuidingDocumentRevisionState.APPROVED:
            raise ValidationError({"document_revision": "O plano institucional deve estar aprovado."})
        if not GuidingDocument.objects.filter(
            pk=revision.document_id,
            current_revision_id=revision.pk,
        ).exists():
            raise ValidationError({"document_revision": "Selecione a revisão institucional vigente."})
        today = timezone.localdate()
        if (
            not revision.effective_from
            or revision.effective_from > today
            or (revision.effective_to and revision.effective_to < today)
        ):
            raise ValidationError({"document_revision": "O plano institucional deve estar vigente."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return str(self.document_revision)


class PlanningPrinciple(PlanningFoundationContent):
    code = models.CharField(max_length=60)
    title = models.CharField(max_length=220)
    description = models.TextField()
    source = models.CharField(max_length=255, blank=True)

    class Meta(PlanningFoundationContent.Meta):
        constraints = [
            models.UniqueConstraint(fields=["foundation", "code"], name="uniq_planning_principle_code")
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)


class PlanningSWOTKind(models.TextChoices):
    STRENGTH = "STRENGTH", "Força"
    WEAKNESS = "WEAKNESS", "Fraqueza"
    OPPORTUNITY = "OPPORTUNITY", "Oportunidade"
    THREAT = "THREAT", "Ameaça"


class PlanningSWOTItem(PlanningFoundationContent):
    content_phase = FoundationItemPhase.DIAGNOSIS

    kind = models.CharField(max_length=12, choices=PlanningSWOTKind.choices)
    description = models.TextField()


class PlanningFoundationSection(PlanningFoundationContent):
    template_section = models.ForeignKey(
        PlanningTemplateSection,
        on_delete=models.PROTECT,
        related_name="foundation_contents",
    )
    title = models.CharField(max_length=220)
    body = models.TextField()

    class Meta(PlanningFoundationContent.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["foundation", "template_section"],
                name="uniq_planning_foundation_section",
            )
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.content_phase = (
            FoundationItemPhase.DIAGNOSIS
            if self.template_section.phase == "DIAGNOSIS"
            else FoundationItemPhase.PREPARATION
        )
        super().save(*args, **kwargs)


class PlanningNeedCampaignState(models.TextChoices):
    DRAFT = "DRAFT", "Rascunho"
    OPEN = "OPEN", "Aberta"
    CLOSED = "CLOSED", "Encerrada"
    CONSOLIDATED = "CONSOLIDATED", "Consolidada"


class PlanningNeedCampaign(TimeStampedUUIDModel):
    foundation = models.OneToOneField(
        PlanningFoundationRevision,
        on_delete=models.CASCADE,
        related_name="need_campaign",
    )
    title = models.CharField(max_length=220)
    instructions = models.TextField()
    starts_on = models.DateField()
    ends_on = models.DateField()
    state = models.CharField(
        max_length=12,
        choices=PlanningNeedCampaignState.choices,
        default=PlanningNeedCampaignState.DRAFT,
    )
    opened_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_planning_need_campaigns",
    )

    def clean(self) -> None:
        if self.ends_on and self.starts_on and self.ends_on < self.starts_on:
            raise ValidationError({"ends_on": "O fim da coleta não pode anteceder o início."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            if previous and previous.state != PlanningNeedCampaignState.DRAFT:
                frozen = ("foundation_id", "title", "instructions", "starts_on", "ends_on")
                if any(getattr(previous, field) != getattr(self, field) for field in frozen):
                    raise ValidationError("A configuração de uma campanha aberta é imutável.")
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.title


class PlanningNeedCategory(models.TextChoices):
    INFORMATION = "INFORMATION", "Informação"
    SERVICE = "SERVICE", "Serviço de TIC"
    INFRASTRUCTURE = "INFRASTRUCTURE", "Infraestrutura de TIC"
    CONTRACTING = "CONTRACTING", "Contratação de TIC"
    PERSONNEL = "PERSONNEL", "Pessoal de TIC"
    OTHER = "OTHER", "Outra"


class PlanningNeedState(models.TextChoices):
    DRAFT = "DRAFT", "Rascunho"
    SUBMITTED = "SUBMITTED", "Submetida"
    RETURNED = "RETURNED", "Devolvida"
    ACCEPTED = "ACCEPTED", "Aceita"
    MERGED = "MERGED", "Fundida"
    REJECTED = "REJECTED", "Rejeitada"


class PlanningNeed(TimeStampedUUIDModel):
    products = models.ManyToManyField(
        Product, blank=True, related_name="planningneeds", verbose_name="Produtos"
    )
    applications = models.ManyToManyField(
        Application, blank=True, related_name="planningneeds", verbose_name="Aplicações"
    )
    configuration_items = models.ManyToManyField(
        ConfigurationItem, blank=True, related_name="planningneeds", verbose_name="Itens de configuração"
    )
    campaign = models.ForeignKey(PlanningNeedCampaign, on_delete=models.CASCADE, related_name="needs")
    code = models.CharField(max_length=60)
    unit = models.ForeignKey(OrganizationUnit, on_delete=models.PROTECT, related_name="planning_needs")
    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="requested_planning_needs",
    )
    category = models.CharField(max_length=16, choices=PlanningNeedCategory.choices)
    title = models.CharField(max_length=220)
    description = models.TextField()
    justification = models.TextField()
    expected_outcome = models.TextField()
    alignment_rationale = models.TextField(blank=True)
    state = models.CharField(
        max_length=12, choices=PlanningNeedState.choices, default=PlanningNeedState.DRAFT
    )
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
    )
    services = models.ManyToManyField(Service, blank=True, related_name="planning_needs")
    processes = models.ManyToManyField(ITProcess, blank=True, related_name="planning_needs")
    contracts = models.ManyToManyField(Contract, blank=True, related_name="planning_needs")
    merged_into = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="merged_needs",
    )
    decision_reason = models.TextField(blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="decided_planning_needs",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    manual_rank = models.PositiveIntegerField(null=True, blank=True)
    rank_override_reason = models.TextField(blank=True)

    class Meta:
        ordering = ["manual_rank", "code"]
        constraints = [
            models.UniqueConstraint(fields=["campaign", "unit", "code"], name="uniq_planning_need_code")
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.merged_into_id:
            if self.merged_into_id == self.pk:
                raise ValidationError({"merged_into": "Uma necessidade não pode ser fundida nela mesma."})
            if self.merged_into.campaign_id != self.campaign_id:
                raise ValidationError({"merged_into": "A necessidade de destino deve ser da campanha."})
        if self.state in {PlanningNeedState.MERGED, PlanningNeedState.REJECTED} and not self.decision_reason:
            raise ValidationError({"decision_reason": "Informe a justificativa da decisão."})
        if self.manual_rank and not self.rank_override_reason:
            raise ValidationError({"rank_override_reason": "Justifique a alteração manual da classificação."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            if previous and previous.state not in {
                PlanningNeedState.DRAFT,
                PlanningNeedState.RETURNED,
            }:
                frozen = (
                    "campaign_id",
                    "code",
                    "unit_id",
                    "requester_id",
                    "category",
                    "title",
                    "description",
                    "justification",
                    "expected_outcome",
                    "alignment_rationale",
                    "visibility",
                )
                if any(getattr(previous, field) != getattr(self, field) for field in frozen):
                    raise ValidationError("O conteúdo de uma necessidade submetida é imutável.")
            if (
                previous
                and self.campaign.foundation.state
                in {
                    PlanningFoundationState.INVENTORY_REVIEW,
                    PlanningFoundationState.READY,
                }
                and (
                    previous.manual_rank != self.manual_rank
                    or previous.rank_override_reason != self.rank_override_reason
                )
            ):
                raise ValidationError("A classificação do inventário aprovado é imutável.")
        self.full_clean(exclude=["services", "processes", "contracts"])
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        state = type(self).objects.values_list("state", flat=True).get(pk=self.pk)
        if state not in {
            PlanningNeedState.DRAFT,
            PlanningNeedState.RETURNED,
        }:
            raise ValidationError("Necessidades com histórico de decisão não podem ser excluídas.")
        return super().delete(*args, **kwargs)

    @property
    def weighted_score(self) -> Decimal:
        scores = list(self.scores.select_related("criterion"))
        total_weight = sum((item.criterion.weight for item in scores), Decimal("0"))
        if not total_weight:
            return Decimal("0")
        value = sum((Decimal(item.value) * item.criterion.weight for item in scores), Decimal("0"))
        return (value / total_weight).quantize(Decimal("0.01"))

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class PlanningNeedAlignment(TimeStampedUUIDModel):
    need = models.ForeignKey(
        PlanningNeed,
        on_delete=models.CASCADE,
        related_name="institutional_alignments",
    )
    institutional_objective_version = models.ForeignKey(
        "InstitutionalObjectiveVersion",
        on_delete=models.PROTECT,
        related_name="need_alignments",
    )
    rationale = models.TextField()
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
    )

    class Meta:
        ordering = ["institutional_objective_version__sort_order", "created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["need", "institutional_objective_version"],
                name="uniq_planning_need_oei_alignment",
            )
        ]

    def clean(self) -> None:
        if not self.need_id or not self.institutional_objective_version_id:
            return
        if not self.rationale.strip():
            raise ValidationError({"rationale": "Informe a justificativa do alinhamento."})
        if (
            self.need.campaign.state == PlanningNeedCampaignState.CONSOLIDATED
            or self.need.campaign.foundation.state
            in {PlanningFoundationState.INVENTORY_REVIEW, PlanningFoundationState.READY}
        ):
            raise ValidationError("O alinhamento do inventário consolidado é imutável.")
        need_state = PlanningNeed.objects.filter(pk=self.need_id).values_list("state", flat=True).first()
        if need_state not in {
            PlanningNeedState.DRAFT,
            PlanningNeedState.RETURNED,
            PlanningNeedState.SUBMITTED,
        }:
            raise ValidationError("O alinhamento de uma necessidade submetida é imutável.")
        foundation = self.need.campaign.foundation
        if not PlanningGuidingDocument.objects.filter(
            foundation=foundation,
            document_revision_id=self.institutional_objective_version.document_revision_id,
        ).exists():
            raise ValidationError(
                {
                    "institutional_objective_version": (
                        "O OEI deve pertencer a um documento selecionado para o ciclo."
                    )
                }
            )

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        PlanningNeedCampaign.objects.select_for_update().get(pk=self.need.campaign_id)
        self.need = PlanningNeed.objects.select_for_update().get(pk=self.need_id)
        self.rationale = self.rationale.strip()
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.need_id != self.need_id:
                raise ValidationError("A necessidade do alinhamento é imutável.")
        self.full_clean()
        super().save(*args, **kwargs)

    @transaction.atomic
    def delete(self, *args: Any, **kwargs: Any):
        PlanningNeedCampaign.objects.select_for_update().get(pk=self.need.campaign_id)
        self.need = PlanningNeed.objects.select_for_update().get(pk=self.need_id)
        if (
            self.need.campaign.state == PlanningNeedCampaignState.CONSOLIDATED
            or self.need.campaign.foundation.state
            in {PlanningFoundationState.INVENTORY_REVIEW, PlanningFoundationState.READY}
        ):
            raise ValidationError("O alinhamento do inventário consolidado é imutável.")
        need_state = PlanningNeed.objects.values_list("state", flat=True).get(pk=self.need_id)
        if need_state not in {
            PlanningNeedState.DRAFT,
            PlanningNeedState.RETURNED,
            PlanningNeedState.SUBMITTED,
        }:
            raise ValidationError("O alinhamento de uma necessidade submetida é imutável.")
        return super().delete(*args, **kwargs)


class PlanningPriorityCriterion(TimeStampedUUIDModel):
    foundation = models.ForeignKey(
        PlanningFoundationRevision,
        on_delete=models.CASCADE,
        related_name="priority_criteria",
    )
    code = models.CharField(max_length=60)
    name = models.CharField(max_length=180)
    description = models.TextField()
    weight = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01")), MaxValueValidator(Decimal("100"))],
    )
    sort_order = models.PositiveSmallIntegerField(default=100)
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
    )

    class Meta:
        ordering = ["sort_order", "code"]
        constraints = [
            models.UniqueConstraint(fields=["foundation", "code"], name="uniq_planning_priority_criterion")
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        editable_diagnosis = self.foundation.state in {
            PlanningFoundationState.DIAGNOSIS_DRAFT,
            PlanningFoundationState.INVENTORY_RETURNED,
        }
        annual_preparation = bool(
            self.foundation.predecessor_id
            and self.foundation.state == PlanningFoundationState.PREPARATION_DRAFT
        )
        if not editable_diagnosis and not annual_preparation:
            raise ValidationError("Critérios só podem mudar durante o diagnóstico.")
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        editable_diagnosis = self.foundation.state in {
            PlanningFoundationState.DIAGNOSIS_DRAFT,
            PlanningFoundationState.INVENTORY_RETURNED,
        }
        annual_preparation = bool(
            self.foundation.predecessor_id
            and self.foundation.state == PlanningFoundationState.PREPARATION_DRAFT
        )
        if not editable_diagnosis and not annual_preparation:
            raise ValidationError("Critérios só podem ser removidos durante o diagnóstico.")
        return super().delete(*args, **kwargs)


class PlanningNeedScore(TimeStampedUUIDModel):
    need = models.ForeignKey(PlanningNeed, on_delete=models.CASCADE, related_name="scores")
    criterion = models.ForeignKey(PlanningPriorityCriterion, on_delete=models.CASCADE, related_name="scores")
    value = models.PositiveSmallIntegerField(validators=[MinValueValidator(0), MaxValueValidator(5)])
    rationale = models.TextField(blank=True)
    scored_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="planning_need_scores",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["need", "criterion"], name="uniq_planning_need_criterion_score")
        ]

    def clean(self) -> None:
        if self.need.campaign.foundation_id != self.criterion.foundation_id:
            raise ValidationError("A necessidade e o critério devem pertencer à mesma base.")

    def save(self, *args: Any, **kwargs: Any) -> None:
        foundation = self.need.campaign.foundation
        editable_diagnosis = foundation.state in {
            PlanningFoundationState.DIAGNOSIS_DRAFT,
            PlanningFoundationState.INVENTORY_RETURNED,
        }
        annual_preparation = bool(
            foundation.predecessor_id and foundation.state == PlanningFoundationState.PREPARATION_DRAFT
        )
        if not editable_diagnosis and not annual_preparation:
            raise ValidationError("As notas do inventário aprovado são imutáveis.")
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        foundation = self.need.campaign.foundation
        editable_diagnosis = foundation.state in {
            PlanningFoundationState.DIAGNOSIS_DRAFT,
            PlanningFoundationState.INVENTORY_RETURNED,
        }
        annual_preparation = bool(
            foundation.predecessor_id and foundation.state == PlanningFoundationState.PREPARATION_DRAFT
        )
        if not editable_diagnosis and not annual_preparation:
            raise ValidationError("As notas do inventário aprovado são imutáveis.")
        return super().delete(*args, **kwargs)


class ICTPlan(TimeStampedUUIDModel):
    cycle = models.ForeignKey(PlanningCycle, on_delete=models.PROTECT, related_name="plans")
    kind = models.CharField(max_length=16, choices=ICTPlanKind.choices)
    code = models.CharField(max_length=60)
    title = models.CharField(max_length=255)
    slug = models.SlugField(max_length=220, unique=True, blank=True)
    current_revision = models.ForeignKey(
        "ICTPlanRevision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="current_for_plans",
    )

    class Meta:
        ordering = ["cycle", "kind"]
        constraints = [
            models.UniqueConstraint(fields=["cycle", "kind"], name="uniq_cycle_plan_kind"),
            models.UniqueConstraint(fields=["cycle", "code"], name="uniq_cycle_plan_code"),
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.cycle.mode == PlanningMode.CONSOLIDATED and self.kind != ICTPlanKind.CONSOLIDATED:
            raise ValidationError({"kind": "Um ciclo consolidado aceita somente o plano consolidado."})
        if self.cycle.mode == PlanningMode.SEPARATE and self.kind == ICTPlanKind.CONSOLIDATED:
            raise ValidationError({"kind": "Um ciclo separado aceita somente PETI e PDTI."})
        if self.current_revision_id and self.current_revision.plan_id != self.pk:
            raise ValidationError({"current_revision": "A revisão atual deve pertencer ao plano."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if not self.slug:
            base = slugify(f"{self.cycle.code}-{self.code}")[:200] or "plano-tic"
            candidate = base
            suffix = 1
            while type(self).objects.exclude(pk=self.pk).filter(slug=candidate).exists():
                suffix += 1
                candidate = f"{base[: 210 - len(str(suffix))]}-{suffix}"
            self.slug = candidate
        self.clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class ICTPlanRevisionState(models.TextChoices):
    DRAFT = "DRAFT", "Rascunho"
    REVIEW = "REVIEW", "Em deliberação"
    RETURNED = "RETURNED", "Devolvido"
    APPROVED = "APPROVED", "Aprovado"
    SUPERSEDED = "SUPERSEDED", "Substituído"


class ICTPlanOrigin(models.TextChoices):
    NATIVE = "NATIVE", "Elaborado no GovTIC"
    LEGACY = "LEGACY", "Histórico importado"


def _add_months(value: date, months: int) -> date:
    from calendar import monthrange

    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    return date(year, month, min(value.day, monthrange(year, month)[1]))


class ICTPlanRevision(TimeStampedUUIDModel):
    DOCUMENT_FIELDS = (
        "plan_id",
        "foundation_id",
        "revision",
        "origin",
        "predecessor_id",
        "strategic_plan_revision_id",
        "start_date",
        "end_date",
        "next_review",
        "presentation",
        "introduction",
        "terms_and_abbreviations",
        "narrative_visibility",
        "no_personnel_reason",
        "no_budget_reason",
    )
    plan = models.ForeignKey(ICTPlan, on_delete=models.PROTECT, related_name="revisions")
    foundation = models.ForeignKey(
        PlanningFoundationRevision,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="plan_revisions",
    )
    revision = models.PositiveIntegerField()
    origin = models.CharField(max_length=8, choices=ICTPlanOrigin.choices, default=ICTPlanOrigin.NATIVE)
    predecessor = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="successors",
    )
    strategic_plan_revision = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="derived_pdti_revisions",
    )
    start_date = models.DateField()
    end_date = models.DateField()
    next_review = models.DateField()
    state = models.CharField(
        max_length=12,
        choices=ICTPlanRevisionState.choices,
        default=ICTPlanRevisionState.DRAFT,
    )
    presentation = models.TextField()
    introduction = models.TextField()
    terms_and_abbreviations = models.TextField(blank=True)
    narrative_visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
    )
    no_personnel_reason = models.TextField(
        blank=True, verbose_name="Sem previsão adicional de pessoal — justificativa"
    )
    no_budget_reason = models.TextField(
        blank=True, verbose_name="Sem previsão orçamentária adicional — justificativa"
    )
    content_hash = models.CharField(max_length=64, blank=True, editable=False)
    snapshot_sha256 = models.CharField(max_length=64, blank=True, editable=False)
    snapshot = models.JSONField(default=dict, blank=True, editable=False)
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_ict_plan_revisions",
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    decision_recorder = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="ict_plan_revision_decisions",
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_ict_plan_revisions",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_ict_plan_revisions",
    )
    approval_carried_from = models.ForeignKey(
        "PlanningDecision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="carried_plan_revisions",
    )

    class Meta:
        ordering = ["plan", "-revision"]
        constraints = [
            models.UniqueConstraint(fields=["plan", "revision"], name="uniq_ict_plan_revision"),
            models.UniqueConstraint(
                fields=["plan"],
                condition=models.Q(
                    state__in=[
                        ICTPlanRevisionState.DRAFT,
                        ICTPlanRevisionState.REVIEW,
                        ICTPlanRevisionState.RETURNED,
                    ]
                ),
                name="uniq_open_ict_plan_revision",
            ),
            models.UniqueConstraint(
                fields=["plan"],
                condition=models.Q(state=ICTPlanRevisionState.APPROVED),
                name="uniq_approved_ict_plan_revision",
            ),
        ]

    def clean(self) -> None:
        if self.end_date and self.start_date and self.end_date < self.start_date:
            raise ValidationError({"end_date": "O fim da vigência não pode anteceder o início."})
        if self.next_review and self.start_date:
            review_base = self.predecessor.next_review if self.predecessor_id else self.start_date
            maximum_review = _add_months(review_base, self.plan.cycle.template.maximum_review_interval_months)
            if self.next_review > maximum_review:
                raise ValidationError(
                    {"next_review": "A revisão excede o intervalo máximo definido pelo template."}
                )
            if self.next_review > self.end_date:
                raise ValidationError({"next_review": "A revisão não pode ocorrer após o fim da vigência."})
        if self.plan.kind == ICTPlanKind.PDTI and self.start_date and self.end_date:
            minimum_end = _add_months(self.start_date, self.plan.cycle.template.minimum_pdti_months)
            if self.end_date < minimum_end:
                raise ValidationError(
                    {"end_date": "A vigência do PDTI é menor que o mínimo definido pelo template."}
                )
            if not self.strategic_plan_revision_id:
                raise ValidationError({"strategic_plan_revision": "Vincule uma revisão aprovada do PETI."})
        if self.strategic_plan_revision_id:
            strategic = self.strategic_plan_revision
            if strategic.plan.cycle_id != self.plan.cycle_id or strategic.plan.kind != ICTPlanKind.PETI:
                raise ValidationError({"strategic_plan_revision": "O PETI deve pertencer ao mesmo ciclo."})
            if strategic.state != ICTPlanRevisionState.APPROVED:
                raise ValidationError({"strategic_plan_revision": "O PETI vinculado deve estar aprovado."})
            if self.start_date < strategic.start_date or self.end_date > strategic.end_date:
                raise ValidationError(
                    {"end_date": "A vigência do PDTI deve estar contida na vigência do PETI."}
                )
        if self.origin == ICTPlanOrigin.NATIVE and not self.foundation_id:
            raise ValidationError({"foundation": "Uma revisão nativa exige uma base de planejamento."})
        if self.origin == ICTPlanOrigin.LEGACY and self.foundation_id:
            raise ValidationError({"foundation": "Um plano histórico não possui base estruturada."})
        if self.foundation_id and self.foundation.cycle_id != self.plan.cycle_id:
            raise ValidationError({"foundation": "A base deve pertencer ao mesmo ciclo."})
        if self.predecessor_id and self.predecessor.plan_id != self.plan_id:
            raise ValidationError({"predecessor": "A revisão anterior deve pertencer ao plano."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            if previous and previous.state in {
                ICTPlanRevisionState.APPROVED,
                ICTPlanRevisionState.SUPERSEDED,
            }:
                raise ValidationError("Revisões aprovadas são imutáveis.")
            if (
                previous
                and previous.state == ICTPlanRevisionState.REVIEW
                and any(
                    getattr(previous, field) != getattr(self, field)
                    for field in (
                        *self.DOCUMENT_FIELDS,
                        "content_hash",
                        *(("snapshot", "snapshot_sha256") if previous.snapshot else ()),
                    )
                )
            ):
                raise ValidationError("A minuta submetida é imutável durante a deliberação.")
        self.full_clean(exclude=["approval_carried_from"])
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.state not in {ICTPlanRevisionState.DRAFT, ICTPlanRevisionState.RETURNED}:
            raise ValidationError("Somente revisões editáveis podem ser excluídas.")
        return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.plan.code} · revisão {self.revision}"

    @property
    def uses_legacy_alignment(self) -> bool:
        if self.state not in {
            ICTPlanRevisionState.APPROVED,
            ICTPlanRevisionState.SUPERSEDED,
        }:
            return False
        objective_revision = self.strategic_plan_revision if self.plan.kind == ICTPlanKind.PDTI else self
        if objective_revision is None:
            return True
        objectives = ICTStrategicObjectiveVersion.objects.filter(plan_revision=objective_revision)
        return (
            objectives.exists()
            and not ICTObjectiveAlignment.objects.filter(ict_objective_version__in=objectives).exists()
        )

    @property
    def requires_strategic_realignment(self) -> bool:
        if not self.foundation_id:
            return False
        return (
            PlanningGuidingDocument.objects.filter(foundation_id=self.foundation_id)
            .exclude(document_revision_id=models.F("document_revision__document__current_revision_id"))
            .exists()
        )


class ICTPlanRevisionContent(TimeStampedUUIDModel):
    plan_revision = models.ForeignKey(
        ICTPlanRevision,
        on_delete=models.CASCADE,
        related_name="%(class)ss",
    )
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
    )
    sort_order = models.PositiveSmallIntegerField(default=100)

    class Meta:
        abstract = True
        ordering = ["sort_order", "created_at"]

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        self.plan_revision = ICTPlanRevision.objects.select_for_update().get(pk=self.plan_revision_id)
        if getattr(self, "annex_id", None) and self.annex.plan_revision_id != self.plan_revision_id:
            raise ValidationError("O anexo deve pertencer à mesma revisão do plano.")
        if self.plan_revision.state not in {
            ICTPlanRevisionState.DRAFT,
            ICTPlanRevisionState.RETURNED,
        }:
            raise ValidationError("O conteúdo do plano não pode ser alterado neste estado.")
        super().save(*args, **kwargs)

    @transaction.atomic
    def delete(self, *args: Any, **kwargs: Any):
        self.plan_revision = ICTPlanRevision.objects.select_for_update().get(pk=self.plan_revision_id)
        if getattr(self, "annex_id", None) and self.annex.plan_revision_id != self.plan_revision_id:
            raise ValidationError("O anexo deve pertencer à mesma revisão do plano.")
        if self.plan_revision.state not in {
            ICTPlanRevisionState.DRAFT,
            ICTPlanRevisionState.RETURNED,
        }:
            raise ValidationError("O conteúdo do plano não pode ser excluído neste estado.")
        return super().delete(*args, **kwargs)


class PlanningNeedDispositionState(models.TextChoices):
    PENDING = "PENDING", "Pendente"
    INCLUDED = "INCLUDED", "Incluída"
    DEFERRED = "DEFERRED", "Adiada"


class PlanningNeedDisposition(ICTPlanRevisionContent):
    need = models.ForeignKey(PlanningNeed, on_delete=models.PROTECT, related_name="dispositions")
    state = models.CharField(
        max_length=12,
        choices=PlanningNeedDispositionState.choices,
        default=PlanningNeedDispositionState.PENDING,
    )
    reason = models.TextField(blank=True, verbose_name="Justificativa")

    class Meta(ICTPlanRevisionContent.Meta):
        constraints = [
            models.UniqueConstraint(fields=["plan_revision", "need"], name="uniq_plan_need_disposition")
        ]

    def clean(self):
        if not self.plan_revision_id or not self.need_id:
            return
        if self.plan_revision.plan.kind == ICTPlanKind.PETI:
            raise ValidationError("A destinação das necessidades pertence ao PDTI ou plano consolidado.")
        if (
            self.need.campaign.foundation_id != self.plan_revision.foundation_id
            or self.need.state != PlanningNeedState.ACCEPTED
        ):
            raise ValidationError("Selecione uma necessidade aceita da base desta revisão.")
        if self.state == PlanningNeedDispositionState.DEFERRED and not self.reason.strip():
            raise ValidationError({"reason": "Justifique o adiamento da necessidade."})
        self.visibility = self.need.visibility

    def save(self, *args, **kwargs):
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.plan_revision_id != self.plan_revision_id or previous.need_id != self.need_id:
                raise ValidationError("A revisão e a necessidade da decisão são imutáveis.")
        self.full_clean()
        super().save(*args, **kwargs)


class PlanningStrategicTheme(ICTPlanRevisionContent):
    code = models.CharField(max_length=60)
    title = models.CharField(max_length=220)
    description = models.TextField()

    class Meta(ICTPlanRevisionContent.Meta):
        constraints = [
            models.UniqueConstraint(fields=["plan_revision", "code"], name="uniq_planning_theme_code")
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class ICTStrategicObjectiveVersion(TimeStampedUUIDModel):
    products = models.ManyToManyField(
        Product, blank=True, related_name="ictstrategicobjectiveversions", verbose_name="Produtos"
    )
    applications = models.ManyToManyField(
        Application, blank=True, related_name="ictstrategicobjectiveversions", verbose_name="Aplicações"
    )
    configuration_items = models.ManyToManyField(
        ConfigurationItem,
        blank=True,
        related_name="ictstrategicobjectiveversions",
        verbose_name="Itens de configuração",
    )
    objective = models.ForeignKey(
        ICTStrategicObjective,
        on_delete=models.PROTECT,
        related_name="versions",
    )
    plan_revision = models.ForeignKey(
        ICTPlanRevision,
        on_delete=models.CASCADE,
        related_name="ict_objective_versions",
    )
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
    )
    sort_order = models.PositiveSmallIntegerField(default=100)
    theme = models.ForeignKey(
        PlanningStrategicTheme,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="objectives",
    )
    title = models.CharField(max_length=220)
    description = models.TextField()
    target_description = models.TextField(help_text="Resultado mensurável que caracteriza o alcance.")
    start_date = models.DateField()
    target_date = models.DateField()
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_ict_objective_versions",
    )
    services = models.ManyToManyField(
        Service,
        blank=True,
        related_name="ict_objective_versions",
    )
    processes = models.ManyToManyField(
        ITProcess,
        blank=True,
        related_name="ict_objective_versions",
    )

    class Meta:
        ordering = ["sort_order", "created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "objective"],
                name="uniq_planning_objective_identity",
            ),
        ]

    def clean(self) -> None:
        if self.target_date and self.start_date and self.target_date < self.start_date:
            raise ValidationError({"target_date": "A data-alvo não pode anteceder o início."})
        if not self.plan_revision_id:
            raise ValidationError({"plan_revision": "Vincule a definição a uma revisão de plano."})
        if self.plan_revision.state not in {
            ICTPlanRevisionState.DRAFT,
            ICTPlanRevisionState.RETURNED,
        }:
            raise ValidationError("A definição só pode ser criada ou alterada em uma revisão editável.")
        if self.theme_id and self.theme.plan_revision_id != self.plan_revision_id:
            raise ValidationError({"theme": "O tema deve pertencer à mesma revisão."})
        if self.plan_revision.plan.kind not in {ICTPlanKind.PETI, ICTPlanKind.CONSOLIDATED}:
            raise ValidationError(
                {
                    "plan_revision": (
                        "Objetivos Estratégicos de TIC (OETICs) pertencem ao PETI ou ao plano consolidado."
                    )
                }
            )
        if (
            self.start_date
            and self.target_date
            and not (
                self.plan_revision.start_date
                <= self.start_date
                <= self.target_date
                <= self.plan_revision.end_date
            )
        ):
            raise ValidationError(
                {"target_date": "O período do objetivo deve estar contido na vigência do plano."}
            )
        cycle = self.plan_revision.plan.cycle
        if (
            self.objective_id
            and self.objective.unit_id
            and cycle.scope == PlanningScope.SELECTED_UNITS
            and not cycle.covered_units.filter(pk=self.objective.unit_id).exists()
        ):
            raise ValidationError({"objective": "A unidade do objetivo não está coberta pelo ciclo."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            previous = type(self).objects.select_related("plan_revision").get(pk=self.pk)
            if previous.plan_revision.state not in {
                ICTPlanRevisionState.DRAFT,
                ICTPlanRevisionState.RETURNED,
            }:
                raise ValidationError("O conteúdo do plano não pode ser alterado neste estado.")
            if previous.objective_id != self.objective_id:
                raise ValidationError("A identidade do objetivo não pode ser alterada.")
            if previous.plan_revision_id != self.plan_revision_id:
                raise ValidationError("A revisão da definição não pode ser alterada.")
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        plan_state = ICTPlanRevision.objects.values_list("state", flat=True).get(pk=self.plan_revision_id)
        if plan_state not in {
            ICTPlanRevisionState.DRAFT,
            ICTPlanRevisionState.RETURNED,
        }:
            raise ValidationError("O conteúdo do plano não pode ser excluído neste estado.")
        objective = self.objective
        result = super().delete(*args, **kwargs)
        if (
            not objective.versions.exists()
            and not objective.governance_decisions.exists()
            and not objective.indicators.exists()
        ):
            objective.delete()
        return result

    @property
    def code(self) -> str:
        return self.objective.code

    @property
    def unit(self):
        return self.objective.unit

    @property
    def status(self) -> str:
        return self.objective.status

    @property
    def progress_percent(self) -> int:
        return self.objective.progress_percent

    @property
    def is_overdue(self) -> bool:
        return (
            self.objective.status
            not in {
                ObjectiveStatus.ACHIEVED,
                ObjectiveStatus.CANCELLED,
            }
            and self.target_date < timezone.localdate()
        )

    def __str__(self) -> str:
        return f"{self.objective.code} — {self.title}"


class ICTObjectiveAlignment(TimeStampedUUIDModel):
    ict_objective_version = models.ForeignKey(
        ICTStrategicObjectiveVersion,
        on_delete=models.CASCADE,
        related_name="institutional_alignments",
    )
    institutional_objective_version = models.ForeignKey(
        "InstitutionalObjectiveVersion",
        on_delete=models.PROTECT,
        related_name="ict_alignments",
    )
    contribution = models.TextField()
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
    )
    sort_order = models.PositiveSmallIntegerField(default=100)

    class Meta:
        ordering = ["sort_order", "created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["ict_objective_version", "institutional_objective_version"],
                name="uniq_ict_objective_oei_alignment",
            )
        ]

    def clean(self) -> None:
        if not self.contribution.strip():
            raise ValidationError({"contribution": "Descreva a contribuição para o OEI."})
        ict_version = ICTStrategicObjectiveVersion.objects.select_related("plan_revision").get(
            pk=self.ict_objective_version_id
        )
        if ict_version.plan_revision.state not in {
            ICTPlanRevisionState.DRAFT,
            ICTPlanRevisionState.RETURNED,
        }:
            raise ValidationError("O alinhamento de um OETIC submetido é imutável.")
        foundation_id = ict_version.plan_revision.foundation_id
        if (
            not foundation_id
            or not PlanningGuidingDocument.objects.filter(
                foundation_id=foundation_id,
                document_revision_id=self.institutional_objective_version.document_revision_id,
            ).exists()
        ):
            raise ValidationError(
                {
                    "institutional_objective_version": (
                        "O OEI deve pertencer a um documento selecionado para o ciclo."
                    )
                }
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.contribution = self.contribution.strip()
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.ict_objective_version_id != self.ict_objective_version_id:
                raise ValidationError("O OETIC do alinhamento é imutável.")
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        plan_state = (
            ICTStrategicObjectiveVersion.objects.filter(pk=self.ict_objective_version_id)
            .values_list("plan_revision__state", flat=True)
            .get()
        )
        if plan_state not in {
            ICTPlanRevisionState.DRAFT,
            ICTPlanRevisionState.RETURNED,
        }:
            raise ValidationError("O alinhamento de um OETIC submetido é imutável.")
        return super().delete(*args, **kwargs)


class PlanningIndicatorCommitment(ICTPlanRevisionContent):
    objective = models.ForeignKey(
        ICTStrategicObjectiveVersion,
        on_delete=models.PROTECT,
        related_name="indicator_commitments",
    )
    indicator = models.ForeignKey(
        "PerformanceIndicator",
        on_delete=models.PROTECT,
        related_name="planning_commitments",
    )
    baseline_value = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True)
    target_value = models.DecimalField(max_digits=18, decimal_places=4)
    target_date = models.DateField()
    definition_snapshot = models.JSONField(default=dict, blank=True, editable=False)
    definition_hash = models.CharField(max_length=64, blank=True, editable=False)

    class Meta(ICTPlanRevisionContent.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "indicator"],
                name="uniq_planning_indicator_commitment",
            )
        ]

    def clean(self) -> None:
        if self.objective_id and self.plan_revision_id:
            revision = self.plan_revision
            expected_revision_id = (
                revision.strategic_plan_revision_id if revision.plan.kind == ICTPlanKind.PDTI else revision.pk
            )
            if self.objective.plan_revision_id != expected_revision_id:
                raise ValidationError(
                    {"objective": "O objetivo deve pertencer à revisão estratégica aplicável."}
                )
        if self.target_date and not (
            self.plan_revision.start_date <= self.target_date <= self.plan_revision.end_date
        ):
            raise ValidationError({"target_date": "A meta deve estar dentro da vigência do plano."})
        if self.indicator_id and self.plan_revision_id:
            kind = self.plan_revision.plan.kind
            level = self.indicator.management_level
            previous_indicator_id = (
                type(self).objects.filter(pk=self.pk).values_list("indicator_id", flat=True).first()
                if self.pk
                else None
            )
            if not self.indicator.active and (
                self._state.adding or previous_indicator_id != self.indicator_id
            ):
                raise ValidationError({"indicator": "Selecione um indicador ativo."})
            if kind == ICTPlanKind.PETI and level != IndicatorManagementLevel.STRATEGIC:
                raise ValidationError({"indicator": "O PETI aceita somente indicadores estratégicos."})
            if kind == ICTPlanKind.PDTI and level not in {
                IndicatorManagementLevel.TACTICAL,
                IndicatorManagementLevel.OPERATIONAL,
            }:
                raise ValidationError(
                    {"indicator": "Compromissos próprios do PDTI devem ser táticos ou operacionais."}
                )
            if self.indicator.periodicity != self.plan_revision.plan.cycle.monitoring_cadence:
                raise ValidationError(
                    {"indicator": "A periodicidade do indicador deve coincidir com a cadência do plano."}
                )
            cycle = self.plan_revision.plan.cycle
            if (
                cycle.scope != PlanningScope.INSTITUTIONAL
                and self.indicator.unit_id
                and not cycle.covered_units.filter(pk=self.indicator.unit_id).exists()
            ):
                raise ValidationError(
                    {"indicator": "O indicador está fora do escopo organizacional do ciclo."}
                )

    def sync_definition(self) -> None:
        self.definition_snapshot = self.indicator.definition_snapshot()
        self.definition_hash = self.indicator.definition_hash

    @property
    def definition_stale(self) -> bool:
        return bool(self.definition_hash and self.definition_hash != self.indicator.definition_hash)

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.indicator_id and (
            not self.definition_hash or self.definition_snapshot.get("id") != str(self.indicator_id)
        ):
            self.sync_definition()
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.indicator.code} — {self.indicator.name}"


class PlanningGoal(ICTPlanRevisionContent):
    code = models.CharField(max_length=60)
    title = models.CharField(max_length=220)
    description = models.TextField()
    target_description = models.TextField()
    target_date = models.DateField()
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_planning_goals",
    )
    strategic_objective = models.ForeignKey(
        ICTStrategicObjectiveVersion,
        on_delete=models.PROTECT,
        related_name="goals",
    )
    indicator_commitments = models.ManyToManyField(
        PlanningIndicatorCommitment, blank=True, related_name="goals"
    )

    class Meta(ICTPlanRevisionContent.Meta):
        constraints = [
            models.UniqueConstraint(fields=["plan_revision", "code"], name="uniq_planning_goal_code")
        ]

    def clean(self) -> None:
        if self.strategic_objective_id:
            strategic_revision = self.plan_revision.strategic_plan_revision or self.plan_revision
            if self.strategic_objective.plan_revision_id != strategic_revision.pk:
                raise ValidationError({"strategic_objective": "O objetivo deve pertencer ao PETI vinculado."})
        if self.target_date and not (
            self.plan_revision.start_date <= self.target_date <= self.plan_revision.end_date
        ):
            raise ValidationError({"target_date": "A meta deve estar dentro da vigência do plano."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        self.full_clean(exclude=["indicator_commitments"])
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class PlanningActionStatus(models.TextChoices):
    PLANNED = "PLANNED", "Planejada"
    ACTIVE = "ACTIVE", "Em execução"
    AT_RISK = "AT_RISK", "Em risco"
    COMPLETED = "COMPLETED", "Concluída"
    CANCELLED = "CANCELLED", "Cancelada"


class PlanningAction(ICTPlanRevisionContent):
    products = models.ManyToManyField(
        Product, blank=True, related_name="planningactions", verbose_name="Produtos"
    )
    applications = models.ManyToManyField(
        Application, blank=True, related_name="planningactions", verbose_name="Aplicações"
    )
    configuration_items = models.ManyToManyField(
        ConfigurationItem, blank=True, related_name="planningactions", verbose_name="Itens de configuração"
    )
    annex = models.ForeignKey(
        "governance.PlanningAnnex",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="actions",
        verbose_name="Anexo temático",
    )
    goal = models.ForeignKey(PlanningGoal, on_delete=models.PROTECT, related_name="actions")
    predecessor_action = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="successor_actions",
    )
    code = models.CharField(max_length=60)
    title = models.CharField(max_length=220)
    description = models.TextField()
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_planning_actions",
    )
    planned_start = models.DateField()
    planned_end = models.DateField()
    baseline_status = models.CharField(
        max_length=12, choices=PlanningActionStatus.choices, default=PlanningActionStatus.PLANNED
    )
    baseline_progress_percent = models.PositiveSmallIntegerField(
        default=0, validators=[MinValueValidator(0), MaxValueValidator(100)]
    )
    estimated_cost = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    needs = models.ManyToManyField(PlanningNeed, related_name="planning_actions")
    services = models.ManyToManyField(Service, blank=True, related_name="planning_actions")
    processes = models.ManyToManyField(ITProcess, blank=True, related_name="planning_actions")
    contracts = models.ManyToManyField(Contract, blank=True, related_name="planning_actions")
    governance_risks = models.ManyToManyField("GovernanceRisk", blank=True, related_name="planning_actions")
    linked_indicators = models.ManyToManyField(
        "PerformanceIndicator", blank=True, related_name="planning_actions"
    )

    class Meta(ICTPlanRevisionContent.Meta):
        constraints = [
            models.UniqueConstraint(fields=["plan_revision", "code"], name="uniq_planning_action_code")
        ]

    def clean(self) -> None:
        if self.annex_id:
            visibility_levels = {"PUBLIC": 0, "INTERNAL": 1, "RESTRICTED": 2}
            if self.annex.plan_revision_id != self.plan_revision_id:
                raise ValidationError({"annex": "O anexo deve pertencer à mesma revisão."})
            if visibility_levels[self.visibility] < visibility_levels[self.annex.visibility]:
                raise ValidationError({"visibility": "A ação deve preservar a visibilidade do anexo."})
        if self.goal_id and self.goal.plan_revision_id != self.plan_revision_id:
            raise ValidationError({"goal": "A meta deve pertencer à mesma revisão."})
        if self.planned_end and self.planned_start and self.planned_end < self.planned_start:
            raise ValidationError({"planned_end": "O fim não pode anteceder o início."})
        if self.planned_start and self.planned_start < self.plan_revision.start_date:
            raise ValidationError({"planned_start": "A ação começa antes da vigência do plano."})
        if self.planned_end and self.planned_end > self.plan_revision.end_date:
            raise ValidationError({"planned_end": "A ação termina após a vigência do plano."})
        if (
            self.predecessor_action_id
            and self.predecessor_action.plan_revision.plan_id != self.plan_revision.plan_id
        ):
            raise ValidationError({"predecessor_action": "A ação anterior deve pertencer ao mesmo plano."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        self.full_clean(
            exclude=["needs", "services", "processes", "contracts", "governance_risks", "linked_indicators"]
        )
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class PlanningMilestone(ICTPlanRevisionContent):
    action = models.ForeignKey(PlanningAction, on_delete=models.PROTECT, related_name="milestones")
    title = models.CharField(max_length=220)
    due_date = models.DateField()
    acceptance_criteria = models.TextField()

    def clean(self) -> None:
        if self.action_id and self.action.plan_revision_id != self.plan_revision_id:
            raise ValidationError({"action": "A ação deve pertencer à mesma revisão."})
        if (
            self.due_date
            and self.action_id
            and not (self.action.planned_start <= self.due_date <= self.action.planned_end)
        ):
            raise ValidationError({"due_date": "O marco deve estar dentro do período da ação."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)


class PlanningPersonnelAction(ICTPlanRevisionContent):
    code = models.CharField(max_length=60)
    title = models.CharField(max_length=220)
    competency_gap = models.TextField()
    planned_response = models.TextField()
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_planning_personnel_actions",
    )
    due_date = models.DateField()
    estimated_people = models.PositiveIntegerField(default=1)

    class Meta(ICTPlanRevisionContent.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "code"], name="uniq_planning_personnel_action_code"
            )
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)


class PlanningBudgetItem(ICTPlanRevisionContent):
    action = models.ForeignKey(
        PlanningAction,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="budget_items",
    )
    fiscal_year = models.PositiveSmallIntegerField()
    category = models.CharField(max_length=120)
    funding_source = models.CharField(max_length=120, blank=True)
    planned_amount = models.DecimalField(max_digits=18, decimal_places=2)
    notes = models.TextField(blank=True)

    class Meta(ICTPlanRevisionContent.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "action", "fiscal_year", "category"],
                name="uniq_planning_budget_item",
            )
        ]

    def clean(self) -> None:
        if self.action_id and self.action.plan_revision_id != self.plan_revision_id:
            raise ValidationError({"action": "A ação deve pertencer à mesma revisão."})
        if self.plan_revision_id and not (
            self.plan_revision.start_date.year <= self.fiscal_year <= self.plan_revision.end_date.year
        ):
            raise ValidationError({"fiscal_year": "O exercício deve estar na vigência do plano."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)


class PlanningCriticalSuccessFactor(ICTPlanRevisionContent):
    title = models.CharField(max_length=220)
    description = models.TextField()


class PlanningRiskStatus(models.TextChoices):
    OPEN = "OPEN", "Aberto"
    TREATING = "TREATING", "Em tratamento"
    MONITORING = "MONITORING", "Em monitoramento"
    CLOSED = "CLOSED", "Encerrado"


class PlanningRiskResponse(models.TextChoices):
    AVOID = "AVOID", "Evitar"
    MITIGATE = "MITIGATE", "Mitigar"
    TRANSFER = "TRANSFER", "Transferir/compartilhar"
    ACCEPT = "ACCEPT", "Aceitar"


class PlanningRisk(ICTPlanRevisionContent):
    risk_register_justification = models.TextField(
        "Justificativa de não vinculação ao registro central", blank=True
    )
    action = models.ForeignKey(
        PlanningAction,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="plan_risks",
    )
    code = models.CharField(max_length=60)
    title = models.CharField(max_length=220)
    description = models.TextField()
    probability = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    impact = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    response = models.CharField(max_length=16, choices=PlanningRiskResponse.choices)
    treatment = models.TextField()
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_planning_risks",
    )
    due_date = models.DateField()
    baseline_status = models.CharField(
        max_length=12, choices=PlanningRiskStatus.choices, default=PlanningRiskStatus.OPEN
    )
    linked_risk = models.ForeignKey(
        "GovernanceRisk",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="planning_risk_definitions",
    )

    class Meta(ICTPlanRevisionContent.Meta):
        constraints = [
            models.UniqueConstraint(fields=["plan_revision", "code"], name="uniq_planning_risk_code")
        ]

    def clean(self) -> None:
        if self.action_id and self.action.plan_revision_id != self.plan_revision_id:
            raise ValidationError({"action": "A ação deve pertencer à mesma revisão."})
        if self.linked_risk_id and self.plan_revision_id:
            cycle = self.plan_revision.plan.cycle
            if (
                cycle.scope != PlanningScope.INSTITUTIONAL
                and not cycle.covered_units.filter(pk=self.linked_risk.unit_id).exists()
            ):
                raise ValidationError({"linked_risk": "O risco deve pertencer à abrangência do ciclo."})

    def validate_risk_register(self) -> None:
        self.clean()
        if self.linked_risk_id:
            return
        policy = RiskPolicy.current()
        if policy is None:
            raise ValidationError("A triagem exige política de risco vigente.")
        if self.score >= policy.escalation_threshold or self.score > policy.tolerance_limit:
            raise ValidationError(f"O risco material {self.code} exige vínculo com o registro central.")
        if not self.risk_register_justification.strip():
            raise ValidationError(
                f"Vincule o risco {self.code} ao registro central ou justifique a não vinculação."
            )

    @property
    def score(self) -> int:
        return self.probability * self.impact

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        self.full_clean()
        super().save(*args, **kwargs)


class PlanningPlanSection(ICTPlanRevisionContent):
    template_section = models.ForeignKey(
        PlanningTemplateSection,
        on_delete=models.PROTECT,
        related_name="plan_contents",
    )
    title = models.CharField(max_length=220)
    body = models.TextField()

    class Meta(ICTPlanRevisionContent.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "template_section"], name="uniq_planning_plan_section"
            )
        ]

    def clean(self) -> None:
        if self.template_section.applies_to not in {None, "", self.plan_revision.plan.kind}:
            raise ValidationError({"template_section": "A seção não se aplica a este tipo de plano."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)


class PlanningGate(models.TextChoices):
    WORK_PLAN = "WORK_PLAN", "Plano de trabalho"
    NEEDS_INVENTORY = "NEEDS_INVENTORY", "Inventário de necessidades"
    FINAL_DRAFT = "FINAL_DRAFT", "Minuta final"
    MONITORING_REPORT = "MONITORING_REPORT", "Relatório de acompanhamento"


class PlanningDecisionOutcome(models.TextChoices):
    APPROVED = "APPROVED", "Aprovado"
    RETURNED = "RETURNED", "Devolvido"


def planning_decision_upload_path(instance: PlanningDecision, filename: str) -> str:
    return f"governance/planning/decisions/{uuid.uuid4()}{Path(filename).suffix.lower()}"


class PlanningDecision(TimeStampedUUIDModel):
    external = models.BooleanField(default=False, editable=False)
    gate = models.CharField(max_length=20, choices=PlanningGate.choices)
    foundation = models.ForeignKey(
        PlanningFoundationRevision,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="decisions",
    )
    plan_revision = models.ForeignKey(
        ICTPlanRevision,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="decisions",
    )
    monitoring_period = models.ForeignKey(
        "PlanningMonitoringPeriod",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="decisions",
    )
    body = models.ForeignKey(GovernanceBody, on_delete=models.PROTECT, related_name="planning_decisions")
    outcome = models.CharField(max_length=12, choices=PlanningDecisionOutcome.choices)
    reference = models.CharField(max_length=100)
    decided_on = models.DateField()
    opinion = models.TextField()
    evidence = models.FileField(upload_to=planning_decision_upload_path, max_length=500, blank=True)
    evidence_url = models.URLField(blank=True)
    evidence_name = models.CharField(max_length=255, blank=True)
    evidence_sha256 = models.CharField(max_length=64, blank=True, editable=False)
    snapshot_hash = models.CharField(max_length=64)
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="submitted_planning_decisions",
    )
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="recorded_planning_decisions",
    )

    class Meta:
        ordering = ["-decided_on", "-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        foundation__isnull=False, plan_revision__isnull=True, monitoring_period__isnull=True
                    )
                    | models.Q(
                        foundation__isnull=True, plan_revision__isnull=False, monitoring_period__isnull=True
                    )
                    | models.Q(
                        foundation__isnull=True, plan_revision__isnull=True, monitoring_period__isnull=False
                    )
                ),
                name="planning_decision_exactly_one_target",
            )
        ]

    def clean(self) -> None:
        if not self.external and self.recorded_by_id and self.recorded_by_id == self.submitted_by_id:
            raise ValidationError({"recorded_by": "O registrador deve ser diferente do submetente."})
        if bool(self.evidence) == bool(self.evidence_url):
            raise ValidationError("Informe exatamente uma evidência: PDF ou URL.")

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValidationError("Deliberações registradas são imutáveis.")
        self.reference = self.reference.strip().upper()
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError("Deliberações registradas não podem ser excluídas.")


class PlanningArtifactKind(models.TextChoices):
    GENERATED_INTERNAL = "GENERATED_INTERNAL", "PDF interno gerado"
    GENERATED_PUBLIC = "GENERATED_PUBLIC", "PDF público gerado"
    SIGNED_INTERNAL = "SIGNED_INTERNAL", "PDF interno assinado"
    SIGNED_PUBLIC = "SIGNED_PUBLIC", "PDF público assinado"


class PlanningArtifactState(models.TextChoices):
    PENDING = "PENDING", "Pendente"
    READY = "READY", "Pronto"
    FAILED = "FAILED", "Falhou"
    WITHDRAWN = "WITHDRAWN", "Retirado"


def planning_artifact_upload_path(instance: PlanningArtifact, filename: str) -> str:
    return (
        f"governance/planning/artifacts/{instance.plan_revision_id}/"
        f"{uuid.uuid4()}{Path(filename).suffix.lower()}"
    )


class PlanningArtifact(TimeStampedUUIDModel):
    plan_revision = models.ForeignKey(ICTPlanRevision, on_delete=models.PROTECT, related_name="artifacts")
    kind = models.CharField(max_length=20, choices=PlanningArtifactKind.choices)
    state = models.CharField(
        max_length=12, choices=PlanningArtifactState.choices, default=PlanningArtifactState.PENDING
    )
    file = models.FileField(upload_to=planning_artifact_upload_path, max_length=500, blank=True)
    filename = models.CharField(max_length=255, blank=True)
    size = models.PositiveBigIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True, editable=False)
    generated_at = models.DateTimeField(null=True, blank=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="uploaded_planning_artifacts",
    )
    error = models.TextField(blank=True)
    withdrawn_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="withdrawn_planning_artifacts",
    )
    withdrawn_at = models.DateTimeField(null=True, blank=True)
    withdraw_reason = models.TextField(blank=True)

    class Meta:
        ordering = ["plan_revision", "kind", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "kind"],
                condition=models.Q(state=PlanningArtifactState.READY),
                name="uniq_ready_planning_artifact_kind",
            )
        ]

    @property
    def is_public(self) -> bool:
        return self.kind in {
            PlanningArtifactKind.GENERATED_PUBLIC,
            PlanningArtifactKind.SIGNED_PUBLIC,
        }

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.state == PlanningArtifactState.WITHDRAWN:
                raise ValidationError("Artefatos retirados são imutáveis.")
            immutable = ("plan_revision_id", "kind", "file", "filename", "size", "sha256")
            if previous.file and any(getattr(previous, field) != getattr(self, field) for field in immutable):
                raise ValidationError("O conteúdo de um artefato é imutável.")
            if self.state == PlanningArtifactState.WITHDRAWN and not (
                self.withdrawn_by_id and self.withdrawn_at and self.withdraw_reason.strip()
            ):
                raise ValidationError("A retirada exige responsável, data e justificativa.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError("Artefatos de planejamento não podem ser excluídos.")


class PlanningMonitoringState(models.TextChoices):
    OPEN = "OPEN", "Aberto"
    REVIEW = "REVIEW", "Em deliberação"
    RETURNED = "RETURNED", "Devolvido"
    APPROVED = "APPROVED", "Aprovado"
    CANCELLED = "CANCELLED", "Cancelado"


class PlanningMonitoringPeriod(TimeStampedUUIDModel):
    plan_revision = models.ForeignKey(
        ICTPlanRevision, on_delete=models.PROTECT, related_name="monitoring_periods"
    )
    period_start = models.DateField()
    period_end = models.DateField()
    due_date = models.DateField()
    state = models.CharField(
        max_length=12, choices=PlanningMonitoringState.choices, default=PlanningMonitoringState.OPEN
    )
    snapshot = models.JSONField(default=dict, blank=True, editable=False)
    content_hash = models.CharField(max_length=64, blank=True, editable=False)
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_planning_monitoring_periods",
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    decision_recorder = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="planning_monitoring_decisions",
    )

    class Meta:
        ordering = ["-period_end"]
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "period_start", "period_end"],
                name="uniq_planning_monitoring_period",
            )
        ]

    @property
    def is_overdue(self) -> bool:
        return bool(
            self.due_date
            and self.due_date < timezone.localdate()
            and self.state
            in {
                PlanningMonitoringState.OPEN,
                PlanningMonitoringState.REVIEW,
                PlanningMonitoringState.RETURNED,
            }
        )

    def clean(self) -> None:
        if (
            self.plan_revision_id
            and self.plan_revision.state != ICTPlanRevisionState.APPROVED
            and self.state != PlanningMonitoringState.CANCELLED
        ):
            raise ValidationError({"plan_revision": "Somente planos aprovados podem ser monitorados."})
        if self.period_end and self.period_start and self.period_end < self.period_start:
            raise ValidationError({"period_end": "O fim do período não pode anteceder o início."})
        if self.period_start and self.plan_revision_id and self.period_start < self.plan_revision.start_date:
            raise ValidationError({"period_start": "O período começa antes da vigência do plano."})
        if self.period_end and self.plan_revision_id and self.period_end > self.plan_revision.end_date:
            raise ValidationError({"period_end": "O período termina após a vigência do plano."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            if previous and previous.state == PlanningMonitoringState.APPROVED:
                raise ValidationError("Relatórios de acompanhamento aprovados são imutáveis.")
            if previous and previous.state == PlanningMonitoringState.CANCELLED:
                raise ValidationError("Relatórios de acompanhamento cancelados são imutáveis.")
            if previous and previous.state == PlanningMonitoringState.REVIEW:
                frozen = (
                    "plan_revision_id",
                    "period_start",
                    "period_end",
                    "due_date",
                    "snapshot",
                    "content_hash",
                    "submitted_by_id",
                    "submitted_at",
                )
                if any(getattr(previous, field) != getattr(self, field) for field in frozen):
                    raise ValidationError("O relatório submetido é imutável durante a decisão.")
        self.full_clean()
        super().save(*args, **kwargs)


class PlanningObjectiveUpdate(TimeStampedUUIDModel):
    period = models.ForeignKey(
        PlanningMonitoringPeriod,
        on_delete=models.CASCADE,
        related_name="objective_updates",
    )
    objective_version = models.ForeignKey(
        ICTStrategicObjectiveVersion,
        on_delete=models.PROTECT,
        related_name="monitoring_updates",
    )
    status = models.CharField(max_length=12, choices=ObjectiveStatus.choices)
    progress_percent = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(0), MaxValueValidator(100)]
    )
    narrative = models.TextField()
    evidence_url = models.URLField(blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="planning_objective_updates",
    )

    class Meta:
        ordering = ["objective_version__objective__code"]
        constraints = [
            models.UniqueConstraint(
                fields=["period", "objective_version"],
                name="uniq_planning_period_objective_update",
            )
        ]

    def clean(self) -> None:
        if (
            self.objective_version_id
            and self.objective_version.plan_revision_id != self.period.plan_revision_id
        ):
            raise ValidationError({"objective_version": "O objetivo não pertence ao plano monitorado."})
        if self.status == ObjectiveStatus.ACHIEVED and self.progress_percent != 100:
            raise ValidationError({"progress_percent": "Um objetivo alcançado deve estar em 100%."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.period.state not in {
            PlanningMonitoringState.OPEN,
            PlanningMonitoringState.RETURNED,
        }:
            raise ValidationError("O período não aceita atualizações.")
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.period.state not in {
            PlanningMonitoringState.OPEN,
            PlanningMonitoringState.RETURNED,
        }:
            raise ValidationError("O período não aceita exclusões.")
        return super().delete(*args, **kwargs)


class PlanningActionUpdate(TimeStampedUUIDModel):
    period = models.ForeignKey(
        PlanningMonitoringPeriod, on_delete=models.CASCADE, related_name="action_updates"
    )
    action = models.ForeignKey(PlanningAction, on_delete=models.PROTECT, related_name="progress_updates")
    status = models.CharField(max_length=12, choices=PlanningActionStatus.choices)
    progress_percent = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(0), MaxValueValidator(100)]
    )
    narrative = models.TextField()
    evidence_url = models.URLField(blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="planning_action_updates",
    )

    class Meta:
        ordering = ["action__code"]
        constraints = [
            models.UniqueConstraint(fields=["period", "action"], name="uniq_planning_period_action_update")
        ]

    def clean(self) -> None:
        if self.action_id and self.action.plan_revision_id != self.period.plan_revision_id:
            raise ValidationError({"action": "A ação deve pertencer ao plano monitorado."})
        if self.status == PlanningActionStatus.COMPLETED and self.progress_percent != 100:
            raise ValidationError({"progress_percent": "Uma ação concluída deve estar em 100%."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.period.state not in {PlanningMonitoringState.OPEN, PlanningMonitoringState.RETURNED}:
            raise ValidationError("O período não aceita atualizações.")
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.period.state not in {
            PlanningMonitoringState.OPEN,
            PlanningMonitoringState.RETURNED,
        }:
            raise ValidationError("O período não aceita exclusões.")
        return super().delete(*args, **kwargs)


class PlanningIndicatorMeasurement(TimeStampedUUIDModel):
    period = models.ForeignKey(
        PlanningMonitoringPeriod,
        on_delete=models.CASCADE,
        related_name="indicator_measurements",
    )
    commitment = models.ForeignKey(
        PlanningIndicatorCommitment,
        on_delete=models.PROTECT,
        related_name="monitoring_measurements",
    )
    measurement = models.ForeignKey(
        "IndicatorMeasurement",
        on_delete=models.PROTECT,
        related_name="planning_links",
    )
    narrative = models.TextField(blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="planning_indicator_measurements",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["period", "commitment"],
                name="uniq_planning_period_indicator_measurement",
            )
        ]

    def clean(self) -> None:
        revision_ids = {self.period.plan_revision_id}
        if self.period.plan_revision.strategic_plan_revision_id:
            revision_ids.add(self.period.plan_revision.strategic_plan_revision_id)
        if self.commitment_id and self.commitment.plan_revision_id not in revision_ids:
            raise ValidationError({"commitment": "O compromisso não pertence ao plano monitorado."})
        if self.measurement_id and self.commitment_id:
            if self.measurement.indicator_id != self.commitment.indicator_id:
                raise ValidationError({"measurement": "A medição pertence a outro indicador."})
            if (
                self.measurement.period_start != self.period.period_start
                or self.measurement.period_end != self.period.period_end
            ):
                raise ValidationError(
                    {"measurement": "A medição deve cobrir exatamente o período monitorado."}
                )
            if (
                self.measurement.state != MeasurementState.APPROVED
                and self.measurement.source_monitoring_period_id != self.period_id
            ):
                raise ValidationError(
                    {"measurement": "Somente uma medição aprovada ou criada neste período pode ser usada."}
                )
            source_period_id = self.measurement.source_monitoring_period_id
            if source_period_id and source_period_id != self.period_id:
                source_link = (
                    type(self)
                    .objects.filter(
                        period_id=source_period_id,
                        measurement_id=self.measurement_id,
                    )
                    .select_related(
                        "commitment",
                        "period__plan_revision__plan",
                    )
                    .first()
                )
                if source_link is None or source_link.period.state != PlanningMonitoringState.APPROVED:
                    raise ValidationError(
                        {"measurement": "A origem de planejamento da medição não está aprovada."}
                    )
                source_cycle_id = source_link.period.plan_revision.plan.cycle_id
                target_cycle_id = self.period.plan_revision.plan.cycle_id
                if (
                    source_cycle_id != target_cycle_id
                    and source_link.commitment.visibility != PlanningVisibility.PUBLIC
                ):
                    raise ValidationError(
                        {"measurement": ("Somente medições públicas podem ser reutilizadas em outro ciclo.")}
                    )
                visibility_rank = {
                    PlanningVisibility.PUBLIC: 0,
                    PlanningVisibility.INTERNAL: 1,
                    PlanningVisibility.RESTRICTED: 2,
                }
                if (
                    source_cycle_id == target_cycle_id
                    and visibility_rank[self.commitment.visibility]
                    < visibility_rank[source_link.commitment.visibility]
                ):
                    raise ValidationError(
                        {"measurement": ("A reutilização não pode ampliar a visibilidade da medição.")}
                    )

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.period.state not in {PlanningMonitoringState.OPEN, PlanningMonitoringState.RETURNED}:
            raise ValidationError("O período não aceita atualizações.")
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.period.state not in {
            PlanningMonitoringState.OPEN,
            PlanningMonitoringState.RETURNED,
        }:
            raise ValidationError("O período não aceita exclusões.")
        return super().delete(*args, **kwargs)

    @property
    def result(self) -> str:
        actual = self.measurement.actual_value
        target = self.commitment.target_value
        direction = self.commitment.definition_snapshot["direction"]["code"]
        if direction == IndicatorDirection.AT_LEAST:
            return MeasurementResult.MET if actual >= target else MeasurementResult.MISSED
        if direction == IndicatorDirection.AT_MOST:
            return MeasurementResult.MET if actual <= target else MeasurementResult.MISSED
        return MeasurementResult.MET if actual == target else MeasurementResult.MISSED

    @property
    def result_label(self) -> str:
        return MeasurementResult(self.result).label


class PlanningBudgetExecution(TimeStampedUUIDModel):
    period = models.ForeignKey(
        PlanningMonitoringPeriod, on_delete=models.CASCADE, related_name="budget_updates"
    )
    budget_item = models.ForeignKey(
        PlanningBudgetItem, on_delete=models.PROTECT, related_name="execution_updates"
    )
    committed_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    executed_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    narrative = models.TextField(blank=True)
    evidence_url = models.URLField(blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="planning_budget_updates",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["period", "budget_item"], name="uniq_planning_period_budget_update"
            )
        ]

    def clean(self) -> None:
        if self.budget_item_id and self.budget_item.plan_revision_id != self.period.plan_revision_id:
            raise ValidationError({"budget_item": "O orçamento não pertence ao plano monitorado."})
        if self.executed_amount > self.committed_amount:
            raise ValidationError({"executed_amount": "O executado não pode superar o empenhado."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.period.state not in {PlanningMonitoringState.OPEN, PlanningMonitoringState.RETURNED}:
            raise ValidationError("O período não aceita atualizações.")
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.period.state not in {
            PlanningMonitoringState.OPEN,
            PlanningMonitoringState.RETURNED,
        }:
            raise ValidationError("O período não aceita exclusões.")
        return super().delete(*args, **kwargs)


class PlanningRiskUpdate(TimeStampedUUIDModel):
    linked_risk = models.ForeignKey(
        "GovernanceRisk",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="planning_monitoring_updates",
        verbose_name="Risco do registro central",
    )
    period = models.ForeignKey(
        PlanningMonitoringPeriod, on_delete=models.CASCADE, related_name="risk_updates"
    )
    risk = models.ForeignKey(PlanningRisk, on_delete=models.PROTECT, related_name="updates")
    status = models.CharField(max_length=12, choices=PlanningRiskStatus.choices)
    probability = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    impact = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    narrative = models.TextField()
    evidence_url = models.URLField(blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="planning_risk_updates",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["period", "risk"], name="uniq_planning_period_risk_update")
        ]

    def clean(self) -> None:
        if self.risk_id and self.risk.plan_revision_id != self.period.plan_revision_id:
            raise ValidationError({"risk": "O risco não pertence ao plano monitorado."})
        if self.linked_risk_id and self.period_id:
            cycle = self.period.plan_revision.plan.cycle
            if (
                cycle.scope != PlanningScope.INSTITUTIONAL
                and not cycle.covered_units.filter(pk=self.linked_risk.unit_id).exists()
            ):
                raise ValidationError({"linked_risk": "O risco deve pertencer à abrangência do ciclo."})

    def validate_risk_register(self) -> None:
        self.clean()
        policy = RiskPolicy.current()
        if policy is None:
            raise ValidationError("O acompanhamento exige política de risco vigente.")
        score = self.probability * self.impact
        if (score >= policy.escalation_threshold or score > policy.tolerance_limit) and not (
            self.linked_risk_id or self.risk.linked_risk_id
        ):
            raise ValidationError(
                f"Vincule o risco material {self.risk.code} ao registro central no acompanhamento."
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.period.state not in {
            PlanningMonitoringState.OPEN,
            PlanningMonitoringState.RETURNED,
        }:
            raise ValidationError("O período não aceita atualizações.")
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.period.state not in {
            PlanningMonitoringState.OPEN,
            PlanningMonitoringState.RETURNED,
        }:
            raise ValidationError("O período não aceita exclusões.")
        return super().delete(*args, **kwargs)


class GuidingDocumentKind(models.TextChoices):
    INSTITUTIONAL_PLAN = "INSTITUTIONAL_PLAN", "Plano institucional"
    POLICY = "POLICY", "Política"
    STANDARD = "STANDARD", "Padrão"
    PROCEDURE = "PROCEDURE", "Procedimento"
    GUIDELINE = "GUIDELINE", "Diretriz"
    LAW = "LAW", "Lei"
    REGULATION = "REGULATION", "Regulamento"
    FRAMEWORK = "FRAMEWORK", "Framework"
    CONTRACTUAL = "CONTRACTUAL", "Obrigação contratual"


class GuidingDocumentVisibility(models.TextChoices):
    INTERNAL = "INTERNAL", "Interno"
    PUBLISHABLE = "PUBLISHABLE", "Publicável"


class GuidingDocumentRevisionState(models.TextChoices):
    DRAFT = "DRAFT", "Rascunho"
    REVIEW = "REVIEW", "Em revisão"
    RETURNED = "RETURNED", "Devolvido"
    APPROVED = "APPROVED", "Aprovado"
    SUPERSEDED = "SUPERSEDED", "Substituído"
    REVOKED = "REVOKED", "Revogado"


class GuidingDocumentSourceKind(models.TextChoices):
    FILE = "FILE", "Arquivo PDF"
    LINK = "LINK", "Link oficial"


class GuidingDocument(TimeStampedUUIDModel):
    code = models.CharField(max_length=80)
    kind = models.CharField(max_length=24, choices=GuidingDocumentKind.choices)
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="guiding_documents",
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_guiding_documents",
    )
    slug = models.SlugField(max_length=220, unique=True, blank=True)
    visibility = models.CharField(
        max_length=12,
        choices=GuidingDocumentVisibility.choices,
        default=GuidingDocumentVisibility.INTERNAL,
    )
    current_revision = models.ForeignKey(
        "GuidingDocumentRevision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="current_for_documents",
    )

    class Meta:
        ordering = ["unit__code", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["code"],
                condition=models.Q(unit__isnull=True),
                name="uniq_global_guiding_document_code",
            ),
            models.UniqueConstraint(
                fields=["unit", "code"],
                condition=models.Q(unit__isnull=False),
                name="uniq_unit_guiding_document_code",
            ),
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN and self.unit_id:
            raise ValidationError({"unit": "Planos institucionais devem possuir abrangência institucional."})
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).values("unit_id", "kind").first()
            if (
                previous
                and (previous["unit_id"] != self.unit_id or previous["kind"] != self.kind)
                and self.revisions.exists()
            ):
                raise ValidationError(
                    "O tipo e o escopo do documento não podem mudar após criar uma revisão."
                )
        if self.owner_id:
            if not self.owner.is_active:
                raise ValidationError({"owner": "O responsável pelo documento deve estar ativo."})
            if not has_action_capability(
                self.owner,
                CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
                "create" if self._state.adding else "update",
                unit_id=str(self.unit_id or ""),
            ):
                raise ValidationError({"owner": "O responsável deve atuar no escopo do documento."})
        if self.current_revision_id and self.current_revision.document_id != self.pk:
            raise ValidationError({"current_revision": "A revisão atual deve pertencer ao documento."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if not self.slug:
            base = slugify(self.code)[:180] or "documento-direcionador"
            if self.unit_id:
                base = f"{base}-{str(self.unit_id)[:8]}"
            candidate = base
            suffix = 1
            while type(self).objects.exclude(pk=self.pk).filter(slug=candidate).exists():
                suffix += 1
                candidate = f"{base[: 210 - len(str(suffix))]}-{suffix}"
            self.slug = candidate
        self.clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        if self.current_revision_id:
            return f"{self.code} — {self.current_revision.title}"
        return self.code


def guiding_document_upload_path(instance: GuidingDocumentRevision, filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    return f"governance/guiding-documents/{instance.document_id}/{uuid.uuid4()}{suffix}"


class GuidingDocumentRevision(TimeStampedUUIDModel):
    _FROZEN_AFTER_SUBMISSION = (
        "document_id",
        "revision",
        "title",
        "summary",
        "issuer",
        "reference",
        "jurisdiction",
        "approval_body_id",
        "published_on",
        "effective_from",
        "effective_to",
        "next_review",
        "catalog_release_id",
        "source_kind",
        "url",
        "original_name",
        "mime_type",
        "size",
        "source_sha256",
        "content_hash",
        "created_by_id",
        "submitted_by_id",
        "submitted_at",
        "mission",
        "vision",
        "values",
    )

    document = models.ForeignKey(
        GuidingDocument,
        on_delete=models.PROTECT,
        related_name="revisions",
    )
    revision = models.PositiveIntegerField()
    state = models.CharField(
        max_length=12,
        choices=GuidingDocumentRevisionState.choices,
        default=GuidingDocumentRevisionState.DRAFT,
    )
    title = models.CharField(max_length=255)
    summary = models.TextField()
    mission = models.TextField(blank=True, help_text="Missão do plano institucional (PEI).")
    vision = models.TextField(blank=True, help_text="Visão de futuro do plano institucional (PEI).")
    values = models.TextField(blank=True, help_text="Valores institucionais, um por linha (PEI).")
    issuer = models.CharField(max_length=255)
    reference = models.CharField(max_length=180)
    jurisdiction = models.CharField(max_length=180, blank=True)
    approval_body = models.ForeignKey(
        GovernanceBody,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_guiding_document_revisions",
    )
    published_on = models.DateField(null=True, blank=True)
    effective_from = models.DateField(null=True, blank=True)
    effective_to = models.DateField(null=True, blank=True)
    next_review = models.DateField(null=True, blank=True)
    catalog_release = models.ForeignKey(
        "compliance.SCFCatalogRelease",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="guiding_document_revisions",
    )
    controls = models.ManyToManyField(
        "compliance.SCFControl",
        blank=True,
        related_name="guiding_document_revisions",
    )
    source_kind = models.CharField(max_length=8, choices=GuidingDocumentSourceKind.choices)
    url = models.URLField(blank=True)
    file = models.FileField(upload_to=guiding_document_upload_path, max_length=500, blank=True)
    original_name = models.CharField(max_length=255, blank=True)
    mime_type = models.CharField(max_length=120, blank=True)
    size = models.PositiveBigIntegerField(default=0)
    source_sha256 = models.CharField(max_length=64, blank=True)
    content_hash = models.CharField(max_length=64, blank=True, editable=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_guiding_document_revisions",
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_guiding_document_revisions",
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="review_guiding_document_revisions",
    )
    returned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="returned_guiding_document_revisions",
    )
    returned_at = models.DateTimeField(null=True, blank=True)
    return_reason = models.TextField(blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_guiding_document_revisions",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="revoked_guiding_document_revisions",
    )
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoke_reason = models.TextField(blank=True)

    class Meta:
        ordering = ["document", "-revision"]
        constraints = [
            models.UniqueConstraint(
                fields=["document", "revision"],
                name="uniq_guiding_document_revision",
            ),
            models.UniqueConstraint(
                fields=["document"],
                condition=models.Q(
                    state__in=[
                        GuidingDocumentRevisionState.DRAFT,
                        GuidingDocumentRevisionState.REVIEW,
                        GuidingDocumentRevisionState.RETURNED,
                    ]
                ),
                name="uniq_guiding_document_open_revision",
            ),
            models.UniqueConstraint(
                fields=["document"],
                condition=models.Q(state=GuidingDocumentRevisionState.APPROVED),
                name="uniq_guiding_document_approved_revision",
            ),
        ]
        indexes = [
            models.Index(fields=["state", "next_review"], name="guiding_doc_review_idx"),
            models.Index(fields=["state", "effective_to"], name="guiding_doc_expiry_idx"),
        ]

    def clean(self) -> None:
        if self.source_kind == GuidingDocumentSourceKind.FILE:
            if not self.file:
                raise ValidationError({"file": "Selecione o arquivo PDF."})
            if self.url:
                raise ValidationError({"url": "Uma revisão em arquivo não pode possuir link."})
        elif self.source_kind == GuidingDocumentSourceKind.LINK:
            if not self.url:
                raise ValidationError({"url": "Informe o link oficial."})
            if self.file:
                raise ValidationError({"file": "Uma revisão em link não pode possuir arquivo."})
        if self.effective_from and self.effective_to and self.effective_to < self.effective_from:
            raise ValidationError({"effective_to": "O término da vigência não pode anteceder o início."})
        if self.next_review and self.effective_from and self.next_review < self.effective_from:
            raise ValidationError({"next_review": "A revisão não pode anteceder o início da vigência."})
        if self.approval_body_id and not self.approval_body.active:
            raise ValidationError({"approval_body": "Selecione uma instância aprovadora ativa."})
        if self.document.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN:
            if self.catalog_release_id:
                raise ValidationError({"catalog_release": "Planos institucionais não utilizam catálogo SCF."})
            if not self.effective_from or not self.effective_to:
                raise ValidationError(
                    {"effective_from": "Informe o período completo de vigência do plano institucional."}
                )
            if not self.approval_body_id:
                raise ValidationError(
                    {"approval_body": "Informe a instância aprovadora do plano institucional."}
                )
        elif not self.catalog_release_id:
            raise ValidationError({"catalog_release": "Selecione o catálogo SCF aplicável ao documento."})
        if self.approval_body_id and self.approval_body.unit_id not in {
            None,
            self.document.unit_id,
        }:
            raise ValidationError(
                {"approval_body": "A instância aprovadora deve ser institucional ou da mesma unidade."}
            )

    @property
    def effective_status(self) -> str:
        if self.state == GuidingDocumentRevisionState.REVOKED:
            return "REVOKED"
        if (
            self.state == GuidingDocumentRevisionState.APPROVED
            and self.effective_to
            and self.effective_to < timezone.localdate()
        ):
            return "EXPIRED"
        return self.state

    @property
    def review_due(self) -> bool:
        return bool(
            self.state == GuidingDocumentRevisionState.APPROVED
            and self.next_review
            and self.next_review <= timezone.localdate()
        )

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self._state.adding:
            if self.state != GuidingDocumentRevisionState.DRAFT:
                raise ValidationError("Uma revisão deve ser criada como rascunho.")
        else:
            previous = type(self).objects.get(pk=self.pk)
            allowed_transitions = {
                GuidingDocumentRevisionState.DRAFT: {
                    GuidingDocumentRevisionState.DRAFT,
                    GuidingDocumentRevisionState.REVIEW,
                },
                GuidingDocumentRevisionState.REVIEW: {
                    GuidingDocumentRevisionState.REVIEW,
                    GuidingDocumentRevisionState.RETURNED,
                    GuidingDocumentRevisionState.APPROVED,
                },
                GuidingDocumentRevisionState.RETURNED: {
                    GuidingDocumentRevisionState.RETURNED,
                    GuidingDocumentRevisionState.REVIEW,
                },
            }
            if self.state not in allowed_transitions.get(previous.state, set()):
                if previous.state == GuidingDocumentRevisionState.REVIEW:
                    raise ValidationError("Revisões submetidas são imutáveis.")
                raise ValidationError("Revisões aprovadas são imutáveis.")
            if (
                previous.state == GuidingDocumentRevisionState.REVIEW
                and self.state != GuidingDocumentRevisionState.RETURNED
            ):
                changed = any(
                    getattr(previous, field) != getattr(self, field)
                    for field in self._FROZEN_AFTER_SUBMISSION
                )
                if previous.file.name != self.file.name:
                    changed = True
                if changed:
                    raise ValidationError("Revisões submetidas são imutáveis.")
        self.clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        state = type(self).objects.values_list("state", flat=True).get(pk=self.pk)
        if state not in {GuidingDocumentRevisionState.DRAFT, GuidingDocumentRevisionState.RETURNED}:
            raise ValidationError("Somente revisões editáveis podem ser excluídas.")
        return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.document.code} · revisão {self.revision} — {self.title}"


class InstitutionalTheme(TimeStampedUUIDModel):
    """Eixo, perspectiva ou tema estratégico que agrupa os OEIs de uma revisão do PEI."""

    document_revision = models.ForeignKey(
        GuidingDocumentRevision,
        on_delete=models.CASCADE,
        related_name="institutional_themes",
    )
    code = models.CharField(max_length=60)
    title = models.CharField(max_length=220)
    description = models.TextField()
    sort_order = models.PositiveSmallIntegerField(default=100)
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
    )

    class Meta:
        ordering = ["sort_order", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["document_revision", "code"],
                name="uniq_institutional_theme_code",
            )
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if not self.document_revision_id:
            return
        if self.document_revision.document.kind != GuidingDocumentKind.INSTITUTIONAL_PLAN:
            raise ValidationError({"document_revision": "Temas só podem integrar planos institucionais."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.document_revision_id != self.document_revision_id:
                raise ValidationError("A revisão do tema é imutável.")
        revision_state = (
            GuidingDocumentRevision.objects.filter(pk=self.document_revision_id)
            .values_list("state", flat=True)
            .first()
        )
        if revision_state not in {
            GuidingDocumentRevisionState.DRAFT,
            GuidingDocumentRevisionState.RETURNED,
        }:
            raise ValidationError("Temas só podem mudar em uma revisão editável.")
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        revision_state = GuidingDocumentRevision.objects.values_list("state", flat=True).get(
            pk=self.document_revision_id
        )
        if revision_state not in {
            GuidingDocumentRevisionState.DRAFT,
            GuidingDocumentRevisionState.RETURNED,
        }:
            raise ValidationError("Temas só podem ser excluídos de uma revisão editável.")
        return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class InstitutionalObjective(TimeStampedUUIDModel):
    """Stable identity for an OEI throughout revisions of one institutional plan."""

    document = models.ForeignKey(
        GuidingDocument,
        on_delete=models.PROTECT,
        related_name="institutional_objectives",
    )
    code = models.CharField(max_length=60)

    class Meta:
        ordering = ["document", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["document", "code"],
                name="uniq_institutional_objective_document_code",
            )
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.document.kind != GuidingDocumentKind.INSTITUTIONAL_PLAN:
            raise ValidationError({"document": "OEIs só podem pertencer a planos institucionais."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.document_id != self.document_id or previous.code != self.code:
                raise ValidationError("O documento e o código do OEI são imutáveis.")
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.versions.exists():
            raise ValidationError("Um OEI com histórico de versões não pode ser excluído.")
        return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return self.code


class InstitutionalObjectiveVersion(TimeStampedUUIDModel):
    objective = models.ForeignKey(
        InstitutionalObjective,
        on_delete=models.PROTECT,
        related_name="versions",
    )
    document_revision = models.ForeignKey(
        GuidingDocumentRevision,
        on_delete=models.CASCADE,
        related_name="institutional_objective_versions",
    )
    title = models.CharField(max_length=220)
    description = models.TextField()
    expected_outcome = models.TextField()
    theme = models.ForeignKey(
        InstitutionalTheme,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="objectives",
    )
    sort_order = models.PositiveSmallIntegerField(default=100)
    visibility = models.CharField(
        max_length=12,
        choices=PlanningVisibility.choices,
        default=PlanningVisibility.INTERNAL,
    )

    class Meta:
        ordering = ["sort_order", "objective__code"]
        constraints = [
            models.UniqueConstraint(
                fields=["document_revision", "objective"],
                name="uniq_institutional_objective_revision",
            )
        ]

    def clean(self) -> None:
        if not self.document_revision_id or not self.objective_id:
            return
        if self.document_revision.document.kind != GuidingDocumentKind.INSTITUTIONAL_PLAN:
            raise ValidationError({"document_revision": "OEIs só podem integrar planos institucionais."})
        if self.objective.document_id != self.document_revision.document_id:
            raise ValidationError({"objective": "O OEI deve pertencer ao mesmo plano institucional."})
        if self.theme_id and self.theme.document_revision_id != self.document_revision_id:
            raise ValidationError({"theme": "O tema deve pertencer à mesma revisão."})
        revision_state = (
            GuidingDocumentRevision.objects.filter(pk=self.document_revision_id)
            .values_list("state", flat=True)
            .first()
        )
        if revision_state not in {
            GuidingDocumentRevisionState.DRAFT,
            GuidingDocumentRevisionState.RETURNED,
        }:
            raise ValidationError("OEIs só podem mudar em uma revisão editável.")

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.document_revision_id != self.document_revision_id:
                raise ValidationError("A revisão do OEI é imutável.")
            if previous.objective_id != self.objective_id:
                raise ValidationError("A identidade do OEI é imutável.")
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        revision_state = GuidingDocumentRevision.objects.values_list("state", flat=True).get(
            pk=self.document_revision_id
        )
        if revision_state not in {
            GuidingDocumentRevisionState.DRAFT,
            GuidingDocumentRevisionState.RETURNED,
        }:
            raise ValidationError("OEIs só podem ser excluídos de uma revisão editável.")
        objective = self.objective
        result = super().delete(*args, **kwargs)
        if not objective.versions.exists():
            objective.delete()
        return result

    @property
    def code(self) -> str:
        return self.objective.code

    def __str__(self) -> str:
        return f"{self.objective.code} — {self.title}"


class InstitutionalIndicatorTarget(TimeStampedUUIDModel):
    """Meta anual de um indicador de OEI: o resultado-chave quantitativo com prazo (OKR)."""

    institutional_objective_version = models.ForeignKey(
        InstitutionalObjectiveVersion,
        on_delete=models.CASCADE,
        related_name="indicator_targets",
    )
    indicator = models.ForeignKey(
        "PerformanceIndicator",
        on_delete=models.PROTECT,
        related_name="institutional_targets",
    )
    fiscal_year = models.PositiveSmallIntegerField()
    target_value = models.DecimalField(max_digits=20, decimal_places=4)

    class Meta:
        ordering = ["institutional_objective_version", "indicator__code", "fiscal_year"]
        constraints = [
            models.UniqueConstraint(
                fields=["institutional_objective_version", "indicator", "fiscal_year"],
                name="uniq_institutional_indicator_target",
            )
        ]

    def clean(self) -> None:
        if not self.institutional_objective_version_id or not self.indicator_id:
            return
        if self.indicator.institutional_objective_id != self.institutional_objective_version.objective_id:
            raise ValidationError({"indicator": "O indicador deve estar vinculado a este OEI."})
        revision = self.institutional_objective_version.document_revision
        if revision.effective_from and self.fiscal_year < revision.effective_from.year:
            raise ValidationError(
                {"fiscal_year": "O exercício não pode anteceder o início da vigência do plano."}
            )
        if revision.effective_to and self.fiscal_year > revision.effective_to.year:
            raise ValidationError(
                {"fiscal_year": "O exercício não pode superar o término da vigência do plano."}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.institutional_objective_version_id != self.institutional_objective_version_id:
                raise ValidationError("A versão do OEI da meta é imutável.")
        revision_state = (
            GuidingDocumentRevision.objects.filter(
                pk=self.institutional_objective_version.document_revision_id
            )
            .values_list("state", flat=True)
            .first()
        )
        if revision_state not in {
            GuidingDocumentRevisionState.DRAFT,
            GuidingDocumentRevisionState.RETURNED,
        }:
            raise ValidationError("Metas só podem mudar em uma revisão editável.")
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        revision_state = GuidingDocumentRevision.objects.values_list("state", flat=True).get(
            pk=self.institutional_objective_version.document_revision_id
        )
        if revision_state not in {
            GuidingDocumentRevisionState.DRAFT,
            GuidingDocumentRevisionState.RETURNED,
        }:
            raise ValidationError("Metas só podem ser excluídas de uma revisão editável.")
        return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.indicator.code} {self.fiscal_year} — {self.target_value}"


class RiskResponse(models.TextChoices):
    AVOID = "AVOID", "Evitar"
    MITIGATE = "MITIGATE", "Mitigar"
    TRANSFER = "TRANSFER", "Transferir/compartilhar"
    ACCEPT = "ACCEPT", "Aceitar"


class RiskStatus(models.TextChoices):
    OPEN = "OPEN", "Aberto"
    TREATING = "TREATING", "Em tratamento"
    MONITORING = "MONITORING", "Em monitoramento"
    CLOSED = "CLOSED", "Encerrado"


class RiskPolicyState(models.TextChoices):
    DRAFT = "DRAFT", "Rascunho"
    APPROVED = "APPROVED", "Aprovada"
    SUPERSEDED = "SUPERSEDED", "Substituída"


def default_risk_policy_review_date() -> date:
    return timezone.localdate() + timedelta(days=365)


class RiskPolicy(TimeStampedUUIDModel):
    """The institution-wide risk scale and decision boundaries."""

    version = models.PositiveIntegerField(unique=True)
    state = models.CharField(max_length=12, choices=RiskPolicyState.choices, default=RiskPolicyState.DRAFT)
    medium_threshold = models.PositiveSmallIntegerField(
        default=6, validators=[MinValueValidator(2), MaxValueValidator(25)]
    )
    high_threshold = models.PositiveSmallIntegerField(
        default=12, validators=[MinValueValidator(3), MaxValueValidator(25)]
    )
    critical_threshold = models.PositiveSmallIntegerField(
        default=20, validators=[MinValueValidator(4), MaxValueValidator(25)]
    )
    appetite_limit = models.PositiveSmallIntegerField(
        default=6, validators=[MinValueValidator(1), MaxValueValidator(25)]
    )
    tolerance_limit = models.PositiveSmallIntegerField(
        default=12, validators=[MinValueValidator(1), MaxValueValidator(25)]
    )
    escalation_threshold = models.PositiveSmallIntegerField(
        default=12, validators=[MinValueValidator(1), MaxValueValidator(25)]
    )
    effective_from = models.DateField(default=timezone.localdate)
    next_review = models.DateField(default=default_risk_policy_review_date)
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_risk_policies",
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_risk_policies",
    )
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-version"]

    def clean(self) -> None:
        if not self.version:
            raise ValidationError({"version": "Informe a versão da política."})
        if not self.medium_threshold < self.high_threshold < self.critical_threshold:
            raise ValidationError("Os limiares devem seguir a ordem médio < alto < crítico.")
        if self.appetite_limit > self.tolerance_limit:
            raise ValidationError({"tolerance_limit": "A tolerância não pode ser menor que o apetite."})
        if self.escalation_threshold < self.tolerance_limit:
            raise ValidationError(
                {"escalation_threshold": "A escalada não pode ocorrer abaixo da tolerância."}
            )
        if self.next_review < self.effective_from:
            raise ValidationError({"next_review": "A revisão deve ocorrer após a vigência."})
        if self.state == RiskPolicyState.APPROVED and not self.approved_by_id and self.version != 1:
            raise ValidationError({"approved_by": "Uma política aprovada deve registrar o aprovador."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()
            if previous and previous.state in {
                RiskPolicyState.APPROVED,
                RiskPolicyState.SUPERSEDED,
            }:
                tracked_fields = (
                    "version",
                    "state",
                    "medium_threshold",
                    "high_threshold",
                    "critical_threshold",
                    "appetite_limit",
                    "tolerance_limit",
                    "escalation_threshold",
                    "effective_from",
                    "next_review",
                    "notes",
                    "created_by_id",
                    "approved_by_id",
                    "approved_at",
                )
                if any(getattr(previous, field) != getattr(self, field) for field in tracked_fields):
                    raise ValidationError("Políticas aprovadas ou substituídas são imutáveis.")
        self.full_clean()
        super().save(*args, **kwargs)

    @classmethod
    def current(cls):
        return (
            cls.objects.filter(
                state=RiskPolicyState.APPROVED,
                effective_from__lte=timezone.localdate(),
            )
            .order_by("-effective_from", "-version")
            .first()
        )

    def level_for_score(self, score: int) -> str:
        if score >= self.critical_threshold:
            return "Crítico"
        if score >= self.high_threshold:
            return "Alto"
        if score >= self.medium_threshold:
            return "Médio"
        return "Baixo"


def risk_level(score: int, policy: RiskPolicy | None = None) -> str:
    policy = policy or RiskPolicy.current()
    if policy:
        return policy.level_for_score(score)
    if score >= 20:
        return "Crítico"
    if score >= 12:
        return "Alto"
    if score >= 6:
        return "Médio"
    return "Baixo"


class GovernanceRisk(TimeStampedUUIDModel):
    products = models.ManyToManyField(
        Product, blank=True, related_name="governancerisks", verbose_name="Produtos"
    )
    applications = models.ManyToManyField(
        Application, blank=True, related_name="governancerisks", verbose_name="Aplicações"
    )
    configuration_items = models.ManyToManyField(
        ConfigurationItem, blank=True, related_name="governancerisks", verbose_name="Itens de configuração"
    )
    program = models.ForeignKey(
        "governance.RiskManagementProgram",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="risks",
    )
    institutional_id = models.CharField(max_length=40, unique=True, null=True, blank=True, editable=False)
    institutionalized_at = models.DateTimeField(null=True, blank=True, editable=False)
    risk_factors = models.TextField("Fatores de risco", blank=True)
    observations = models.TextField("Observação", blank=True)
    external_decision_required = models.BooleanField("Depende de decisão externa", default=False)
    requested_resources = models.TextField("Recursos solicitados", blank=True)
    code = models.CharField(max_length=40)
    title = models.CharField(max_length=220)
    description = models.TextField()
    category = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        related_name="risks",
        limit_choices_to={"kind": ReferenceValueKind.RISK_CATEGORY},
    )
    unit = models.ForeignKey(OrganizationUnit, on_delete=models.PROTECT, related_name="risks")
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="owned_risks")
    probability = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    impact = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    residual_probability = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)]
    )
    residual_impact = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)]
    )
    response = models.CharField(max_length=12, choices=RiskResponse.choices)
    treatment_plan = models.TextField()
    due_date = models.DateField(null=True, blank=True)
    next_review = models.DateField()
    status = models.CharField(max_length=12, choices=RiskStatus.choices, default=RiskStatus.OPEN)
    services = models.ManyToManyField(Service, blank=True, related_name="risks")
    processes = models.ManyToManyField(ITProcess, blank=True, related_name="risks")
    contracts = models.ManyToManyField(Contract, blank=True, related_name="risks")
    program_controls = models.ManyToManyField(
        "compliance.ProgramControl",
        through="GovernanceRiskControl",
        blank=True,
        related_name="governance_risks",
    )

    class Meta:
        ordering = ["status", "-impact", "-probability", "code"]
        constraints = [models.UniqueConstraint(fields=["unit", "code"], name="uniq_risk_unit_code")]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        _validate_reference(
            self.category if self.category_id else None, ReferenceValueKind.RISK_CATEGORY, "category"
        )

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            previous = type(self).objects.get(pk=self.pk)
            if previous.program_id and any(
                getattr(previous, f) != getattr(self, f)
                for f in ("program_id", "institutional_id", "institutionalized_at")
            ):
                raise ValidationError("O ingresso e o ID institucional do risco são imutáveis.")
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    @property
    def inherent_score(self) -> int:
        return self.probability * self.impact

    @property
    def residual_score(self) -> int:
        return self.residual_probability * self.residual_impact

    @property
    def inherent_level(self) -> str:
        return risk_level(self.inherent_score)

    @property
    def residual_level(self) -> str:
        return risk_level(self.residual_score)

    @property
    def review_overdue(self) -> bool:
        return self.status != RiskStatus.CLOSED and (
            self.next_review < timezone.localdate()
            or (self.response == RiskResponse.ACCEPT and not self.acceptance_valid)
        )

    @property
    def acceptance_valid(self) -> bool:
        if self.response != RiskResponse.ACCEPT:
            return False
        latest = self.assessments.first()
        policy = RiskPolicy.current()
        return bool(
            latest
            and latest.response == RiskResponse.ACCEPT
            and latest.accepted_until
            and latest.accepted_until >= timezone.localdate()
            and policy
            and self.residual_score <= policy.tolerance_limit
            and self.residual_score < policy.escalation_threshold
        )

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class GovernanceRiskControl(TimeStampedUUIDModel):
    risk = models.ForeignKey(GovernanceRisk, on_delete=models.CASCADE, related_name="control_links")
    program_control = models.ForeignKey(
        "compliance.ProgramControl", on_delete=models.PROTECT, related_name="risk_links"
    )
    linked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="linked_risk_controls"
    )

    class Meta:
        ordering = ["risk", "program_control"]
        constraints = [
            models.UniqueConstraint(
                fields=["risk", "program_control"], name="uniq_governance_risk_program_control"
            )
        ]

    def clean(self) -> None:
        if self.risk_id and self.program_control_id:
            program_unit_id = self.program_control.baseline.program.unit_id
            if program_unit_id != self.risk.unit_id and not self.risk.program_id:
                raise ValidationError({"program_control": "O controle deve pertencer à unidade do risco."})
            if self.program_control.baseline.state != "ACTIVE":
                raise ValidationError(
                    {"program_control": "O controle deve pertencer a uma linha de base ativa."}
                )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)


class RiskAssessmentDecision(models.TextChoices):
    MIGRATION = "MIGRATION", "Migração"
    INITIAL = "INITIAL", "Avaliação inicial"
    REASSESSMENT = "REASSESSMENT", "Reavaliação"
    TREATMENT = "TREATMENT", "Tratamento"
    ACCEPTANCE = "ACCEPTANCE", "Aceitação"
    CLOSURE = "CLOSURE", "Encerramento"


class GovernanceRiskAssessment(TimeStampedUUIDModel):
    reporting_snapshot = models.JSONField(default=dict, blank=True, editable=False)
    """Immutable record of a management risk assessment or treatment decision."""

    risk = models.ForeignKey(GovernanceRisk, on_delete=models.PROTECT, related_name="assessments")
    policy = models.ForeignKey(RiskPolicy, on_delete=models.PROTECT, related_name="risk_assessments")
    decision = models.CharField(max_length=16, choices=RiskAssessmentDecision.choices)
    assessed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="risk_assessments"
    )
    inherent_probability = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)]
    )
    inherent_impact = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)]
    )
    residual_probability = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)]
    )
    residual_impact = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)]
    )
    response = models.CharField(max_length=12, choices=RiskResponse.choices)
    treatment_plan = models.TextField()
    due_date = models.DateField(null=True, blank=True)
    next_review = models.DateField()
    status = models.CharField(max_length=12, choices=RiskStatus.choices)
    rationale = models.TextField(blank=True)
    accepted_until = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def clean(self) -> None:
        if self.policy_id and self.policy.state != RiskPolicyState.APPROVED:
            raise ValidationError({"policy": "A avaliação deve usar uma política aprovada."})
        if self.response == RiskResponse.ACCEPT and not self.accepted_until:
            raise ValidationError({"accepted_until": "A aceitação deve possuir prazo de validade."})
        if self.response == RiskResponse.ACCEPT:
            if self.accepted_until <= timezone.localdate():
                raise ValidationError({"accepted_until": "A validade da aceitação deve ser futura."})
            score = self.residual_probability * self.residual_impact
            if score > self.policy.tolerance_limit or score >= self.policy.escalation_threshold:
                raise ValidationError(
                    "A exposição exige escalada à governança institucional e não pode ser aceita sob a política vigente. Registre tratamento ou revise formalmente a política."
                )
            if self.next_review > self.accepted_until:
                raise ValidationError(
                    {"next_review": "A revisão deve ocorrer até o vencimento da aceitação."}
                )
        if self.decision == RiskAssessmentDecision.ACCEPTANCE and not self.rationale.strip():
            raise ValidationError({"rationale": "Justifique a aceitação do risco."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValidationError("O histórico de riscos é imutável.")
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError("O histórico de riscos não pode ser excluído.")


class IndicatorDirection(models.TextChoices):
    AT_LEAST = "AT_LEAST", "Quanto maior, melhor"
    AT_MOST = "AT_MOST", "Quanto menor, melhor"
    EXACT = "EXACT", "Valor exato"


class IndicatorPeriodicity(models.TextChoices):
    MONTHLY = "MONTHLY", "Mensal"
    BIMONTHLY = "BIMONTHLY", "Bimestral"
    QUARTERLY = "QUARTERLY", "Trimestral"
    SEMIANNUAL = "SEMIANNUAL", "Semestral"
    ANNUAL = "ANNUAL", "Anual"
    ON_DEMAND = "ON_DEMAND", "Sob demanda"


class IndicatorManagementLevel(models.TextChoices):
    STRATEGIC = "STRATEGIC", "Estratégico"
    TACTICAL = "TACTICAL", "Tático"
    OPERATIONAL = "OPERATIONAL", "Operacional"


class IndicatorNature(models.TextChoices):
    INPUT = "INPUT", "Insumo"
    PROCESS = "PROCESS", "Processo"
    OUTPUT = "OUTPUT", "Produto"
    OUTCOME = "OUTCOME", "Resultado"
    IMPACT = "IMPACT", "Impacto"


class PerformanceIndicator(TimeStampedUUIDModel):
    product = models.ForeignKey(
        Product,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicators",
        verbose_name="Produto",
    )
    application = models.ForeignKey(
        Application,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicators",
        verbose_name="Aplicação",
    )
    configuration_item = models.ForeignKey(
        ConfigurationItem,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicators",
        verbose_name="Item de configuração",
    )
    DEFINITION_FIELDS = (
        "code",
        "name",
        "description",
        "unit_id",
        "owner_id",
        "service_id",
        "product_id",
        "application_id",
        "configuration_item_id",
        "process_id",
        "contract_id",
        "objective_id",
        "institutional_objective_id",
        "unit_of_measure_id",
        "direction",
        "periodicity",
        "calculation_method",
        "management_level",
        "nature",
    )

    code = models.CharField(max_length=40)
    name = models.CharField(max_length=220)
    description = models.TextField()
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicators",
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="owned_indicators"
    )
    service = models.ForeignKey(
        Service, on_delete=models.PROTECT, null=True, blank=True, related_name="indicators"
    )
    process = models.ForeignKey(
        ITProcess, on_delete=models.PROTECT, null=True, blank=True, related_name="indicators"
    )
    contract = models.ForeignKey(
        Contract, on_delete=models.PROTECT, null=True, blank=True, related_name="indicators"
    )
    objective = models.ForeignKey(
        ICTStrategicObjective,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicators",
    )
    institutional_objective = models.ForeignKey(
        InstitutionalObjective,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicators",
        help_text="OEI do plano institucional (PEI) ao qual o indicador serve de resultado-chave.",
    )
    unit_of_measure = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        related_name="indicators",
        limit_choices_to={"kind": ReferenceValueKind.INDICATOR_UNIT},
    )
    management_level = models.CharField(max_length=12, choices=IndicatorManagementLevel.choices)
    nature = models.CharField(max_length=12, choices=IndicatorNature.choices)
    direction = models.CharField(max_length=12, choices=IndicatorDirection.choices)
    target_value = models.DecimalField(max_digits=20, decimal_places=4)
    warning_value = models.DecimalField(max_digits=20, decimal_places=4, null=True, blank=True)
    periodicity = models.CharField(max_length=12, choices=IndicatorPeriodicity.choices)
    calculation_method = models.TextField()
    deduction_rule = models.TextField(blank=True, help_text="Regra contratual de glosa, quando aplicável.")
    weight = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("100.00"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
    )
    active = models.BooleanField(default=True)
    definition_hash = models.CharField(max_length=64, editable=False)

    class Meta:
        ordering = ["code", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["unit", "code"],
                condition=models.Q(unit__isnull=False),
                name="uniq_indicator_unit_code",
            ),
            models.UniqueConstraint(
                fields=["code"],
                condition=models.Q(unit__isnull=True),
                name="uniq_global_indicator_code",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        service__isnull=False,
                        product__isnull=True,
                        application__isnull=True,
                        configuration_item__isnull=True,
                        process__isnull=True,
                        contract__isnull=True,
                        objective__isnull=True,
                        institutional_objective__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=False,
                        application__isnull=True,
                        configuration_item__isnull=True,
                        process__isnull=True,
                        contract__isnull=True,
                        objective__isnull=True,
                        institutional_objective__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=True,
                        application__isnull=False,
                        configuration_item__isnull=True,
                        process__isnull=True,
                        contract__isnull=True,
                        objective__isnull=True,
                        institutional_objective__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=True,
                        application__isnull=True,
                        configuration_item__isnull=False,
                        process__isnull=True,
                        contract__isnull=True,
                        objective__isnull=True,
                        institutional_objective__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=True,
                        application__isnull=True,
                        configuration_item__isnull=True,
                        process__isnull=False,
                        contract__isnull=True,
                        objective__isnull=True,
                        institutional_objective__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=True,
                        application__isnull=True,
                        configuration_item__isnull=True,
                        process__isnull=True,
                        contract__isnull=False,
                        objective__isnull=True,
                        institutional_objective__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=True,
                        application__isnull=True,
                        configuration_item__isnull=True,
                        process__isnull=True,
                        contract__isnull=True,
                        objective__isnull=False,
                        institutional_objective__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=True,
                        application__isnull=True,
                        configuration_item__isnull=True,
                        process__isnull=True,
                        contract__isnull=True,
                        objective__isnull=True,
                        institutional_objective__isnull=False,
                    )
                ),
                name="indicator_exactly_one_scope",
            ),
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        _validate_reference(
            self.unit_of_measure if self.unit_of_measure_id else None,
            ReferenceValueKind.INDICATOR_UNIT,
            "unit_of_measure",
        )
        if (
            sum(
                bool(value)
                for value in [
                    self.service_id,
                    self.product_id,
                    self.application_id,
                    self.configuration_item_id,
                    self.process_id,
                    self.contract_id,
                    self.objective_id,
                    self.institutional_objective_id,
                ]
            )
            != 1
        ):
            raise ValidationError(
                "Vincule o indicador a exatamente um serviço, produto, aplicação, CI, processo, contrato, objetivo ou OEI."
            )
        linked_units = {
            value
            for value in [
                self.service.unit_id if self.service_id else None,
                self.product.unit_id if self.product_id else None,
                self.application.unit_id if self.application_id else None,
                self.configuration_item.unit_id if self.configuration_item_id else None,
                self.process.unit_id if self.process_id else None,
                self.contract.unit_id if self.contract_id else None,
                self.objective.unit_id if self.objective_id else None,
            ]
            if value is not None
        }
        if linked_units and linked_units != {self.unit_id}:
            raise ValidationError("Indicador e objetos vinculados devem pertencer à mesma unidade.")
        if self.unit_id is None and any(
            [
                self.service_id,
                self.product_id,
                self.application_id,
                self.configuration_item_id,
                self.process_id,
                self.contract_id,
            ]
        ):
            raise ValidationError("Indicadores institucionais devem estar vinculados a um objetivo global.")
        if self.institutional_objective_id:
            if self.unit_id:
                raise ValidationError("Indicadores de OEI são institucionais e não pertencem a uma unidade.")
            if self.management_level != IndicatorManagementLevel.STRATEGIC:
                raise ValidationError("Indicadores de OEI devem ter nível de gestão estratégico.")
        if self.direction == IndicatorDirection.EXACT and self.warning_value is not None:
            raise ValidationError({"warning_value": "Indicadores de valor exato não usam faixa de atenção."})
        if self.warning_value is not None:
            if self.direction == IndicatorDirection.AT_LEAST and self.warning_value > self.target_value:
                raise ValidationError({"warning_value": "O alerta deve ser menor ou igual à meta."})
            if self.direction == IndicatorDirection.AT_MOST and self.warning_value < self.target_value:
                raise ValidationError({"warning_value": "O alerta deve ser maior ou igual à meta."})

    def definition_snapshot(self) -> dict[str, Any]:
        if self.service_id:
            scope = {"type": "SERVICE", "id": str(self.service_id), "label": self.service.name}
        elif self.product_id:
            scope = {"type": "PRODUCT", "id": str(self.product_id), "label": str(self.product)}
        elif self.application_id:
            scope = {"type": "APPLICATION", "id": str(self.application_id), "label": str(self.application)}
        elif self.configuration_item_id:
            scope = {
                "type": "CI",
                "id": str(self.configuration_item_id),
                "label": str(self.configuration_item),
            }
        elif self.process_id:
            scope = {"type": "PROCESS", "id": str(self.process_id), "label": str(self.process)}
        elif self.contract_id:
            scope = {
                "type": "CONTRACT",
                "id": str(self.contract_id),
                "label": self.contract.display_number,
            }
        elif self.institutional_objective_id:
            scope = {
                "type": "INSTITUTIONAL_OBJECTIVE",
                "id": str(self.institutional_objective_id),
                "label": str(self.institutional_objective),
            }
        else:
            scope = {"type": "OBJECTIVE", "id": str(self.objective_id), "label": str(self.objective)}
        return {
            "id": str(self.pk),
            "code": self.code,
            "name": self.name,
            "description": self.description,
            "unit_id": str(self.unit_id) if self.unit_id else "",
            "unit": self.unit.code if self.unit_id else "",
            "owner_id": str(self.owner_id),
            "owner": self.owner.get_full_name() or self.owner.get_username(),
            "scope": scope,
            "unit_of_measure": {
                "id": str(self.unit_of_measure_id),
                "label": self.unit_of_measure.label,
            },
            "management_level": {
                "code": self.management_level,
                "label": self.get_management_level_display(),
            },
            "nature": {"code": self.nature, "label": self.get_nature_display()},
            "direction": {"code": self.direction, "label": self.get_direction_display()},
            "periodicity": {
                "code": self.periodicity,
                "label": self.get_periodicity_display(),
            },
            "calculation_method": self.calculation_method,
        }

    def _definition_digest(
        self,
        values: dict[str, Any] | None = None,
    ) -> str:
        values = values or {field: getattr(self, field) for field in self.DEFINITION_FIELDS}
        payload = {
            field: (str(value) if field.endswith("_id") and value is not None else value)
            for field, value in values.items()
            if value is not None
        }
        return hashlib.sha256(
            json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode()
        ).hexdigest()

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        update_fields = kwargs.get("update_fields")
        requested_attnames: set[str] | None = None
        if update_fields is not None:
            attname_by_field = {
                alias: field.attname
                for field in self._meta.concrete_fields
                for alias in (field.name, field.attname)
            }
            requested_attnames = {attname_by_field.get(field, field) for field in update_fields}
        previous = (
            PerformanceIndicator.objects.filter(pk=self.pk)
            .values(
                "unit_id",
                "service_id",
                "product_id",
                "application_id",
                "configuration_item_id",
                "process_id",
                "contract_id",
                "objective_id",
                "institutional_objective_id",
                "target_value",
                "warning_value",
                "unit_of_measure_id",
                "direction",
                "periodicity",
                "calculation_method",
            )
            .first()
            if self.pk
            else None
        )
        if previous and self.measurements.filter(state=MeasurementState.APPROVED).exists():
            current = {
                "unit_id": self.unit_id,
                "product_id": self.product_id,
                "application_id": self.application_id,
                "configuration_item_id": self.configuration_item_id,
                "service_id": self.service_id,
                "process_id": self.process_id,
                "contract_id": self.contract_id,
                "objective_id": self.objective_id,
                "institutional_objective_id": self.institutional_objective_id,
                "target_value": self.target_value,
                "warning_value": self.warning_value,
                "unit_of_measure_id": self.unit_of_measure_id,
                "direction": self.direction,
                "periodicity": self.periodicity,
                "calculation_method": self.calculation_method,
            }
            if previous != current:
                raise ValidationError(
                    "A definição de um indicador com medições aprovadas é imutável; crie uma nova versão."
                )
        self.full_clean(exclude=["definition_hash"])
        definition_fields = set(self.DEFINITION_FIELDS)
        definition_changed = (
            requested_attnames is None or self._state.adding or bool(requested_attnames & definition_fields)
        )
        if definition_changed:
            definition_values = None
            if self.pk and requested_attnames is not None:
                definition_values = PerformanceIndicator.objects.values(*self.DEFINITION_FIELDS).get(
                    pk=self.pk
                )
                for field in requested_attnames & definition_fields:
                    definition_values[field] = getattr(self, field)
            self.definition_hash = self._definition_digest(definition_values)
            if update_fields is not None:
                kwargs["update_fields"] = set(update_fields) | {"definition_hash"}
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.name}"


class MeasurementState(models.TextChoices):
    DRAFT = "DRAFT", "Rascunho"
    REVIEW = "REVIEW", "Em revisão"
    RETURNED = "RETURNED", "Devolvida"
    APPROVED = "APPROVED", "Aprovada"
    CANCELLED = "CANCELLED", "Cancelada"


class MeasurementResult(models.TextChoices):
    MET = "MET", "Meta atendida"
    WARNING = "WARNING", "Faixa de atenção"
    MISSED = "MISSED", "Meta não atendida"


class IndicatorMeasurement(TimeStampedUUIDModel):
    legacy_unplanned = models.BooleanField(default=False, editable=False)
    indicator = models.ForeignKey(PerformanceIndicator, on_delete=models.CASCADE, related_name="measurements")
    period_start = models.DateField()
    period_end = models.DateField()
    actual_value = models.DecimalField(max_digits=20, decimal_places=4)
    deduction_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    source_reference = models.CharField(max_length=180, blank=True)
    evidence_url = models.URLField(blank=True)
    notes = models.TextField(blank=True)
    source_monitoring_period = models.ForeignKey(
        PlanningMonitoringPeriod,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="created_indicator_measurements",
    )
    measured_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="indicator_measurements"
    )
    state = models.CharField(max_length=12, choices=MeasurementState.choices, default=MeasurementState.DRAFT)
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="review_indicator_measurements",
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_indicator_measurements",
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    returned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="returned_indicator_measurements",
    )
    returned_at = models.DateTimeField(null=True, blank=True)
    return_reason = models.TextField(blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_indicator_measurements",
    )
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-period_end", "indicator__code"]
        constraints = [
            models.UniqueConstraint(
                fields=["indicator", "period_start", "period_end"], name="uniq_indicator_period"
            ),
            models.CheckConstraint(
                condition=models.Q(deduction_amount__gte=0), name="measurement_deduction_nonnegative"
            ),
        ]

    def clean(self) -> None:
        if self.period_end and self.period_start and self.period_end < self.period_start:
            raise ValidationError({"period_end": "O fim do período não pode anteceder o início."})
        if self.state == MeasurementState.APPROVED and not self.approved_by_id:
            raise ValidationError({"approved_by": "Uma medição aprovada deve registrar o aprovador."})
        if self.state == MeasurementState.CANCELLED and not self.source_monitoring_period_id:
            raise ValidationError("Somente medições originadas no planejamento podem ser canceladas.")
        if self.source_monitoring_period_id and (
            self.period_start != self.source_monitoring_period.period_start
            or self.period_end != self.source_monitoring_period.period_end
        ):
            raise ValidationError("A medição deve cobrir exatamente seu período de origem.")

    def save(self, *args: Any, **kwargs: Any) -> None:
        previous = IndicatorMeasurement.objects.filter(pk=self.pk).only("state").first() if self.pk else None
        if previous and previous.state in {MeasurementState.APPROVED, MeasurementState.CANCELLED}:
            raise ValidationError("Medições aprovadas ou canceladas são imutáveis.")
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.state in {MeasurementState.APPROVED, MeasurementState.CANCELLED}:
            raise ValidationError("Medições aprovadas ou canceladas não podem ser excluídas.")
        return super().delete(*args, **kwargs)

    @property
    def result(self) -> str:
        target = self.indicator.target_value
        warning = self.indicator.warning_value
        if self.indicator.direction == IndicatorDirection.AT_LEAST:
            if self.actual_value >= target:
                return MeasurementResult.MET
            if warning is not None and self.actual_value >= warning:
                return MeasurementResult.WARNING
            return MeasurementResult.MISSED
        if self.indicator.direction == IndicatorDirection.AT_MOST and self.actual_value <= target:
            return MeasurementResult.MET
        if (
            self.indicator.direction == IndicatorDirection.AT_MOST
            and warning is not None
            and self.actual_value <= warning
        ):
            return MeasurementResult.WARNING
        if self.indicator.direction == IndicatorDirection.EXACT and self.actual_value == target:
            return MeasurementResult.MET
        return MeasurementResult.MISSED

    @property
    def result_label(self) -> str:
        return MeasurementResult(self.result).label

    @property
    def approval_source(self) -> str:
        return "PLANNING" if self.source_monitoring_period_id else "INDIVIDUAL"

    def __str__(self) -> str:
        return f"{self.indicator.code}: {self.period_start:%d/%m/%Y}–{self.period_end:%d/%m/%Y}"


class AcceptanceRecommendation(models.TextChoices):
    ACCEPT = "ACCEPT", "Aceitar integralmente"
    ACCEPT_WITH_DEDUCTION = "ACCEPT_WITH_DEDUCTION", "Aceitar com glosa"
    REJECT = "REJECT", "Não aceitar"


class ContractPerformanceReview(TimeStampedUUIDModel):
    contract = models.ForeignKey(Contract, on_delete=models.PROTECT, related_name="performance_reviews")
    reference_month = models.DateField(help_text="Informe o primeiro dia do mês de referência.")
    prepared_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="prepared_contract_reviews",
    )
    measurements = models.ManyToManyField(IndicatorMeasurement, blank=True, related_name="contract_reviews")
    summary = models.TextField()
    gross_amount = models.DecimalField(max_digits=18, decimal_places=2)
    deduction_amount = models.DecimalField(
        max_digits=18, decimal_places=2, default=Decimal("0"), editable=False
    )
    recommendation = models.CharField(max_length=24, choices=AcceptanceRecommendation.choices)
    evidence_url = models.URLField(blank=True)
    state = models.CharField(max_length=12, choices=MeasurementState.choices, default=MeasurementState.DRAFT)
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="review_contract_performance_reviews",
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_contract_performance_reviews",
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    returned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="returned_contract_performance_reviews",
    )
    returned_at = models.DateTimeField(null=True, blank=True)
    return_reason = models.TextField(blank=True)
    evidence_snapshot = models.JSONField(default=dict, blank=True, editable=False)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_contract_reviews",
    )
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-reference_month", "contract__number"]
        constraints = [
            models.UniqueConstraint(
                fields=["contract", "reference_month"], name="uniq_contract_review_month"
            ),
            models.CheckConstraint(condition=models.Q(gross_amount__gte=0), name="review_gross_nonnegative"),
            models.CheckConstraint(
                condition=models.Q(deduction_amount__gte=0), name="review_deduction_nonnegative"
            ),
        ]

    def clean(self) -> None:
        if self.reference_month and self.reference_month.day != 1:
            raise ValidationError({"reference_month": "Use o primeiro dia do mês de referência."})
        if self.deduction_amount > self.gross_amount:
            raise ValidationError({"deduction_amount": "A glosa não pode superar o valor bruto."})
        if self.state == MeasurementState.APPROVED and not self.approved_by_id:
            raise ValidationError({"approved_by": "Uma fiscalização aprovada deve registrar o aprovador."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        previous = (
            ContractPerformanceReview.objects.filter(pk=self.pk).only("state").first() if self.pk else None
        )
        if previous and previous.state == MeasurementState.APPROVED:
            raise ValidationError("Fiscalizações aprovadas são imutáveis.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.state == MeasurementState.APPROVED:
            raise ValidationError("Fiscalizações aprovadas não podem ser excluídas.")
        return super().delete(*args, **kwargs)

    @property
    def calculated_deduction_amount(self) -> Decimal:
        if self.state == MeasurementState.APPROVED:
            return self.deduction_amount
        return sum((item.deduction_amount for item in self.measurements.all()), Decimal("0"))

    @property
    def accepted_amount(self) -> Decimal:
        if self.recommendation == AcceptanceRecommendation.REJECT:
            return Decimal("0")
        return max(self.gross_amount - self.calculated_deduction_amount, Decimal("0"))

    def __str__(self) -> str:
        return f"{self.contract.display_number} — {self.reference_month:%m/%Y}"


class ObligationStatus(models.TextChoices):
    PENDING = "PENDING", "Pendente"
    COMPLIANT = "COMPLIANT", "Cumprida"
    NONCOMPLIANT = "NONCOMPLIANT", "Descumprida"
    WAIVED = "WAIVED", "Dispensada"


class ContractObligation(TimeStampedUUIDModel):
    contract = models.ForeignKey(Contract, on_delete=models.CASCADE, related_name="obligations")
    title = models.CharField(max_length=220)
    description = models.TextField()
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="contract_obligations",
    )
    frequency = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="contract_obligations",
        limit_choices_to={"kind": ReferenceValueKind.OBLIGATION_FREQUENCY},
    )
    due_date = models.DateField(null=True, blank=True)
    status = models.CharField(
        max_length=16, choices=ObligationStatus.choices, default=ObligationStatus.PENDING
    )
    evidence_url = models.URLField(blank=True)
    penalty_terms = models.TextField(blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["status", "due_date", "title"]

    def clean(self) -> None:
        _validate_reference(
            self.frequency if self.frequency_id else None,
            ReferenceValueKind.OBLIGATION_FREQUENCY,
            "frequency",
        )

    @property
    def is_overdue(self) -> bool:
        return bool(
            self.due_date and self.due_date < timezone.localdate() and self.status == ObligationStatus.PENDING
        )

    def __str__(self) -> str:
        return f"{self.contract.display_number} — {self.title}"


class ChangeStatus(models.TextChoices):
    DRAFT = "DRAFT", "Rascunho"
    ASSESSED = "ASSESSED", "Avaliada"
    RETURNED = "RETURNED", "Devolvida"
    APPROVED = "APPROVED", "Aprovada"
    REJECTED = "REJECTED", "Rejeitada"
    IMPLEMENTED = "IMPLEMENTED", "Implementada"
    FAILED = "FAILED", "Falhou"
    CANCELLED = "CANCELLED", "Cancelada"


class ChangeAssessment(TimeStampedUUIDModel):
    external_reference = models.CharField(
        max_length=80, blank=True, help_text="Referência interna ou identificador da mudança no GLPI. Gerada quando omitida."
    )
    glpi_url = models.URLField(blank=True)
    title = models.CharField(max_length=220)
    description = models.TextField()
    unit = models.ForeignKey(OrganizationUnit, on_delete=models.PROTECT, related_name="change_assessments")
    change_type = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        related_name="change_assessments",
        limit_choices_to={"kind": ReferenceValueKind.CHANGE_TYPE},
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="owned_change_assessments"
    )
    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="requested_change_assessments",
    )
    planned_start = models.DateTimeField()
    planned_end = models.DateTimeField()
    likelihood = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    target_nodes = models.ManyToManyField("TopologyNode", related_name="change_assessments")
    status = models.CharField(max_length=12, choices=ChangeStatus.choices, default=ChangeStatus.DRAFT)
    impact_score = models.PositiveSmallIntegerField(null=True, blank=True, editable=False)
    impact_snapshot = models.JSONField(default=dict, blank=True, editable=False)
    assessed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="assessed_changes",
    )
    assessed_at = models.DateTimeField(null=True, blank=True)
    decision_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="decided_changes",
    )
    decision_at = models.DateTimeField(null=True, blank=True)
    decision_reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="review_change_assessments",
    )
    returned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="returned_change_assessments",
    )
    returned_at = models.DateTimeField(null=True, blank=True)
    return_reason = models.TextField(blank=True)
    decision_notes = models.TextField(blank=True)
    implementation_notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-planned_start", "external_reference"]
        constraints = [
            models.UniqueConstraint(fields=["unit", "external_reference"], name="uniq_change_unit_reference")
        ]

    def clean(self) -> None:
        self.external_reference = self.external_reference.strip().upper()
        _validate_reference(
            self.change_type if self.change_type_id else None, ReferenceValueKind.CHANGE_TYPE, "change_type"
        )
        if self.planned_end and self.planned_start and self.planned_end <= self.planned_start:
            raise ValidationError({"planned_end": "O fim planejado deve ser posterior ao início."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.external_reference = self.external_reference.strip().upper() or f"MUD-{str(self.pk)[:18].upper()}"
        super().save(*args, **kwargs)

    @property
    def risk_score(self) -> int | None:
        return self.likelihood * self.impact_score if self.impact_score is not None else None

    @property
    def risk_level(self) -> str:
        return risk_level(self.risk_score) if self.risk_score is not None else "Não avaliado"

    def __str__(self) -> str:
        return f"{self.external_reference} — {self.title}"


class ContinuityPlanStatus(models.TextChoices):
    DRAFT = "DRAFT", "Rascunho"
    REVIEW = "REVIEW", "Em revisão"
    RETURNED = "RETURNED", "Devolvido"
    APPROVED = "APPROVED", "Aprovado"
    REVIEW_REQUIRED = "REVIEW_REQUIRED", "Revisão necessária"
    RETIRED = "RETIRED", "Retirado"


class ContinuityPlan(TimeStampedUUIDModel):
    product = models.ForeignKey(
        Product,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="continuity_plans",
        verbose_name="Produto",
    )
    application = models.ForeignKey(
        Application,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="continuity_plans",
        verbose_name="Aplicação",
    )
    configuration_item = models.ForeignKey(
        ConfigurationItem,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="continuity_plans",
        verbose_name="Item de configuração",
    )
    code = models.CharField(max_length=40)
    title = models.CharField(max_length=220)
    service = models.ForeignKey(
        Service,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="continuity_plans",
    )
    process = models.ForeignKey(
        ITProcess,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="continuity_plans",
    )
    unit = models.ForeignKey(OrganizationUnit, on_delete=models.PROTECT, related_name="continuity_plans")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="owned_continuity_plans"
    )
    strategy = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        related_name="continuity_plans",
        limit_choices_to={"kind": ReferenceValueKind.CONTINUITY_STRATEGY},
    )
    activation_criteria = models.TextField()
    recovery_procedure = models.TextField()
    dependencies = models.TextField(blank=True)
    communication_plan = models.TextField()
    document_url = models.URLField(blank=True)
    status = models.CharField(
        max_length=20, choices=ContinuityPlanStatus.choices, default=ContinuityPlanStatus.DRAFT
    )
    last_review = models.DateField(null=True, blank=True)
    next_review = models.DateField()
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="review_continuity_plans",
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_continuity_plans",
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    returned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="returned_continuity_plans",
    )
    returned_at = models.DateTimeField(null=True, blank=True)
    return_reason = models.TextField(blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_continuity_plans",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    retired_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="retired_continuity_plans",
    )
    retired_at = models.DateTimeField(null=True, blank=True)
    retire_reason = models.TextField(blank=True)

    class Meta:
        ordering = ["status", "next_review", "code"]
        constraints = [
            models.UniqueConstraint(fields=["unit", "code"], name="uniq_continuity_unit_code"),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        service__isnull=False,
                        product__isnull=True,
                        application__isnull=True,
                        configuration_item__isnull=True,
                        process__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=False,
                        application__isnull=True,
                        configuration_item__isnull=True,
                        process__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=True,
                        application__isnull=False,
                        configuration_item__isnull=True,
                        process__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=True,
                        application__isnull=True,
                        configuration_item__isnull=False,
                        process__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        product__isnull=True,
                        application__isnull=True,
                        configuration_item__isnull=True,
                        process__isnull=False,
                    )
                ),
                name="continuity_exactly_one_target",
            ),
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        _validate_reference(
            self.strategy if self.strategy_id else None, ReferenceValueKind.CONTINUITY_STRATEGY, "strategy"
        )
        if (
            sum(
                bool(value)
                for value in [
                    self.service_id,
                    self.product_id,
                    self.application_id,
                    self.configuration_item_id,
                    self.process_id,
                ]
            )
            != 1
        ):
            raise ValidationError(
                "Vincule o plano a exatamente um serviço, produto, aplicação, CI ou processo."
            )
        for field in ("product", "application", "configuration_item"):
            target = getattr(self, field)
            if target and target.unit_id != self.unit_id:
                raise ValidationError({field: "O alvo e o plano devem pertencer à mesma unidade."})
        if self.service_id and self.service.unit_id != self.unit_id:
            raise ValidationError({"service": "O serviço e o plano devem pertencer à mesma unidade."})
        if self.process_id and self.process.unit_id != self.unit_id:
            raise ValidationError({"process": "O processo e o plano devem pertencer à mesma unidade."})
        if self.last_review and self.next_review <= self.last_review:
            raise ValidationError({"next_review": "A próxima revisão deve ser posterior à última."})
        if self.status == ContinuityPlanStatus.APPROVED and not self.approved_by_id:
            raise ValidationError({"approved_by": "Um plano aprovado deve registrar o aprovador."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        previous = (
            ContinuityPlan.objects.filter(pk=self.pk)
            .values(
                "status",
                "service_id",
                "product_id",
                "application_id",
                "configuration_item_id",
                "process_id",
                "strategy_id",
                "activation_criteria",
                "recovery_procedure",
                "dependencies",
                "communication_plan",
                "document_url",
                "next_review",
            )
            .first()
            if self.pk
            else None
        )
        if previous and previous["status"] == ContinuityPlanStatus.APPROVED:
            protected = {key: value for key, value in previous.items() if key != "status"}
            current = {
                "product_id": self.product_id,
                "application_id": self.application_id,
                "configuration_item_id": self.configuration_item_id,
                "service_id": self.service_id,
                "process_id": self.process_id,
                "strategy_id": self.strategy_id,
                "activation_criteria": self.activation_criteria,
                "recovery_procedure": self.recovery_procedure,
                "dependencies": self.dependencies,
                "communication_plan": self.communication_plan,
                "document_url": self.document_url,
                "next_review": self.next_review,
            }
            if self.status == ContinuityPlanStatus.APPROVED and protected != current:
                self.status = ContinuityPlanStatus.REVIEW_REQUIRED
                self.approved_by = None
                self.approved_at = None
        super().save(*args, **kwargs)

    @property
    def review_overdue(self) -> bool:
        return self.status != ContinuityPlanStatus.RETIRED and self.next_review < timezone.localdate()

    @property
    def target(self) -> Service | Product | Application | ConfigurationItem | ITProcess:
        return self.process or self.service or self.product or self.application or self.configuration_item

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class ExerciseOutcome(models.TextChoices):
    PLANNED = "PLANNED", "Planejado"
    SUCCESS = "SUCCESS", "Bem-sucedido"
    PARTIAL = "PARTIAL", "Parcial"
    FAILED = "FAILED", "Falhou"
    CANCELLED = "CANCELLED", "Cancelado"


class ContinuityExercise(TimeStampedUUIDModel):
    legacy_unplanned = models.BooleanField(default=False, editable=False)
    plan = models.ForeignKey(ContinuityPlan, on_delete=models.CASCADE, related_name="exercises")
    exercise_type = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        related_name="continuity_exercises",
        limit_choices_to={"kind": ReferenceValueKind.EXERCISE_TYPE},
    )
    scheduled_for = models.DateField()
    occurred_on = models.DateField(null=True, blank=True)
    led_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="led_continuity_exercises"
    )
    outcome = models.CharField(
        max_length=12, choices=ExerciseOutcome.choices, default=ExerciseOutcome.PLANNED
    )
    achieved_rto_hours = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    achieved_rpo_hours = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    findings = models.TextField(blank=True)
    corrective_actions = models.TextField(blank=True)
    action_due = models.DateField(null=True, blank=True)
    closed_at = models.DateField(null=True, blank=True)
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="cancelled_continuity_exercises",
    )
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancellation_reason = models.TextField(blank=True)

    class Meta:
        ordering = ["-scheduled_for"]

    def clean(self) -> None:
        _validate_reference(
            self.exercise_type if self.exercise_type_id else None,
            ReferenceValueKind.EXERCISE_TYPE,
            "exercise_type",
        )
        if self.occurred_on and self.occurred_on < self.scheduled_for:
            raise ValidationError({"occurred_on": "A execução não pode anteceder a data planejada."})
        if self.occurred_on and self.occurred_on > timezone.localdate():
            raise ValidationError({"occurred_on": "A execução não pode estar em uma data futura."})
        if self.action_due and self.occurred_on and self.action_due < self.occurred_on:
            raise ValidationError(
                {"action_due": "O prazo das ações corretivas não pode anteceder a execução."}
            )
        if self.outcome not in {ExerciseOutcome.PLANNED, ExerciseOutcome.CANCELLED} and not self.occurred_on:
            raise ValidationError({"occurred_on": "Informe a data de execução do exercício."})
        if self.outcome == ExerciseOutcome.CANCELLED and not self.cancellation_reason:
            raise ValidationError({"cancellation_reason": "Informe o motivo do cancelamento."})
        if self.outcome == ExerciseOutcome.PLANNED and self.closed_at:
            raise ValidationError({"closed_at": "Um exercício planejado ainda não pode estar encerrado."})
        if self.outcome == ExerciseOutcome.SUCCESS and self.plan_id:
            if self.met_rto is False or self.met_rpo is False:
                raise ValidationError({"outcome": "RTO/RPO descumprido exige resultado parcial ou falhou."})

    @property
    def met_rto(self) -> bool | None:
        if self.plan.product_id or self.achieved_rto_hours is None or self.plan.target.rto_hours is None:
            return None
        return self.achieved_rto_hours <= self.plan.target.rto_hours

    @property
    def met_rpo(self) -> bool | None:
        if self.plan.product_id or self.achieved_rpo_hours is None or self.plan.target.rpo_hours is None:
            return None
        return self.achieved_rpo_hours <= self.plan.target.rpo_hours

    def __str__(self) -> str:
        return f"{self.plan.code} — {self.scheduled_for:%d/%m/%Y}"


class EvaluationState(models.TextChoices):
    DRAFT = "DRAFT", "Rascunho"
    REVIEW = "REVIEW", "Em revisão"
    RETURNED = "RETURNED", "Devolvida"
    APPROVED = "APPROVED", "Aprovada"


class SupplierEvaluation(TimeStampedUUIDModel):
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name="evaluations")
    unit = models.ForeignKey(OrganizationUnit, on_delete=models.PROTECT, related_name="supplier_evaluations")
    period_start = models.DateField()
    period_end = models.DateField()
    evaluator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="supplier_evaluations"
    )
    quality_score = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    timeliness_score = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)]
    )
    support_score = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    compliance_score = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)]
    )
    findings = models.TextField()
    action_plan = models.TextField(blank=True)
    action_due = models.DateField(null=True, blank=True)
    state = models.CharField(max_length=12, choices=EvaluationState.choices, default=EvaluationState.DRAFT)
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="review_supplier_evaluations",
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_supplier_evaluations",
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    returned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="returned_supplier_evaluations",
    )
    returned_at = models.DateTimeField(null=True, blank=True)
    return_reason = models.TextField(blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_supplier_evaluations",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    action_responsible = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="responsible_supplier_actions",
    )
    action_completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="completed_supplier_actions",
    )
    action_completed_at = models.DateTimeField(null=True, blank=True)
    action_completion_notes = models.TextField(blank=True)
    action_evidence_url = models.URLField(blank=True)

    class Meta:
        ordering = ["-period_end", "supplier__legal_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["supplier", "unit", "period_start", "period_end"],
                name="uniq_supplier_evaluation_period",
            )
        ]

    def clean(self) -> None:
        if self.period_end and self.period_start and self.period_end < self.period_start:
            raise ValidationError({"period_end": "O fim do período não pode anteceder o início."})
        validate_evaluator = bool(self.evaluator_id)
        if validate_evaluator and self.pk and self.state == EvaluationState.APPROVED:
            previous = type(self).objects.filter(pk=self.pk).only("state", "evaluator_id", "unit_id").first()
            validate_evaluator = not (
                previous
                and previous.state == EvaluationState.APPROVED
                and previous.evaluator_id == self.evaluator_id
                and previous.unit_id == self.unit_id
            )
        if validate_evaluator:
            if not self.evaluator.is_active:
                raise ValidationError({"evaluator": "O avaliador selecionado não está ativo."})
            if not has_action_capability(
                self.evaluator,
                CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE,
                "create" if self._state.adding else "update",
                unit_id=str(self.unit_id or ""),
            ):
                raise ValidationError(
                    {"evaluator": "O avaliador não possui papel de gestão no escopo desta unidade."}
                )
        if self.state == EvaluationState.APPROVED and not self.approved_by_id:
            raise ValidationError({"approved_by": "Uma avaliação aprovada deve registrar o aprovador."})
        completion_values = [
            self.action_responsible_id,
            self.action_completed_by_id,
            self.action_completed_at,
            self.action_completion_notes,
            self.action_evidence_url,
        ]
        if any(completion_values) and not all(completion_values):
            raise ValidationError(
                "A conclusão do plano de ação exige responsável, data, observação e evidência."
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        previous = SupplierEvaluation.objects.filter(pk=self.pk).first() if self.pk else None
        if previous and previous.state == EvaluationState.APPROVED:
            completion_fields = {
                "action_responsible",
                "action_completed_by",
                "action_completed_at",
                "action_completion_notes",
                "action_evidence_url",
            }
            changed_fields = {
                field.name
                for field in self._meta.concrete_fields
                if field.name not in {"created_at", "updated_at"}
                and getattr(previous, field.attname) != getattr(self, field.attname)
            }
            if changed_fields - completion_fields:
                raise ValidationError("O conteúdo de avaliações aprovadas é imutável.")
            if previous.action_completed_at and changed_fields:
                raise ValidationError("A conclusão do plano de ação é imutável.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.state == EvaluationState.APPROVED:
            raise ValidationError("Avaliações aprovadas não podem ser excluídas.")
        return super().delete(*args, **kwargs)

    @property
    def overall_score(self) -> Decimal:
        return (
            Decimal(self.quality_score + self.timeliness_score + self.support_score + self.compliance_score)
            / Decimal("4")
        ).quantize(Decimal("0.01"))

    def __str__(self) -> str:
        return f"{self.supplier.legal_name} — {self.period_start:%d/%m/%Y}–{self.period_end:%d/%m/%Y}"


class NodeKind(models.TextChoices):
    IT_PROCESS = "IT_PROCESS", "Processo de TI"
    BUSINESS_SERVICE = "BUSINESS_SERVICE", "Serviço de negócio"
    TECHNICAL_SERVICE = "TECHNICAL_SERVICE", "Serviço técnico"
    PRODUCT = "PRODUCT", "Produto"
    APPLICATION = "APPLICATION", "Aplicação"
    CI = "CI", "Item de configuração"
    CONTRACT = "CONTRACT", "Contrato"
    SUPPLIER = "SUPPLIER", "Fornecedor"


class RelationKind(models.TextChoices):
    DEPENDS_ON = "DEPENDS_ON", "Depende de"
    COMPOSED_OF = "COMPOSED_OF", "Composto por"
    SUPPORTED_BY = "SUPPORTED_BY", "Sustentado por"
    HOSTED_ON = "HOSTED_ON", "Hospedado em"
    PROVIDED_BY = "PROVIDED_BY", "Fornecido por"


SERVICE_NODE_KIND = {
    ServiceType.BUSINESS: NodeKind.BUSINESS_SERVICE,
    ServiceType.TECHNICAL: NodeKind.TECHNICAL_SERVICE,
}


class TopologyNode(TimeStampedUUIDModel):
    product = models.OneToOneField(
        Product,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="topology_node",
        verbose_name="Produto",
    )
    application = models.OneToOneField(
        Application,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="topology_node",
        verbose_name="Aplicação",
    )
    configuration_item = models.OneToOneField(
        ConfigurationItem,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="topology_node",
        verbose_name="Item de configuração",
    )
    kind = models.CharField(max_length=24, choices=NodeKind.choices, db_index=True)
    label = models.CharField(max_length=255)
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="topology_nodes",
    )
    service = models.OneToOneField(
        Service,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="topology_node",
    )
    process = models.OneToOneField(
        ITProcess,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="topology_node",
    )
    contract = models.OneToOneField(
        Contract,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="topology_node",
    )
    supplier = models.OneToOneField(
        Supplier,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="topology_node",
    )
    external_source = models.CharField(max_length=80, blank=True)
    external_id = models.CharField(max_length=220, blank=True)
    active = models.BooleanField(default=True)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["kind", "label"]
        constraints = [
            models.UniqueConstraint(
                fields=["external_source", "external_id"],
                condition=~models.Q(external_source="") & ~models.Q(external_id=""),
                name="uniq_topology_external",
            )
        ]
        indexes = [models.Index(fields=["kind", "active"], name="node_kind_active_idx")]

    def clean(self) -> None:
        linked = [
            bool(self.service_id),
            bool(self.product_id),
            bool(self.application_id),
            bool(self.configuration_item_id),
            bool(self.process_id),
            bool(self.contract_id),
            bool(self.supplier_id),
        ]
        if sum(linked) > 1:
            raise ValidationError("Um nó só pode estar vinculado a um objeto de domínio.")
        if not any(linked) and not (self.external_source and self.external_id):
            raise ValidationError("Nó sem objeto local deve possuir origem e identificador externos.")
        expected = None
        if self.service_id:
            expected = SERVICE_NODE_KIND[self.service.service_type]
        elif self.product_id:
            expected = NodeKind.PRODUCT
        elif self.application_id:
            expected = NodeKind.APPLICATION
        elif self.configuration_item_id:
            expected = NodeKind.CI
        elif self.process_id:
            expected = NodeKind.IT_PROCESS
        elif self.contract_id:
            expected = NodeKind.CONTRACT
        elif self.supplier_id:
            expected = NodeKind.SUPPLIER
        for field in ("service", "product", "application", "configuration_item"):
            local = getattr(self, field)
            if local and self.unit_id != local.unit_id:
                raise ValidationError({"unit": "A unidade do nó deve corresponder ao cadastro vinculado."})
        if expected and self.kind != expected:
            raise ValidationError({"kind": "O tipo do nó não corresponde ao objeto vinculado."})

    def __str__(self) -> str:
        return self.label


class TopologyEdge(TimeStampedUUIDModel):
    source = models.ForeignKey(TopologyNode, on_delete=models.CASCADE, related_name="outgoing_edges")
    target = models.ForeignKey(TopologyNode, on_delete=models.CASCADE, related_name="incoming_edges")
    relation = models.CharField(max_length=20, choices=RelationKind.choices)
    notes = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ["source__label", "target__label"]
        constraints = [
            models.UniqueConstraint(fields=["source", "target", "relation"], name="uniq_topology_edge"),
            models.CheckConstraint(
                condition=~models.Q(source=models.F("target")), name="topology_no_self_edge"
            ),
        ]
        indexes = [
            models.Index(fields=["source", "relation"], name="edge_source_relation_idx"),
            models.Index(fields=["target", "relation"], name="edge_target_relation_idx"),
        ]

    def clean(self) -> None:
        from governance.services.topology import validate_edge

        validate_edge(self)

    def __str__(self) -> str:
        return f"{self.source} {self.get_relation_display().lower()} {self.target}"


class TopologyReachability(ImmutableIdentityModel):
    ancestor = models.ForeignKey(TopologyNode, on_delete=models.CASCADE, related_name="reachable_descendants")
    descendant = models.ForeignKey(TopologyNode, on_delete=models.CASCADE, related_name="reachable_ancestors")
    depth = models.PositiveIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["ancestor", "descendant"], name="uniq_topology_reachability"),
            models.CheckConstraint(condition=models.Q(depth__gte=0), name="topology_depth_nonnegative"),
        ]
        indexes = [
            models.Index(fields=["ancestor", "depth"], name="reach_ancestor_depth_idx"),
            models.Index(fields=["descendant", "depth"], name="reach_desc_depth_idx"),
        ]


class PublicationState(models.TextChoices):
    DRAFT = "DRAFT", "Rascunho"
    REVIEW = "REVIEW", "Em revisão"
    RETURNED = "RETURNED", "Devolvido"
    PUBLISHED = "PUBLISHED", "Publicado"
    WITHDRAWN = "WITHDRAWN", "Retirado"


class PublicationResource(models.TextChoices):
    SERVICE = "SERVICE", "Serviço"
    PROCESS = "PROCESS", "Processo"
    SUPPLIER = "SUPPLIER", "Fornecedor"
    CONTRACT = "CONTRACT", "Contrato"
    PAGE = "PAGE", "Página institucional"
    GUIDING_DOCUMENT = "GUIDING_DOCUMENT", "Documento direcionador"
    INDICATOR = "INDICATOR", "Indicador de desempenho"
    PLAN = "PLAN", "Plano de TIC"


class Publication(TimeStampedUUIDModel):
    resource_type = models.CharField(max_length=24, choices=PublicationResource.choices)
    resource_id = models.UUIDField(null=True, blank=True)
    slug = models.SlugField(max_length=220)
    title = models.CharField(max_length=255)
    state = models.CharField(max_length=12, choices=PublicationState.choices, default=PublicationState.DRAFT)
    draft_payload = models.JSONField(default=dict)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_publications",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="updated_publications",
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_publications",
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="review_publications",
    )
    returned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="returned_publications",
    )
    returned_at = models.DateTimeField(null=True, blank=True)
    return_reason = models.TextField(blank=True)
    withdrawn_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="withdrawn_publications",
    )
    withdrawn_at = models.DateTimeField(null=True, blank=True)
    withdraw_reason = models.TextField(blank=True)

    class Meta:
        ordering = ["resource_type", "title"]
        constraints = [
            models.UniqueConstraint(
                fields=["resource_type", "resource_id"], name="uniq_publication_resource"
            ),
            models.UniqueConstraint(fields=["resource_type", "slug"], name="uniq_publication_slug"),
        ]

    def get_absolute_url(self) -> str:
        names = {
            PublicationResource.SERVICE: "public:service-detail",
            PublicationResource.PROCESS: "public:process-detail",
            PublicationResource.SUPPLIER: "public:supplier-detail",
            PublicationResource.CONTRACT: "public:contract-detail",
            PublicationResource.PAGE: "public:page-detail",
            PublicationResource.GUIDING_DOCUMENT: "public:guiding-document-detail",
            PublicationResource.INDICATOR: "public:indicator-detail",
            PublicationResource.PLAN: "public:planning-detail",
        }
        return reverse(names[self.resource_type], kwargs={"slug": self.slug})

    def __str__(self) -> str:
        return self.title


class PublishedSnapshot(ImmutableIdentityModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    publication = models.ForeignKey(Publication, on_delete=models.PROTECT, related_name="snapshots")
    revision = models.PositiveIntegerField()
    slug = models.SlugField(max_length=220)
    title = models.CharField(max_length=255)
    payload = models.JSONField()
    search_text = models.TextField(editable=False)
    checksum = models.CharField(max_length=64, editable=False)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="approved_snapshots",
    )
    published_at = models.DateTimeField(default=timezone.now, db_index=True)
    withdrawn_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-revision"]
        constraints = [
            models.UniqueConstraint(fields=["publication", "revision"], name="uniq_publication_revision")
        ]
        indexes = [
            models.Index(fields=["publication", "withdrawn_at"], name="snapshot_current_idx"),
            models.Index(fields=["slug", "withdrawn_at"], name="snapshot_slug_current_idx"),
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            allowed = set(kwargs.get("update_fields") or [])
            if allowed != {"withdrawn_at"}:
                raise ValidationError("Snapshots publicados são imutáveis.")
        searchable_payload = json.dumps(self.payload, ensure_ascii=False, default=str)
        self.search_text = f"{self.title}\n{searchable_payload}"[:20_000]
        encoded = json.dumps(
            {"slug": self.slug, "title": self.title, "payload": self.payload},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode()
        self.checksum = hashlib.sha256(encoded).hexdigest()
        super().save(*args, **kwargs)

    def get_absolute_url(self) -> str:
        names = {
            PublicationResource.SERVICE: "public:service-detail",
            PublicationResource.PROCESS: "public:process-detail",
            PublicationResource.SUPPLIER: "public:supplier-detail",
            PublicationResource.CONTRACT: "public:contract-detail",
            PublicationResource.PAGE: "public:page-detail",
            PublicationResource.GUIDING_DOCUMENT: "public:guiding-document-detail",
            PublicationResource.INDICATOR: "public:indicator-detail",
            PublicationResource.PLAN: "public:planning-detail",
        }
        return reverse(names[self.publication.resource_type], kwargs={"slug": self.slug})

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError("Snapshots publicados não podem ser excluídos.")


class ImportStatus(models.TextChoices):
    UPLOADED = "UPLOADED", "Recebido"
    VALIDATED = "VALIDATED", "Validado"
    PROCESSING = "PROCESSING", "Processando"
    COMPLETED = "COMPLETED", "Concluído"
    FAILED = "FAILED", "Falhou"


class ImportBatch(TimeStampedUUIDModel):
    original_name = models.CharField(max_length=255)
    status = models.CharField(max_length=16, choices=ImportStatus.choices, default=ImportStatus.UPLOADED)
    source_hash = models.CharField(max_length=64, unique=True)
    source_content = models.BinaryField(null=True, blank=True, editable=False)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="imports"
    )
    parameters = models.JSONField(default=dict, blank=True)
    summary = models.JSONField(default=dict, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]


class ImportRowStatus(models.TextChoices):
    VALID = "VALID", "Válido"
    WARNING = "WARNING", "Com ressalva"
    INVALID = "INVALID", "Inválido"
    IMPORTED = "IMPORTED", "Importado"


class ImportRow(ImmutableIdentityModel):
    id = models.BigAutoField(primary_key=True)
    batch = models.ForeignKey(ImportBatch, on_delete=models.CASCADE, related_name="rows")
    row_number = models.PositiveIntegerField()
    raw_data = models.JSONField()
    normalized_data = models.JSONField(default=dict)
    status = models.CharField(max_length=12, choices=ImportRowStatus.choices)
    messages = models.JSONField(default=list)
    contract = models.ForeignKey(Contract, on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        ordering = ["row_number"]
        constraints = [models.UniqueConstraint(fields=["batch", "row_number"], name="uniq_import_row")]


class ExportFormat(models.TextChoices):
    CSV = "CSV", "CSV"
    XLSX = "XLSX", "XLSX"
    PDF = "PDF", "PDF"


class ExportStatus(models.TextChoices):
    PENDING = "PENDING", "Pendente"
    PROCESSING = "PROCESSING", "Processando"
    READY = "READY", "Pronto"
    FAILED = "FAILED", "Falhou"


class ExportRequest(TimeStampedUUIDModel):
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="exports",
    )
    format = models.CharField(max_length=8, choices=ExportFormat.choices)
    resource = models.CharField(max_length=32, default="CONTRACTS")
    parameters = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=12, choices=ExportStatus.choices, default=ExportStatus.PENDING)
    filename = models.CharField(max_length=255, blank=True)
    content_type = models.CharField(max_length=120, blank=True)
    content = models.BinaryField(null=True, blank=True, editable=False)
    error = models.TextField(blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    downloaded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def available(self) -> bool:
        return bool(
            self.status == ExportStatus.READY
            and self.content
            and (self.expires_at is None or self.expires_at >= timezone.now())
        )


from governance.grc_models import (  # noqa: E402, F401
    GRCReport,
    GRCReportCorrespondence,
    GRCReportProfile,
    RiskInstitutionalOrigin,
    RiskManagementProgram,
    RiskTreatmentAction,
    RiskTreatmentReferral,
)
from governance.pdca_models import (  # noqa: E402, F401
    PlanningAnnex,
    PlanningExecutionAuthorization,
    PlanningImprovement,
    PlanningImprovementProposal,
    PlanningManagementCommitment,
    PlanningManagementReview,
)

from .release_models import (  # noqa: E402, F401
    DeploymentState,
    DeploymentTarget,
    ItemVersion,
    Release,
    ReleaseEvent,
    ReleaseItem,
    ReleaseStage,
    StageItem,
    TechnicalDocument,
    VersionDependency,
)
