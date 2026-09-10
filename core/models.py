from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection, models, transaction
from django.db.models import Q
from django.utils import timezone

from .identity import ImmutableIdentityModel

User = get_user_model()
logger = logging.getLogger(__name__)


class ModuleConfiguration(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    disabled_keys = models.JSONField(default=list, blank=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(id=1), name="module_configuration_singleton")]

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def clean(self):
        from core.module_access import MODULES

        if self.pk != 1:
            raise ValidationError("A configuração de módulos deve ser global e única.")
        if not isinstance(self.disabled_keys, list) or any(
            not isinstance(key, str) or key not in MODULES for key in self.disabled_keys
        ):
            raise ValidationError({"disabled_keys": "Selecione apenas módulos configuráveis válidos."})


class TimeStampedUUIDModel(ImmutableIdentityModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class OrganizationUnit(TimeStampedUUIDModel):
    code = models.CharField(max_length=32, unique=True)
    name = models.CharField(max_length=180)
    parent = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="children"
    )
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["code"]

    def __str__(self) -> str:
        return f"{self.code} — {self.name}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.parent_id and self.parent_id == self.pk:
            raise ValidationError({"parent": "Uma unidade não pode ser subordinada a si mesma."})
        ancestor = self.parent
        visited = {self.pk}
        while ancestor is not None:
            if ancestor.pk in visited:
                raise ValidationError({"parent": "A hierarquia de unidades não pode conter ciclos."})
            visited.add(ancestor.pk)
            ancestor = ancestor.parent


class Role(models.TextChoices):
    ADMIN = "ADMIN", "Administrador"
    GOVERNANCE_MANAGER = "GOVERNANCE_MANAGER", "Gestor de governança"
    COMPLIANCE_MANAGER = "COMPLIANCE_MANAGER", "Gestor de conformidade"
    SERVICE_ARCHITECT = "SERVICE_ARCHITECT", "Arquiteto de serviços"
    CONTRACT_MANAGER = "CONTRACT_MANAGER", "Gestor de contrato"
    CONTRACT_INSPECTOR = "CONTRACT_INSPECTOR", "Fiscal de contrato"
    EDITOR = "EDITOR", "Editor"
    PUBLISHER = "PUBLISHER", "Publicador"
    AUDITOR = "AUDITOR", "Auditor"
    VIEWER = "VIEWER", "Leitor"


class CapabilityCategory(models.TextChoices):
    PORTFOLIO = "PORTFOLIO", "Portfólio e arquitetura"
    MANAGEMENT = "MANAGEMENT", "Gestão do trabalho"
    CONTRACTS = "CONTRACTS", "Contratos e fornecedores"
    GOVERNANCE = "GOVERNANCE", "Governança"
    PUBLICATION = "PUBLICATION", "Publicação"
    COMPLIANCE = "COMPLIANCE", "Conformidade"
    OPERATION = "OPERATION", "Operação"
    SETTINGS = "SETTINGS", "Configurações"


