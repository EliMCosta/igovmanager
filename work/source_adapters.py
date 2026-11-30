from __future__ import annotations

from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.db.models import CharField, Exists, Func, OuterRef, Q, UUIDField, Value
from django.db.models.functions import Cast, Replace
from django.utils.module_loading import import_string
from django.utils.translation import gettext, gettext_lazy

from core import cache_epochs
from core.models import CapabilityCode
from core.permissions import has_action_capability

from .adapters import register_adapter

DOMAIN_CAPABILITIES = {
    "estrategia": (CapabilityCode.GOVERNANCE_MANAGE,),
    "planejamento": (
        CapabilityCode.PLANNING_MANAGE,
        CapabilityCode.PLANNING_APPROVE,
        CapabilityCode.PLANNING_MONITOR,
    ),
    "decisoes": (CapabilityCode.GOVERNANCE_MANAGE,),
    "riscos": (CapabilityCode.GOVERNANCE_MANAGE,),
    "indicadores": (CapabilityCode.INDICATORS_MANAGE, CapabilityCode.INDICATORS_REVIEW),
    "contratos": (CapabilityCode.CONTRACTS_MANAGE, CapabilityCode.CONTRACTS_INSPECT),
    "obrigacoes": (CapabilityCode.CONTRACTS_MANAGE, CapabilityCode.CONTRACTS_INSPECT),
    "processos": (CapabilityCode.PROCESSES_MANAGE,),
    "continuidade": (CapabilityCode.CONTINUITY_MANAGE, CapabilityCode.CONTINUITY_REVIEW),
    "documentos-direcionadores": (
        CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
        CapabilityCode.GUIDING_DOCUMENTS_REVIEW,
    ),
    "mudancas": (CapabilityCode.CHANGES_MANAGE, CapabilityCode.CHANGES_REVIEW),
    "servicos": (CapabilityCode.SERVICES_MANAGE, CapabilityCode.GOVERNANCE_MANAGE),
    "releases": ("portfolio.versions.manage",),
    "fornecedores": (
        CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE,
        CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW,
    ),
    "publicacoes": (CapabilityCode.PUBLICATIONS_PREPARE, CapabilityCode.PUBLICATIONS_REVIEW),
    "conformidade": (CapabilityCode.COMPLIANCE_VIEW,),
}


def domain_label(code):
    from governance.services.attention import PERSONAL_TASK_DOMAIN_LABELS

    return str(PERSONAL_TASK_DOMAIN_LABELS.get(code, code))


# Source-owned responsibilities change only through the module's authorized
# reassignment service; anything not listed here is rejected.
REASSIGNMENT_SERVICES = {
    ("governance.indicatormeasurement", "reviewer"): "governance.services.oversight.reassign_measurement",
    ("governance.contractperformancereview", "reviewer"): (
        "governance.services.oversight.reassign_contract_review"
    ),
    ("governance.guidingdocumentrevision", "reviewer"): (
        "governance.services.guiding_documents.reassign_revision"
    ),
    ("governance.changeassessment", "decision_reviewer"): "governance.services.oversight.reassign_change",
    ("governance.continuityplan", "reviewer"): "governance.services.oversight.reassign_continuity_plan",
    ("governance.supplierevaluation", "evaluator"): (
        "governance.services.oversight.reassign_supplier_evaluator"
    ),
    ("governance.supplierevaluation", "reviewer"): (
        "governance.services.oversight.reassign_supplier_evaluation"
    ),
    ("governance.publication", "reviewer"): "governance.services.publication.reassign_publication",
    ("governance.planningfoundationrevision", "decision_recorder"): (
        "governance.services.planning.reassign_decision_recorder"
    ),
    ("governance.ictplanrevision", "decision_recorder"): (
        "governance.services.planning.reassign_decision_recorder"
    ),
    ("governance.planningmonitoringperiod", "decision_recorder"): (
        "governance.services.planning.reassign_decision_recorder"
    ),
    ("governance.release", "owner"): "governance.services.releases.reassign_release_owner",
    ("compliance.externalauditdiligence", "owner"): "compliance.services.diligences.reassign_diligence",
    ("compliance.compliancefinding", "owner"): "compliance.services.findings.reassign_finding",
    ("compliance.findingaction", "owner"): "compliance.services.findings.reassign_finding_action",
    ("compliance.controlassessment", "executor"): (
        "compliance.services.workflow.reassign_assessment_executor"
    ),
    ("compliance.controlassessment", "reviewer"): (
        "compliance.services.workflow.reassign_assessment_reviewer"
    ),
}


