from __future__ import annotations

from uuid import UUID

from django import forms
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.urls import reverse
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from compliance.models import (
    AssessmentCampaign,
    AssessmentMethod,
    AssessmentState,
    BaselineDirectControl,
    BaselineRevision,
    BaselineState,
    ComplianceFinding,
    ComplianceProgram,
    ComplianceReport,
    ConformityResult,
    ControlAssessment,
    ControlException,
    ControlResponsibility,
    ControlTest,
    DiligenceArtifactDirection,
    EvidenceArtifact,
    ExecutionMode,
    ExternalAuditDiligence,
    ExternalAuditDiligenceArtifact,
    ExternalAuditDiligenceExtension,
    ExternalAuditDiligenceStatus,
    ExternalAuditEngagement,
    ExternalAuditReport,
    FindingAction,
    FindingDeadlineExtension,
    FindingDeadlineKind,
    FindingResponseStatus,
    FindingRetest,
    FindingSeverity,
    ObjectiveResult,
    ProgramControl,
    ProgramStatus,
    ReportFormat,
    RequirementClass,
    SCFCatalogRelease,
    SCFDomain,
    SCFReferenceSource,
    TestExecution,
)
from compliance.permissions import can_execute_program, can_review_program
from core.forms import label_blank_choice, picker_label
from core.holder_forms import (
    VISIBILITY_FIELDS,
    VISIBILITY_SECTION,
    HolderFormMixin,
    add_visibility,
    clean_visibility,
    holderize,
)
from core.holders import holder_label
from core.models import CapabilityCode, Holder, OrganizationUnit
from core.people import people
from core.review import reviewer_queryset
from governance.models import (
    GovernanceRisk,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
    RiskStatus,
)
from work.permissions import eligible_users


def _active_users_for_program(program, capability, action="read", *, inherit=True, include=()):
    """People the model's clean() accepts as responsible in the program unit."""
    return eligible_users(
        {program.unit_id}, capability=capability, action=action, inherit=inherit, include=include
    )


def _change(instance) -> str:
    return "create" if instance._state.adding else "update"