class CapabilityCode(models.TextChoices):
    SERVICES_MANAGE = "portfolio.services.manage", "Gerenciar serviços"
    PROCESSES_MANAGE = "portfolio.processes.manage", "Gerenciar processos"
    PROJECTS_MANAGE = "portfolio.projects.manage", "Gerenciar projetos"
    TASKS_MANAGE = "management.tasks.manage", "Gerenciar tarefas"
    TOPOLOGY_MANAGE = "portfolio.topology.manage", "Gerenciar topologia"
    SUPPLIERS_MANAGE = "contracts.suppliers.manage", "Gerenciar fornecedores"
    CONTRACTS_MANAGE = "contracts.records.manage", "Gerenciar contratos"
    CONTRACTS_INSPECT = "contracts.inspection.manage", "Fiscalizar contratos"
    CONTRACTS_INSPECT_REVIEW = "contracts.inspection.review", "Revisar fiscalizações contratuais"
    GOVERNANCE_MANAGE = "governance.strategy.manage", "Gerenciar estratégia e governança"
    PLANNING_MANAGE = "governance.planning.manage", "Elaborar planejamento de TIC"
    PLANNING_CONTRIBUTE = "governance.planning.contribute", "Contribuir com o planejamento de TIC"
    PLANNING_APPROVE = "governance.planning.approve", "Aprovar planejamento de TIC"
    PLANNING_MONITOR = "governance.planning.monitor", "Monitorar planejamento de TIC"
    GUIDING_DOCUMENTS_MANAGE = (
        "governance.guiding_documents.manage",
        "Gerenciar documentos direcionadores",
    )
    GUIDING_DOCUMENTS_REVIEW = (
        "governance.guiding_documents.review",
        "Revisar documentos direcionadores",
    )
    INDICATORS_MANAGE = "governance.indicators.manage", "Gerenciar indicadores"
    INDICATORS_REVIEW = "governance.indicators.review", "Revisar indicadores"
    CHANGES_MANAGE = "governance.changes.manage", "Gerenciar mudanças"
    CHANGES_REVIEW = "governance.changes.review", "Revisar mudanças"
    CONTINUITY_MANAGE = "governance.continuity.manage", "Gerenciar continuidade"
    CONTINUITY_REVIEW = "governance.continuity.review", "Revisar continuidade"
    SUPPLIER_EVALUATIONS_MANAGE = (
        "governance.supplier-evaluations.manage",
        "Gerenciar avaliações de fornecedores",
    )
    SUPPLIER_EVALUATIONS_REVIEW = (
        "governance.supplier-evaluations.review",
        "Revisar avaliações de fornecedores",
    )
    PAGES_MANAGE = "publication.pages.manage", "Gerenciar páginas institucionais"
    PUBLICATIONS_PREPARE = "publication.content.prepare", "Preparar publicações"
    PUBLICATIONS_REVIEW = "publication.content.review", "Revisar e publicar conteúdo"
    COMPLIANCE_VIEW = "compliance.access", "Acessar conformidade"
    COMPLIANCE_ASSURANCE_READ = "compliance.assurance.read", "Consultar evidências de conformidade"
    COMPLIANCE_PROGRAMS_MANAGE = "compliance.programs.manage", "Gerenciar programas e baselines"
    COMPLIANCE_PROGRAMS_REVIEW = "compliance.programs.review", "Revisar programas e avaliações"
    COMPLIANCE_EXTERNAL_AUDIT_MANAGE = (
        "compliance.external-audits.manage",
        "Gerenciar auditorias externas",
    )
    COMPLIANCE_FINDINGS_MANAGE = "compliance.findings.manage", "Coordenar achados e providências"
    SCF_CATALOG_IMPORT = "compliance.catalog.import", "Importar catálogo SCF"
    CONTRACT_IMPORT_VIEW = "operation.contract-imports.view", "Consultar importações contratuais"
    CONTRACT_IMPORT_MANAGE = "operation.contract-imports.manage", "Executar importações contratuais"
    JOBS_VIEW = "operation.jobs.view", "Consultar fila de processamento"
    JOBS_RETRY = "operation.jobs.retry", "Repetir trabalhos com erro"
    AUDIT_VIEW = "operation.audit.view", "Consultar trilha de auditoria"
    SETTINGS_UNITS_MANAGE = "settings.units.manage", "Gerenciar unidades organizacionais"
    SETTINGS_REFERENCE_DATA_MANAGE = (
        "settings.reference-data.manage",
        "Gerenciar listas auxiliares",
    )
    SETTINGS_INTEGRATIONS_VIEW = "settings.integrations.view", "Consultar integrações"
    SETTINGS_INTEGRATIONS_MANAGE = "settings.integrations.manage", "Gerenciar integrações"


AUDITOR_INCOMPATIBLE_CAPABILITIES = frozenset(
    {
        CapabilityCode.COMPLIANCE_VIEW,
        CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
        CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,
        CapabilityCode.COMPLIANCE_EXTERNAL_AUDIT_MANAGE,
        CapabilityCode.COMPLIANCE_FINDINGS_MANAGE,
        CapabilityCode.SCF_CATALOG_IMPORT,
    }
)


