import json
from datetime import timedelta
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import models
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from rest_framework.exceptions import ValidationError as APIValidationError

from core.list_filters import PAGE_SIZE, list_filter_context, search_filter
from core.localization import display_value, format_date
from core.models import AuditEvent, CapabilityCode
from core.navigation import navigation_read_required
from core.people import people
from core.permissions import has_action_capability
from core.review import record_transition
from governance.forms import StyledModelForm
from governance.management_views.common import _api_error_message, _limit_form_units
from governance.service_management_api import RESOURCES, related_queryset, serializer_for
from governance.services import service_management as services


def definition(kind):
    if kind not in RESOURCES:
        raise Http404
    return RESOURCES[kind]


def navigation(actor, service="", *, current_kind=None):
    suffix = f"?{urlencode({'service': service})}" if service else ""
    return [
        {
            "key": "overview",
            "active": current_kind is None,
            "label": _("Overview"),
            "url": reverse("management:service-management") + suffix,
        }
    ] + [
        {
            "key": key,
            "active": key == current_kind,
            "label": title,
            "url": reverse("management:service-management-list", args=[key]) + suffix,
        }
        for key, (model, title) in RESOURCES.items()
        if services.can_read(actor, model)
    ]


@navigation_read_required("service-management")
def overview(request):
    """Landing: results, breached service levels and the improvement queue, then every resource."""
    service = request.GET.get("service", "")
    tabs = navigation(request.user, service)
    if len(tabs) == 1:
        raise PermissionDenied
    from governance.models import Service
    from governance.service_management_models import ServiceObservation
    from governance.services.service_outcomes import improvement_queue, outcomes

    metrics = outcomes(request.user)
    observations = services.visible(request.user, ServiceObservation).filter(
        models.Q(availability__lt=models.F("agreement__availability_target"))
        | models.Q(response_minutes__gt=models.F("agreement__response_minutes"))
        | models.Q(resolution_minutes__gt=models.F("agreement__resolution_minutes"))
    )
    try:
        if service:
            observations = observations.filter(agreement__service_id=service)
        observations = list(observations.select_related("agreement__service").order_by("-period_end")[:10])
    except ValidationError:
        raise Http404 from None
    readable_services = set(
        related_queryset(request.user, Service)
        .filter(pk__in={item.agreement.service_id for item in observations})
        .values_list("pk", flat=True)
    )
    breaches = []
    for observation in observations:
        breached = observation.agreement.service
        breaches.append(
            {
                "service": breached,
                "service_url": reverse("management:service-detail", args=[breached.pk])
                if breached.pk in readable_services
                else "",
                "observation": observation,
                "url": reverse("management:service-management-detail", args=["observations", observation.pk]),
            }
        )
    return render(
        request,
        "management/service_management_overview.html",
        {
            "resource_navigation": tabs,
            "metrics": [(label, metrics[key]) for key, label in METRIC_LABELS.items()],
            "latest_measurement": metrics.get("latest_measurement"),
            "breaches": breaches,
            "improvement_queue": improvement_queue(request.user, service=service or None),
        },
    )


METRIC_LABELS = {
    "standard_percent": gettext_lazy("Standard changes (%)"),
    "change_failure_percent": gettext_lazy("Failed changes (%)"),
    "authorization_to_availability_hours": gettext_lazy("Authorization to availability (hours)"),
    "confirmed_incidents": gettext_lazy("Confirmed associated incidents"),
    "measurement_coverage_percent": gettext_lazy("Complete measurements (%)"),
    "agreement_compliance_percent": gettext_lazy("Service level compliance (%)"),
    "effective_improvements_percent": gettext_lazy("Effective improvements (%)"),
}

# Some related models have no explicit verbose name. Keep their form labels
# meaningful and extractable without changing model or API contracts.
SERVICE_FORM_LABELS = {
    "authority": gettext_lazy("Responsible authority"),
    "practice": gettext_lazy("Process practice"),
    "deployment": gettext_lazy("Deployment state"),
    "observed_version": gettext_lazy("Observed version"),
    "minimum_priority": gettext_lazy("Minimum priority"),
    "period_days": gettext_lazy("Observation period (days)"),
    "due_days": gettext_lazy("Improvement deadline (days)"),
}


