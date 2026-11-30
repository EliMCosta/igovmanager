from __future__ import annotations

import logging
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.db.models.signals import post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver
from django.utils import timezone
from django.utils.translation import gettext

from core.holders import assignments_moved
from core.models import AccessRole, BackgroundJob, OrganizationUnit, Position, RoleAssignment
from work.models import TaskStructure

from .models import (
    TERMINAL_PROJECT_STATUSES,
    TERMINAL_TASK_STATUSES,
    Project,
    ProjectMember,
    ProjectStatus,
    Task,
    TaskPoolPolicy,
    TaskStatus,
)
from .permissions import pool_eligible_user_ids

logger = logging.getLogger(__name__)

RESPONSIBILITY_SOURCE_MODELS = {
    "governance.ictstrategicobjective",
    "governance.ictstrategicobjectiveversion",
    "governance.governancedecision",
    "governance.governancerisk",
    "governance.performanceindicator",
    "governance.indicatormeasurement",
    "governance.contract",
    "governance.contractassignment",
    "governance.contractobligation",
    "governance.contractperformancereview",
    "governance.acquisitionconsumption",
    "governance.acquisitionacceptance",
    "governance.itprocess",
    "governance.continuityplan",
    "governance.continuityexercise",
    "governance.guidingdocument",
    "governance.guidingdocumentrevision",
    "governance.changeassessment",
    "governance.supplierevaluation",
    "governance.planningfoundationrevision",
    "governance.ictplanrevision",
    "governance.planningmonitoringperiod",
    "governance.planningneed",
    "governance.planningdemand",
    "governance.planningimprovement",
    "governance.publication",
    "governance.release",
    "governance.releasestage",
    "compliance.controlassessment",
    "compliance.compliancefinding",
    "compliance.findingaction",
    "compliance.externalauditdiligence",
}

OPERATION_SOURCE_MODELS = {
    "core.backgroundjob",
    "governance.importbatch",
    "compliance.scfcatalogimport",
    "integrations.externalmapping",
}

OPERATION_ACTIVE_STATES = {
    "core.backgroundjob": ("status", "DEAD"),
    "governance.importbatch": ("status", "VALIDATED"),
    "compliance.scfcatalogimport": ("status", "VALIDATED"),
    "integrations.externalmapping": ("state", "CONFLICT"),
}


def _mapping_intent_only(label, update_fields):
    return (
        label == "integrations.externalmapping"
        and update_fields is not None
        and set(update_fields) <= {"reconciliation", "updated_at"}
    )


# These sources are saved repeatedly by one planning operation. Materialize their
# final responsibilities once the enclosing transaction has committed.
PLANNING_COMMIT_SOURCES = {
    "governance.ictplanrevision",
    "governance.planningmonitoringperiod",
    "governance.planningdemand",
}


def _open_tasks():
    return Task.objects.exclude(status__in=TERMINAL_TASK_STATUSES)


def _open_pool_tasks():
    return (
        _open_tasks()
        .filter(assignee__isnull=True, structure_type="ACTIVITY")
        .filter(Q(required_role__isnull=False) | Q(required_capability__isnull=False))
    )


def _pool_loses_last_eligible(task: Task, **exclusions) -> bool:
    current = pool_eligible_user_ids(task)
    return bool(current and not pool_eligible_user_ids(task, **exclusions))


def _related_user_ids(instance) -> set[int]:
    from core.models import Holder, RoleAssignment

    user_model = get_user_model()
    user_ids = set()
    roles = set()
    for field in instance._meta.concrete_fields:
        if not field.is_relation or field.related_model not in {user_model, Holder}:
            continue
        value = getattr(instance, field.attname, None)
        if value and field.related_model is user_model:
            user_ids.add(value)
        elif value:
            roles.add(value)
    for role_id, unit_id in Holder.objects.filter(pk__in=roles, role__isnull=False).values_list(
        "role_id", "unit_id"
    ):
        # A role answers: its holders' tasks change too.
        user_ids.update(
            RoleAssignment.objects.filter(role_id=role_id, unit_id=unit_id, role__active=True).values_list(
                "user_id", flat=True
            )
        )
    return user_ids


