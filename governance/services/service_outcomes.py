"""Read projections of outcomes and existing improvement workflows."""

from collections import defaultdict
from datetime import UTC, datetime, time, timedelta

from django.db.models import Count, F, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from core.holders import holder_label
from core.models import CapabilityCode
from core.permissions import scope_queryset
from governance.models import ChangeAssessment, PlanningAction, PlanningImprovement
from governance.service_management_models import ServiceAgreement, ServiceImprovement, ServiceObservation
from governance.services.institutional_risks import visible_risks
from governance.services.service_management import visible
from integrations.operational_models import OperationalRecord


def ratio(numerator, denominator):
    return round(100 * numerator / denominator, 2) if denominator else None


def outcomes(actor):
    changes = scope_queryset(ChangeAssessment.objects.all(), actor)
    count = changes.aggregate(
        total=Count("pk"),
        standard=Count("pk", filter=Q(operational_class="STANDARD")),
        finished=Count("pk", filter=Q(status__in=["IMPLEMENTED", "FAILED"])),
        failed=Count("pk", filter=Q(status="FAILED")),
    )
    observations = visible(actor, ServiceObservation)
    complete = observations.filter(quality="COMPLETE")
    breaches = complete.filter(
        Q(availability__lt=F("agreement__availability_target"))
        | Q(response_minutes__gt=F("agreement__response_minutes"))
        | Q(resolution_minutes__gt=F("agreement__resolution_minutes"))
    )
    improvements = visible(actor, ServiceImprovement)
    operations = scope_queryset(
        OperationalRecord.objects.all(), actor, capability=CapabilityCode.SERVICES_MANAGE
    )
    durations = []
    for change in (
        changes.filter(status="IMPLEMENTED").exclude(decision_at=None).prefetch_related("release_stages")
    ):
        dates = [s.accepted_at for s in change.release_stages.all() if s.accepted_at]
        if dates:
            durations.append(max(0, (max(dates) - change.decision_at).total_seconds() / 3600))
    return {
        "changes": count["total"],
        "standard_percent": ratio(count["standard"], count["total"]),
        "change_failure_percent": ratio(count["failed"], count["finished"]),
        "authorization_to_availability_hours": round(sum(durations) / len(durations), 2)
        if durations
        else None,
        "confirmed_incidents": operations.filter(kind="INCIDENT", correlation_confirmed=True).count(),
        "measurement_coverage_percent": ratio(complete.count(), observations.count()),
        "agreement_compliance_percent": ratio(complete.count() - breaches.count(), complete.count()),
        "effective_improvements_percent": ratio(
            improvements.filter(effective=True).count(), improvements.filter(effective__isnull=False).count()
        ),
        "latest_measurement": observations.order_by("-period_end")
        .values_list("period_end", flat=True)
        .first(),
    }