CAPABILITY_METADATA = {
    CapabilityCode.SERVICES_MANAGE: (CapabilityCategory.PORTFOLIO, "Criar e alterar serviços."),
    CapabilityCode.PROCESSES_MANAGE: (CapabilityCategory.PORTFOLIO, "Criar e alterar processos."),
    CapabilityCode.PROJECTS_MANAGE: (
        CapabilityCategory.PORTFOLIO,
        "Criar e administrar projetos no escopo autorizado.",
    ),
    CapabilityCode.TASKS_MANAGE: (
        CapabilityCategory.MANAGEMENT,
        "Criar, distribuir e reatribuir tarefas e configurar pools.",
    ),
    CapabilityCode.TOPOLOGY_MANAGE: (CapabilityCategory.PORTFOLIO, "Alterar nós, escopos e relações."),
    CapabilityCode.SUPPLIERS_MANAGE: (CapabilityCategory.CONTRACTS, "Criar e alterar fornecedores."),
    CapabilityCode.CONTRACTS_MANAGE: (CapabilityCategory.CONTRACTS, "Criar e alterar contratos."),
    CapabilityCode.CONTRACTS_INSPECT: (
        CapabilityCategory.CONTRACTS,
        "Registrar instrumentos, responsáveis, medições e fiscalização.",
    ),
    CapabilityCode.CONTRACTS_INSPECT_REVIEW: (
        CapabilityCategory.CONTRACTS,
        "Revisar e aprovar fiscalizações contratuais.",
    ),
    CapabilityCode.GOVERNANCE_MANAGE: (
        CapabilityCategory.GOVERNANCE,
        "Gerenciar objetivos, decisões, riscos e instâncias de governança.",
    ),
    CapabilityCode.PLANNING_MANAGE: (
        CapabilityCategory.GOVERNANCE,
        "Configurar ciclos, elaborar PETI/PDTI e manter suas revisões.",
    ),
    CapabilityCode.PLANNING_CONTRIBUTE: (
        CapabilityCategory.GOVERNANCE,
        "Submeter necessidades e atualizar itens sob sua responsabilidade.",
    ),
    CapabilityCode.PLANNING_APPROVE: (
        CapabilityCategory.GOVERNANCE,
        "Registrar deliberações colegiadas do planejamento de TIC.",
    ),
    CapabilityCode.PLANNING_MONITOR: (
        CapabilityCategory.GOVERNANCE,
        "Consolidar e acompanhar a execução de PETI/PDTI.",
    ),
    CapabilityCode.GUIDING_DOCUMENTS_MANAGE: (
        CapabilityCategory.GOVERNANCE,
        "Elaborar documentos direcionadores e suas revisões.",
    ),
    CapabilityCode.GUIDING_DOCUMENTS_REVIEW: (
        CapabilityCategory.GOVERNANCE,
        "Revisar e aprovar documentos direcionadores.",
    ),
    CapabilityCode.INDICATORS_MANAGE: (CapabilityCategory.GOVERNANCE, "Criar indicadores e medições."),
    CapabilityCode.INDICATORS_REVIEW: (CapabilityCategory.GOVERNANCE, "Revisar medições."),
    CapabilityCode.CHANGES_MANAGE: (CapabilityCategory.GOVERNANCE, "Registrar e avaliar mudanças."),
    CapabilityCode.CHANGES_REVIEW: (CapabilityCategory.GOVERNANCE, "Decidir avaliações de mudança."),
    CapabilityCode.CONTINUITY_MANAGE: (CapabilityCategory.GOVERNANCE, "Elaborar planos e exercícios."),
    CapabilityCode.CONTINUITY_REVIEW: (CapabilityCategory.GOVERNANCE, "Revisar planos de continuidade."),
    CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE: (
        CapabilityCategory.GOVERNANCE,
        "Elaborar avaliações de fornecedores.",
    ),
    CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW: (
        CapabilityCategory.GOVERNANCE,
        "Revisar avaliações de fornecedores.",
    ),
    CapabilityCode.PAGES_MANAGE: (CapabilityCategory.PUBLICATION, "Gerenciar páginas institucionais."),
    CapabilityCode.PUBLICATIONS_PREPARE: (CapabilityCategory.PUBLICATION, "Preparar conteúdo público."),
    CapabilityCode.PUBLICATIONS_REVIEW: (CapabilityCategory.PUBLICATION, "Aprovar e retirar publicações."),
    CapabilityCode.COMPLIANCE_VIEW: (CapabilityCategory.COMPLIANCE, "Consultar o módulo de conformidade."),
    CapabilityCode.COMPLIANCE_ASSURANCE_READ: (
        CapabilityCategory.COMPLIANCE,
        "Consultar registros, evidências e relatórios de conformidade para asseguração independente.",
    ),
    CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE: (
        CapabilityCategory.COMPLIANCE,
        "Configurar programas, baselines, campanhas e controles.",
    ),
    CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW: (
        CapabilityCategory.COMPLIANCE,
        "Executar a segunda linha e decidir revisões.",
    ),
    CapabilityCode.COMPLIANCE_EXTERNAL_AUDIT_MANAGE: (
        CapabilityCategory.COMPLIANCE,
        "Registrar auditorias, diligências e relatórios externos.",
    ),
    CapabilityCode.COMPLIANCE_FINDINGS_MANAGE: (
        CapabilityCategory.COMPLIANCE,
        "Coordenar achados, respostas e prorrogações.",
    ),
    CapabilityCode.SCF_CATALOG_IMPORT: (CapabilityCategory.COMPLIANCE, "Importar versões do catálogo SCF."),
    CapabilityCode.CONTRACT_IMPORT_VIEW: (CapabilityCategory.OPERATION, "Consultar lotes de contratos."),
    CapabilityCode.CONTRACT_IMPORT_MANAGE: (CapabilityCategory.OPERATION, "Importar dados contratuais."),
    CapabilityCode.JOBS_VIEW: (CapabilityCategory.OPERATION, "Consultar trabalhos e erros."),
    CapabilityCode.JOBS_RETRY: (CapabilityCategory.OPERATION, "Reenfileirar trabalhos mortos."),
    CapabilityCode.AUDIT_VIEW: (CapabilityCategory.OPERATION, "Consultar a trilha de auditoria."),
    CapabilityCode.SETTINGS_UNITS_MANAGE: (CapabilityCategory.SETTINGS, "Manter a estrutura de unidades."),
    CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE: (
        CapabilityCategory.SETTINGS,
        "Manter valores utilizados em campos de seleção.",
    ),
    CapabilityCode.SETTINGS_INTEGRATIONS_VIEW: (
        CapabilityCategory.SETTINGS,
        "Consultar conexões, sincronizações e conflitos.",
    ),
    CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE: (
        CapabilityCategory.SETTINGS,
        "Configurar e operar conexões externas.",
    ),
}