@navigation_read_required("service-management")
def workspace(request, kind):
    model, title = definition(kind)
    if not services.can_read(request.user, model):
        service = request.GET.get("service", "")
        return redirect(
            reverse("management:service-management")
            + (f"?{urlencode({'service': service})}" if service else "")
        )
    rows = services.visible(request.user, model)
    query = request.GET.get("q", "").strip()
    if query:
        rows = rows.filter(title__icontains=query)
    service = request.GET.get("service", "")
    if service and any(f.name == "service" for f in model._meta.fields):
        try:
            rows = rows.filter(service_id=service)
        except ValidationError:
            raise Http404 from None
    page = Paginator(rows.select_related("unit", "owner"), PAGE_SIZE).get_page(request.GET.get("page"))
    can_create = kind not in {"operations", "reviews"} and has_action_capability(
        request.user, services.CAPABILITIES[model], "create"
    )

    from governance.services.service_outcomes import agreement_coverage

    coverage = (
        agreement_coverage(request.user, timezone.now() - timedelta(days=30), timezone.now())
        if kind == "agreements"
        else []
    )
    return render(
        request,
        "management/service_management_list.html",
        {
            "title": title,
            "kind": kind,
            "page": page,
            "query": query,
            "service_filter": service,
            "resource_navigation": navigation(request.user, service, current_kind=kind),
            "can_create": can_create,
            "coverage": coverage,
            **list_filter_context(
                clear_url=reverse("management:service-management-list", args=[kind])
                + (f"?{urlencode({'service': service})}" if service else ""),
                total=page.paginator.count,
                filter_id="service-record-filters",
                controls=[search_filter("q", _("Search"), query)],
                active_labels=[_("search: “{value0}”").format(value0=query) if query else None],
                hidden={"service": service},
            ),
        },
    )


class UnitOptionSelect(forms.Select):
    """A select whose options carry their units (data-units) for a picker that follows a unit field."""

    def __init__(self, units, attrs=None):
        super().__init__(attrs)
        self.units = units

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        option["attrs"]["data-units"] = " ".join(self.units.get(str(getattr(value, "value", value)), ()))
        return option