def _hidden_sources(user, grants=None) -> dict:
    """Model label -> the restricted records (core.visibility) behind responsibility tasks ``user`` doesn't
    read: campaigns and what follows them (assessments, findings, actions), risks and processes. Lazy."""
    from compliance.models import ComplianceFinding, ControlAssessment, FindingAction
    from compliance.permissions import hidden_campaigns
    from core.visibility import hidden_records
    from governance.models import GovernanceRisk, ITProcess

    campaigns = hidden_campaigns(user, grants)
    return {
        "compliance.assessmentcampaign": campaigns,
        "compliance.controlassessment": ControlAssessment.objects.filter(campaign__in=campaigns),
        "compliance.compliancefinding": ComplianceFinding.objects.filter(assessment__campaign__in=campaigns),
        "compliance.findingaction": FindingAction.objects.filter(finding__assessment__campaign__in=campaigns),
        "governance.governancerisk": hidden_records(GovernanceRisk, user, grants),
        "governance.itprocess": hidden_records(ITProcess, user, grants),
    }


class _SafePgUUID(Func):
    """Cast a text/JSONB UUID string to PostgreSQL uuid safely so PK B-tree indexes are used."""

    output_field = UUIDField()
    _UUID_RE = "^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$|^[0-9a-fA-F]{32}$"

    def as_sql(self, compiler, connection, function=None, template=None, arg_joiner=None, **extra_context):
        expr_sql, expr_params = compiler.compile(self.source_expressions[0])
        sql = f"(CASE WHEN ({expr_sql}) ~ '{self._UUID_RE}' THEN ({expr_sql})::uuid ELSE NULL END)"
        return sql, [*expr_params, *expr_params]


def _bare_id(expression):
    # A UUID as text without hyphens, alike on PostgreSQL and SQLite (which stores it as 32 hex digits).
    return Replace(expression, Value("-"), Value(""))


def _match_outer_pk(records, outer_expr):
    """Filter ``records`` by PK matching ``outer_expr`` using B-tree index on PostgreSQL."""
    if connection.vendor == "postgresql" and records.model._meta.pk.get_internal_type() == "UUIDField":
        return records.filter(pk=_SafePgUUID(outer_expr))
    return records.annotate(_bare=_bare_id(Cast("pk", CharField()))).filter(_bare=_bare_id(outer_expr))


def _hidden_sources_q(user, grants) -> Q:
    """Tasks whose source is a restricted record ``user`` doesn't read, in SQL (``has_key``: NULL-safe)."""
    hidden = Q(pk__in=[])
    for label, records in _hidden_sources(user, grants).items():
        same = _match_outer_pk(records, OuterRef("source_object_id"))
        hidden |= Q(source_snapshot__has_key="model_label", source_snapshot__model_label=label) & Q(
            Exists(same)
        )
    return hidden


