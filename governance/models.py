from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify

from core.models import CapabilityCode, OrganizationUnit, RoleAssignment, TimeStampedUUIDModel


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
    APPLICATION = "APPLICATION", "Aplicação"
    COMPONENT = "COMPONENT", "Componente de infraestrutura"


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

    def save(self, *args: Any, **kwargs: Any) -> None:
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
        end_dates = [item.end_date for item in instruments if item.end_date]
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
        self.current_end_date = max(end_dates) if end_dates else None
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


class GovernanceSettings(models.Model):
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
                if self.approved_normative_revisions.exclude(
                    instrument__unit_id=self.unit_id
                ).exists():
                    raise ValidationError(
                        {
                            "unit": (
                                "A unidade não pode mudar enquanto houver revisões normativas "
                                "de outro escopo."
                            )
                        }
                    )
        if self.chair_id and not self.chair.is_active:
            raise ValidationError({"chair": "A presidência deve ser atribuída a uma pessoa ativa."})
        if self.chair_id and not self.chair.is_superuser:
            scope = models.Q(unit__isnull=True)
            if self.unit_id:
                scope |= models.Q(unit_id=self.unit_id)
            if not RoleAssignment.objects.filter(
                scope, user=self.chair, role__active=True
            ).exists():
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


class GovernanceObjective(TimeStampedUUIDModel):
    code = models.CharField(max_length=40)
    title = models.CharField(max_length=220)
    description = models.TextField()
    unit = models.ForeignKey(OrganizationUnit, on_delete=models.PROTECT, related_name="objectives")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="governance_objectives",
    )
    start_date = models.DateField()
    target_date = models.DateField()
    status = models.CharField(max_length=12, choices=ObjectiveStatus.choices, default=ObjectiveStatus.PLANNED)
    target_description = models.TextField(help_text="Resultado mensurável que caracteriza o alcance.")
    progress_percent = models.PositiveSmallIntegerField(
        default=0, validators=[MinValueValidator(0), MaxValueValidator(100)]
    )
    services = models.ManyToManyField(Service, blank=True, related_name="governance_objectives")
    processes = models.ManyToManyField(ITProcess, blank=True, related_name="governance_objectives")

    class Meta:
        ordering = ["status", "target_date", "code"]
        constraints = [models.UniqueConstraint(fields=["unit", "code"], name="uniq_objective_unit_code")]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.target_date and self.start_date and self.target_date < self.start_date:
            raise ValidationError({"target_date": "A data-alvo não pode anteceder o início."})
        if self.status == ObjectiveStatus.ACHIEVED and self.progress_percent != 100:
            raise ValidationError({"progress_percent": "Um objetivo alcançado deve estar em 100%."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    @property
    def is_overdue(self) -> bool:
        return self.status not in {ObjectiveStatus.ACHIEVED, ObjectiveStatus.CANCELLED} and (
            self.target_date < timezone.localdate()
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
        GovernanceObjective,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="decisions",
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
                    type(self)
                    .objects.filter(pk=self.pk)
                    .values_list("decision_body_id", flat=True)
                    .first()
                    if not self._state.adding
                    else None
                )
                if previous_body_id != self.decision_body_id:
                    raise ValidationError(
                        {"decision_body": "Selecione uma instância decisória ativa."}
                    )
            if self.decision_body.unit_id not in {None, self.unit_id}:
                raise ValidationError(
                    {
                        "decision_body": (
                            "A instância decisória deve ser institucional ou da mesma unidade."
                        )
                    }
                )
        if self.objective_id and self.objective.unit_id != self.unit_id:
            raise ValidationError({"objective": "A decisão e o objetivo devem pertencer à mesma unidade."})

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


class NormativeKind(models.TextChoices):
    POLICY = "POLICY", "Política"
    STANDARD = "STANDARD", "Padrão"
    PROCEDURE = "PROCEDURE", "Procedimento"
    GUIDELINE = "GUIDELINE", "Diretriz"
    LAW = "LAW", "Lei"
    REGULATION = "REGULATION", "Regulamento"
    FRAMEWORK = "FRAMEWORK", "Framework"
    CONTRACTUAL = "CONTRACTUAL", "Obrigação contratual"


class NormativeVisibility(models.TextChoices):
    INTERNAL = "INTERNAL", "Interno"
    PUBLISHABLE = "PUBLISHABLE", "Publicável"


class NormativeRevisionState(models.TextChoices):
    DRAFT = "DRAFT", "Rascunho"
    REVIEW = "REVIEW", "Em revisão"
    RETURNED = "RETURNED", "Devolvido"
    APPROVED = "APPROVED", "Aprovado"
    SUPERSEDED = "SUPERSEDED", "Substituído"
    REVOKED = "REVOKED", "Revogado"


class NormativeSourceKind(models.TextChoices):
    FILE = "FILE", "Arquivo PDF"
    LINK = "LINK", "Link oficial"


class NormativeInstrument(TimeStampedUUIDModel):
    code = models.CharField(max_length=80)
    kind = models.CharField(max_length=16, choices=NormativeKind.choices)
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="normative_instruments",
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_normative_instruments",
    )
    slug = models.SlugField(max_length=220, unique=True, blank=True)
    visibility = models.CharField(
        max_length=12,
        choices=NormativeVisibility.choices,
        default=NormativeVisibility.INTERNAL,
    )
    current_revision = models.ForeignKey(
        "NormativeRevision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="current_for_instruments",
    )

    class Meta:
        ordering = ["unit__code", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["code"],
                condition=models.Q(unit__isnull=True),
                name="uniq_global_normative_code",
            ),
            models.UniqueConstraint(
                fields=["unit", "code"],
                condition=models.Q(unit__isnull=False),
                name="uniq_unit_normative_code",
            ),
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.pk:
            previous_unit_id = (
                type(self).objects.filter(pk=self.pk).values_list("unit_id", flat=True).first()
            )
            if previous_unit_id != self.unit_id and self.revisions.exists():
                raise ValidationError(
                    {"unit": "O escopo do normativo não pode mudar após criar uma revisão."}
                )
        if self.owner_id:
            if not self.owner.is_active:
                raise ValidationError({"owner": "O responsável pelo normativo deve estar ativo."})
            if not self.owner.is_superuser:
                scope = models.Q(unit__isnull=True)
                if self.unit_id:
                    scope |= models.Q(unit_id=self.unit_id)
                if not RoleAssignment.objects.filter(
                    scope, user=self.owner, role__active=True
                ).exists():
                    raise ValidationError({"owner": "O responsável deve atuar no escopo do normativo."})
        if self.current_revision_id and self.current_revision.instrument_id != self.pk:
            raise ValidationError({"current_revision": "A revisão atual deve pertencer ao normativo."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        if not self.slug:
            base = slugify(self.code)[:180] or "normativo"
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


def normative_upload_path(instance: NormativeRevision, filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    return f"governance/normatives/{instance.instrument_id}/{uuid.uuid4()}{suffix}"


class NormativeRevision(TimeStampedUUIDModel):
    _FROZEN_AFTER_SUBMISSION = (
        "instrument_id",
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
    )

    instrument = models.ForeignKey(
        NormativeInstrument,
        on_delete=models.PROTECT,
        related_name="revisions",
    )
    revision = models.PositiveIntegerField()
    state = models.CharField(
        max_length=12,
        choices=NormativeRevisionState.choices,
        default=NormativeRevisionState.DRAFT,
    )
    title = models.CharField(max_length=255)
    summary = models.TextField()
    issuer = models.CharField(max_length=255)
    reference = models.CharField(max_length=180)
    jurisdiction = models.CharField(max_length=180, blank=True)
    approval_body = models.ForeignKey(
        GovernanceBody,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_normative_revisions",
    )
    published_on = models.DateField(null=True, blank=True)
    effective_from = models.DateField(null=True, blank=True)
    effective_to = models.DateField(null=True, blank=True)
    next_review = models.DateField(null=True, blank=True)
    catalog_release = models.ForeignKey(
        "compliance.SCFCatalogRelease",
        on_delete=models.PROTECT,
        related_name="normative_revisions",
    )
    controls = models.ManyToManyField(
        "compliance.SCFControl",
        related_name="normative_revisions",
    )
    source_kind = models.CharField(max_length=8, choices=NormativeSourceKind.choices)
    url = models.URLField(blank=True)
    file = models.FileField(upload_to=normative_upload_path, max_length=500, blank=True)
    original_name = models.CharField(max_length=255, blank=True)
    mime_type = models.CharField(max_length=120, blank=True)
    size = models.PositiveBigIntegerField(default=0)
    source_sha256 = models.CharField(max_length=64, blank=True)
    content_hash = models.CharField(max_length=64, blank=True, editable=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_normative_revisions",
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="submitted_normative_revisions",
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="review_normative_revisions",
    )
    returned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="returned_normative_revisions",
    )
    returned_at = models.DateTimeField(null=True, blank=True)
    return_reason = models.TextField(blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_normative_revisions",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="revoked_normative_revisions",
    )
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoke_reason = models.TextField(blank=True)

    class Meta:
        ordering = ["instrument", "-revision"]
        constraints = [
            models.UniqueConstraint(
                fields=["instrument", "revision"],
                name="uniq_normative_instrument_revision",
            ),
            models.UniqueConstraint(
                fields=["instrument"],
                condition=models.Q(
                    state__in=[
                        NormativeRevisionState.DRAFT,
                        NormativeRevisionState.REVIEW,
                        NormativeRevisionState.RETURNED,
                    ]
                ),
                name="uniq_normative_instrument_open",
            ),
            models.UniqueConstraint(
                fields=["instrument"],
                condition=models.Q(state=NormativeRevisionState.APPROVED),
                name="uniq_normative_instrument_approved",
            ),
        ]
        indexes = [
            models.Index(fields=["state", "next_review"], name="normative_review_idx"),
            models.Index(fields=["state", "effective_to"], name="normative_expiry_idx"),
        ]

    def clean(self) -> None:
        if self.source_kind == NormativeSourceKind.FILE:
            if not self.file:
                raise ValidationError({"file": "Selecione o arquivo PDF."})
            if self.url:
                raise ValidationError({"url": "Uma revisão em arquivo não pode possuir link."})
        elif self.source_kind == NormativeSourceKind.LINK:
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
        if self.approval_body_id and self.approval_body.unit_id not in {
            None,
            self.instrument.unit_id,
        }:
            raise ValidationError(
                {"approval_body": "A instância aprovadora deve ser institucional ou da mesma unidade."}
            )

    @property
    def effective_status(self) -> str:
        if self.state == NormativeRevisionState.REVOKED:
            return "REVOKED"
        if (
            self.state == NormativeRevisionState.APPROVED
            and self.effective_to
            and self.effective_to < timezone.localdate()
        ):
            return "EXPIRED"
        return self.state

    @property
    def review_due(self) -> bool:
        return bool(
            self.state == NormativeRevisionState.APPROVED
            and self.next_review
            and self.next_review <= timezone.localdate()
        )

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self._state.adding:
            if self.state != NormativeRevisionState.DRAFT:
                raise ValidationError("Uma revisão normativa deve ser criada como rascunho.")
        else:
            previous = type(self).objects.get(pk=self.pk)
            allowed_transitions = {
                NormativeRevisionState.DRAFT: {
                    NormativeRevisionState.DRAFT,
                    NormativeRevisionState.REVIEW,
                },
                NormativeRevisionState.REVIEW: {
                    NormativeRevisionState.REVIEW,
                    NormativeRevisionState.RETURNED,
                    NormativeRevisionState.APPROVED,
                },
                NormativeRevisionState.RETURNED: {
                    NormativeRevisionState.RETURNED,
                    NormativeRevisionState.REVIEW,
                },
            }
            if self.state not in allowed_transitions.get(previous.state, set()):
                if previous.state == NormativeRevisionState.REVIEW:
                    raise ValidationError("Revisões normativas submetidas são imutáveis.")
                raise ValidationError("Revisões normativas aprovadas são imutáveis.")
            if previous.state == NormativeRevisionState.REVIEW and self.state != NormativeRevisionState.RETURNED:
                changed = any(
                    getattr(previous, field) != getattr(self, field)
                    for field in self._FROZEN_AFTER_SUBMISSION
                )
                if previous.file.name != self.file.name:
                    changed = True
                if changed:
                    raise ValidationError("Revisões normativas submetidas são imutáveis.")
        self.clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        state = type(self).objects.values_list("state", flat=True).get(pk=self.pk)
        if state not in {NormativeRevisionState.DRAFT, NormativeRevisionState.RETURNED}:
            raise ValidationError("Somente revisões normativas editáveis podem ser excluídas.")
        return super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.instrument.code} · revisão {self.revision} — {self.title}"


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


def risk_level(score: int) -> str:
    if score >= 20:
        return "Crítico"
    if score >= 12:
        return "Alto"
    if score >= 6:
        return "Médio"
    return "Baixo"


class GovernanceRisk(TimeStampedUUIDModel):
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

    class Meta:
        ordering = ["status", "-impact", "-probability", "code"]
        constraints = [models.UniqueConstraint(fields=["unit", "code"], name="uniq_risk_unit_code")]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        _validate_reference(
            self.category if self.category_id else None, ReferenceValueKind.RISK_CATEGORY, "category"
        )

    def save(self, *args: Any, **kwargs: Any) -> None:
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
        return self.status != RiskStatus.CLOSED and self.next_review < timezone.localdate()

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class IndicatorDirection(models.TextChoices):
    AT_LEAST = "AT_LEAST", "Quanto maior, melhor"
    AT_MOST = "AT_MOST", "Quanto menor, melhor"


class IndicatorPeriodicity(models.TextChoices):
    MONTHLY = "MONTHLY", "Mensal"
    QUARTERLY = "QUARTERLY", "Trimestral"
    SEMIANNUAL = "SEMIANNUAL", "Semestral"
    ANNUAL = "ANNUAL", "Anual"
    ON_DEMAND = "ON_DEMAND", "Sob demanda"


class PerformanceIndicator(TimeStampedUUIDModel):
    code = models.CharField(max_length=40)
    name = models.CharField(max_length=220)
    description = models.TextField()
    unit = models.ForeignKey(OrganizationUnit, on_delete=models.PROTECT, related_name="indicators")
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
        GovernanceObjective,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="indicators",
    )
    unit_of_measure = models.ForeignKey(
        ReferenceValue,
        on_delete=models.PROTECT,
        related_name="indicators",
        limit_choices_to={"kind": ReferenceValueKind.INDICATOR_UNIT},
    )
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

    class Meta:
        ordering = ["code", "name"]
        constraints = [
            models.UniqueConstraint(fields=["unit", "code"], name="uniq_indicator_unit_code"),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        service__isnull=False,
                        process__isnull=True,
                        contract__isnull=True,
                        objective__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        process__isnull=False,
                        contract__isnull=True,
                        objective__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        process__isnull=True,
                        contract__isnull=False,
                        objective__isnull=True,
                    )
                    | models.Q(
                        service__isnull=True,
                        process__isnull=True,
                        contract__isnull=True,
                        objective__isnull=False,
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
                for value in [self.service_id, self.process_id, self.contract_id, self.objective_id]
            )
            != 1
        ):
            raise ValidationError(
                "Vincule o indicador a exatamente um processo, serviço, contrato ou objetivo."
            )
        linked_units = {
            value
            for value in [
                self.service.unit_id if self.service_id else None,
                self.process.unit_id if self.process_id else None,
                self.contract.unit_id if self.contract_id else None,
                self.objective.unit_id if self.objective_id else None,
            ]
            if value is not None
        }
        if linked_units and linked_units != {self.unit_id}:
            raise ValidationError("Indicador e objetos vinculados devem pertencer à mesma unidade.")
        if self.warning_value is not None:
            if self.direction == IndicatorDirection.AT_LEAST and self.warning_value > self.target_value:
                raise ValidationError({"warning_value": "O alerta deve ser menor ou igual à meta."})
            if self.direction == IndicatorDirection.AT_MOST and self.warning_value < self.target_value:
                raise ValidationError({"warning_value": "O alerta deve ser maior ou igual à meta."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        previous = (
            PerformanceIndicator.objects.filter(pk=self.pk)
            .values(
                "direction",
                "target_value",
                "warning_value",
                "unit_of_measure_id",
                "periodicity",
            )
            .first()
            if self.pk
            else None
        )
        if previous and self.measurements.filter(state=MeasurementState.APPROVED).exists():
            current = {
                "direction": self.direction,
                "target_value": self.target_value,
                "warning_value": self.warning_value,
                "unit_of_measure_id": self.unit_of_measure_id,
                "periodicity": self.periodicity,
            }
            if previous != current:
                raise ValidationError(
                    "A definição de um indicador com medições aprovadas é imutável; crie uma nova versão."
                )
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} — {self.name}"


class MeasurementState(models.TextChoices):
    DRAFT = "DRAFT", "Rascunho"
    REVIEW = "REVIEW", "Em revisão"
    RETURNED = "RETURNED", "Devolvida"
    APPROVED = "APPROVED", "Aprovada"


class MeasurementResult(models.TextChoices):
    MET = "MET", "Meta atendida"
    WARNING = "WARNING", "Faixa de atenção"
    MISSED = "MISSED", "Meta não atendida"


class IndicatorMeasurement(TimeStampedUUIDModel):
    indicator = models.ForeignKey(PerformanceIndicator, on_delete=models.CASCADE, related_name="measurements")
    period_start = models.DateField()
    period_end = models.DateField()
    actual_value = models.DecimalField(max_digits=20, decimal_places=4)
    deduction_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    source_reference = models.CharField(max_length=180, blank=True)
    evidence_url = models.URLField(blank=True)
    notes = models.TextField(blank=True)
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

    def save(self, *args: Any, **kwargs: Any) -> None:
        previous = IndicatorMeasurement.objects.filter(pk=self.pk).only("state").first() if self.pk else None
        if previous and previous.state == MeasurementState.APPROVED:
            raise ValidationError("Medições aprovadas são imutáveis.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        if self.state == MeasurementState.APPROVED:
            raise ValidationError("Medições aprovadas não podem ser excluídas.")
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
        if self.actual_value <= target:
            return MeasurementResult.MET
        if warning is not None and self.actual_value <= warning:
            return MeasurementResult.WARNING
        return MeasurementResult.MISSED

    @property
    def result_label(self) -> str:
        return MeasurementResult(self.result).label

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
    def accepted_amount(self) -> Decimal:
        if self.recommendation == AcceptanceRecommendation.REJECT:
            return Decimal("0")
        return max(self.gross_amount - self.deduction_amount, Decimal("0"))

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
        max_length=80, help_text="Número ou identificador da mudança no GLPI."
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
        self.external_reference = self.external_reference.strip().upper()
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
                    models.Q(service__isnull=False, process__isnull=True)
                    | models.Q(service__isnull=True, process__isnull=False)
                ),
                name="continuity_exactly_one_target",
            ),
        ]

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        _validate_reference(
            self.strategy if self.strategy_id else None, ReferenceValueKind.CONTINUITY_STRATEGY, "strategy"
        )
        if sum(bool(value) for value in [self.service_id, self.process_id]) != 1:
            raise ValidationError("Vincule o plano a exatamente um processo ou serviço.")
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
    def target(self) -> Service | ITProcess:
        return self.process if self.process_id else self.service

    def __str__(self) -> str:
        return f"{self.code} — {self.title}"