def _renewal_fallback_user_ids(contract_id, unit_id=None) -> set[int]:
    """A designation added, ended or removed can hand the contract's renewal to or from its unit's managers."""
    from governance.models import Contract
    from governance.services.contracts import renewal_fallback_managers

    if unit_id is None:
        unit_id = Contract.objects.filter(pk=contract_id).values_list("unit_id", flat=True).first()
    return {user.pk for user in renewal_fallback_managers(unit_id)} if unit_id else set()


# What the tasks derived from a contract read: its number and supplier (the title), term, status, value,
# renewal and unit.
CONTRACT_TASK_FIELDS = (
    "number",
    "year",
    "supplier_id",
    "status",
    "phase",
    "active",
    "current_end_date",
    "current_value",
    "renewal_decision",
    "renewal_started_at",
    "renewal_evaluation_id",
    "unit_id",
)


def _contract_task_user_ids(contract_id, *, units=()) -> set[int]:
    """The people whose derived tasks a contract (or its ledger) can open or close: current designees,
    and, given the contract's ``units``, those units' managers who take the renewal when no designation does."""
    from governance.models import ContractAssignment

    user_ids = set(
        ContractAssignment.objects.current()
        .filter(contract_id=contract_id, user__isnull=False)
        .values_list("user_id", flat=True)
    )
    for unit_id in units:
        user_ids |= _renewal_fallback_user_ids(contract_id, unit_id)
    return user_ids


@receiver(pre_save)
def capture_source_users(sender, instance, raw=False, **kwargs):
    if raw:
        return
    label = instance._meta.label_lower
    if _mapping_intent_only(label, kwargs.get("update_fields")):
        return
    if label in OPERATION_ACTIVE_STATES:
        field, _active_state = OPERATION_ACTIVE_STATES[label]
        previous_state = None
        if instance.pk:
            previous_state = sender.objects.filter(pk=instance.pk).values_list(field, flat=True).first()
        instance._work_previous_operation_state = previous_state
        return
    if label not in RESPONSIBILITY_SOURCE_MODELS:
        return
    # Saving a source synchronizes tasks after its audit event. Acquire the
    # task graph lock first, as project/task writes do, to avoid an audit/graph
    # deadlock when those operations run concurrently.
    from .project_services import lock_graph

    lock_graph()
    user_ids = _related_user_ids(instance)
    previous = sender.objects.filter(pk=instance.pk).first() if instance.pk else None
    if previous is not None:
        user_ids.update(_related_user_ids(previous))
    if label == "governance.contract":
        # Saves that leave all of these alone (notes, links, a recalculation with the same values) change no task.
        changed = previous is None or any(
            getattr(previous, field) != getattr(instance, field) for field in CONTRACT_TASK_FIELDS
        )
        instance._work_task_units = (
            {instance.unit_id, *([previous.unit_id] if previous else [])} if changed else set()
        )
    instance._work_source_user_ids = user_ids


def _retry_reconciliation(label: str) -> None:
    # The business record stays saved; the failing keys were logged and a full run retries them.

    logger.error("Task synchronization failed after saving %s; reconciliation queued.", label)
    BackgroundJob.enqueue(
        "work.reconcile",
        unique_key=f"work-reconcile:retry:{timezone.now():%Y%m%d%H}",
        run_at=timezone.now() + timedelta(minutes=5),
        priority=44,
    )