class ResponsibilitySourceAdapter:
    visibility_group = "responsibility"

    def __init__(self, source_type: str):
        self.source_type = source_type

    # The owner of a service improvement treats it without reading service management (an exercise
    # lead, a configuration recorder): the task assigned to them for it stays theirs to see.
    OWNER_TREATED = Q(
        source_snapshot__model_label="governance.serviceimprovement",
        source_snapshot__assignment_field="owner",
    )

    def can_view(self, *, user, task) -> bool:
        unit_scope = str(task.unit_id) if task.unit_id else ""
        domain = task.source_snapshot.get("domain_key", "")
        if (
            task.assignee_id == user.pk
            and task.source_snapshot.get("model_label") == "governance.serviceimprovement"
            and task.source_snapshot.get("assignment_field") == "owner"
        ):
            return True
        if not any(
            has_action_capability(user, capability, "read", unit_id=unit_scope)
            for capability in DOMAIN_CAPABILITIES.get(domain, ())
        ):
            return False
        hidden = _hidden_sources(user).get(task.source_snapshot.get("model_label", "").casefold())
        if hidden is not None and hidden.filter(pk=task.source_object_id).exists():
            return False
        if task.source_snapshot.get("model_label", "").casefold() == "governance.planningneed":
            from governance.models import PlanningNeed, PlanningVisibility
            from governance.services.planning_access import can_view_cycle

            need = (
                PlanningNeed.objects.select_related("campaign__foundation__cycle")
                .filter(pk=task.source_object_id)
                .first()
            )
            return need is not None and (
                need.visibility != PlanningVisibility.RESTRICTED
                or need.requester_id == user.pk
                or can_view_cycle(user, need.campaign.foundation.cycle, restricted=True)
            )
        if task.source_snapshot.get("model_label", "").casefold() == "governance.planningdemand":
            from governance.services.planning_value import visible_demands

            return visible_demands(user).filter(pk=task.source_object_id).exists()
        return True

    def visibility_q(self, *, user, grants):
        visible = self.OWNER_TREATED & Q(assignee_id=user.pk)
        for domain, capabilities in DOMAIN_CAPABILITIES.items():
            for capability in capabilities:
                visible |= Q(source_snapshot__domain_key=domain) & grants.scope_q(capability, "read")
        # Restricted records the user doesn't read keep their tasks hidden too.
        visible &= ~_hidden_sources_q(user, grants)
        # Restricted planning records keep their object-level rules in can_view.
        # has_key keeps the negation in source_visibility_q NULL-safe.
        return visible, Q(
            source_snapshot__has_key="model_label", source_snapshot__model_label__in=self.OBJECT_CHECKED
        )

    OBJECT_CHECKED = ("governance.planningneed", "governance.planningdemand")

    def apply_assignment(self, *, task, assignee, actor, reason="") -> None:
        if task.source_snapshot.get("functional"):
            return
        model_label = task.source_snapshot.get("model_label", "").casefold()
        field = task.source_snapshot.get("assignment_field", "")
        # Contract tasks (and the acceptance of a contract item's receipt) follow its designated people.
        if field == "assignments" and model_label in {"governance.contract", "governance.acquisitionitem"}:
            raise ValidationError(
                gettext(
                    "This task follows the contract's designated people: change the contract's manager or "
                    "reviewers to reassign it."
                )
            )
        if (model_label, field) not in REASSIGNMENT_SERVICES:
            raise ValidationError(
                gettext("This responsibility has no executor field or reassignable reviewer.")
            )
        if assignee is None:
            raise ValidationError(gettext("The origin of this responsibility requires a responsible person."))
        source = apps.get_model(model_label).objects.filter(pk=task.source_object_id).first()
        if source is None:
            raise ValidationError(gettext("Select an existing record."))
        if getattr(source, f"{field}_id") == assignee.pk:
            raise ValidationError(gettext("The selected person is already responsible for this item."))
        service = import_string(REASSIGNMENT_SERVICES[(model_label, field)])
        try:
            service(source, actor, assignee, reason=reason or gettext("Task assigned"))
        except PermissionDenied as exc:
            raise ValidationError(str(exc)) from exc


class OperationSourceAdapter:
    source_type = "operation"

    def can_view(self, *, user, task) -> bool:
        capability = task.source_snapshot.get("access_capability", "")
        if not (
            capability
            and has_action_capability(
                user,
                capability,
                "read",
                unit_id=str(task.unit_id) if task.unit_id else "",
            )
        ):
            return False
        if task.source_key.endswith(":dead-job"):
            # The task copies the job error; it inherits the job detail restrictions.
            from core.models import BackgroundJob
            from governance.management_views.operations import _can_view_job

            job = BackgroundJob.objects.filter(pk=task.source_object_id).first()
            return job is not None and _can_view_job(user, job)
        return True

    def visibility_q(self, *, user, grants):
        from .models import Task

        capabilities = cache_epochs.get_or_load(
            "work_op_caps",
            lambda: tuple(
                cap
                for cap in Task.objects.filter(source_type=self.source_type)
                .order_by()
                .values_list("source_snapshot__access_capability", flat=True)
                .distinct()
                if cap
            ),
        )
        visible = Q(pk__in=[])
        for capability in capabilities:
            visible |= Q(source_snapshot__access_capability=capability) & grants.scope_q(capability, "read")
        # Dead-job alerts copy the job error and inherit the job detail rules.
        return visible, visible & Q(source_key__endswith=":dead-job")

    def apply_assignment(self, *, task, assignee, actor, reason="") -> None:
        # Operational records do not have an executor field of their own.
        return None