class ExerciseOutcome(models.TextChoices):
    PLANNED = "PLANNED", "Planejado"
    SUCCESS = "SUCCESS", "Bem-sucedido"
    PARTIAL = "PARTIAL", "Parcial"
    FAILED = "FAILED", "Falhou"
    CANCELLED = "CANCELLED", "Cancelado"


class ContinuityExercise(TimeStampedUUIDModel):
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

    @property
    def met_rto(self) -> bool | None:
        if self.achieved_rto_hours is None or self.plan.target.rto_hours is None:
            return None
        return self.achieved_rto_hours <= self.plan.target.rto_hours

    @property
    def met_rpo(self) -> bool | None:
        if self.achieved_rpo_hours is None or self.plan.target.rpo_hours is None:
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
            previous = (
                type(self)
                .objects.filter(pk=self.pk)
                .only("state", "evaluator_id", "unit_id")
                .first()
            )
            validate_evaluator = not (
                previous
                and previous.state == EvaluationState.APPROVED
                and previous.evaluator_id == self.evaluator_id
                and previous.unit_id == self.unit_id
            )
        if validate_evaluator:
            assignment_scope = models.Q(unit__isnull=True)
            if self.unit_id:
                assignment_scope |= models.Q(unit_id=self.unit_id)
            if not self.evaluator.is_active:
                raise ValidationError({"evaluator": "O avaliador selecionado não está ativo."})
            if not self.evaluator.is_superuser and not RoleAssignment.objects.filter(
                assignment_scope,
                user_id=self.evaluator_id,
                role__active=True,
                role__capabilities__code=CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE,
            ).exists():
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
    ServiceType.APPLICATION: NodeKind.APPLICATION,
    ServiceType.COMPONENT: NodeKind.CI,
}