@receiver(post_save)
def synchronize_source_responsibilities(sender, instance, raw=False, **kwargs):
    if raw:
        return
    label = instance._meta.label_lower
    update_fields = kwargs.get("update_fields")
    if _mapping_intent_only(label, update_fields):
        # Private send/readback metadata changes no operational task. Its save is
        # still audited, without rebuilding the whole operational inbox.
        return
    if (
        label == "governance.planningneed"
        and update_fields is not None
        and set(update_fields) <= {"manual_rank", "rank_override_reason", "updated_at"}
    ):
        # Classification is audited normally, but none of these fields changes a task.
        return
    if label == "work.taskpoolpolicy":
        from core import cache_epochs

        cache_epochs.invalidate("work_pool_caps")
    elif label == "work.task":
        from core import cache_epochs

        source_type = getattr(instance, "source_type", "")
        if source_type == "operation":
            cache_epochs.invalidate("work_op_caps")
        if source_type:
            cache_epochs.invalidate(f"work_src_caps:{source_type}")
    if label in RESPONSIBILITY_SOURCE_MODELS:
        user_ids = set(getattr(instance, "_work_source_user_ids", set()))
        user_ids.update(_related_user_ids(instance))
        if label == "governance.planningdemand":
            # The unit's planning managers hold the triage task: open it and close it with the demand.
            # ponytail: runs on every demand save; filter on triage changes if demand saves get hot.
            from core.models import CapabilityCode

            from .permissions import eligible_users

            user_ids.update(
                eligible_users(
                    {instance.unit_id},
                    capability=CapabilityCode.PLANNING_MANAGE,
                    action="update",
                    people_only=False,
                ).values_list("pk", flat=True)
            )
        if label == "governance.contract":
            # A contract has no user field: closing it, moving its term or status reaches its designees.
            from .reconciliation import reconcile_after_commit

            if units := getattr(instance, "_work_task_units", None):
                reconcile_after_commit(_contract_task_user_ids(instance.pk, units=units))
        # Only a row with a user, now or before, can change who the renewal reaches (imports save many without).
        if label == "governance.contractassignment" and user_ids:
            user_ids.update(_renewal_fallback_user_ids(instance.contract_id))
        if label in {"governance.acquisitionconsumption", "governance.acquisitionacceptance"}:
            # The contract's managers accept a receipt: open their task on it, close it on acceptance or reversal.
            from governance.services.acquisition_execution import acceptance_managers

            receipt = instance.receipt if label == "governance.acquisitionacceptance" else instance
            user_ids.update(user.pk for user in acceptance_managers(receipt.item.contract))
        if label == "governance.releasestage":
            # Without a named acceptance owner, the release owner accepts the deployed stage.
            user_ids.add(instance.release.owner_id)
        # Only the cycle owner executes the foundation, revision and period steps (responsibilities.py).
        if label == "governance.planningfoundationrevision":
            user_ids.add(instance.cycle.owner_id)
        elif label == "governance.ictplanrevision":
            user_ids.add(instance.plan.cycle.owner_id)
        elif label == "governance.planningmonitoringperiod":
            user_ids.add(instance.plan_revision.plan.cycle.owner_id)
        # The cycle's monitors verify done improvements: open their review task once the improvement
        # is done in an approved period, and settle it on verification.
        cycle = None
        if label == "governance.planningimprovement":
            cycle = instance.review.period.plan_revision.plan.cycle
        elif label == "governance.planningmonitoringperiod" and instance.state == "APPROVED":
            cycle = instance.plan_revision.plan.cycle
        if cycle is not None:
            # ponytail: reconciles the whole cycle team on each improvement or approved-period save;
            # narrow it to the cycle's monitors if teams or these saves grow.
            user_ids.add(cycle.owner_id)
            user_ids.update(cycle.team_memberships.filter(active=True).values_list("user_id", flat=True))
        if user_ids:
            from .reconciliation import defer_responsibilities

            if defer_responsibilities(user_ids):
                return
            if label in PLANNING_COMMIT_SOURCES:
                from .reconciliation import reconcile_after_commit

                reconcile_after_commit(user_ids)
                return
            from .reconciliation import reconcile_responsibilities

            if reconcile_responsibilities(user_ids)["failures"]:
                _retry_reconciliation(label)
    elif label == "governance.financialentry" and instance.contract_id:
        # A commitment recorded answers the designee's task to reinforce it (the entry has no user field).
        from governance.models import FinancialEntryType

        from .reconciliation import reconcile_after_commit

        # The task reads net commitments and the settlements that set the schedule's months; not payments.
        if instance.entry_type not in (FinancialEntryType.PAYMENT, FinancialEntryType.ADJUSTMENT):
            reconcile_after_commit(_contract_task_user_ids(instance.contract_id))
    elif label in OPERATION_SOURCE_MODELS:
        field, active_state = OPERATION_ACTIVE_STATES[label]
        previous_state = getattr(instance, "_work_previous_operation_state", None)
        if getattr(instance, field) != active_state and previous_state != active_state:
            return
        from .reconciliation import reconcile_operational_tasks

        if reconcile_operational_tasks()["failures"]:
            _retry_reconciliation(label)