register_adapter(ResponsibilitySourceAdapter("governance"))
register_adapter(ResponsibilitySourceAdapter("compliance"))
register_adapter(OperationSourceAdapter())


def _grc_source_scope(source_type: str, user) -> dict | None:
    """Return ORM filter kwargs matching ``_grc_source_visible`` when SQL-expressible, else None."""
    from compliance.permissions import scoped_external_audit_diligences, scoped_findings, scoped_programs
    from governance.services import bpm
    from governance.services.institutional_risks import visible_risks

    builders = {
        "governance.processcycle": lambda: {"pk__in": bpm.visible(user).values("pk")},
        "governance.processmodelrevision": lambda: {"cycle__in": bpm.visible(user).values("pk")},
        # Its destination manager sees it through the task assignment (GrcPendingAdapter.can_view).
        "governance.processdelivery": lambda: {"cycle__in": bpm.visible(user).values("pk")},
        "compliance.controlexception": lambda: {
            "program_control__baseline__program__in": scoped_programs(user)
        },
        "compliance.controltestrevision": lambda: {
            "test__program_control__baseline__program__in": scoped_programs(user)
        },
        "compliance.findingdisposition": lambda: {"finding__in": scoped_findings(user).values("pk")},
        "compliance.findingresponse": lambda: {"finding__in": scoped_findings(user).values("pk")},
        "compliance.findingdeadlineextension": lambda: {"finding__in": scoped_findings(user).values("pk")},
        "compliance.compliancefinding": lambda: {"pk__in": scoped_findings(user).values("pk")},
        "compliance.externalauditdiligenceresponse": lambda: {
            "diligence__in": scoped_external_audit_diligences(user).values("pk")
        },
        "compliance.externalauditdiligenceextension": lambda: {
            "diligence__in": scoped_external_audit_diligences(user).values("pk")
        },
        "governance.risktreatmentreferral": lambda: {"risk__in": visible_risks(user).values("pk")},
        "governance.risktreatmentaction": lambda: {"risk__in": visible_risks(user).values("pk")},
        "governance.governancerisk": lambda: {"pk__in": visible_risks(user).values("pk")},
    }
    builder = builders.get(source_type)
    return builder() if builder is not None else None


def _grc_source_visible(source_type: str, user, pk) -> bool:
    """Mirror each GRC module's detail-page access rule for its pending item."""
    from governance.services import grc_reports, planning_access

    rows = apps.get_model(source_type).objects.filter(pk=pk)
    if source_type == "governance.grcreport":
        report = rows.first()
        return report is not None and grc_reports.can_report(user, kind=report.kind, unit_id=report.unit_id)
    if source_type == "governance.planningexecutionauthorization":
        item = rows.select_related("action__plan_revision__plan__cycle").first()
        return item is not None and planning_access.can_view_cycle(user, item.action.plan_revision.plan.cycle)
    scope = _grc_source_scope(source_type, user)
    if scope is None:
        return False
    return rows.filter(**scope).exists()


class GrcPendingAdapter:
    """Tasks opened by governance.services.grc_work for GRC workflow states."""

    def __init__(self, source_type: str):
        self.source_type = source_type

    def can_view(self, *, user, task) -> bool:
        return task.assignee_id == user.pk or _grc_source_visible(
            self.source_type, user, task.source_object_id
        )

    def visibility_q(self, *, user, grants):
        scope = _grc_source_scope(self.source_type, user)
        if scope is None:
            return Q(assignee_id=user.pk), ~Q(assignee_id=user.pk)
        records = apps.get_model(self.source_type).objects.filter(**scope)
        visible = Q(assignee_id=user.pk) | Exists(_match_outer_pk(records, OuterRef("source_object_id")))
        return visible, Q(pk__in=[])

    def apply_assignment(self, *, task, assignee, actor, reason="") -> None:
        if task.required_role_id or task.required_capability_id:
            # Pool claims are local task state; upsert_source_task keeps the claimant.
            return None
        raise ValidationError(gettext("Change the responsible person in the source record."))


