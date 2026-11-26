"""Shared authorization and transactional writes for consolidated management."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext

from core.audit import audit_actor_id
from core.models import CapabilityCode, OrganizationUnit, Role, RoleAssignment
from core.permissions import action_capability_candidates, authorized_queryset, has_action_capability
from core.review import record_transition

from .models import (
    PROJECT_TRANSITIONS,
    TERMINAL_PROJECT_STATUSES,
    ExecutiveReport,
    ManagementMembership,
    ManagementPortfolio,
    ManagementRelation,
    Program,
    Project,
)
from .permissions import can_manage_project, project_queryset_for_user
from .project_services import lock_graph

MODELS = {"project": Project, "program": Program, "portfolio": ManagementPortfolio}
CAPABILITIES = {
    "project": CapabilityCode.PROJECTS_MANAGE,
    "program": CapabilityCode.PROGRAMS_MANAGE,
    "portfolio": CapabilityCode.MANAGEMENT_PORTFOLIOS_MANAGE,
}


def kind_of(obj):
    return next(key for key, model in MODELS.items() if isinstance(obj, model))


def visible(actor, kind):
    model = MODELS.get(kind)
    if model is None:
        raise ValidationError(gettext("Invalid registration type."))
    if not actor.is_authenticated or not actor.is_active:
        return model.objects.none()
    if kind == "project":
        return authorized_queryset(project_queryset_for_user(actor), actor, capability=CAPABILITIES[kind])
    return authorized_queryset(
        model.objects.select_related("manager", "unit", *(["planning_plan"] if kind == "portfolio" else [])),
        actor,
        capability=CAPABILITIES[kind],
    )


def resolve(actor, kind, pk):
    if kind not in MODELS:
        raise Http404(gettext("Type of non-existent record."))
    try:
        return get_object_or_404(visible(actor, kind), pk=pk)
    except (ValidationError, ValueError, TypeError) as exc:
        raise Http404(gettext("Record not found.")) from exc


def parent_memberships(subject):
    kind = kind_of(subject)
    if kind == "portfolio":
        return ManagementMembership.objects.filter(portfolio=subject)
    if kind == "program":
        return ManagementMembership.objects.filter(program=subject, portfolio__isnull=True)
    return ManagementMembership.objects.none()


def can_manage(actor, obj, action="update"):
    if not actor.is_authenticated or not actor.is_active:
        return False
    if isinstance(obj, Project):
        return can_manage_project(actor, obj, action=action)
    return actor.pk in {obj.manager_id, obj.created_by_id} and has_action_capability(
        actor, CAPABILITIES[kind_of(obj)], action, unit_id=str(obj.unit_id or "")
    )


def require_manage(actor, obj):
    if not visible(actor, kind_of(obj)).filter(pk=obj.pk).exists() or not can_manage(actor, obj):
        raise PermissionDenied(gettext("You can't run this record."))


def save_audited(actor, obj):
    token = audit_actor_id.set(actor.pk)
    try:
        obj.full_clean()
        obj.save()
    finally:
        audit_actor_id.reset(token)
    return obj


def group_creation_units(actor, kind):
    assignments = RoleAssignment.objects.filter(
        user=actor,
        role__active=True,
        role__capabilities__code__in=action_capability_candidates(CAPABILITIES[kind], "create"),
    ).exclude(role_id=Role.ADMIN)
    global_access = assignments.filter(unit=None).exists()
    units = OrganizationUnit.objects.filter(active=True)
    if not global_access:
        units = units.filter(pk__in=assignments.values("unit_id"))
    return units, global_access


@transaction.atomic
def save_group(*, actor, kind, values, instance=None, context=None, planning_plan=None):
    if kind not in {"program", "portfolio"}:
        raise ValidationError(gettext("Invalid grouping."))
    allowed = {
        "code",
        "title",
        "description",
        "objective",
        "unit",
        "manager",
        "planned_start",
        "planned_end",
        "status",
    }
    if set(values) - allowed:
        raise ValidationError(gettext("Invalid grouping field."))
    if instance and context is not None:
        raise ValidationError(gettext("The creation link can only be used in a new record."))
    lock_graph()
    previous_status = None
    if instance:
        instance = MODELS[kind].objects.select_for_update().get(pk=instance.pk)
        require_manage(actor, instance)
        if instance.status in TERMINAL_PROJECT_STATUSES:
            raise ValidationError(gettext("Closed groupings cannot be edited."))
        previous_status = instance.status
        if "unit" in values and values["unit"] != instance.unit:
            raise ValidationError(gettext("The unit of the grouping is unchangeable."))
        if "code" in values and values["code"].strip().upper() != instance.code:
            raise ValidationError(gettext("The grouping code is unchangeable."))
    else:
        if "unit" not in values:
            units, global_access = group_creation_units(actor, kind)
            if not global_access:
                candidates = list(units[:2])
                if len(candidates) == 1:
                    values = {**values, "unit": candidates[0]}
                elif candidates:
                    raise ValidationError(
                        {"unit": gettext("Select the unit responsible for the registration.")}
                    )
        unit = values.get("unit")
        if not actor.is_active or not has_action_capability(
            actor, CAPABILITIES[kind], "create", unit_id=str(unit.pk if unit else "")
        ):
            raise PermissionDenied
        instance = MODELS[kind](created_by=actor, manager=actor)
        values = {
            **values,
            "code": values.get("code", "").strip()
            or f"{'PRG' if kind == 'program' else 'PTF'}-{instance.pk.hex[:12].upper()}",
        }
    status = values.get("status")
    if instance._state.adding and status in TERMINAL_PROJECT_STATUSES:
        raise ValidationError({"status": gettext("New groupings cannot start closed.")})
    if (
        status is not None
        and not instance._state.adding
        and status != instance.status
        and status not in PROJECT_TRANSITIONS.get(instance.status, set())
    ):
        raise ValidationError(gettext("Invalid project transition."))
    if status == "COMPLETED" and not instance._state.adding and _has_open_children(instance):
        raise ValidationError(gettext("Complete or cancel the grouped programs and projects first."))
    for name, value in values.items():
        setattr(instance, name, value)
    if not instance.manager.is_active or not has_action_capability(
        instance.manager, CAPABILITIES[kind], "read", unit_id=str(instance.unit_id or "")
    ):
        raise ValidationError(
            {"manager": gettext("The person responsible must be active and have reading in this scope.")}
        )
    group = save_audited(actor, instance)
    if previous_status is not None and group.status != previous_status:
        record_transition(group, actor, group.status, metadata={"from": previous_status})
    if planning_plan is not None:
        if kind != "portfolio":
            raise ValidationError(gettext("Only portfolios can be associated with the IT tactical plan."))
        from .planning import link_plan_portfolio

        group = link_plan_portfolio(actor=actor, plan=planning_plan, portfolio=group)
    if context is not None:
        if kind_of(context) == "portfolio" and kind == "program":
            associate(actor=actor, parent=context, child=group)
        else:
            associate(actor=actor, parent=group, child=context)
    return group


def _has_open_children(group):
    rows = group.memberships.all()
    if kind_of(group) == "program":
        rows = rows.filter(project__isnull=False)
    if rows.filter(
        Q(project__isnull=False) & ~Q(project__status__in=TERMINAL_PROJECT_STATUSES)
        | Q(project__isnull=True) & ~Q(program__status__in=TERMINAL_PROJECT_STATUSES)
    ).exists():
        return True
    if kind_of(group) == "portfolio" and group.planning_plan_id:
        from .models import PlanningActionProjectLink
        from .planning import current_action_links

        plan_links = PlanningActionProjectLink.objects.filter(
            action__plan_revision__plan_id=group.planning_plan_id
        )
        if group.planning_plan.current_revision_id:
            plan_links = current_action_links(plan_links)
        if plan_links.exclude(project__status__in=TERMINAL_PROJECT_STATUSES).exists():
            return True
    return False


@transaction.atomic
def transition_group(*, actor, group, target_status, justification=""):
    kind = kind_of(group)
    lock_graph()
    group = MODELS[kind].objects.select_for_update().get(pk=group.pk)
    require_manage(actor, group)
    if target_status not in PROJECT_TRANSITIONS.get(group.status, set()):
        raise ValidationError(gettext("Invalid program or portfolio transition."))
    reopening = group.status == "COMPLETED" and target_status == "ACTIVE"
    if (target_status in {"CANCELLED", "PAUSED"} or reopening) and not justification.strip():
        raise ValidationError(gettext("Please state the justification for this transition."))
    if target_status == "COMPLETED" and _has_open_children(group):
        raise ValidationError(gettext("Complete or cancel the grouped programs and projects first."))
    previous = group.status
    group.status = target_status
    group.status_note = justification.strip()
    group = save_audited(actor, group)
    record_transition(
        group, actor, target_status, metadata={"from": previous, "justification": justification.strip()}
    )
    return group


def graph_key(obj):
    return f"{kind_of(obj)}:{obj.pk}"


def relation_rows():
    return ManagementRelation.objects.select_related(
        "source_project", "source_program", "target_project", "target_program"
    )


def validate_relation_membership(program, project):
    if (
        ManagementRelation.objects.filter(kind="DEPENDS")
        .filter(
            Q(source_program=program, target_project=project)
            | Q(target_program=program, source_project=project)
        )
        .exists()
    ):
        raise ValidationError(
            gettext("Remove the dependency between program and project before associating them.")
        )


@transaction.atomic
def associate(*, actor, parent, child):
    lock_graph()
    parent = MODELS[kind_of(parent)].objects.select_for_update().get(pk=parent.pk)
    require_manage(actor, parent)
    if parent.status in TERMINAL_PROJECT_STATUSES:
        raise ValidationError(gettext("Closed groupings do not accept new members."))
    if not visible(actor, kind_of(child)).filter(pk=child.pk).exists():
        raise PermissionDenied
    pair = (kind_of(parent), kind_of(child))
    if pair not in {("portfolio", "program"), ("portfolio", "project"), ("program", "project")}:
        raise ValidationError(gettext("Invalid association."))
    if pair == ("program", "project"):
        validate_relation_membership(parent, child)
    return save_audited(actor, ManagementMembership(**{pair[0]: parent, pair[1]: child}, created_by=actor))


@transaction.atomic
def dissociate(*, actor, membership):
    lock_graph()
    parent = MODELS[kind_of(membership.parent)].objects.select_for_update().get(pk=membership.parent.pk)
    require_manage(actor, parent)
    if parent.status in TERMINAL_PROJECT_STATUSES:
        raise ValidationError(gettext("Closed groupings cannot be modified."))
    if not visible(actor, kind_of(membership.child)).filter(pk=membership.child.pk).exists():
        raise PermissionDenied
    token = audit_actor_id.set(actor.pk)
    try:
        membership.delete()
    finally:
        audit_actor_id.reset(token)


@transaction.atomic
def add_relation(*, actor, source, target, kind, justification):
    lock_graph()
    require_manage(actor, source)
    if not visible(actor, kind_of(target)).filter(pk=target.pk).exists():
        raise PermissionDenied
    if kind_of(source) == "portfolio" or kind_of(target) == "portfolio" or source == target:
        raise ValidationError(gettext("Select distinct projects or programs."))
    if kind not in {"RELATED", "DEPENDS"} or not justification.strip():
        raise ValidationError(gettext("Report a valid relationship and your justification."))
    if kind == "DEPENDS" and {kind_of(source), kind_of(target)} == {"project", "program"}:
        pair = {kind_of(source): source, kind_of(target): target}
        if ManagementMembership.objects.filter(portfolio=None, **pair).exists():
            raise ValidationError(gettext("A program cannot depend on its own project, nor on the reverse."))
    left, right = graph_key(source), graph_key(target)
    edges = {}
    for row in relation_rows():
        a, b = graph_key(row.source), graph_key(row.target)
        if row.kind == kind and ((a, b) == (left, right) or kind == "RELATED" and (a, b) == (right, left)):
            raise ValidationError(gettext("This relationship already exists."))
        if row.kind == "DEPENDS":
            edges.setdefault(a, []).append(b)
    if kind == "DEPENDS":
        pending, seen = [right], set()
        while pending:
            item = pending.pop()
            if item == left:
                raise ValidationError(gettext("Dependency would create a cycle."))
            if item not in seen:
                seen.add(item)
                pending.extend(edges.get(item, []))
    # RELATED is stored canonically so the database also rejects reversed duplicates.
    if kind == "RELATED" and right < left:
        source, target = target, source
    return save_audited(
        actor,
        ManagementRelation(
            **{f"source_{kind_of(source)}": source, f"target_{kind_of(target)}": target},
            kind=kind,
            justification=justification.strip(),
            created_by=actor,
        ),
    )


@transaction.atomic
def remove_relation(*, actor, relation):
    lock_graph()
    if relation.kind == "RELATED" and can_manage(actor, relation.target):
        require_manage(actor, relation.target)
    else:
        require_manage(actor, relation.source)
    if not all(
        visible(actor, kind_of(obj)).filter(pk=obj.pk).exists() for obj in (relation.source, relation.target)
    ):
        raise PermissionDenied
    token = audit_actor_id.set(actor.pk)
    try:
        relation.delete()
    finally:
        audit_actor_id.reset(token)


@transaction.atomic
def publish_report(*, actor, subject, comment, health, next_steps=""):
    require_manage(actor, subject)
    return save_audited(
        actor,
        ExecutiveReport(
            **{kind_of(subject): subject},
            comment=comment.strip(),
            health=health,
            next_steps=next_steps.strip(),
            metrics_snapshot=_report_metrics(actor, subject),
            created_by=actor,
        ),
    )


def _report_metrics(actor, subject) -> dict:
    """The figures the manager saw when reporting, so later reports can be compared."""
    from core.unit_scope import authorization_only

    from .ppm_queries import ManagementData

    with authorization_only(actor):
        data = ManagementData(actor, defer_task_facts=True)
        if subject.pk not in data.objects[kind_of(subject)]:
            return {}
        ids = data.project_ids(subject)
        data.load_task_facts(ids)
        row = data.row(subject, ids, include_releases=False)
    metrics = row["metrics"]
    return {
        "captured_at": timezone.now().isoformat(),
        "progress": metrics["progress"],
        "deliveries_done": metrics["deliveries_done"],
        "deliveries_total": metrics["deliveries_total"],
        "overdue": metrics["overdue"],
        "finish_variance_days": metrics["finish_variance_days"],
        "cost_estimated": str(metrics["cost_estimated"]) if metrics["cost_estimated"] is not None else None,
        "cost_actual": str(metrics["cost_actual"]) if metrics["cost_actual"] is not None else None,
    }


def suggested_group_dates(actor, group):
    """Suggest a span only when every contributing record is authorized."""
    if kind_of(group) == "program":
        project_ids = set(
            ManagementMembership.objects.filter(program=group, portfolio=None).values_list(
                "project_id", flat=True
            )
        )
    else:
        program_ids = set(
            ManagementMembership.objects.filter(portfolio=group, project=None).values_list(
                "program_id", flat=True
            )
        )
        if program_ids - set(visible(actor, "program").values_list("pk", flat=True)):
            return None
        project_ids = set(
            ManagementMembership.objects.filter(
                Q(portfolio=group, program=None) | Q(portfolio=None, program_id__in=program_ids)
            ).values_list("project_id", flat=True)
        )
        if group.planning_plan_id:
            from governance.services.planning_access import can_view_cycle, scoped_planning_cycles

            from .models import PlanningActionProjectLink

            cycle = group.planning_plan.cycle
            if not scoped_planning_cycles(actor).filter(pk=cycle.pk).exists():
                return None
            links = PlanningActionProjectLink.objects.filter(action__plan_revision__plan=group.planning_plan)
            if group.planning_plan.current_revision_id:
                from .planning import current_action_links

                links = current_action_links(links)
            if links.filter(action__visibility="RESTRICTED").exists() and not can_view_cycle(
                actor, cycle, restricted=True
            ):
                return None
            project_ids.update(links.values_list("project_id", flat=True))
    projects = list(visible(actor, "project").filter(pk__in=project_ids))
    if not projects or {project.pk for project in projects} != project_ids:
        return None
    return {
        "start": min(project.planned_start for project in projects).isoformat(),
        "end": max(project.planned_end for project in projects).isoformat(),
    }