class ComplianceStyledForm(HolderFormMixin, forms.ModelForm):
    def _save_m2m(self):
        from governance.services.portfolio import preserve_hidden_portfolio_links

        names = ("products", "applications", "configuration_items", "services", "processes", "contracts")
        preserve_hidden_portfolio_links(
            self.instance,
            self.cleaned_data,
            {name: self.fields[name].queryset for name in names if name in self.fields},
        )
        super()._save_m2m()

    field_labels = {
        "active": gettext_lazy("Active"),
        "actual_maturity": gettext_lazy("Current maturity (0–5)"),
        "baseline": gettext_lazy("Control baseline"),
        "state": gettext_lazy("Status"),
        "status": gettext_lazy("Status"),
        "cadence": gettext_lazy("Cadence"),
        "classification": gettext_lazy("MCR/DSR classification"),
        "compensating_controls": gettext_lazy("Compensatory controls"),
        "control": gettext_lazy("SCF control"),
        "controls": gettext_lazy("Related SCF controls"),
        "contracts": gettext_lazy("Related contracts"),
        "code": gettext_lazy("Code"),
        "default_executor": gettext_lazy("Default assessor"),
        "description": gettext_lazy("Description"),
        "due_date": gettext_lazy("Deadline"),
        "ends_on": gettext_lazy("End of validity"),
        "erl_code": gettext_lazy("Reference ERL"),
        "execution_mode": gettext_lazy("Execution mode"),
        "expected_result": gettext_lazy("Expected result"),
        "implementation_guidance": gettext_lazy("Local implementation guidance"),
        "local_title": gettext_lazy("Local title"),
        "maturity": gettext_lazy("Maturity"),
        "name": gettext_lazy("Name"),
        "notes": gettext_lazy("Notes"),
        "objective": gettext_lazy("Test objective"),
        "owner": gettext_lazy("Owner"),
        "parent": gettext_lazy("Organizational program"),
        "parent_revision": gettext_lazy("Organizational review"),
        "processes": gettext_lazy("Related processes"),
        "procedure": gettext_lazy("Procedure"),
        "rationale": gettext_lazy("Justification of inclusion"),
        "reference": gettext_lazy("Reference"),
        "release": gettext_lazy("SCF catalog version"),
        "result": gettext_lazy("Result"),
        "reviewer": gettext_lazy("Second-line reviewer"),
        "services": gettext_lazy("Related services"),
        "severity": gettext_lazy("Severity"),
        "shared_with_descendants": gettext_lazy("Share with descending units"),
        "sort_order": gettext_lazy("Order"),
        "source": gettext_lazy("External source or SCF profile"),
        "starts_on": gettext_lazy("Start of validity"),
        "target_maturity": gettext_lazy("Target maturity (0–5)"),
        "title": gettext_lazy("Title"),
        "unit": gettext_lazy("Unit"),
        "url": gettext_lazy("URL"),
        "valid_until": gettext_lazy("Validity"),
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            field.label = self.field_labels.get(name, field.label)
            label_blank_choice(field)
            if isinstance(field.widget, forms.DateInput) and field.widget.input_type in {"text", "date"}:
                field.widget.input_type = "date"
                field.widget.format = "%Y-%m-%d"
            if isinstance(field.widget, forms.Textarea) and str(field.widget.attrs.get("rows")) == "10":
                field.widget.attrs["rows"] = 4
            if isinstance(field.widget, (forms.CheckboxSelectMultiple, forms.RadioSelect)):
                pass
            elif isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs.setdefault("class", "ui-choice")
            elif isinstance(field.widget, (forms.Select, forms.SelectMultiple)):
                field.widget.attrs.setdefault("class", "ui-select")
            else:
                field.widget.attrs.setdefault("class", "ui-input")
            if isinstance(field, (forms.ModelChoiceField, forms.ModelMultipleChoiceField)):
                current_id = getattr(self.instance, f"{name}_id", None) if self.instance else None
                if field.queryset.model is get_user_model():
                    # The record's current people (FK value or M2M members) stay offered, or an edit drops them.
                    current = [current_id]
                    if isinstance(field, forms.ModelMultipleChoiceField):
                        current += [getattr(user, "pk", user) for user in self.initial.get(name) or ()]
                    field.queryset = people(
                        field.queryset.filter(Q(is_active=True, is_superuser=False) | Q(pk__in=current)),
                        current,
                    ).order_by("first_name", "last_name", "username")
                    field.label_from_instance = picker_label
                elif field.queryset.model is OrganizationUnit:
                    field.queryset = field.queryset.filter(Q(active=True) | Q(pk=current_id))


class ProgramForm(ComplianceStyledForm):
    layout_sections = (
        {"title": gettext_lazy("Identification"), "fields": ("code", "name", "description")},
        {"title": gettext_lazy("Scope"), "fields": ("unit", "parent")},
    )
    field_presentation = {
        "code": {"size": "medium"},
        "name": {"size": "wide"},
        "parent": {"required_when": "unit"},
    }

    class Meta:
        model = ComplianceProgram
        fields = ["code", "name", "description", "unit", "parent"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Unit programs adopt an active organizational revision (create_next_baseline); the current
        # parent stays so an existing program still saves.
        adoptable = (
            ComplianceProgram.objects.filter(unit=None, baselines__state=BaselineState.ACTIVE)
            .exclude(status=ProgramStatus.ARCHIVED)
            .values("pk")
        )
        self.fields["parent"].queryset = ComplianceProgram.objects.filter(
            Q(pk__in=adoptable) | Q(pk=self.instance.parent_id)
        )


class _SCFReleaseChoiceField(forms.ModelChoiceField):
    def __init__(self, *args, active_release_id=None, **kwargs):
        self.active_release_id = active_release_id
        super().__init__(*args, **kwargs)

    def label_from_instance(self, obj):
        base = str(obj)
        if not obj.is_builtin:
            return base
        if self.active_release_id and obj.pk == self.active_release_id:
            return f"{base} ({gettext('Current')})"
        if self.active_release_id:
            return f"{base} ({gettext('Historical')})"
        return base


class BaselineCreateForm(forms.Form):
    release = _SCFReleaseChoiceField(
        label=gettext_lazy("SCF catalog version"), queryset=SCFCatalogRelease.objects.none()
    )
    parent_revision = forms.ModelChoiceField(
        label=gettext_lazy("Organizational review"), queryset=BaselineRevision.objects.none(), required=False
    )
    notes = forms.CharField(label=gettext_lazy("Notes"), widget=forms.Textarea, required=False)

    def __init__(self, *args, program=None, **kwargs):
        super().__init__(*args, **kwargs)
        from compliance.services.scf_loader import active_scf_release

        self.program = program
        active_release = active_scf_release()
        self.fields["release"].active_release_id = active_release.pk if active_release else None
        self.fields["release"].queryset = SCFCatalogRelease.objects.all()
        self.fields["release"].widget.attrs["class"] = "ui-select"
        self.fields["parent_revision"].widget.attrs["class"] = "ui-select"
        self.fields["notes"].widget.attrs["class"] = "ui-input"
        if program and program.parent_id:
            self.fields["parent_revision"].queryset = program.parent.baselines.filter(state="ACTIVE")
            if program.parent.current_baseline_id:
                self.fields["parent_revision"].initial = program.parent.current_baseline_id
                self.fields["release"].initial = program.parent.current_baseline.release_id
        else:
            self.fields.pop("parent_revision")
            if active_release is not None and not self.initial.get("release"):
                self.fields["release"].initial = active_release.pk

    def clean(self):
        data = super().clean()
        parent = data.get("parent_revision")
        release = data.get("release")
        if parent and release and parent.release_id != release.pk:
            self.add_error("release", gettext("The version should be the same as the organizational review."))
        return data


class BaselineRequirementForm(forms.Form):
    source_revision = forms.ModelChoiceField(
        label=gettext_lazy("Approved standard"),
        queryset=GuidingDocumentRevision.objects.none(),
    )
    classification = forms.ChoiceField(label=gettext_lazy("Class"), choices=RequirementClass.choices)
    rationale = forms.CharField(
        label=gettext_lazy("Reason"),
        widget=forms.Textarea(attrs={"rows": 3}),
        required=False,
    )

    def __init__(self, *args, baseline=None, **kwargs):
        super().__init__(*args, **kwargs)
        if baseline:
            self.fields["source_revision"].queryset = (
                GuidingDocumentRevision.objects.filter(
                    state=GuidingDocumentRevisionState.APPROVED,
                    catalog_release=baseline.release,
                )
                .exclude(document__kind=GuidingDocumentKind.INSTITUTIONAL_PLAN)
                .filter(Q(document__unit=None) | Q(document__unit=baseline.program.unit))
                .select_related("document")
            )
        for field in self.fields.values():
            field.widget.attrs.setdefault("class", "ui-select")
        self.fields["rationale"].widget.attrs["class"] = "ui-input"

    def clean(self):
        data = super().clean()
        revision = data.get("source_revision")
        if (
            revision
            and revision.document.kind
            in {GuidingDocumentKind.LAW, GuidingDocumentKind.REGULATION, GuidingDocumentKind.CONTRACTUAL}
            and data.get("classification") != RequirementClass.MCR
        ):
            self.add_error(
                "classification", gettext("External obligations included in the baseline must be MCR.")
            )
        return data


def _valid_uuids(values) -> list[str]:
    valid = []
    for value in values:
        try:
            valid.append(str(UUID(str(value).strip())))
        except (TypeError, ValueError, AttributeError):
            continue
    return valid


class DirectControlForm(ComplianceStyledForm):
    class Meta:
        model = BaselineDirectControl
        fields = ["control", "rationale"]

    def __init__(self, *args, baseline=None, **kwargs):
        super().__init__(*args, **kwargs)
        if baseline:
            self.instance.baseline = baseline
            self.fields["control"].queryset = baseline.release.controls.filter(deprecated=False)
            selected_id = self.data.get(self.add_prefix("control")) if self.is_bound else None
            selected_ids = _valid_uuids([selected_id]) if selected_id else []
            selected_items = (
                baseline.release.controls.filter(pk__in=selected_ids).select_related("domain")
                if selected_ids
                else baseline.release.controls.none()
            )
            self.control_picker = {
                "field_name": "control",
                "search_url": (f"{reverse('management:control-search')}?release={baseline.release_id}"),
                "selected_items": [
                    {
                        "id": str(item.pk),
                        "code": item.code,
                        "title": item.title,
                        "domain": item.domain.name,
                    }
                    for item in selected_items
                ],
                "release_field_id": "",
                "multiple": False,
                "help": gettext("Search the SCF catalog of the baseline and choose a control."),
            }


class ControlResponsibilityForm(ComplianceStyledForm):
    class Meta:
        model = ControlResponsibility
        fields = ["user", "responsibility"]

    def __init__(self, *args, program_control=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.program_control = program_control
        self.instance.program_control = program_control
        # Exact unit, as ControlResponsibility.clean() and the baseline readiness check.
        self.fields["user"].queryset = _active_users_for_program(
            program_control.baseline.program, CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, inherit=False
        )


class ProgramControlForm(ComplianceStyledForm):
    layout_sections = (
        {
            "title": gettext_lazy("Responsibility and execution"),
            "fields": (
                "owner",
                "default_reviewer",
                "execution_mode",
                "cadence",
                "next_due",
                "target_maturity",
            ),
        },
        {"title": gettext_lazy("Local guidance"), "fields": ("local_title", "implementation_guidance")},
        {
            "title": gettext_lazy("Related information"),
            "fields": (
                "services",
                "products",
                "applications",
                "configuration_items",
                "processes",
                "contracts",
            ),
            "secondary": True,
        },
    )

    class Meta:
        model = ProgramControl
        fields = [
            "owner",
            "default_reviewer",
            "target_maturity",
            "cadence",
            "execution_mode",
            "local_title",
            "implementation_guidance",
            "services",
            "products",
            "applications",
            "configuration_items",
            "processes",
            "contracts",
            "next_due",
        ]
        widgets = {"next_due": forms.DateInput(attrs={"type": "date"})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        unit_id = self.instance.baseline.program.unit_id
        self.fields["owner"].queryset = _active_users_for_program(
            self.instance.baseline.program,
            CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
            _change(self.instance),
            include=[self.instance.owner_id],
        )
        reviewer_qs = reviewer_queryset(
            roles=(CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,),
            unit_id=unit_id,
        )
        if self.instance.default_reviewer_id:
            # Show the saved selection even if its reviewer has since lost eligibility.
            reviewer_qs = get_user_model().objects.filter(
                Q(pk__in=reviewer_qs.order_by().values("pk")) | Q(pk=self.instance.default_reviewer_id)
            )
        self.fields["default_reviewer"].queryset = reviewer_qs.order_by("username")
        if unit_id:
            for field in ("products", "applications", "configuration_items"):
                self.fields[field].queryset = self.fields[field].queryset.filter(unit_id=unit_id)
            self.fields["services"].queryset = self.fields["services"].queryset.filter(unit_id=unit_id)
            self.fields["processes"].queryset = self.fields["processes"].queryset.filter(unit_id=unit_id)
            self.fields["contracts"].queryset = self.fields["contracts"].queryset.filter(unit_id=unit_id)
        for name in (
            "owner",
            "default_reviewer",
            "services",
            "products",
            "applications",
            "configuration_items",
            "processes",
            "contracts",
        ):
            self.fields[name].widget.attrs["data-searchable"] = "true"
            if isinstance(self.fields[name].widget, forms.SelectMultiple):
                self.fields[name].widget.attrs["size"] = 6
                self.fields[name].help_text = gettext(
                    "Search by code or name. Selected items stay visible while you search. "
                    "Use Ctrl (Command on Mac) to select more than one item."
                )
        from governance.services.portfolio import hide_retired_choices

        hide_retired_choices(self)
        unit = str(unit_id or "")
        holderize(
            self,
            "owner",
            grant=(CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, _change(self.instance), unit),
            head_users=_active_users_for_program(
                self.instance.baseline.program, CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "execute"
            ),
        )
        holderize(
            self,
            "default_reviewer",
            grant=(CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "review", unit),
            head_users=reviewer_qs,
        )


class BaselineDefaultsForm(forms.Form):
    owner = forms.ModelChoiceField(
        label=gettext_lazy("Default person responsible"),
        queryset=get_user_model().objects.filter(is_active=True, is_superuser=False),
    )
    target_maturity = forms.IntegerField(
        label=gettext_lazy("Standard target maturity"), min_value=0, max_value=5
    )
    execution_mode = forms.ChoiceField(
        label=gettext_lazy("Execution mode"),
        required=False,
        choices=[("", gettext_lazy("Keep current"))]
        + list(ProgramControl._meta.get_field("execution_mode").choices),
        help_text=gettext_lazy(
            "Every control already has a mode, so it only changes when “Only fill fields that are still "
            "unset” is unchecked."
        ),
    )
    cadence = forms.ChoiceField(
        label=gettext_lazy("Cadence (optional)"),
        required=False,
        choices=[("", gettext_lazy("Keep cadence imported"))]
        + list(ProgramControl._meta.get_field("cadence").choices),
    )
    domains = forms.ModelMultipleChoiceField(
        label=gettext_lazy("Restrict to domains (optional)"),
        queryset=SCFDomain.objects.none(),
        required=False,
    )
    only_unset = forms.BooleanField(
        label=gettext_lazy("Only fill fields that are still unset"),
        required=False,
        initial=True,
    )

    def __init__(self, *args, baseline=None, **kwargs):
        super().__init__(*args, **kwargs)
        if baseline:
            self.fields["owner"].queryset = _active_users_for_program(
                baseline.program, CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "update"
            )
            self.fields["owner"].label_from_instance = picker_label
            self.fields["domains"].queryset = baseline.release.domains.all()
            holderize(
                self,
                "owner",
                grant=(
                    CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
                    "update",
                    str(baseline.program.unit_id or ""),
                ),
            )
            self.fields["owner"].widget.attrs.update({"class": "ui-select", "data-searchable": "true"})


class BaselineScheduleForm(forms.Form):
    first_due = forms.DateField(
        label=gettext_lazy("First assessments due on"),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    spread_days = forms.IntegerField(
        label=gettext_lazy("Spread over (days)"),
        min_value=0,
        max_value=730,
        initial=90,
        help_text=gettext_lazy("Due dates are spread evenly over this many days, domain by domain."),
    )
    domains = forms.ModelMultipleChoiceField(
        label=gettext_lazy("Restrict to domains (optional)"),
        queryset=SCFDomain.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple(attrs={"class": "ui-choice"}),
    )
    only_unscheduled = forms.BooleanField(
        label=gettext_lazy("Only controls without a due date"), required=False, initial=True
    )

    def __init__(self, *args, baseline=None, **kwargs):
        super().__init__(*args, **kwargs)
        if baseline:
            self.fields["domains"].queryset = baseline.release.domains.all()
        for name in ("first_due", "spread_days"):
            self.fields[name].widget.attrs["class"] = "ui-input"


class ControlTestForm(ComplianceStyledForm):
    layout_sections = (
        {
            "title": gettext_lazy("Test definition"),
            "fields": ("name", "objective", "procedure", "expected_result"),
        },
        {"title": gettext_lazy("Execution"), "fields": ("default_executor", "active", "sort_order")},
    )

    class Meta:
        model = ControlTest
        fields = [
            "name",
            "objective",
            "procedure",
            "expected_result",
            "default_executor",
            "active",
            "sort_order",
        ]

    def __init__(self, *args, program_control=None, **kwargs):
        super().__init__(*args, **kwargs)
        control = program_control or (
            self.instance.program_control if getattr(self.instance, "program_control_id", None) else None
        )
        if control is not None:
            program = control.baseline.program
            candidates = _active_users_for_program(
                program, CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "execute"
            ).filter(is_superuser=False)
            self.fields["default_executor"].queryset = candidates.filter(
                pk__in=[user.pk for user in candidates if can_execute_program(user, program)]
            )
        else:
            self.fields["default_executor"].queryset = get_user_model().objects.none()
        self.fields["default_executor"].label_from_instance = picker_label
        holderize(
            self,
            "default_executor",
            grant=(
                CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
                "execute",
                str(control.baseline.program.unit_id or ""),
            )
            if control is not None
            else None,
        )


class AssessmentTestForm(forms.Form):
    test = forms.ModelChoiceField(
        queryset=ControlTest.objects.none(),
        label=gettext_lazy("Test"),
        widget=forms.Select(attrs={"class": "ui-select"}),
    )

    def __init__(self, *args, assessment, **kwargs):
        from compliance.services.procedures import approved_tests

        super().__init__(*args, **kwargs)
        eligible_ids = [test.pk for test in approved_tests(assessment.program_control)]
        self.fields["test"].queryset = assessment.program_control.tests.filter(pk__in=eligible_ids).exclude(
            pk__in=assessment.test_runs.filter(test__isnull=False).values("test_id")
        )
        self.fields["test"].label_from_instance = lambda test: test.name


class CampaignForm(ComplianceStyledForm):
    layout_sections = (
        {"title": gettext_lazy("Campaign"), "fields": ("name", "starts_on", "due_date", "reviewer")},
        {"title": gettext_lazy("Controls in scope"), "fields": ("domains", "sources", "controls")},
        VISIBILITY_SECTION,
    )

    reviewer = forms.ModelChoiceField(
        label=gettext_lazy("Default second-line reviewer"),
        queryset=get_user_model().objects.none(),
        required=False,
        help_text=gettext_lazy(
            "Applied when a control has neither a per-control override nor a baseline default assurance reviewer."
        ),
    )
    domains = forms.ModelMultipleChoiceField(
        label=gettext_lazy("Domains"), queryset=SCFDomain.objects.none(), required=False
    )
    sources = forms.ModelMultipleChoiceField(
        label=gettext_lazy("Sources"), queryset=SCFReferenceSource.objects.none(), required=False
    )
    controls = forms.ModelMultipleChoiceField(
        label=gettext_lazy("Controls"), queryset=ProgramControl.objects.none(), required=False
    )
    control_assignments = forms.JSONField(widget=forms.HiddenInput, required=False)

    class Meta:
        model = AssessmentCampaign
        fields = ["name", "starts_on", "due_date", *VISIBILITY_FIELDS]
        widgets = {
            "starts_on": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "due_date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        }

    def __init__(self, *args, program=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.program = program
        add_visibility(self)
        self.fields["reviewer"].queryset = reviewer_queryset(
            roles=(CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,),
            unit_id=program.unit_id if program else None,
        ).order_by("username")
        self.executor_queryset = (
            _active_users_for_program(
                program,
                CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
                "execute",
            )
            if program
            else get_user_model().objects.none()
        )
        self.raw_control_executors = {}
        self.raw_control_reviewers = {}
        if program and program.current_baseline:
            release = program.current_baseline.release
            self.fields["domains"].queryset = release.domains.all()
            self.fields["sources"].queryset = release.reference_sources.all()
            controls = program.current_baseline.controls.select_related("control", "owner")
            if program.unit_id:
                controls = controls.filter(execution_mode=ExecutionMode.LOCAL)
            self.fields["controls"].queryset = controls
            if self.is_bound:
                field_name = self.add_prefix("controls")
                if hasattr(self.data, "getlist"):
                    selected_ids = self.data.getlist(field_name)
                else:
                    selected_ids = self.data.get(field_name, [])
                    if not isinstance(selected_ids, (list, tuple)):
                        selected_ids = [selected_ids]
            else:
                selected_ids = self.initial.get("controls", [])
            valid_selected_ids = _valid_uuids(selected_ids)
            selected_items = (
                controls.filter(pk__in=valid_selected_ids)
                .select_related("control__domain")
                .order_by("control__source_order", "control__code")
                if valid_selected_ids
                else controls.none()
            )
            controls_auto_id = self["controls"].auto_id
            selected_include = f"[data-control-query], #{controls_auto_id}_selected input"
            self.control_picker = {
                "field_name": "controls",
                "search_url": reverse("compliance:program-control-search", args=[program.pk]),
                "selected_items": [
                    {
                        "id": str(item.pk),
                        "code": item.control.code,
                        "title": item.control.title,
                        "domain": item.control.domain.name,
                        "owner": holder_label(item, "owner") or gettext("Not allocated"),
                    }
                    for item in selected_items
                ],
                "release_field_id": "",
                "multiple": True,
                "help": gettext(
                    "Approved tests are linked automatically when available. Selecting a domain or source "
                    "without picking controls scopes the campaign to every matching baseline control."
                ),
                "extra_include": f"#{self['domains'].auto_id}, #{self['sources'].auto_id}",
            }
            # Changing the field/source filters re-runs the control search so the picker
            # (and its "Add all N results" action) reflects the narrowed scope.
            for name, other in (("domains", "sources"), ("sources", "domains")):
                self.fields[name].widget.attrs.update(
                    {
                        "hx-get": self.control_picker["search_url"],
                        "hx-target": f"#{controls_auto_id}_results",
                        "hx-sync": "closest form:replace",
                        "hx-trigger": "change",
                        "hx-include": f"{selected_include}, #{self[other].auto_id}",
                    }
                )
        for name in ("reviewer", "domains", "sources", "controls"):
            self.fields[name].widget.attrs["class"] = "ui-select"

    def clean_control_assignments(self):
        assignments = self.cleaned_data["control_assignments"]
        if assignments is None:
            return {}
        if not isinstance(assignments, dict) or any(
            role not in {"executor", "reviewer"}
            or not isinstance(users, dict)
            or any(not isinstance(user_id, str) for user_id in users.values())
            for role, users in assignments.items()
        ):
            raise ValidationError(self.fields["control_assignments"].error_messages["invalid"])
        self.raw_control_executors = {
            key: value for key, value in assignments.get("executor", {}).items() if value
        }
        self.raw_control_reviewers = {
            key: value for key, value in assignments.get("reviewer", {}).items() if value
        }
        return assignments

    def clean(self):
        cleaned_data = super().clean()
        clean_visibility(self, cleaned_data)
        if not self.errors:
            domains = cleaned_data.get("domains")
            sources = cleaned_data.get("sources")
            controls = cleaned_data.get("controls")
            if not controls and not domains and not sources:
                self.add_error("controls", gettext("Select at least one control, or a field/source filter."))
            elif not (selected := self.selected_controls()):
                self.add_error("controls", gettext("No baseline control matches the selected filters."))
            else:
                selected_ids = {str(item.pk) for item in selected}
                executors_by_id = {
                    str(u.pk): u for u in self.executor_queryset if can_execute_program(u, self.program)
                }
                reviewers_by_id = {str(u.pk): u for u in self.fields["reviewer"].queryset}
                control_executors = {}
                control_reviewers = {}
                for control_id, raw_user_id in self.raw_control_executors.items():
                    if control_id not in selected_ids:
                        continue
                    user = executors_by_id.get(raw_user_id)
                    if user is None:
                        self.add_error(
                            None,
                            gettext("The assessor may not perform the assessment in this scope."),
                        )
                        break
                    control_executors[control_id] = user
                for control_id, raw_user_id in self.raw_control_reviewers.items():
                    if control_id not in selected_ids:
                        continue
                    user = reviewers_by_id.get(raw_user_id)
                    if user is None:
                        self.add_error(
                            None,
                            gettext(
                                "The reviewer shall have the role of Conformity Manager within the scope of the program."
                            ),
                        )
                        break
                    control_reviewers[control_id] = user
                cleaned_data["control_executors"] = control_executors
                cleaned_data["control_reviewers"] = control_reviewers
        return cleaned_data

    def selected_controls(self):
        queryset = self.program.current_baseline.controls.all()
        if self.program.unit_id:
            queryset = queryset.filter(execution_mode="LOCAL")
        domains = self.cleaned_data["domains"]
        sources = self.cleaned_data["sources"]
        controls = self.cleaned_data["controls"]
        if domains:
            queryset = queryset.filter(control__domain__in=domains)
        if sources:
            queryset = queryset.filter(control__reference_mappings__reference__source__in=sources).distinct()
        if controls:
            queryset = queryset.filter(pk__in=controls)
        return list(queryset)


class CampaignVisibilityForm(ComplianceStyledForm):
    layout_sections = ({**VISIBILITY_SECTION, "secondary": False},)

    class Meta:
        model = AssessmentCampaign
        fields = VISIBILITY_FIELDS

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        add_visibility(self)

    def clean(self):
        cleaned = super().clean()
        clean_visibility(self, cleaned)
        return cleaned


class AssessmentForm(ComplianceStyledForm):
    class Meta:
        model = ControlAssessment
        fields = [
            "result",
            "actual_maturity",
            "justification",
            "risks",
            "risk_triage_reason",
            "risk_triage_due_date",
            "examination_notes",
            "interview_notes",
        ]
        widgets = {
            "actual_maturity": forms.RadioSelect,
            "examination_notes": forms.Textarea(attrs={"rows": 3}),
            "interview_notes": forms.Textarea(attrs={"rows": 3}),
            "risk_triage_reason": forms.Textarea(attrs={"rows": 3}),
            "risk_triage_due_date": forms.DateInput(attrs={"type": "date"}),
        }
        help_texts = {
            "examination_notes": gettext_lazy(
                "Record the scope, period, population, sample and selection method. Compare observed privileges with documented authorizations; an account inventory alone does not prove authorization."
            ),
            "justification": gettext_lazy(
                "Justify the result against each objective and the maturity level against the published criteria. A sample pass rate is not a maturity level."
            ),
            "interview_notes": gettext_lazy(
                "Identify the participants or roles, the date and what you learned."
            ),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        risk_form = RiskLinkForm(
            program=self.instance.campaign.program,
            user=user,
            linked=self.instance.risks.all() if self.instance.pk else None,
        )
        self.fields["risks"].queryset = risk_form.fields["risks"].queryset
        self.fields["risks"].label_from_instance = risk_form.fields["risks"].label_from_instance
        self.fields["risks"].widget.attrs.update(risk_form.fields["risks"].widget.attrs)
        self.fields["risks"].label = gettext("Related institutional risks")
        self.fields["risks"].help_text = format_lazy(
            "{} {}",
            gettext(
                "For a partial or nonconforming control or a failed test, link a risk or request risk triage."
            ),
            risk_form.fields["risks"].help_text,
        )
        # Levels only: the long criteria texts sit behind "View criteria" on the execution page.
        self.fields["actual_maturity"].widget.choices = [(level, str(level)) for level in range(6)]
        if self.instance.result in {ConformityResult.PARTIAL, ConformityResult.NONCONFORMING}:
            self.fields["justification"].label = gettext("Deficiency observed")
        elif self.instance.result == ConformityResult.NOT_APPLICABLE:
            self.fields["justification"].label = gettext("Justification")


class CorrectionProposalForm(forms.Form):
    """Optional assessed proposal. The finding owner still decides the actual action."""

    title = forms.CharField(label=gettext_lazy("Action"), max_length=240, required=False)
    description = forms.CharField(
        label=gettext_lazy("Work to perform"), required=False, widget=forms.Textarea(attrs={"rows": 3})
    )
    owner = forms.ModelChoiceField(
        label=gettext_lazy("Owner"), queryset=get_user_model().objects.none(), required=False
    )
    due_date = forms.DateField(
        label=gettext_lazy("Deadline"),
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )

    def __init__(self, *args, assessment, **kwargs):
        kwargs.setdefault("prefix", "proposal")
        kwargs.setdefault("initial", assessment.correction_proposal)
        super().__init__(*args, **kwargs)
        program = assessment.campaign.program
        self.fields["owner"].queryset = _active_users_for_program(
            program, CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, "create"
        )
        self.fields["owner"].label_from_instance = picker_label
        holderize(
            self,
            "owner",
            grant=(CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, "create", str(program.unit_id or "")),
        )

    def clean(self):
        data = super().clean()
        if any(data.values()):
            for field in ("title", "description", "owner", "due_date"):
                if not data.get(field) and field not in self.errors:
                    self.add_error(field, gettext("Complete the proposal or leave all its fields empty."))
        return data

    def proposal(self, actor):
        from core.holder_forms import holder_value

        if not any(self.cleaned_data.values()):
            return {}
        data = self.cleaned_data
        return {
            "title": data["title"],
            "description": data["description"],
            "owner": str(holder_value(data["owner"])),
            "owner_label": picker_label(data["owner"])
            if hasattr(data["owner"], "get_full_name")
            else str(data["owner"]),
            "due_date": data["due_date"].isoformat(),
            "author_id": actor.pk,
            "author_label": picker_label(actor),
        }


class FindingRetestForm(ComplianceStyledForm):
    class Meta:
        model = FindingRetest
        fields = ["corrected_at", "tested_at", "result", "notes", "evidence"]
        widgets = {
            name: forms.DateTimeInput(
                format="%Y-%m-%dT%H:%M:%S", attrs={"type": "datetime-local", "step": "1"}
            )
            for name in ("corrected_at", "tested_at")
        }
        help_texts = {
            "notes": gettext_lazy(
                "Describe how you tested the deficiency above, including the sample, expected result and what you observed."
            ),
            "evidence": gettext_lazy(
                "Select evidence already recorded here or add the new evidence of the retest below."
            ),
        }

    def __init__(self, *args, **kwargs):
        from compliance.services.finding_retests import retest_evidence

        super().__init__(*args, **kwargs)
        for name in ("corrected_at", "tested_at"):
            self.fields[name].input_formats = ["%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"]
        self.fields["evidence"].queryset = retest_evidence(self.instance.assessment)
        self.fields["result"].label = gettext("Retest result")
        self.fields["notes"].label = gettext("Work performed and result observed")


class TestExecutionForm(ComplianceStyledForm):
    class Meta:
        model = TestExecution
        fields = ["result", "notes", "skip_reason"]
        widgets = {
            "notes": forms.Textarea(attrs={"rows": 3}),
            "skip_reason": forms.Textarea(attrs={"rows": 2}),
        }
        help_texts = {
            "skip_reason": gettext_lazy("Leave the result blank if the test was not run."),
        }


TestExecutionFormSet = forms.modelformset_factory(
    TestExecution, form=TestExecutionForm, extra=0, edit_only=True
)


class AssessmentObjectiveForm(forms.Form):
    result = forms.ChoiceField(
        label=gettext_lazy("Objective result"),
        choices=[("", gettext_lazy("Pending")), *ObjectiveResult.choices],
        required=False,
        widget=forms.Select(attrs={"class": "ui-select"}),
    )
    notes = forms.CharField(
        label=gettext_lazy("Reason"),
        required=False,
        widget=forms.Textarea(attrs={"class": "ui-input", "rows": 2}),
    )
    sources = forms.MultipleChoiceField(
        label=gettext_lazy("Supporting work"), required=False, widget=forms.CheckboxSelectMultiple
    )

    def __init__(self, *args, objective, outcome, source_choices, **kwargs):
        self.objective = objective
        super().__init__(
            *args,
            prefix=f"objective-{objective['code']}",
            initial={
                **outcome,
                "sources": [*outcome.get("methods", []), *outcome.get("test_executions", [])],
            },
            **kwargs,
        )
        self.fields["sources"].choices = source_choices

    @property
    def result_label(self):
        return dict(self.fields["result"].choices).get(self["result"].value() or "", gettext("Pending"))

    def outcome(self):
        if not any(self.cleaned_data.values()):
            return None
        selected = set(self.cleaned_data["sources"])
        return {
            "code": self.objective["code"],
            "result": self.cleaned_data["result"],
            "notes": self.cleaned_data["notes"],
            "methods": [method for method in AssessmentMethod.values if method in selected],
            "test_executions": [
                value
                for value, _label in self.fields["sources"].choices
                if value in selected and value not in AssessmentMethod.values
            ],
        }


class EvidenceForm(forms.Form):
    layout_sections = (
        {
            "title": gettext_lazy("Evidence"),
            "fields": ("title", "file", "valid_until", "description"),
        },
        {
            "title": gettext_lazy("Related information"),
            "fields": ("erl_code", "supersedes", "shared_with_descendants"),
            "secondary": True,
        },
    )
    # The validity decides whether the evidence counts: it shares the file's row.
    field_presentation = {"file": {"size": "wide"}}

    title = forms.CharField(label=gettext_lazy("Title"), max_length=240)
    valid_until = forms.DateField(
        label=gettext_lazy("Valid until"),
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
        help_text=gettext_lazy(
            "Leave blank when the evidence does not expire (e.g. a policy until revised)."
        ),
    )
    description = forms.CharField(
        label=gettext_lazy("Description"), widget=forms.Textarea(attrs={"rows": 3}), required=False
    )
    file = forms.FileField(
        label=gettext_lazy("Private file"),
        error_messages={"required": gettext_lazy("Attach the evidence file.")},
    )
    erl_code = forms.ChoiceField(label=gettext_lazy("Reference ERL"), choices=(), required=False)
    supersedes = forms.ModelChoiceField(
        label=gettext_lazy("Replaces the evidence"), queryset=EvidenceArtifact.objects.none(), required=False
    )
    shared_with_descendants = forms.BooleanField(
        label=gettext_lazy("Share with descending units"), required=False
    )

    def __init__(self, *args, assessment=None, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        choices = [("", gettext("No specific ERL"))]
        if assessment:
            choices.extend(
                (code, code)
                for code in assessment.program_control.control.evidence_requests.values_list(
                    "code", flat=True
                )
            )
            queryset = assessment.campaign.program.evidence.filter(
                assessment__program_control__control__code=assessment.program_control.control.code,
                assessment__state=AssessmentState.APPROVED,
            )
            if user is not None:
                from compliance.permissions import hidden_campaigns

                queryset = queryset.exclude(assessment__campaign__in=hidden_campaigns(user))
            self.fields["supersedes"].queryset = queryset
        self.fields["erl_code"].choices = choices
        for field in self.fields.values():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs["class"] = "ui-choice"
            elif isinstance(field.widget, forms.Select):
                field.widget.attrs["class"] = "ui-select"
            else:
                field.widget.attrs["class"] = "ui-input"


class AssessmentReassignForm(forms.Form):
    """Pick a new executor or reviewer among the people the reassignment service accepts."""

    person = forms.ModelChoiceField(queryset=get_user_model().objects.none(), widget=forms.Select)
    reason = forms.CharField(
        label=gettext_lazy("Reason for reassignment"), widget=forms.Textarea(attrs={"rows": 3})
    )

    def __init__(self, *args, assessment, field, **kwargs):
        super().__init__(*args, prefix=field, **kwargs)
        program = assessment.campaign.program
        # start_campaign keeps executors and reviewers apart across the whole campaign.
        rows = assessment.campaign.assessments.values_list("executor_id", "reviewer_id", "submitted_by_id")
        if field == "executor":
            candidates = _active_users_for_program(
                program, CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "execute"
            )
            eligible, conflicts = can_execute_program, {reviewer for _, reviewer, _ in rows}
            grant = (CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "execute")
            self.fields["person"].label = gettext_lazy("New executor")
        else:
            candidates = reviewer_queryset(
                roles=(CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,), unit_id=program.unit_id
            )
            eligible = can_review_program
            grant = (CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "review")
            conflicts = {person for executor, _, submitter in rows for person in (executor, submitter)}
            self.fields["person"].label = gettext_lazy("New reviewer")
        conflicts.add(getattr(assessment, f"{field}_id"))
        # ponytail: one permission check per candidate; fine for a unit's eligible people.
        self.fields["person"].queryset = candidates.filter(
            pk__in=[user.pk for user in candidates if user.pk not in conflicts and eligible(user, program)]
        )
        self.fields["person"].label_from_instance = picker_label
        holderize(self, "person", grant=(*grant, str(program.unit_id or "")))
        self.fields["person"].widget.attrs["class"] = "ui-select"
        self.fields["reason"].widget.attrs["class"] = "ui-input"


class ReviewForm(forms.Form):
    notes = forms.CharField(
        label=gettext_lazy("Remarks of the review"), widget=forms.Textarea(attrs={"rows": 3}), required=False
    )

    def __init__(self, *args, required=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["notes"].required = required
        self.fields["notes"].widget.attrs["class"] = "ui-input"


class AssessmentReturnForm(ReviewForm):
    def __init__(self, *args, **kwargs):
        from compliance.services.workflow import ASSESSMENT_RETURN_SECTIONS

        super().__init__(*args, required=True, **kwargs)
        self.fields["notes"].label = gettext("Reason for return")
        self.fields["section"] = forms.ChoiceField(
            label=gettext("Section to correct"),
            choices=[("", gettext("Several sections")), *ASSESSMENT_RETURN_SECTIONS.items()],
            required=False,
            widget=forms.Select(attrs={"class": "ui-select"}),
        )


class AssessmentReviewForm(ReviewForm):
    # Any action field filled in (or the box ticked) asks for the whole action; the owner is preselected.
    ACTION_INTENT = ("create_action", "action_title", "action_description", "action_due_date")
    field_presentation = dict.fromkeys(
        ("action_title", "action_description", "action_owner", "action_due_date"),
        {"required_when": " ".join(ACTION_INTENT)},
    )

    severity = forms.ChoiceField(
        label=gettext_lazy("Finding severity"),
        choices=[("", gettext_lazy("Set later")), *FindingSeverity.choices],
        required=False,
    )
    remediation_due_date = forms.DateField(
        label=gettext_lazy("Finding deadline"),
        widget=forms.DateInput(attrs={"type": "date"}),
        required=False,
    )
    create_action = forms.BooleanField(label=gettext_lazy("Register the first action"), required=False)
    action_title = forms.CharField(label=gettext_lazy("Action"), max_length=240, required=False)
    action_description = forms.CharField(
        label=gettext_lazy("Description of correction"),
        widget=forms.Textarea(attrs={"rows": 3}),
        required=False,
    )
    action_owner = forms.ModelChoiceField(
        label=gettext_lazy("Executor of action"),
        queryset=get_user_model().objects.none(),
        required=False,
    )
    action_due_date = forms.DateField(
        label=gettext_lazy("Deadline of this action"),
        widget=forms.DateInput(attrs={"type": "date"}),
        required=False,
    )

    def __init__(self, *args, program, can_coordinate=False, owner=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.can_coordinate = can_coordinate
        if can_coordinate:
            self.fields["action_owner"].queryset = _active_users_for_program(
                program,
                CapabilityCode.COMPLIANCE_FINDINGS_MANAGE,
                "create",
                include=[getattr(owner, "pk", owner)] if owner and not isinstance(owner, Holder) else (),
            )
            self.fields["action_owner"].label_from_instance = picker_label
            self.initial.setdefault("action_owner", owner)
            holderize(
                self,
                "action_owner",
                grant=(CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, "create", str(program.unit_id or "")),
            )
        else:
            for name in list(self.fields):
                if name != "notes":
                    self.fields.pop(name)
        for field in self.fields.values():
            field.widget.attrs["class"] = (
                "ui-choice"
                if isinstance(field.widget, forms.CheckboxInput)
                else "ui-select"
                if isinstance(field.widget, forms.Select)
                else "ui-input"
            )

    def clean(self):
        data = super().clean()
        if not self.can_coordinate and any(
            self.data.get(self.add_prefix(name)) for name in self.base_fields if name != "notes"
        ):
            raise ValidationError(
                gettext(
                    "The referral requires permission to coordinate findings and an assessment with deficiencies."
                )
            )
        if any(data.get(name) for name in self.ACTION_INTENT):
            data["create_action"] = True
            for name in ("action_title", "action_description", "action_owner", "action_due_date"):
                if not data.get(name):
                    self.add_error(name, gettext("Fill in this field to record the action."))
            if (
                data.get("action_due_date")
                and data.get("remediation_due_date")
                and data["action_due_date"] > data["remediation_due_date"]
            ):
                self.add_error(
                    "action_due_date",
                    gettext("The period of action may not exceed the deadline of the finding."),
                )
        return data


class ExceptionForm(ComplianceStyledForm):
    class Meta:
        model = ControlException
        fields = ["justification", "compensating_controls", "valid_until"]
        widgets = {"valid_until": forms.DateInput(attrs={"type": "date"})}


class FindingForm(ComplianceStyledForm):
    class Meta:
        model = ComplianceFinding
        fields = ["severity", "owner", "response_due_date", "remediation_due_date"]
        widgets = {
            "response_due_date": forms.DateInput(attrs={"type": "date"}),
            "remediation_due_date": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, program=None, settled="", **kwargs):
        """``settled`` is finding_settled: a verified correction freezes the action deadline, and the
        reply deadline once the reply is sent."""
        super().__init__(*args, **kwargs)
        if program:
            self.fields["owner"].queryset = _active_users_for_program(
                program,
                CapabilityCode.COMPLIANCE_FINDINGS_MANAGE,
                _change(self.instance),
                include=[self.instance.owner_id],
            )
            holderize(
                self,
                "owner",
                grant=(
                    CapabilityCode.COMPLIANCE_FINDINGS_MANAGE,
                    _change(self.instance),
                    str(program.unit_id or ""),
                ),
            )
        if self.instance.assessment_id:
            self.fields.pop("response_due_date")
        else:
            self.fields["response_due_date"].label = gettext("Reply deadline")
        self.fields["remediation_due_date"].label = gettext("Finding deadline")
        frozen = set()
        if settled:
            from compliance.services.findings import finding_reply_open

            frozen = {"remediation_due_date"} | (
                set() if finding_reply_open(self.instance) else {"response_due_date"}
            )
        for name in ("response_due_date", "remediation_due_date"):
            if name not in self.fields:
                continue
            if name in frozen:
                self.fields[name].disabled = True
                self.fields[name].help_text = settled
            elif getattr(self.instance, name):
                self.fields[name].disabled = True
                self.fields[name].help_text = gettext("Use an extension request to change this deadline.")


class ExternalAuditReportForm(ComplianceStyledForm):
    layout_sections = (
        {"title": gettext_lazy("Identification"), "fields": ("reference", "title")},
        {"title": gettext_lazy("Dates"), "fields": ("issued_on", "received_on", "response_due_date")},
        {"title": gettext_lazy("Document"), "fields": ("file", "notes")},
    )
    field_presentation = {"reference": {"size": "medium"}, "title": {"size": "wide"}}

    class Meta:
        model = ExternalAuditReport
        fields = [
            "reference",
            "title",
            "issued_on",
            "received_on",
            "response_due_date",
            "file",
            "notes",
        ]
        widgets = {
            "issued_on": forms.DateInput(attrs={"type": "date"}),
            "received_on": forms.DateInput(attrs={"type": "date"}),
            "response_due_date": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, engagement=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.engagement = engagement
        self.instance.program = engagement.program
        self.fields["reference"].label = gettext("Report number or reference")
        self.fields["issued_on"].label = gettext("Date of issue")
        self.fields["received_on"].label = gettext("Date of receipt")
        self.fields["response_due_date"].label = gettext("Default deadline for response")
        self.fields["file"].label = gettext("Original report")


class ExternalAuditEngagementForm(ComplianceStyledForm):
    layout_sections = (
        {"title": gettext_lazy("Identification"), "fields": ("reference", "title", "audit_firm")},
        {"title": gettext_lazy("Scope and period"), "fields": ("scope", "starts_on", "expected_report_on")},
        {"title": gettext_lazy("Additional information"), "fields": ("notes",), "secondary": True},
    )
    field_presentation = {"reference": {"size": "medium"}, "title": {"size": "wide"}}

    class Meta:
        model = ExternalAuditEngagement
        fields = [
            "reference",
            "title",
            "audit_firm",
            "scope",
            "starts_on",
            "expected_report_on",
            "notes",
        ]
        widgets = {
            "starts_on": forms.DateInput(attrs={"type": "date"}),
            "expected_report_on": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, program=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.program = program
        self.fields["reference"].label = gettext("Reference of audit or campaign")
        self.fields["audit_firm"].label = gettext("Auditing company")
        self.fields["scope"].label = gettext("Scope")
        self.fields["starts_on"].label = gettext("Start date")
        self.fields["expected_report_on"].label = gettext("Report forecast")


class ExternalAuditDiligenceForm(ComplianceStyledForm):
    layout_sections = (
        {"title": gettext_lazy("Request"), "fields": ("reference", "title", "request_text")},
        {
            "title": gettext_lazy("Responsibility and deadline"),
            "fields": ("owner", "received_on", "response_due_date"),
        },
    )
    field_presentation = {"reference": {"size": "medium"}, "title": {"size": "wide"}}

    class Meta:
        model = ExternalAuditDiligence
        fields = [
            "reference",
            "title",
            "request_text",
            "received_on",
            "response_due_date",
            "owner",
        ]
        widgets = {
            "received_on": forms.DateInput(attrs={"type": "date"}),
            "response_due_date": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, engagement=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.engagement = engagement
        self.fields["reference"].label = gettext("Audit request reference")
        self.fields["request_text"].label = gettext("Request received")
        self.fields["received_on"].label = gettext("Date of receipt")
        self.fields["response_due_date"].label = gettext("Reply deadline")
        self.fields["owner"].label = gettext("First-line owner")
        self.fields["owner"].required = True
        self.fields["owner"].queryset = _active_users_for_program(
            engagement.program,
            CapabilityCode.COMPLIANCE_FINDINGS_MANAGE,
            "update",
            include=[self.instance.owner_id],
        )
        holderize(
            self,
            "owner",
            grant=(
                CapabilityCode.COMPLIANCE_FINDINGS_MANAGE,
                "update",
                str(engagement.program.unit_id or ""),
            ),
        )


class ExternalAuditDiligenceArtifactForm(ComplianceStyledForm):
    class Meta:
        model = ExternalAuditDiligenceArtifact
        fields = ["direction", "title", "description", "file", "url"]

    def __init__(self, *args, diligence, can_manage=False, **kwargs):
        super().__init__(*args, **kwargs)
        # create_diligence_artifact's rules: the 2nd line registers received documents and, once the
        # response is sent, its proof; response evidence is frozen from the review on.
        status = diligence.status
        allowed = {
            DiligenceArtifactDirection.RECEIVED: can_manage,
            DiligenceArtifactDirection.RESPONSE: status
            not in {ExternalAuditDiligenceStatus.UNDER_REVIEW, ExternalAuditDiligenceStatus.RESPONDED},
            DiligenceArtifactDirection.DELIVERY: can_manage
            and status == ExternalAuditDiligenceStatus.RESPONDED,
        }
        choices = [(value, label) for value, label in DiligenceArtifactDirection.choices if allowed[value]]
        self.fields["direction"].choices = (
            [("", gettext("Select…")), *choices] if len(choices) > 1 else choices
        )


class ExternalAuditDiligenceExtensionForm(ComplianceStyledForm):
    class Meta:
        model = ExternalAuditDiligenceExtension
        fields = ["requested_due_date", "justification"]
        widgets = {"requested_due_date": forms.DateInput(attrs={"type": "date"})}

    def __init__(self, *args, diligence=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.diligence = diligence
        self.fields["requested_due_date"].label = gettext("New deadline requested")

    def clean_requested_due_date(self):
        value = self.cleaned_data["requested_due_date"]
        if self.diligence and value <= self.diligence.response_due_date:
            raise ValidationError(gettext("The new deadline shall be after the current deadline."))
        return value


class ExternalFindingForm(ComplianceStyledForm):
    layout_sections = (
        {"title": gettext_lazy("Finding"), "fields": ("reference", "title", "description", "recommendation")},
        {
            "title": gettext_lazy("Response and remediation"),
            "fields": ("severity", "owner", "response_due_date", "remediation_due_date"),
        },
        {"title": gettext_lazy("Related controls"), "fields": ("related_controls",), "secondary": True},
    )
    field_presentation = {"reference": {"size": "medium"}, "title": {"size": "wide"}}

    class Meta:
        model = ComplianceFinding
        fields = [
            "reference",
            "title",
            "description",
            "recommendation",
            "severity",
            "owner",
            "response_due_date",
            "remediation_due_date",
            "related_controls",
        ]
        widgets = {
            "response_due_date": forms.DateInput(attrs={"type": "date"}),
            "remediation_due_date": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, report=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.report = report
        self.instance.program = report.program
        self.instance.external_report = report
        self.fields["reference"].label = gettext("Reference of finding in the report")
        self.fields["description"].label = gettext("Original finding text")
        self.fields["recommendation"].label = gettext("Audit recommendation")
        self.fields["owner"].queryset = _active_users_for_program(
            report.program,
            CapabilityCode.COMPLIANCE_FINDINGS_MANAGE,
            _change(self.instance),
            include=[self.instance.owner_id],
        )
        holderize(
            self,
            "owner",
            grant=(
                CapabilityCode.COMPLIANCE_FINDINGS_MANAGE,
                _change(self.instance),
                str(report.program.unit_id or ""),
            ),
        )
        self.fields["response_due_date"].label = gettext("Reply deadline")
        self.fields["response_due_date"].initial = report.response_due_date
        self.fields["remediation_due_date"].label = gettext("Finding deadline")
        from compliance.services.findings import finding_control_choices

        self.fields["related_controls"].queryset = finding_control_choices(self.instance)
        self.fields["related_controls"].widget.attrs["data-searchable"] = "true"


class FindingActionForm(ComplianceStyledForm):
    layout_sections = (
        {"title": gettext_lazy("Action"), "fields": ("title", "description")},
        {"title": gettext_lazy("Responsibility and deadline"), "fields": ("owner", "due_date")},
    )

    class Meta:
        model = FindingAction
        fields = ["title", "description", "owner", "due_date"]
        widgets = {"due_date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"})}
        help_texts = {
            "description": gettext_lazy(
                "Address the immediate defect and its cause. Include resources, proof of success and recurrence prevention."
            )
        }

    def __init__(self, *args, finding=None, **kwargs):
        super().__init__(*args, **kwargs)
        if finding:
            self.fields["owner"].required = True
            self.fields["owner"].queryset = _active_users_for_program(
                finding.program,
                CapabilityCode.COMPLIANCE_FINDINGS_MANAGE,
                _change(self.instance),
                include=[self.instance.owner_id],
            )
            holderize(
                self,
                "owner",
                grant=(
                    CapabilityCode.COMPLIANCE_FINDINGS_MANAGE,
                    _change(self.instance),
                    str(finding.program.unit_id or ""),
                ),
            )
        self.fields["due_date"].label = gettext("Deadline of this action")


class FindingDeadlineExtensionForm(ComplianceStyledForm):
    class Meta:
        model = FindingDeadlineExtension
        fields = ["kind", "requested_due_date", "justification"]
        labels = {"kind": gettext_lazy("Deadline type")}
        widgets = {"requested_due_date": forms.DateInput(attrs={"type": "date"})}

    def __init__(self, *args, finding=None, settled=None, **kwargs):
        """``settled`` is finding_settled when the caller already has it."""
        super().__init__(*args, **kwargs)
        self.finding = finding
        from compliance.services.findings import finding_settled

        choices = []
        # A verified correction takes no new action deadline (_validate_deadline_extension_allowed).
        if finding and settled is None:
            settled = finding_settled(finding)
        if finding and finding.remediation_due_date and not settled:
            choices.append((FindingDeadlineKind.REMEDIATION, gettext("Finding deadline")))
        if (
            finding
            and finding.external_report_id
            and not finding.responses.filter(status=FindingResponseStatus.SENT).exists()
        ):
            choices.insert(0, (FindingDeadlineKind.RESPONSE, gettext("Reply deadline")))
        self.fields["kind"].choices = choices
        self.fields["requested_due_date"].label = gettext("New deadline requested")
        self.fields["justification"].label = gettext("Justification of the extension")

    def clean(self):
        data = super().clean()
        if not self.finding or not data.get("kind"):
            return data
        current = (
            self.finding.response_due_date
            if data["kind"] == FindingDeadlineKind.RESPONSE
            else self.finding.remediation_due_date
        )
        if not current:
            raise ValidationError(gettext("Set the initial deadline before requesting an extension."))
        if data.get("requested_due_date") and data["requested_due_date"] <= current:
            raise ValidationError(gettext("The new deadline shall be after the current deadline."))
        return data


class FindingResponseForm(forms.Form):
    response_text = forms.CharField(label=gettext_lazy("Administration response"), widget=forms.Textarea)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["response_text"].widget.attrs["class"] = "ui-input"


class FindingResponseReviewForm(forms.Form):
    notes = forms.CharField(
        label=gettext_lazy("Remarks of the review"), widget=forms.Textarea, required=False
    )

    def __init__(self, *args, required=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["notes"].required = required
        self.fields["notes"].widget.attrs["class"] = "ui-input"


class FindingResponseSendForm(forms.Form):
    delivery_reference = forms.CharField(
        label=gettext_lazy("Protocol, message or sending reference"), max_length=240
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["delivery_reference"].widget.attrs["class"] = "ui-input"


class FindingActionCompletionForm(forms.Form):
    completion_notes = forms.CharField(
        label=gettext_lazy("Conclusion of action"),
        widget=forms.Textarea,
        help_text=gettext_lazy(
            "Identify the change, affected assets, execution date and before/after evidence. Explain how the cause was addressed and who will monitor recurrence."
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["completion_notes"].widget.attrs["class"] = "ui-input"


class FindingActionEvidenceForm(forms.Form):
    title = forms.CharField(label=gettext_lazy("Title"), max_length=240)
    description = forms.CharField(
        label=gettext_lazy("Description"), widget=forms.Textarea(attrs={"rows": 3}), required=False
    )
    file = forms.FileField(
        label=gettext_lazy("Private file"),
        error_messages={"required": gettext_lazy("Attach the evidence file.")},
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["class"] = "ui-input"


class RiskLinkForm(forms.Form):
    risks = forms.ModelMultipleChoiceField(
        label=gettext_lazy("Existing institutional risks"),
        queryset=GovernanceRisk.objects.none(),
    )

    def __init__(self, *args, program=None, finding=None, user=None, linked=None, **kwargs):
        super().__init__(*args, **kwargs)

        from governance.services.institutional_risks import central_manager, readable_risks

        queryset = readable_risks(user) if user else GovernanceRisk.objects.none()

        if program and program.unit_id and not (user and central_manager(user)):
            queryset = queryset.filter(unit_id=program.unit_id)
        # A closed risk takes no new link; the links already made stay, marked closed.
        if linked is None and finding is not None:
            linked = finding.risks.all()
        offered = ~Q(status=RiskStatus.CLOSED)
        if linked is not None:
            offered |= Q(pk__in=linked.values("pk"))
        self.fields["risks"].queryset = queryset.filter(offered)
        self.fields["risks"].label_from_instance = lambda risk: (
            f"{risk} · {risk.get_status_display()}" if risk.status == RiskStatus.CLOSED else str(risk)
        )
        self.fields["risks"].widget.attrs["class"] = "ui-select"
        self.fields["risks"].widget.attrs["data-searchable"] = "true"
        self.fields["risks"].widget.attrs["size"] = 6
        self.fields["risks"].help_text = gettext(
            "Search institutional risks by code or title. Selected risks stay visible while you search. Closed risks cannot receive new links; existing links are preserved."
        )
        if finding and not self.is_bound:
            self.fields["risks"].initial = finding.risks.all()


class ReportRequestForm(forms.Form):
    campaign = forms.ModelChoiceField(
        label=gettext_lazy("Campaign (optional)"),
        queryset=AssessmentCampaign.objects.none(),
        required=False,
    )
    format = forms.ChoiceField(
        label=gettext_lazy("Format"),
        choices=[*ReportFormat.choices, ("BOTH", gettext_lazy("PDF and CSV"))],
        initial=ReportFormat.PDF,
    )

    def __init__(self, *args, program=None, user=None, **kwargs):
        from compliance.permissions import authorized_campaigns

        super().__init__(*args, **kwargs)
        self.program = program
        self.fields["campaign"].queryset = authorized_campaigns(user).filter(program=program)
        self.fields["campaign"].label_from_instance = lambda campaign: campaign.name
        self.fields["campaign"].widget.attrs["class"] = "ui-select"
        self.fields["format"].widget.attrs["class"] = "ui-select"

    def clean(self):
        data = super().clean()
        if not self.errors:
            ComplianceReport(program=self.program, campaign=data.get("campaign")).clean()
        return data