class RiskTreatmentActionAdapter(GrcPendingAdapter):
    """Mitigation actions are executed and reassigned here; the risk only observes their status."""

    # Finishing says what was done: the note reaches the risk owner (announce_action_outcome).
    completion_note_required = True

    def apply_assignment(self, *, task, assignee, actor, reason="") -> None:
        return None


def _register_grc_adapters():
    from governance.services.grc_work import PENDING

    for source_type in PENDING:
        register_adapter(GrcPendingAdapter(source_type))
    # Not in PENDING: the action has no state of its own, its task status is the state.
    register_adapter(RiskTreatmentActionAdapter("governance.risktreatmentaction"))


_register_grc_adapters()


def _pool_member_q(source_type, user, grants):
    """SQL twin of user_meets_task_requirement for the pool tasks of one source type."""
    from django.db.models import Exists, OuterRef

    from core.models import RoleAssignment

    from .models import ProjectMember, Task
    from .permissions import _unit_match, required_capability_action

    role_holder = RoleAssignment.objects.filter(
        Q(unit__isnull=True) | Q(unit_id=OuterRef("unit_id")),
        user=user,
        role_id=OuterRef("required_role_id"),
        role__active=True,
    )
    visible = Q(required_role__isnull=False) & Exists(role_holder)
    source_caps = cache_epochs.get_or_load(
        f"work_src_caps:{source_type}",
        lambda: tuple(
            Task.objects.filter(source_type=source_type, required_role__isnull=True)
            .exclude(required_capability__isnull=True)
            .order_by()
            .values_list("required_capability_id", flat=True)
            .distinct()
        ),
    )
    for capability in source_caps:
        visible |= Q(required_role__isnull=True, required_capability_id=capability) & grants.scope_q(
            capability, required_capability_action(capability)
        )
    member = Q(project__isnull=True) | _unit_match(
        ProjectMember.objects.filter(project_id=OuterRef("project_id"), user=user)
    )
    return visible & member


def _project_team_q(user, grants):
    """SQL twin of can_view_project_detail for the task's project."""
    from django.db.models import Exists, OuterRef

    from .models import Project, ProjectMember
    from .permissions import program_overseer_q

    project = OuterRef("project_id")
    team = (
        Q(project__manager=user)
        | Q(project__created_by=user)
        | Exists(ProjectMember.objects.filter(project_id=project, user=user))
        | Exists(Project.products.through.objects.filter(project_id=project, product__owner=user))
        | Exists(Project.services.through.objects.filter(project_id=project, service__owner=user))
        | program_overseer_q(user)
    )
    readers = grants.scope_q(CapabilityCode.PROJECTS_MANAGE, "read", field="project__unit_id")
    return Q(project__isnull=False) & readers & team


def _context_reader(user, task) -> bool:
    """Whether ``user`` reads the record a process task's instance runs for (``bpms_engine.start_in_context``)."""
    from .flow_types import get_flow_type

    flow_type = get_flow_type(task.source_snapshot.get("context") or "")
    subject_id = task.source_snapshot.get("subject")
    if not flow_type or not subject_id:
        return False
    try:
        subject = flow_type.model.objects.filter(pk=subject_id).first()
    except (ValueError, ValidationError):
        return False
    return subject is not None and flow_type.can_view(user=user, subject=subject)