class Capability(ImmutableIdentityModel):
    id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    code = models.CharField(primary_key=True, max_length=80, choices=CapabilityCode.choices)
    name = models.CharField(max_length=160)
    description = models.TextField()
    category = models.CharField(max_length=20, choices=CapabilityCategory.choices)

    class Meta:
        ordering = ["category", "name"]

    def __str__(self) -> str:
        return self.name

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValidationError("O catálogo de capacidades é imutável.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError("O catálogo de capacidades é imutável.")


class AccessRole(ImmutableIdentityModel):
    id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    code = models.CharField(primary_key=True, max_length=32)
    name = models.CharField(max_length=120)
    description = models.TextField(blank=True)
    active = models.BooleanField(default=True)
    protected = models.BooleanField(default=False)
    capabilities = models.ManyToManyField(Capability, blank=True, related_name="roles")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name", "code"]

    def __str__(self) -> str:
        return self.name

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        original_code = getattr(self, "_original_code", self.code)
        if not self._state.adding and self.code != original_code:
            raise ValidationError({"code": "O código do papel é imutável."})
        if not self._state.adding and type(self).objects.filter(pk=original_code, protected=True).exists():
            previous = type(self).objects.get(pk=original_code)
            if (
                self.code != previous.code
                or self.name != previous.name
                or self.description != previous.description
                or self.active != previous.active
                or not self.protected
            ):
                raise ValidationError("Papéis padrão protegidos não podem ser alterados.")
        self.full_clean()
        super().save(*args, **kwargs)
        self._original_code = self.code

    def delete(self, *args: Any, **kwargs: Any):
        if self.protected:
            raise ValidationError("Papéis padrão protegidos não podem ser excluídos.")
        raise ValidationError("Desative o papel para preservar o histórico.")

    def clean(self) -> None:
        if (
            self.active
            and not self._state.adding
            and self.capabilities.filter(code__in=AUDITOR_INCOMPATIBLE_CAPABILITIES).exists()
            and self.has_assigned_auditors()
        ):
            raise ValidationError("Papéis de gestão de conformidade não podem ser ativados para um Auditor.")

    def has_assigned_auditors(self) -> bool:
        if self._state.adding:
            return False
        return self.assignments.filter(
            user__role_assignments__role_id=Role.AUDITOR,
            user__role_assignments__role__active=True,
        ).exists()

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._original_code = instance.code
        return instance


class AssignmentSource(models.TextChoices):
    LOCAL = "LOCAL", "Local"
    LDAP = "LDAP", "LDAP"


class RoleAssignmentManager(models.Manager):
    @staticmethod
    def _normalize_role(kwargs: dict[str, Any]) -> dict[str, Any]:
        role = kwargs.get("role")
        if isinstance(role, str):
            kwargs = dict(kwargs)
            kwargs["role_id"] = kwargs.pop("role")
        return kwargs

    def create(self, **kwargs):
        return super().create(**self._normalize_role(kwargs))

    def get_or_create(self, defaults=None, **kwargs):
        return super().get_or_create(defaults=defaults, **self._normalize_role(kwargs))

    def update_or_create(self, defaults=None, create_defaults=None, **kwargs):
        return super().update_or_create(
            defaults=defaults,
            create_defaults=create_defaults,
            **self._normalize_role(kwargs),
        )


class RoleAssignment(TimeStampedUUIDModel):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="role_assignments"
    )
    role = models.ForeignKey(
        AccessRole,
        on_delete=models.PROTECT,
        related_name="assignments",
        db_column="role",
    )
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="role_assignments",
        help_text="Vazio indica escopo global para o papel.",
    )
    source = models.CharField(max_length=12, choices=AssignmentSource.choices, default=AssignmentSource.LOCAL)

    objects = RoleAssignmentManager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "role", "unit"],
                condition=Q(unit__isnull=False),
                name="uniq_user_role_unit",
            ),
            models.UniqueConstraint(
                fields=["user", "role"],
                condition=Q(unit__isnull=True),
                name="uniq_user_global_role",
            ),
        ]
        ordering = ["user__username", "role", "unit__code"]

    def __str__(self) -> str:
        scope = self.unit.code if self.unit else "global"
        return f"{self.user.username}: {self.role_id} ({scope})"

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def get_role_display(self) -> str:
        return self.role.name

    def clean(self) -> None:
        if not self.user_id:
            return

        other_assignments = type(self).objects.filter(user_id=self.user_id).exclude(pk=self.pk)
        role_id = self.role_id or ""
        if (
            role_id == Role.AUDITOR
            and other_assignments.filter(
                role__active=True,
                role__capabilities__code__in=AUDITOR_INCOMPATIBLE_CAPABILITIES,
            ).exists()
        ):
            raise ValidationError(
                {"role": "O papel Auditor não pode coexistir com papéis de gestão de conformidade."}
            )
        selected_role_has_compliance = bool(
            self.role_id
            and AccessRole.objects.filter(
                pk=self.role_id,
                active=True,
                capabilities__code__in=AUDITOR_INCOMPATIBLE_CAPABILITIES,
            ).exists()
        )
        if selected_role_has_compliance and other_assignments.filter(role_id=Role.AUDITOR).exists():
            raise ValidationError(
                {"role": "Papéis de gestão de conformidade não podem ser atribuídos a um Auditor."}
            )
        if role_id != Role.AUDITOR:
            return

        from compliance.models import (
            ComplianceFinding,
            ControlAssessment,
            ControlResponsibility,
            ControlTest,
            ExternalAuditDiligence,
            FindingAction,
            ProgramControl,
        )

        active_responsibilities = (
            ControlAssessment.objects.exclude(state="APROVADA")
            .filter(Q(executor_id=self.user_id) | Q(reviewer_id=self.user_id))
            .exists()
            or ProgramControl.objects.filter(
                owner_id=self.user_id,
                baseline__state__in=["DRAFT", "ACTIVE"],
            ).exists()
            or ControlResponsibility.objects.filter(
                user_id=self.user_id,
                program_control__baseline__state__in=["DRAFT", "ACTIVE"],
            ).exists()
            or ControlTest.objects.filter(
                default_executor_id=self.user_id,
                program_control__baseline__state__in=["DRAFT", "ACTIVE"],
            ).exists()
            or ComplianceFinding.objects.filter(owner_id=self.user_id, risks__isnull=True).exists()
            or ComplianceFinding.objects.filter(owner_id=self.user_id, external_report__isnull=False)
            .exclude(responses__status="SENT")
            .exists()
            or FindingAction.objects.exclude(status="COMPLETED").filter(owner_id=self.user_id).exists()
            or ExternalAuditDiligence.objects.exclude(status="CLOSED").filter(owner_id=self.user_id).exists()
        )
        if active_responsibilities:
            raise ValidationError(
                {"role": "Reatribua as responsabilidades de conformidade antes de conceder o papel Auditor."}
            )