class TopologyNode(TimeStampedUUIDModel):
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
        elif self.process_id:
            expected = NodeKind.IT_PROCESS
        elif self.contract_id:
            expected = NodeKind.CONTRACT
        elif self.supplier_id:
            expected = NodeKind.SUPPLIER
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


class TopologyReachability(models.Model):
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
    NORMATIVE = "NORMATIVE", "Normativo"
    INDICATOR = "INDICATOR", "Indicador de desempenho"


class Publication(TimeStampedUUIDModel):
    resource_type = models.CharField(max_length=12, choices=PublicationResource.choices)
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
            PublicationResource.NORMATIVE: "public:normative-detail",
            PublicationResource.INDICATOR: "public:indicator-detail",
        }
        return reverse(names[self.resource_type], kwargs={"slug": self.slug})

    def __str__(self) -> str:
        return self.title


class PublishedSnapshot(models.Model):
    id = models.UUIDField(primary_key=True, editable=False)
    publication = models.ForeignKey(Publication, on_delete=models.PROTECT, related_name="snapshots")
    revision = models.PositiveIntegerField()
    payload = models.JSONField()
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
        indexes = [models.Index(fields=["publication", "withdrawn_at"], name="snapshot_current_idx")]

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            allowed = set(kwargs.get("update_fields") or [])
            if allowed != {"withdrawn_at"}:
                raise ValidationError("Snapshots publicados são imutáveis.")
        if not self.id:
            import uuid

            self.id = uuid.uuid4()
        encoded = json.dumps(self.payload, sort_keys=True, separators=(",", ":"), default=str).encode()
        self.checksum = hashlib.sha256(encoded).hexdigest()
        super().save(*args, **kwargs)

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


class ImportRow(models.Model):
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