@receiver(pre_delete)
def lock_graph_before_source_delete(sender, instance, **kwargs):
    # Same lock order as saving a source: task graph first, then the delete and its audit event.
    if instance._meta.label_lower in RESPONSIBILITY_SOURCE_MODELS:
        from .project_services import lock_graph

        lock_graph()


@receiver(post_delete)
def synchronize_deleted_source_responsibilities(sender, instance, **kwargs):
    """A deleted source takes its open tasks with it: settle the people it named once the delete commits, so
    a cascade reconciles once, after its parent is gone."""
    label = instance._meta.label_lower
    if label == "work.taskpoolpolicy":
        from core import cache_epochs

        cache_epochs.invalidate("work_pool_caps")
    elif label == "work.task":
        from core import cache_epochs

        source_type = getattr(instance, "source_type", "")
        if source_type == "operation":
            cache_epochs.invalidate("work_op_caps")
        if source_type:
            cache_epochs.invalidate(f"work_src_caps:{source_type}")
    if label not in RESPONSIBILITY_SOURCE_MODELS:
        return
    user_ids = _related_user_ids(instance)
    if label == "governance.contractassignment" and user_ids:
        user_ids.update(_renewal_fallback_user_ids(instance.contract_id))
    from .reconciliation import reconcile_after_commit

    reconcile_after_commit(user_ids)


# Monitoring updates and who owns the item each one updates.
MONITORING_UPDATE_OWNERS = {
    "governance.planningobjectiveupdate": "objective_version__owner_id",
    "governance.planningactionupdate": "action__owner_id",
    "governance.planningindicatormeasurement": "commitment__indicator__owner_id",
}


@receiver(post_save)
def settle_period_owner_task(sender, instance, raw=False, **kwargs):
    """An owner's last missing update answers their period task (planning-period-owner) at once."""
    path = MONITORING_UPDATE_OWNERS.get(instance._meta.label_lower)
    if raw or path is None:
        return
    owner_id = sender.objects.filter(pk=instance.pk).values_list(path, flat=True).first()
    if (
        not owner_id
        or not _open_tasks()
        .filter(source_type="governance", source_object_id=str(instance.period_id), assignee_id=owner_id)
        .exists()
    ):
        return
    from governance.services.planning import owners_with_missing_updates

    # Earlier updates leave the task open; carrying several over reconciles the owner once.
    if owner_id not in owners_with_missing_updates(instance.period):
        from .reconciliation import reconcile_after_commit

        reconcile_after_commit({owner_id})


@receiver(post_save, sender=Task)
def hand_done_improvement_to_verification(sender, instance: Task, raw=False, **kwargs):
    # ponytail: only DONE wakes the monitors; a reopened task's review task waits for the daily full sync.
    if raw or instance.status != TaskStatus.DONE:
        return
    from governance.models import PlanningImprovement

    improvement = (
        PlanningImprovement.objects.filter(task=instance, completed_at__isnull=True)
        .select_related("review__period__plan_revision__plan__cycle")
        .first()
    )
    if improvement is not None:
        from core.review import request_subject, settle_requests

        # The owner's request to correct or improve is answered by the finished task (R4-PLAN-06).
        settle_requests(request_subject(improvement), recipient_id=improvement.owner_id)
        synchronize_source_responsibilities(PlanningImprovement, improvement)