class UserIdentitySource(models.TextChoices):
    REFERENCE = "REFERENCE", "Referência local"
    LDAP = "LDAP", "Diretório LDAP"


class UserIdentity(TimeStampedUUIDModel):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="identity_metadata",
    )
    source = models.CharField(
        max_length=12,
        choices=UserIdentitySource.choices,
        default=UserIdentitySource.REFERENCE,
    )
    provider = models.CharField(max_length=255, blank=True)
    subject = models.CharField(max_length=255, blank=True)
    last_directory_sync_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "subject"],
                condition=~Q(subject=""),
                name="uniq_directory_identity_subject",
            )
        ]

    def __str__(self) -> str:
        return f"{self.user.username} ({self.get_source_display()})"


class TotpCredential(TimeStampedUUIDModel):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="totp_credential",
    )
    secret = models.CharField(max_length=64, editable=False)
    confirmed_at = models.DateTimeField(editable=False)
    last_counter = models.BigIntegerField(default=-1, editable=False)

    class Meta:
        ordering = ["user__username"]

    def __str__(self) -> str:
        return f"TOTP de {self.user.get_username()}"


class AuthenticationThrottle(ImmutableIdentityModel):
    key = models.CharField(max_length=64, primary_key=True, editable=False)
    failures = models.PositiveIntegerField(default=0)
    window_started_at = models.DateTimeField()
    blocked_until = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["blocked_until"], name="auth_throttle_block_idx")]