@login_required
def edit(request, kind, pk=None):
    model, title = definition(kind)
    obj = get_object_or_404(services.visible(request.user, model), pk=pk) if pk else None
    if not obj and kind in {"operations", "reviews"}:
        raise PermissionDenied
    if obj and (
        kind
        in {
            "reviews",
            "observations",
            "capacity-observations",
            "capability",
            "configuration-observations",
        }
        or (
            request.method == "POST"
            and (getattr(obj, "approved_at", None) or getattr(obj, "effective", False))
        )
    ):
        raise PermissionDenied
    if not has_action_capability(
        request.user,
        services.CAPABILITIES[model],
        "update" if obj else "create",
        **({"unit_id": str(obj.unit_id)} if obj else {}),
    ):
        raise PermissionDenied
    serializer_class = serializer_for(model)
    readonly = serializer_class.Meta.read_only_fields
    field_names = [f.name for f in model._meta.fields if f.editable and f.name not in readonly] + [
        f.name for f in model._meta.many_to_many
    ]
    widgets = {
        f.name: forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M")
        if isinstance(f, models.DateTimeField)
        else forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
        for f in model._meta.fields
        if isinstance(f, models.DateField) and f.name in field_names
    }
    form_class = forms.modelform_factory(model, form=StyledModelForm, fields=field_names, widgets=widgets)
    # A source record (an indicator in attention...) opens the form prefilled; scoping below still applies.
    initial = (
        {}
        if obj
        else {
            f.name: request.GET[f.name]
            for f in model._meta.fields
            if f.name in field_names and f.name in request.GET
        }
    )
    form = form_class(request.POST or None, instance=obj, initial=initial)
    for name, field in form.fields.items():
        field.label = SERVICE_FORM_LABELS.get(name, _(str(field.label)))
        if name == "enabled":
            # The generic hint describes integration synchronization, not these records.
            field.description = ""
        if hasattr(field, "queryset"):
            field.queryset = related_queryset(request.user, field.queryset.model)
            if field.queryset.model is get_user_model():
                from core.forms import picker_label

                # The record's current people stay offered, or an edit drops them.
                current = form.initial.get(name) if obj else None
                current = current if isinstance(current, (list, tuple)) else [current]
                field.queryset = people(field.queryset, [getattr(user, "pk", user) for user in current])
                field.label_from_instance = picker_label
            elif field.queryset.model._meta.label_lower == "compliance.testexecution":
                # The assessment queryset already enforces its own visibility rules.
                field.queryset = field.queryset.select_related(
                    "assessment__program_control__control", "assessment__campaign", "test"
                )

                def test_execution_label(execution):
                    assessment = execution.assessment
                    name = execution.test_snapshot.get("name") or (
                        execution.test.name if execution.test_id else _("Test")
                    )
                    return (
                        f"{assessment.program_control.control.code} · {assessment.campaign.name} · "
                        f"{name} · {str(execution.pk)[:8]}"
                    )

                field.label_from_instance = test_execution_label
            elif field.queryset.model._meta.label_lower == "governance.deploymentstate":
                from governance.release_models import TARGET_FIELDS, ItemVersion

                states = field.queryset
                visible_versions = set(
                    related_queryset(request.user, ItemVersion)
                    .filter(
                        models.Q(pk__in=states.values("installed_id"))
                        | models.Q(pk__in=states.values("available_id"))
                    )
                    .values_list("pk", flat=True)
                )
                field.queryset = states.select_related(
                    "target_environment",
                    "installed",
                    "available",
                    *(
                        f"{version}__{target}"
                        for version in ("installed", "available")
                        for target in TARGET_FIELDS
                    ),
                )

                def deployment_label(deployment, allowed=visible_versions):
                    version = next(
                        (
                            item
                            for item in (deployment.installed, deployment.available)
                            if item and item.pk in allowed
                        ),
                        None,
                    )
                    detail = str(version) if version else str(deployment.pk)[:8]
                    return f"{deployment.target_environment} · {detail}"

                field.label_from_instance = deployment_label
            elif field.queryset.model._meta.label_lower == "governance.continuityexercise":
                # Two exercises of a plan can fall on the same day: the type, the lead and the time the
                # result was recorded tell them apart, and the result says which one deviated
                # (R4-XCUT-03, R5-XCUT-02). A completed exercise is not edited, so its update is the result.
                from core.forms import person_label
                from core.localization import format_time

                field.queryset = field.queryset.select_related("plan", "exercise_type", "led_by")
                field.label_from_instance = lambda exercise: " · ".join(
                    [
                        str(exercise),
                        exercise.exercise_type.display_label,
                        exercise.get_outcome_display(),
                        person_label(exercise.led_by),
                    ]
                    + ([format_time(exercise.updated_at)] if exercise.outcome != "PLANNED" else [])
                )
    # Preserve existing foreign-key links outside the editor's read scope instead of silently wiping them.
    hidden_relations = set()
    if obj is not None:
        for model_field in model._meta.fields:
            if (
                isinstance(model_field, models.ForeignKey)
                and model_field.name in form.fields
                and model_field.name not in {"unit", "owner"}
            ):
                current_pk = getattr(obj, model_field.attname)
                if (
                    current_pk is not None
                    and not form.fields[model_field.name].queryset.filter(pk=current_pk).exists()
                ):
                    hidden_relations.add(model_field.name)
                    form.initial[model_field.name] = None
                    form.fields[model_field.name].disabled = True
                    form.fields[model_field.name].required = False
                    form.fields[model_field.name].help_text = _(
                        "You cannot read this linked record, so it stays linked and cannot be changed here."
                    )
    # The unit owns the record, so offer only units where the action is allowed.
    _limit_form_units(form, request.user, services.CAPABILITIES[model], action="update" if obj else "create")
    if kind == "improvements" and "owner" in form.fields:
        from work.permissions import eligible_users

        # The owner treats the improvement as a task: offer who can execute tasks in any unit the form
        # allows, and keep the current owner of an existing record. Each person names the units they may
        # own it in, so the picker follows the unit chosen before saving (XCUT-10) without emptying
        # itself or hiding who another unit needs; the save refuses an owner who cannot act in the chosen
        # unit. ponytail: one query per offered unit; one grouped query if forms offer many.
        units = form.fields["unit"].queryset
        owner_units = {str(obj.owner_id): [str(obj.unit_id)]} if obj else {}
        for unit_id in units.values_list("pk", flat=True):
            for pk in eligible_users(
                {unit_id}, capability=CapabilityCode.TASKS_MANAGE, action="execute"
            ).values_list("pk", flat=True):
                owner_units.setdefault(str(pk), []).append(str(unit_id))
        form.fields["owner"].widget = UnitOptionSelect(
            owner_units, attrs={**form.fields["owner"].widget.attrs, "data-follows": "unit"}
        )
        form.fields["owner"].queryset = eligible_users(
            units,
            capability=CapabilityCode.TASKS_MANAGE,
            action="execute",
            include=[obj.owner_id] if obj else [],
        )
        base_clean = form.clean

        def clean():
            cleaned = base_clean()
            owner, unit = form.cleaned_data.get("owner"), form.cleaned_data.get("unit")
            if owner and unit and str(unit.pk) not in owner_units.get(str(owner.pk), ()):
                from core.forms import person_label

                form.add_error(
                    "owner",
                    _("%(person)s cannot execute tasks in %(unit)s, so cannot own an improvement there.")
                    % {"person": person_label(owner), "unit": unit},
                )
            return cleaned

        form.clean = clean
    if kind == "improvements" and "change" in form.fields:
        # A rejected or withdrawn change carries nothing out; the record's own change stays (XCUT-11).
        form.fields["change"].queryset = form.fields["change"].queryset.filter(
            ~models.Q(status__in=["REJECTED", "CANCELLED"]) | models.Q(pk=getattr(obj, "change_id", None))
        )
    form_warning = None
    if kind == "improvements" and "continuity_exercise" in form.fields:
        # A deviating exercise opens its improvement with its result: before a second one is created for
        # it, the form names the one it has and links it (R4-XCUT-03).
        existing = {}
        for row in (
            services.visible_or_owned(request.user, model)
            .filter(continuity_exercise__in=form.fields["continuity_exercise"].queryset)
            .exclude(pk=getattr(obj, "pk", None))
            .order_by("created_at")
        ):
            existing.setdefault(str(row.continuity_exercise_id), row)
        warnings = {
            key: {
                "text": _("This exercise already has improvement %(title)s.") % {"title": row.title},
                "url": reverse("management:service-management-detail", args=["improvements", row.pk]),
                "link": _("Open the improvement"),
            }
            for key, row in existing.items()
        }
        form.fields["continuity_exercise"].widget.attrs["data-option-warnings"] = json.dumps(warnings)
        chosen = str(form["continuity_exercise"].value() or "")
        if chosen in warnings and chosen != str(getattr(obj, "continuity_exercise_id", "") or ""):
            form_warning = warnings[chosen]
    # Prefill only records the user may pick here, or the form would refuse its own defaults.
    for name, value in initial.items():
        queryset = getattr(form.fields[name], "queryset", None)
        try:
            allowed = queryset is None or queryset.filter(pk=value).exists()
        except (ValidationError, ValueError):
            allowed = False
        if not allowed:
            form.initial.pop(name)
    if request.method == "POST" and form.is_valid():
        data = {
            name: [str(v.pk) for v in value]
            if isinstance(value, models.QuerySet)
            else str(value.pk)
            if isinstance(value, models.Model)
            else value
            for name, value in form.cleaned_data.items()
            if name not in hidden_relations
        }
        serializer = serializer_class(
            obj, data=data, partial=bool(hidden_relations), context={"request": request}
        )
        try:
            serializer.is_valid(raise_exception=True)
            record = serializer.save()
            record_transition(record, request.user, "UPDATE" if obj else "CREATE")
            messages.success(request, _("Record saved."))
            return redirect("management:service-management-detail", kind=kind, pk=record.pk)
        except (ValidationError, APIValidationError) as exc:
            form.add_error(None, _api_error_message(exc))
    return render(
        request,
        "management/form.html",
        {
            "title": title,
            "form": form,
            "form_warning": form_warning and form_warning["text"],
            "form_warning_link": form_warning and {"url": form_warning["url"], "label": form_warning["link"]},
            "cancel_url": reverse("management:service-management-list", args=[kind]),
        },
    )