@receiver(post_save, sender=Project)
def ensure_project_manager_membership(sender, instance: Project, created=False, raw=False, **kwargs):
    if raw:
        return
    ProjectMember.objects.get_or_create(
        project=instance,
        user=instance.manager,
        defaults={"unit": instance.unit, "added_by": instance.created_by},
    )


@receiver(pre_save, sender=AccessRole)
def protect_role_deactivation(sender, instance: AccessRole, raw=False, **kwargs):
    if raw or instance._state.adding or instance.active:
        return
    previous = AccessRole.objects.filter(pk=instance.pk, active=True).exists()
    if not previous:
        return
    if _open_tasks().filter(required_role_id=instance.pk).exists():
        raise ValidationError(gettext("The role is required by open tasks and cannot be disabled."))
    from core.holders import holds_open_assignments
    from core.models import Holder

    if holds_open_assignments(Holder.objects.filter(role_id=instance.pk)):
        raise ValidationError(gettext("The role answers for open assignments: reassign them first."))
    if TaskPoolPolicy.objects.filter(required_role_id=instance.pk).exists():
        raise ValidationError(gettext("role sets up a task pool and cannot be disabled."))
    capability_ids = set(instance.capabilities.values_list("pk", flat=True))
    capability_tasks = _open_tasks().filter(required_capability_id__in=capability_ids)
    for task in capability_tasks.select_related("project"):
        if task.assignee_id:
            current = pool_eligible_user_ids(task, only_user_id=task.assignee_id)
            remaining = pool_eligible_user_ids(
                task,
                only_user_id=task.assignee_id,
                exclude_role_id=instance.pk,
            )
            loses_responsible = bool(current and not remaining)
        else:
            loses_responsible = _pool_loses_last_eligible(task, exclude_role_id=instance.pk)
        if loses_responsible:
            raise ValidationError(gettext("The role supports the last eligible person for an open task."))

    affected_user_ids = instance.assignments.values_list("user_id", flat=True)
    memberships = ProjectMember.objects.filter(
        user_id__in=affected_user_ids,
        project__status__in=[
            ProjectStatus.PLANNED,
            ProjectStatus.ACTIVE,
            ProjectStatus.PAUSED,
        ],
    ).select_related("project")
    for membership in memberships:
        scope = Q(unit__isnull=True)
        if membership.unit_id:
            scope |= Q(unit_id=membership.unit_id)
        if (
            not RoleAssignment.objects.filter(
                scope,
                user_id=membership.user_id,
                role__active=True,
            )
            .exclude(role_id=instance.pk)
            .exists()
        ):
            raise ValidationError(gettext("The role supports the participation of an open project user."))

    for capability_id in capability_ids:
        if (
            AccessRole.objects.exclude(pk=instance.pk)
            .filter(active=True, capabilities__pk=capability_id)
            .exists()
        ):
            continue
        if (
            _open_tasks().filter(required_capability_id=capability_id).exists()
            or TaskPoolPolicy.objects.filter(required_capability_id=capability_id).exists()
        ):
            raise ValidationError(
                gettext("The role is the last one granting a permission used by an open task pool or task.")
            )


@receiver(pre_save, sender=OrganizationUnit)
def protect_unit_deactivation(sender, instance: OrganizationUnit, raw=False, **kwargs):
    if raw or instance._state.adding or instance.active:
        return
    if not OrganizationUnit.objects.filter(pk=instance.pk, active=True).exists():
        return
    if Project.objects.exclude(status__in=TERMINAL_PROJECT_STATUSES).filter(unit=instance).exists():
        raise ValidationError(gettext("The unit leads open project and cannot be disabled."))
    if ProjectMember.objects.filter(
        unit=instance,
        project__status__in=[
            ProjectStatus.PLANNED,
            ProjectStatus.ACTIVE,
            ProjectStatus.PAUSED,
        ],
    ).exists():
        raise ValidationError(gettext("The unit is represented in open project and cannot be disabled."))
    if _open_tasks().filter(unit=instance).exists():
        raise ValidationError(gettext("The unit performs open tasks and cannot be disabled."))
    if TaskPoolPolicy.objects.filter(unit=instance).exists():
        raise ValidationError(gettext("The unit has task pool policies and cannot be disabled."))
    if instance.positions.filter(occupant__isnull=False).exists():
        raise ValidationError(gettext("The unit has occupied positions and cannot be disabled."))
    from core.holders import holds_open_assignments
    from core.models import Holder

    if holds_open_assignments(Holder.objects.filter(unit=instance)):
        raise ValidationError(
            gettext("A role in the unit answers for open assignments: reassign them first.")
        )