class TotpEnrollmentAuthorization(TimeStampedUUIDModel):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="totp_enrollment_authorization",
    )

    class Meta:
        ordering = ["user__username"]

    def __str__(self) -> str:
        return f"Cadastro TOTP autorizado para {self.user.get_username()}"


class AuditEvent(ImmutableIdentityModel):
    id = models.BigAutoField(primary_key=True)
    occurred_at = models.DateTimeField(default=timezone.now, editable=False, db_index=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        editable=False,
        related_name="audit_events",
    )
    actor_identifier = models.CharField(max_length=150, blank=True, editable=False)
    action = models.CharField(max_length=64, editable=False, db_index=True)
    object_type = models.CharField(max_length=160, editable=False, db_index=True)
    object_id = models.CharField(max_length=64, blank=True, editable=False, db_index=True)
    source = models.CharField(max_length=32, default="WEB", editable=False)
    request_id = models.UUIDField(null=True, blank=True, editable=False, db_index=True)
    before = models.JSONField(default=dict, blank=True, editable=False)
    after = models.JSONField(default=dict, blank=True, editable=False)
    metadata = models.JSONField(default=dict, blank=True, editable=False)
    previous_hash = models.CharField(max_length=64, blank=True, editable=False)
    entry_hash = models.CharField(max_length=64, unique=True, editable=False)

    class Meta:
        ordering = ["-id"]

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValidationError("Eventos de auditoria são imutáveis.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        raise ValidationError("Eventos de auditoria não podem ser excluídos.")

    @classmethod
    def append(
        cls,
        *,
        action: str,
        object_type: str,
        object_id: str = "",
        actor: User | None = None,
        source: str = "WEB",
        request_id: uuid.UUID | None = None,
        before: dict[str, Any] | None = None,
        after: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> AuditEvent:
        with transaction.atomic():
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(%s)", [734_821_047])
            previous = cls.objects.order_by("-id").only("entry_hash").first()
            occurred_at = timezone.now()
            safe_before = json.loads(json.dumps(before or {}, default=str))
            safe_after = json.loads(json.dumps(after or {}, default=str))
            safe_metadata = json.loads(json.dumps(metadata or {}, default=str))
            payload = {
                "occurred_at": occurred_at.isoformat(),
                "actor": actor.get_username() if actor else "",
                "action": action,
                "object_type": object_type,
                "object_id": str(object_id),
                "source": source,
                "request_id": str(request_id or ""),
                "before": safe_before,
                "after": safe_after,
                "metadata": safe_metadata,
                "previous_hash": previous.entry_hash if previous else "",
            }
            encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
            return cls.objects.create(
                occurred_at=occurred_at,
                actor=actor,
                actor_identifier=payload["actor"],
                action=action,
                object_type=object_type,
                object_id=str(object_id),
                source=source,
                request_id=request_id,
                before=safe_before,
                after=safe_after,
                metadata=safe_metadata,
                previous_hash=payload["previous_hash"],
                entry_hash=hashlib.sha256(encoded).hexdigest(),
            )


class NotificationSeverity(models.TextChoices):
    INFO = "INFO", "Informação"
    WARNING = "WARNING", "Atenção"
    CRITICAL = "CRITICAL", "Crítico"


class EmailState(models.TextChoices):
    PENDING = "PENDING", "Pendente"
    SENT = "SENT", "Enviado"
    FAILED = "FAILED", "Falhou"
    SKIPPED = "SKIPPED", "Ignorado"


class Notification(TimeStampedUUIDModel):
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="notifications"
    )
    title = models.CharField(max_length=180)
    message = models.TextField()
    severity = models.CharField(
        max_length=12, choices=NotificationSeverity.choices, default=NotificationSeverity.INFO
    )
    link = models.CharField(max_length=500, blank=True)
    dedup_key = models.CharField(max_length=255, unique=True)
    read_at = models.DateTimeField(null=True, blank=True)
    email_state = models.CharField(max_length=12, choices=EmailState.choices, default=EmailState.PENDING)
    email_error = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]

    def save(self, *args: Any, **kwargs: Any) -> None:
        max_length = self._meta.get_field("title").max_length
        self.title = self.title[:max_length]
        super().save(*args, **kwargs)