def _context_reader_q(user):
    """SQL twin of _context_reader: the snapshot's subject (its id without dashes) among the records the user
    reads, per flow type."""
    from django.db.models.fields.json import KT, KeyTextTransform
    from django.db.models.lookups import In

    from .flow_types import flow_types

    condition = Q(pk__in=[])
    for code, flow_type in flow_types().items():
        if connection.vendor == "postgresql" and flow_type.model._meta.pk.get_internal_type() == "UUIDField":
            subjects = flow_type.visible_subjects(user).filter(
                pk=_SafePgUUID(KeyTextTransform("subject", OuterRef("source_snapshot")))
            )
            condition |= Q(source_snapshot__context=code) & Exists(subjects)
        else:
            # uuid::varchar has dashes on PostgreSQL, SQLite stores the hex digits: compare without them.
            subjects = flow_type.visible_subjects(user).annotate(
                _subject=Replace(Cast("pk", CharField()), Value("-"), Value(""))
            )
            condition |= Q(source_snapshot__context=code) & Q(
                In(KT("source_snapshot__subject"), subjects.values("_subject"))
            )
    return condition


def _empty(value) -> bool:
    return value in (None, "", [])


class ProcessTokenAdapter:
    """User and manual tasks of a running process instance, completed here.

    They carry case data (the instance's title, a filled description, pre-filled fields), which is for the
    process operators only: seen by the assignee, by members of the task's pool, and by the process owner or
    whoever executes processes in the process unit (both kept in the snapshot when the task is created), not
    by the process's readers and reviewers. A project instance's tasks are the project team's too, as any task
    of the project; those of an instance run for a record, its readers' too.
    """

    source_type = "governance.processtoken"
    deadline_warning = gettext_lazy("Planned after the step's deadline.")
    # As with GRC tasks, finishing a step offers the note-and-evidence form instead of a bare
    # button whose basis lives in a free comment; the note stays optional unless the step's
    # own configuration (evidence_required, a decision, required fields) demands more.
    completion_form_offered = True

    def can_view(self, *, user, task) -> bool:
        from .permissions import can_view_project_detail, user_meets_task_requirement

        unit = task.source_snapshot.get("process_unit")
        return (
            task.assignee_id == user.pk
            or bool(
                (task.required_role_id or task.required_capability_id)
                and user_meets_task_requirement(user, task)
            )
            or task.source_snapshot.get("process_owner") == user.pk
            or bool(unit)
            and has_action_capability(user, CapabilityCode.PROCESSES_MANAGE, "execute", unit_id=unit)
            or bool(task.project_id)
            and can_view_project_detail(user, task.project)
            or _context_reader(user, task)
        )

    def visibility_q(self, *, user, grants):
        """SQL twin of can_view."""
        visible = Q(assignee_id=user.pk) | _pool_member_q(self.source_type, user, grants)
        operators = grants.scope_q(
            CapabilityCode.PROCESSES_MANAGE, "execute", field="source_snapshot__process_unit"
        )
        visible |= Q(source_snapshot__process_owner=user.pk) | (
            Q(source_snapshot__has_key="process_unit")
            & ~Q(source_snapshot__process_unit="")
            & ~Q(source_snapshot__process_unit=None)
            & operators
        )
        return visible | _project_team_q(user, grants) | _context_reader_q(user), Q(pk__in=[])

    @staticmethod
    def _step(task):
        """(token, node) of the task, read once per task object: boards ask about each status of a card."""
        if not hasattr(task, "_process_step") and task.source_snapshot.get("planned"):
            from governance.bpms_models import ProcessInstance, ProcessToken

            # A planned step's task, its token not there yet: a token yet to come stands in for it.
            # ponytail: one instance query per planned card, cached per task object only; share it per instance id
            # across a board's cards (with the token batch P1-T5 notes) if boards of planned steps get slow.
            try:
                instance = (
                    ProcessInstance.objects.select_related("deployment", "process", "project")
                    .filter(pk=task.source_object_id)
                    .first()
                )
            except (ValueError, ValidationError):
                instance = None
            element = task.source_key.rsplit(":", 1)[-1]
            token = ProcessToken(instance=instance, element_id=element) if instance else None
            task._process_step = (
                token,
                instance.deployment.graph["nodes"].get(element, {}) if instance else {},
            )
        if not hasattr(task, "_process_step"):
            from governance.bpms_models import ProcessToken

            try:
                token = (
                    ProcessToken.objects.select_related(
                        "instance__deployment", "instance__process", "instance__project"
                    )
                    .filter(pk=task.source_object_id)
                    .first()
                )
            except (ValueError, ValidationError):  # not a token's id
                token = None
            node = token.instance.deployment.graph["nodes"].get(token.element_id, {}) if token else {}
            task._process_step = token, node
        return task._process_step

    @staticmethod
    def _performed_apart(token, node, user) -> str:
        """The names of the steps ``node`` is kept apart from that ``user`` performed in this instance, or ""."""
        separate = node.get("separate_from") or []
        if not separate or user is None:
            return ""
        done = set(
            token.instance.tokens.filter(element_id__in=separate, performed_by=user).values_list(
                "element_id", flat=True
            )
        )
        return ", ".join(token.instance.element_name(ident) for ident in separate if ident in done)

    @staticmethod
    def _not_yet(token) -> str:
        """Why a planned step's task can't start: the steps before it."""
        from governance.bpms_models import LIVE_STATES
        from governance.services.bpm_steps import step_predecessors

        # Its token got there but couldn't take it on (an incident): it waits for the incident, not for a step.
        if (
            token is None
            or token.instance.tokens.filter(element_id=token.element_id, state__in=LIVE_STATES).exists()
        ):
            return gettext("This process step is not waiting for this task any more.")
        before = step_predecessors(token.instance.deployment.graph).get(token.element_id) or []
        if not before:
            return gettext("This step starts when its process reaches it.")
        return gettext("This step starts after %(steps)s.") % {
            "steps": ", ".join(token.instance.element_name(ident) for ident in before)
        }

    def transition_blocker(self, *, task, target, actor, authorized=False) -> str | None:
        """A step moves only while its process waits for this task, back to its pool only when it has one, and
        is completed by its assignee, with what the step asks for: required fields, the checklist, its
        decision, its evidence, and someone other than who performed the steps it is kept apart from."""
        from governance.bpms_models import OPEN_STATES, ProcessInstance, ProcessToken

        from .custom_fields import definitions
        from .task_workflow import CHECKLIST_PENDING

        if task.source_snapshot.get("planned"):  # not reached: it doesn't move at all
            if target == "CANCELLED":  # its instance's end cancels it, not a person
                return None if authorized else gettext("Cancelling belongs to its process.")
            return self._not_yet(self._step(task)[0])
        if target in {"WAITING", "BLOCKED", "CANCELLED"}:
            return None
        if target == "TODO":  # back to its pool, which a step its process gives to someone has not
            if task.required_role_id or task.required_capability_id:
                return None
            return gettext(
                "This step is assigned by its process; ask the project manager to change who performs it."
            )
        # ponytail: one token query per card (plus the field definitions when the viewer is its assignee), cached
        # per task object across the statuses a board asks about; batch the tokens into transition_options' facts
        # if boards of many process cards get slow.
        token, node = self._step(task)
        if not (
            token
            and token.instance.state in OPEN_STATES
            and (token.state, token.wait) == (ProcessToken.State.WAITING, ProcessToken.Wait.TASK)
        ):
            return gettext("This process step is not waiting for this task any more.")
        if target != "DONE":
            return None
        if (
            token.instance.state == ProcessInstance.State.SUSPENDED
        ):  # it would not go on: done once it resumes
            project = token.instance.project
            if project is not None and project.status == "PAUSED":
                return gettext("The project is paused.")
            return gettext("This process is suspended.")
        if task.assignee_id != actor.pk and not authorized:  # the engine moving it as the process
            return gettext("Only the person this step is assigned to can complete it.")
        if names := self._performed_apart(token, node, actor):
            return gettext("Someone other than who performed %(element)s must complete this step.") % {
                "element": names
            }
        try:
            fields = definitions(task.project, task.template)
        except ValidationError as exc:
            return " ".join(exc.messages)
        values = task.custom_values or {}
        if missing := [field.label for field in fields if field.required and _empty(values.get(field.key))]:
            return gettext("Fill in the required fields before completing: %(fields)s.") % {
                "fields": ", ".join(missing)
            }
        checklist = getattr(task, "_prefetched_objects_cache", {}).get("checklist")
        if (
            any(item.completed_at is None and not item.not_applicable_reason for item in checklist)
            if checklist is not None
            else task.checklist.filter(completed_at__isnull=True, not_applicable_reason="").exists()
        ):
            return str(CHECKLIST_PENDING)
        if (decision := node.get("decision")) and _empty(values.get(decision)):
            label = next((field.label for field in fields if field.key == decision), decision)
            return gettext("Choose %(field)s before completing this step.") % {"field": label}
        if (
            node.get("evidence_required")
            and not task.attachments.filter(removed_at__isnull=True).exclude(file="").exists()
        ):
            return gettext("Attach the evidence before completing this step.")
        return None

    def apply_assignment(self, *, task, assignee, actor, reason="") -> None:
        """Whoever takes a step on from its pool may; anyone else is given a project's step by its manager or
        the process operators. Never someone who performed a step it is kept apart from. What the task asked of
        anyone else (its pool's notices, a previous assignee's) is no longer theirs to do."""
        from django.contrib.auth import get_user_model

        from .services import settle_task_requests

        if assignee is not None:
            token, node = self._step(task)
            # Only claim_task sets claimed_at (assign_task and reassign_source_task clear it), after checking the pool.
            claimed = assignee.pk == actor.pk and task.claimed_at is not None
            if task.project_id and not claimed:
                from governance.services.bpms_engine import can_start_manually

                from .permissions import is_project_manager

                if not (
                    is_project_manager(actor, task.project)
                    or token
                    and can_start_manually(actor, token.instance.process)
                ):
                    raise PermissionDenied(
                        gettext(
                            "Only the project manager or the process operators can change who performs a step."
                        )
                    )
            if token and (names := self._performed_apart(token, node, assignee)):
                raise ValidationError(
                    gettext("Someone other than who performed %(element)s must perform this step.")
                    % {"element": names}
                )
        others = get_user_model().objects.exclude(pk=getattr(assignee, "pk", None))
        settle_task_requests(task, others.values("pk"))

    @staticmethod
    def source_editable_fields(task) -> set[str]:
        """The project plans the dates of a step not started yet; its deadline, title and performer stay the
        process's."""
        from .models import TaskStatus

        return {"start_date", "due_date"} if task.project_id and task.status == TaskStatus.TODO else set()

    def step_run(self, task):
        """The instance id of the task's step, or None."""
        token, _node = self._step(task)
        return token.instance_id if token else None

    def later_steps(self, task) -> list:
        """The open tasks of the task's instance at the steps its step leads to."""
        from .models import TERMINAL_TASK_STATUSES, Task

        token, _node = self._step(task)
        if token is None:
            return []
        instance = token.instance
        nodes, flows = instance.deployment.graph["nodes"], instance.deployment.graph["flows"]
        reached, pending = set(), [token.element_id]
        while pending:
            for flow in nodes.get(pending.pop(), {}).get("out", []):
                if (target := flows[flow]["dst"]) not in reached:
                    reached.add(target)
                    pending.append(target)
        ids = [str(instance.pk), *(str(pk) for pk in instance.tokens.values_list("pk", flat=True))]
        found = (
            Task.objects.filter(source_type=self.source_type, source_object_id__in=ids)
            .exclude(status__in=TERMINAL_TASK_STATUSES)
            .exclude(pk=task.pk)
        )
        return [item for item in found if item.source_key.rsplit(":", 1)[-1] in reached]


register_adapter(ProcessTokenAdapter())


class EditorialCorrectionAdapter:
    source_type = "governance.publicationcorrectionrequest"

    def can_view(self, *, user, task):
        from governance.models import PublicationCorrectionRequest
        from governance.services.publication_corrections import can_view_request

        item = (
            PublicationCorrectionRequest.objects.select_related("publication")
            .filter(pk=task.source_object_id)
            .first()
        )
        return item is not None and can_view_request(user, item)

    def apply_assignment(self, *, task, assignee, actor, reason=""):
        raise ValidationError(gettext("Change the responsible person in the correction request."))

    def transition_blocker(self, *, task, target, actor, authorized=False):
        return gettext("Respond or confirm completion in the editorial correction request.")


register_adapter(EditorialCorrectionAdapter())