@login_required
def detail(request, kind, pk):
    model, title = definition(kind)
    obj = get_object_or_404(services.visible_or_owned(request.user, model), pk=pk)
    actions = []
    if kind in {"policies", "agreements"}:
        # Neither the owner nor whoever asked for the approval approves a revision.
        independent = request.user.pk not in (
            {obj.owner_id} if kind == "policies" else {obj.owner_id, *services.agreement_submitter_ids(obj)}
        )
        actions = (
            ([("approve", _("Approve revision"))] if independent else [])
            if not obj.approved_at
            else [("revoke", _("Revoke policy"))]
            if kind == "policies" and not obj.revoked_at
            else []
        )
    if kind == "agreements" and obj.approved_at and obj.contract_id:
        actions.append(("prepare-contract-review", _("Prepare monitoring record")))
    # The owner never verifies their own improvement.
    if (kind == "improvements" and obj.awaiting_verification and obj.owner_id != request.user.pk) or (
        kind == "reviews" and not obj.verified_at
    ):
        actions = [("verify", _("Verify effectiveness"))]
    if kind == "improvements" and not obj.task_id and obj.effective is not True:
        actions.append(("create-task", _("Create execution task")))
    # The owner treats the improvement: start it, then record the action taken for verification.
    owner_actions = []
    if kind == "improvements" and obj.owner_id == request.user.pk and obj.effective is not True:
        if not obj.started_at:
            owner_actions.append(("start", _("Start treatment")))
        if not obj.awaiting_verification:
            owner_actions.append(("record-action", _("Record the action taken")))
    if kind == "operations" and obj.stage_id and not obj.correlation_confirmed:
        actions = [("correlate", _("Confirm incident association"))]
    allowed = []
    for key, label in actions:
        try:
            if key == "prepare-contract-review":
                services.require(request.user, obj, "read")
                if not has_action_capability(
                    request.user,
                    CapabilityCode.CONTRACTS_INSPECT,
                    "create",
                    unit_id=str(obj.unit_id),
                ):
                    raise PermissionDenied
            else:
                services.require(
                    request.user,
                    obj,
                    "review"
                    if key == "verify"
                    else "update"
                    if key in {"correlate", "create-task"}
                    else "approve",
                )
            allowed.append((key, label))
        except PermissionDenied:
            pass
    allowed = owner_actions + allowed
    posted_action = request.POST.get("operation") if request.method == "POST" else None
    needs_review_fields = (
        posted_action in {"verify", "revoke", "correlate", "prepare-contract-review", "record-action"}
        if request.method == "POST"
        else any(
            key in {"verify", "revoke", "correlate", "prepare-contract-review"} for key, label in allowed
        )
    )
    action_form = forms.Form(request.POST or None)
    action_form.fields["notes"] = forms.CharField(
        label=_("Action taken") if owner_actions else _("Reason and evidence"),
        widget=forms.Textarea(attrs={"rows": 3, "class": "ui-input"}),
    )
    if kind == "improvements" and "verify" in dict(allowed):
        action_form.fields["effective"] = forms.ChoiceField(
            label=_("Result"),
            choices=[("true", _("Effective")), ("false", _("Further improvement required"))],
            required=(posted_action == "verify") if request.method == "POST" else True,
        )
    if kind == "agreements" and "prepare-contract-review" in dict(allowed):
        from governance.models import AcceptanceRecommendation

        action_form.fields["reference_month"] = forms.DateField(
            label=_("Reference month"), widget=forms.DateInput(attrs={"type": "date"})
        )
        action_form.fields["gross_amount"] = forms.DecimalField(
            label=_("Gross value of the period"), max_digits=20, decimal_places=4, min_value=0
        )
        action_form.fields["recommendation"] = forms.ChoiceField(
            label=_("Recommendation for acceptance"), choices=AcceptanceRecommendation.choices
        )
    action_form.fields["notes"].required = needs_review_fields
    for field in action_form.fields.values():
        field.widget.attrs.setdefault("class", "ui-input")
    if request.method == "POST":
        action = request.POST.get("operation")
        if action not in dict(allowed):
            raise PermissionDenied
        if action_form.is_valid():
            try:
                if action == "prepare-contract-review":
                    review = services.prepare_contract_review(
                        actor=request.user, agreement=obj, **action_form.cleaned_data
                    )
                    return redirect(
                        "management:contract-review-edit", pk=review.contract_id, review_pk=review.pk
                    )
                elif action == "create-task":
                    services.create_improvement_task(actor=request.user, record=obj)
                    done = _("Execution task created.")
                elif action == "start":
                    services.start_treatment(actor=request.user, record=obj)
                    done = _("Treatment started.")
                elif action == "record-action":
                    services.record_improvement_action(
                        actor=request.user, record=obj, notes=action_form.cleaned_data["notes"]
                    )
                    done = _("Action recorded.")
                elif action == "approve":
                    services.approve_record(actor=request.user, record=obj)
                    done = _("Revision approved.")
                elif action == "revoke":
                    services.revoke_policy(
                        actor=request.user, record=obj, notes=action_form.cleaned_data["notes"]
                    )
                    done = _("Policy revoked.")
                elif action == "correlate":
                    from integrations.operations import confirm_correlation

                    confirm_correlation(
                        actor=request.user, record=obj, notes=action_form.cleaned_data["notes"]
                    )
                    done = _("Incident association confirmed.")
                else:
                    effective = action_form.cleaned_data.get("effective", "true") == "true"
                    services.verify_record(
                        actor=request.user,
                        record=obj,
                        notes=action_form.cleaned_data["notes"],
                        effective=effective,
                    )
                    done = (
                        _("Review completed.")
                        if kind == "reviews"
                        else _("Effectiveness verified.")
                        if effective
                        else _("Verified: further improvement required.")
                    )
                messages.success(request, done)
                return redirect(request.path)
            except ValidationError as exc:
                action_form.add_error(None, exc)

    history = list(
        AuditEvent.objects.filter(object_type=obj._meta.label_lower, object_id=str(obj.pk)).order_by(
            "-occurred_at"
        )[:30]
    )
    # A workflow step names what its save did: drop the generic created/updated row of the same
    # request beside it, or every step reads twice (R3-XCUT-10).
    steps = {
        event.request_id for event in history if event.request_id and event.action.startswith("WORKFLOW_")
    }
    history = [
        event for event in history if not (event.action in {"CREATE", "UPDATE"} and event.request_id in steps)
    ]
    relation_routes = {
        "governance.service": "service-detail",
        "governance.itprocess": "process-detail",
        "work.project": "project-detail",
        "work.task": "task-detail",
        "governance.performanceindicator": "indicator-detail",
        "governance.changeassessment": "change-detail",
        "governance.contract": "contract-detail",
    }
    fields, narrative = [], []
    if kind == "observations" and obj.measurement_pending:
        fields.append(
            (
                _("Indicator measurement"),
                _("This observation requires reconciliation with the existing indicator measurement."),
                "",
            )
        )
    for field in model._meta.fields:
        if field.name in {"id", "source_key", "digest", "observation_digest"}:
            continue
        value = getattr(obj, field.name)
        if value is None or value == "":
            continue
        if (
            isinstance(value, models.Model)
            and not related_queryset(request.user, type(value)).filter(pk=value.pk).exists()
        ):
            value = _("Restricted record")
        url = ""
        if isinstance(value, models.Model):
            resource = next(
                (key for key, (related_model, title) in RESOURCES.items() if related_model is type(value)),
                None,
            )
            if resource:
                url = reverse("management:service-management-detail", args=[resource, value.pk])
            elif value._meta.label_lower in relation_routes:
                url = reverse("management:" + relation_routes[value._meta.label_lower], args=[value.pk])
        # Long texts lead the main column; the short facts go to the summary rail.
        (narrative if isinstance(field, models.TextField) else fields).append(
            (
                _(str(field.verbose_name).capitalize()),
                display_value(field, value),
                url,
            )
        )
    for field in model._meta.many_to_many:
        values = getattr(obj, field.name).filter(pk__in=related_queryset(request.user, field.related_model))
        fields.append((field.verbose_name, ", ".join(str(value) for value in values), ""))
    if kind == "capacity-metrics":
        latest = obj.observations.order_by("-measured_at").first()
        if latest:
            fields.append(
                (_("Latest utilization (%)"), f"{latest.utilization} ({format_date(latest.measured_at)})", "")
            )
        reached = services.forecast_capacity(obj)
        fields.append(
            (_("Warning threshold forecast"), format_date(reached) if reached else _("No rising trend"), "")
        )
    operational_context = None
    if kind == "operations":
        operational_context = serializer_for(model)(obj, context={"request": request}).data
    unit_id = str(obj.unit_id or "")
    can_edit = (
        kind
        not in {
            "reviews",
            "observations",
            "capacity-observations",
            "capability",
            "configuration-observations",
        }
        and not getattr(obj, "approved_at", None)
        and not getattr(obj, "effective", False)
        and has_action_capability(request.user, services.CAPABILITIES[model], "update", unit_id=unit_id)
    )
    from governance.models import PlanningResultReview
    from governance.services.planning_value import visible as visible_value

    demand = refer = None
    if kind == "improvements":
        from governance.services.planning_access import visible_demands
        from governance.services.planning_value import can_refer

        demand = visible_demands(request.user).filter(source_improvement=obj).first()
        refer = not demand and can_refer(request.user, obj, "source_improvement")
    next_action = _next_action(request.user, kind, obj)

    return render(
        request,
        "management/service_management_detail.html",
        {
            "title": title,
            "record": obj,
            "history": history,
            "result_reviews": visible_value(request.user, PlanningResultReview).filter(benefit=obj)
            if kind == "benefits"
            else [],
            "operational_context": operational_context,
            "can_create_change": kind == "operations"
            and obj.kind in {"PROBLEM", "REQUEST"}
            and not obj.change_id
            and has_action_capability(request.user, CapabilityCode.CHANGES_MANAGE, "create", unit_id=unit_id)
            and has_action_capability(
                request.user, CapabilityCode.SERVICES_MANAGE, "update", unit_id=unit_id
            ),
            "kind": kind,
            "fields": fields,
            "narrative": narrative,
            "demand": demand,
            "can_refer": refer,
            "next_action": next_action,
            "actions": allowed,
            "form": action_form,
            "can_edit": can_edit,
            # An owner may reach their own improvement without reading the list.
            "can_list": services.can_read(request.user, model),
            "resource_navigation": navigation(request.user, current_kind=kind),
        },
    )