@receiver(pre_save, sender=get_user_model())
def protect_user_deactivation(sender, instance, raw=False, **kwargs):
    if raw or instance._state.adding or instance.is_active:
        return
    if not sender.objects.filter(pk=instance.pk, is_active=True).exists():
        return
    if Project.objects.exclude(status__in=TERMINAL_PROJECT_STATUSES).filter(manager=instance).exists():
        raise ValidationError(gettext("Transfer the management of open projects before deactivating."))
    if _open_tasks().filter(assignee=instance).exists():
        raise ValidationError(gettext("Reassign open tasks before disabling the user."), code="open_tasks")
    if Position.objects.filter(occupant=instance).exists():
        raise ValidationError(
            gettext("Vacate the user's position before disabling the user."), code="occupied_position"
        )
    for task in _open_pool_tasks().select_related("project"):
        if instance.pk in pool_eligible_user_ids(task) and _pool_loses_last_eligible(
            task, exclude_user_id=instance.pk
        ):
            raise ValidationError(gettext("The user is the last eligible person for an open task pool."))


def _assignment_is_required(instance: RoleAssignment) -> bool:
    remaining = RoleAssignment.objects.filter(
        user_id=instance.user_id,
        role__active=True,
    ).exclude(pk=instance.pk)
    tasks = _open_tasks().filter(assignee_id=instance.user_id)
    if instance.unit_id:
        tasks = tasks.filter(unit_id=instance.unit_id)
    for task in tasks.select_related("required_capability"):
        scope = Q(unit__isnull=True)
        if task.unit_id:
            scope |= Q(unit_id=task.unit_id)
        alternatives = remaining.filter(scope)
        if (
            task.required_role_id == instance.role_id
            and not alternatives.filter(role_id=task.required_role_id).exists()
        ):
            return True
        if (
            task.required_capability_id
            and not alternatives.filter(role__capabilities__code=task.required_capability_id).exists()
        ):
            return True
    pool_tasks = _open_pool_tasks()
    if instance.unit_id:
        pool_tasks = pool_tasks.filter(unit_id=instance.unit_id)
    for task in pool_tasks.select_related("project"):
        if _pool_loses_last_eligible(task, exclude_assignment_id=instance.pk):
            return True
    managed_projects = Project.objects.exclude(status__in=TERMINAL_PROJECT_STATUSES).filter(
        manager_id=instance.user_id
    )
    if instance.unit_id:
        managed_projects = managed_projects.filter(unit_id=instance.unit_id)
    for project in managed_projects:
        scope = Q(unit__isnull=True)
        if project.unit_id:
            scope |= Q(unit_id=project.unit_id)
        if not remaining.filter(scope).exists():
            return True
    memberships = ProjectMember.objects.filter(user_id=instance.user_id).exclude(
        project__status__in=TERMINAL_PROJECT_STATUSES
    )
    if instance.unit_id:
        memberships = memberships.filter(unit_id=instance.unit_id)
    for membership in memberships:
        scope = Q(unit__isnull=True)
        if membership.unit_id:
            scope |= Q(unit_id=membership.unit_id)
        if not remaining.filter(scope).exists():
            return True
    return False


@receiver(pre_delete, sender=RoleAssignment)
def protect_assignment_removal(sender, instance: RoleAssignment, **kwargs):
    if _assignment_is_required(instance):
        raise ValidationError(
            gettext("The assignment backs an open project or task; replace the person responsible first.")
        )