def improvement_queue(actor, service=None):
    """Pending improvements of every source; with a service, only that service's improvements."""
    from compliance.permissions import scoped_findings
    from core.forms import person_label
    from governance.grc_models import RiskTreatmentAction
    from governance.services.planning_access import scoped_planning_cycles

    rows = []
    improvements = visible(actor, ServiceImprovement).exclude(effective=True)
    if service:
        improvements = improvements.filter(service_id=service)
    for item in improvements.select_related("owner")[:100]:
        rows.append(
            {
                "title": item.title,
                "origin": _("Service improvement"),
                "owner": person_label(item.owner),
                "due": item.due_date,
                "url": reverse(
                    "management:service-management-detail", kwargs={"kind": "improvements", "pk": item.pk}
                ),
            }
        )
    if service:
        return rows
    from governance.service_management_api import related_queryset

    cycles = scoped_planning_cycles(actor)
    for item in PlanningImprovement.objects.filter(
        review__period__plan_revision__plan__cycle__in=cycles,
        review__action__in=related_queryset(actor, PlanningAction),
        completed_at__isnull=True,
    ).select_related("owner", "review__period")[:100]:
        rows.append(
            {
                "title": item.description,
                "origin": _("Planning review"),
                "owner": person_label(item.owner),
                "due": item.due_date,
                "url": reverse("management:planning-pdca", args=[item.review.period.plan_revision_id]),
            }
        )
    # Keep finding and risk lifecycle authority in their existing modules.
    for finding in (
        scoped_findings(actor)
        .filter(risk_disposition="PENDING")
        .select_related("assessment__program_control__control", "assessment__campaign")[:100]
    ):
        rows.append(
            {
                "title": str(finding),
                "origin": _("Compliance finding"),
                "owner": holder_label(finding, "owner"),
                "due": None,
                "url": reverse("compliance:finding-detail", args=[finding.pk]),
            }
        )
    from governance.services.institutional_risks import treatment_action_rows
    from work.permissions import task_queryset_for_user

    actions = (
        RiskTreatmentAction.objects.active()
        .filter(risk__in=visible_risks(actor))
        .filter(
            Q(task__in=task_queryset_for_user(actor).exclude(status__in=["DONE", "CANCELLED"]))
            | Q(
                finding_action__finding__in=scoped_findings(actor).exclude(program__status="ARCHIVED"),
                finding_action__status__in=["OPEN", "IN_PROGRESS"],
            )
        )
        .select_related("task__assignee", "finding_action__owner")[:100]
    )
    for action in treatment_action_rows(actions, actor):
        rows.append(
            {
                "title": action.label,
                "origin": _("Risk treatment"),
                "owner": action.assignee_label,
                "due": action.due_date,
                "url": action.link_url,
            }
        )
    return rows


def agreement_coverage(actor, period_start, period_end):
    if period_end <= period_start:
        return []
    # Agreements use inclusive local dates; observations/report windows use [start, end).
    first_day = timezone.localdate(period_start)
    last_day = timezone.localdate(period_end - timedelta(microseconds=1))
    agreements = list(
        visible(actor, ServiceAgreement).filter(
            approved_at__isnull=False, valid_from__lte=last_day, valid_until__gte=first_day
        )
    )
    # One query for the observations of every agreement; each is clipped to its window below.
    by_agreement = defaultdict(list)
    for observation in (
        visible(actor, ServiceObservation)
        .filter(agreement__in=agreements, period_start__lt=period_end, period_end__gt=period_start)
        .order_by("period_start")
    ):
        by_agreement[observation.agreement_id].append(observation)
    rows = []
    for agreement in agreements:
        start = max(
            period_start, timezone.make_aware(datetime.combine(agreement.valid_from, time.min))
        ).astimezone(UTC)
        end = min(
            period_end,
            timezone.make_aware(datetime.combine(agreement.valid_until + timedelta(days=1), time.min)),
        ).astimezone(UTC)
        if end <= start:
            continue
        observations = [
            item for item in by_agreement[agreement.pk] if item.period_start < end and item.period_end > start
        ]
        complete = [item for item in observations if item.quality == "COMPLETE"]
        covered = timedelta()
        covered_until = start
        for observation in complete:
            left, right = max(start, observation.period_start), min(end, observation.period_end)
            if right > max(left, covered_until):
                covered += right - max(left, covered_until)
                covered_until = right
        coverage_percent = ratio(covered.total_seconds(), (end - start).total_seconds())
        gaps = []
        if (
            agreement.supplier_availability is not None
            and agreement.supplier_availability < agreement.availability_target
        ):
            gaps.append("availability")
        if (
            agreement.supplier_response_minutes is not None
            and agreement.supplier_response_minutes > agreement.response_minutes
        ):
            gaps.append("response")
        if (
            agreement.supplier_resolution_minutes is not None
            and agreement.supplier_resolution_minutes > agreement.resolution_minutes
        ):
            gaps.append("resolution")
        rows.append(
            {
                "agreement": str(agreement.pk),
                "title": agreement.title,
                "period_start": period_start,
                "period_end": period_end,
                "quality": "COMPLETE"
                if covered == end - start and end > start
                else "INCOMPLETE"
                if observations
                else "NO_DATA",
                "coverage_percent": coverage_percent,
                "supplier_gaps": gaps,
            }
        )
    return rows