def _next_action(user, kind, record):
    """Who takes the next step of a policy, agreement, review, improvement or operational correlation."""
    from core.forms import person_label
    from core.people import people

    if kind == "policies" and not record.approved_at and not record.revoked_at:
        deciders = services.next_actors(record, CapabilityCode.CHANGES_REVIEW, "approve", record.owner_id)
        step, action, responsible = 2, _("Approve the policy revision"), deciders
        steps = [_("Draft"), _("Awaiting approval"), _("Approved")]
    elif kind == "agreements" and not record.approved_at:
        deciders = services.next_actors(
            record,
            CapabilityCode.GOVERNANCE_MANAGE,
            "approve",
            record.owner_id,
            *services.agreement_submitter_ids(record),
        )
        step, action, responsible = 2, _("Approve the agreement revision"), deciders
        steps = [_("Draft"), _("Awaiting approval"), _("Approved")]
    elif kind == "reviews" and not record.verified_at:
        steps = [_("Change execution"), _("Post-change review"), _("Verified")]
        if record.change.status in {"IMPLEMENTED", "FAILED", "CANCELLED"}:
            verifiers = services.next_actors(record, CapabilityCode.CHANGES_REVIEW, "review", record.owner_id)
            step, action, responsible = 2, _("Verify effectiveness"), verifiers
        else:
            step, action, responsible = (
                1,
                _("Complete the change before its post-change review"),
                get_user_model().objects.filter(pk=record.change.owner_id),
            )
    elif kind == "improvements" and record.effective is not True:
        owner = get_user_model().objects.filter(pk=record.owner_id)
        steps = [_("Start treatment"), _("Record the action taken"), _("Verify effectiveness")]
        if record.awaiting_verification:
            verifiers = services.next_actors(
                record, CapabilityCode.GOVERNANCE_MANAGE, "review", record.owner_id
            )
            step, action, responsible = 3, _("Verify effectiveness"), verifiers
        elif record.started_at:
            step, action, responsible = 2, _("Record the action taken"), owner
        else:
            step, action, responsible = 1, _("Start treatment"), owner
    elif kind == "operations" and record.stage_id and not record.correlation_confirmed:
        operators = services.next_actors(record, CapabilityCode.SERVICES_MANAGE, "update")
        step, action, responsible = 1, _("Confirm incident association"), operators
        steps = [_("Candidate correlation"), _("Confirmed")]
    else:
        return None
    responsible = list(people(responsible))
    return {
        "step": step,
        "steps": steps,
        "action": action,
        "can_act": any(person.pk == user.pk for person in responsible),
        "responsible": ", ".join(person_label(person) for person in responsible),
    }