class JobStatus(models.TextChoices):
    PENDING = "PENDING", "Pendente"
    RUNNING = "RUNNING", "Executando"
    RETRY = "RETRY", "Nova tentativa"
    SUCCEEDED = "SUCCEEDED", "Concluído"
    DEAD = "DEAD", "Erro definitivo"


class BackgroundJob(ImmutableIdentityModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job_type = models.CharField(max_length=100, db_index=True)
    payload = models.JSONField(default=dict)
    priority = models.SmallIntegerField(default=100, db_index=True)
    status = models.CharField(
        max_length=12, choices=JobStatus.choices, default=JobStatus.PENDING, db_index=True
    )
    run_at = models.DateTimeField(default=timezone.now, db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    max_attempts = models.PositiveSmallIntegerField(default=settings.JOB_MAX_ATTEMPTS)
    locked_at = models.DateTimeField(null=True, blank=True)
    locked_by = models.CharField(max_length=120, blank=True)
    last_error = models.TextField(blank=True)
    result = models.JSONField(default=dict, blank=True)
    unique_key = models.CharField(max_length=255, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["priority", "run_at", "created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["unique_key"], condition=Q(unique_key__isnull=False), name="uniq_job_key"
            )
        ]
        indexes = [models.Index(fields=["status", "run_at", "priority"], name="job_ready_idx")]

    @classmethod
    def enqueue(
        cls,
        job_type: str,
        payload: dict[str, Any] | None = None,
        *,
        unique_key: str | None = None,
        run_at: Any | None = None,
        priority: int = 100,
    ) -> tuple[BackgroundJob, bool]:
        defaults = {
            "job_type": job_type,
            "payload": payload or {},
            "run_at": run_at or timezone.now(),
            "priority": priority,
        }
        if unique_key:
            return cls.objects.get_or_create(unique_key=unique_key, defaults=defaults)
        return cls.objects.create(**defaults), True

    @classmethod
    @transaction.atomic
    def recover_stale(cls) -> int:
        now = timezone.now()
        cutoff = now - timedelta(seconds=settings.JOB_LOCK_TIMEOUT_SECONDS)
        recovered = 0
        for job in cls.objects.select_for_update().filter(status=JobStatus.RUNNING, locked_at__lt=cutoff):
            exhausted = job.attempts >= job.max_attempts
            job.status = JobStatus.DEAD if exhausted else JobStatus.RETRY
            job.finished_at = now if exhausted else None
            job.locked_at = None
            job.locked_by = ""
            job.run_at = now
            job.last_error = (
                "Trava expirada; limite de tentativas atingido."
                if exhausted
                else "Trava expirada; trabalho recuperado automaticamente."
            )
            job.save(
                update_fields=[
                    "status",
                    "finished_at",
                    "locked_at",
                    "locked_by",
                    "run_at",
                    "last_error",
                    "updated_at",
                ]
            )
            recovered += 1
        return recovered

    @classmethod
    def claim(cls, worker_id: str) -> BackgroundJob | None:
        with transaction.atomic():
            queryset = cls.objects.filter(
                status__in=[JobStatus.PENDING, JobStatus.RETRY], run_at__lte=timezone.now()
            ).order_by("priority", "run_at", "created_at")
            if connection.features.has_select_for_update_skip_locked:
                queryset = queryset.select_for_update(skip_locked=True)
            else:
                queryset = queryset.select_for_update()
            job = queryset.first()
            if not job:
                return None
            job.status = JobStatus.RUNNING
            job.locked_at = timezone.now()
            job.locked_by = worker_id
            job.attempts += 1
            job.save(update_fields=["status", "locked_at", "locked_by", "attempts", "updated_at"])
            return job

    def _owns_locked_attempt(self) -> bool:
        current = type(self).objects.select_for_update().get(pk=self.pk)
        owns_attempt = (
            current.status == JobStatus.RUNNING
            and current.attempts == self.attempts
            and current.locked_by == self.locked_by
            and current.locked_at == self.locked_at
        )
        if not owns_attempt:
            logger.warning("Resultado descartado para tentativa expirada do trabalho %s.", self.pk)
        return owns_attempt

    @transaction.atomic
    def succeed(self, result: dict[str, Any] | None = None) -> None:
        if not self._owns_locked_attempt():
            return
        self.status = JobStatus.SUCCEEDED
        self.result = result or {}
        self.last_error = ""
        self.finished_at = timezone.now()
        self.locked_at = None
        self.locked_by = ""
        self.save(
            update_fields=[
                "status",
                "result",
                "last_error",
                "finished_at",
                "locked_at",
                "locked_by",
                "updated_at",
            ]
        )

    @transaction.atomic
    def fail(self, error: Exception) -> None:
        if not self._owns_locked_attempt():
            return
        self.last_error = str(error)[:8000]
        self.locked_at = None
        self.locked_by = ""
        if self.attempts >= self.max_attempts:
            self.status = JobStatus.DEAD
            self.finished_at = timezone.now()
        else:
            self.status = JobStatus.RETRY
            delay = min(3600, 30 * (2 ** max(0, self.attempts - 1)))
            self.run_at = timezone.now() + timedelta(seconds=delay)
        self.save(
            update_fields=[
                "status",
                "last_error",
                "locked_at",
                "locked_by",
                "run_at",
                "finished_at",
                "updated_at",
            ]
        )