@receiver(pre_delete, sender=ProjectMember)
def protect_project_member_removal(sender, instance: ProjectMember, **kwargs):
    if instance.user_id == instance.project.manager_id:
        raise ValidationError(
            gettext("Change the person responsible for the project before removing them from the team.")
        )
    from core.forms import person_label

    from .services import process_label, running_processes

    bound = f"user:{instance.user_id}"
    for process in running_processes(instance.project):
        if bound in process.responsibilities.values():
            raise ValidationError(
                gettext("%(person)s is set to perform a step of %(process)s; change who performs it first.")
                % {"person": person_label(instance.user), "process": process_label(process)}
            )
    if (
        instance.project.tasks.exclude(status__in=TERMINAL_TASK_STATUSES)
        .filter(assignee_id=instance.user_id)
        .exists()
    ):
        raise ValidationError(gettext("Reassign open tasks before removing the member."))
    if (
        instance.unit_id != instance.project.unit_id
        and not instance.project.memberships.filter(unit_id=instance.unit_id).exclude(pk=instance.pk).exists()
        and instance.project.tasks.exclude(status__in=TERMINAL_TASK_STATUSES)
        .filter(unit_id=instance.unit_id)
        .exists()
    ):
        raise ValidationError(
            gettext(
                "The unit performs open tasks; keep a representative in the team before removing the member."
            )
        )
    pool_tasks = instance.project.tasks.exclude(status__in=TERMINAL_TASK_STATUSES).filter(
        assignee__isnull=True,
        unit_id=instance.unit_id,
    )
    for task in pool_tasks.select_related("project"):
        if instance.user_id in pool_eligible_user_ids(task) and _pool_loses_last_eligible(
            task, exclude_membership_id=instance.pk
        ):
            raise ValidationError(
                gettext("The member is the last eligible person for an open task pool of the project.")
            )


@receiver(pre_delete, sender=Project)
def prevent_project_deletion(sender, instance: Project, **kwargs):
    raise ValidationError(gettext("Projects cannot be deleted; end the life cycle."))


@receiver(pre_delete, sender=Task)
def prevent_task_deletion(sender, instance: Task, **kwargs):
    raise ValidationError(gettext("Tasks cannot be deleted; cancel the task."))


@receiver(post_save, sender=Task)
def update_project_hierarchy(sender, instance, raw=False, **kwargs):
    if not raw and instance.project_id:
        from .project_services import defer_rollup, rollup

        if defer_rollup(instance.project):
            return
        rollup(instance.project)
        if instance.structure_type == TaskStructure.PACKAGE:
            instance.refresh_from_db()


@receiver(post_save, sender=Task)
def announce_mitigation_outcome(sender, instance, created=False, raw=False, **kwargs):
    # Completing and cancelling both save the task; the notice key makes repeated saves harmless.
    if (
        not raw
        and not created
        and instance.source_type == "governance.risktreatmentaction"
        and instance.status in TERMINAL_TASK_STATUSES
    ):
        from governance.services.institutional_risks import announce_action_outcome

        announce_action_outcome(instance)


@receiver(assignments_moved)
def reconcile_moved_assignments(sender, user_ids, **kwargs):
    """A position changed hands: the tasks of the assignments it holds move to who answers now."""
    from .reconciliation import reconcile_after_commit

    reconcile_after_commit(user_ids)


@receiver(post_save, sender=RoleAssignment)
@receiver(post_delete, sender=RoleAssignment)
def reconcile_role_holders(sender, instance: RoleAssignment, raw=False, **kwargs):
    """Someone joined or left a role in a unit that holds assignments: the role's shared tasks follow."""
    from core.models import Holder

    from .reconciliation import reconcile_after_commit

    if raw or not instance.unit_id:
        return
    if not Holder.objects.filter(role_id=instance.role_id, unit_id=instance.unit_id).exists():
        return
    members = set(
        RoleAssignment.objects.filter(role_id=instance.role_id, unit_id=instance.unit_id).values_list(
            "user_id", flat=True
        )
    )
    reconcile_after_commit(members | {instance.user_id})
