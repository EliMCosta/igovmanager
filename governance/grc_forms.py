from django import forms
from django.contrib.auth import get_user_model
from django.utils.translation import gettext, gettext_lazy

from compliance.models import FindingAction
from core.fields import MoneyFormField
from core.forms import picker_label
from core.models import CapabilityCode, OrganizationUnit
from governance.forms import StyledModelForm
from governance.models import (
    GRCReport,
    GRCReportCorrespondence,
    GRCReportProfile,
    RiskActionReview,
    RiskContingencyPlan,
    RiskFactor,
    RiskManagementProgram,
    RiskStatus,
    RiskTreatmentReferral,
)
from governance.services.grc_reports import (
    DEFAULT_COLUMNS,
    PERFORMANCE_COLUMNS,
    can_report,
    validate_parameters,
)


class ReferralForm(StyledModelForm):
    field_descriptions = {
        "authority": gettext_lazy("Enter the body to which the treatment was referred."),
        "sent_on": gettext_lazy("Enter the date of the external formalization."),
        "expected_on": gettext_lazy("Set the deadline to follow the return."),
        "sent_document": gettext_lazy("Attach, if available, the PDF of the sent treatment."),
    }

    class Meta:
        model = RiskTreatmentReferral
        fields = ["authority", "reference", "sent_on", "expected_on", "sent_document"]
        # The model's labels read "Addressee body" and "Date of shipment"; renaming them needs a migration.
        labels = {"authority": gettext_lazy("Deciding body"), "sent_on": gettext_lazy("Sent on")}
        widgets = {f: forms.DateInput(attrs={"type": "date"}) for f in ["sent_on", "expected_on"]}


class ReturnForm(StyledModelForm):
    field_descriptions = {
        "outcome": gettext_lazy("Select the decision the addressee body returned on the treatment."),
        "document": gettext_lazy("Attach the PDF of the deliberation; required if Approved."),
    }

    class Meta:
        model = RiskTreatmentReferral
        fields = ["outcome", "decided_on", "notes", "document"]
        widgets = {
            "decided_on": forms.DateInput(attrs={"type": "date"}),
            "notes": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["outcome"].choices = [
            c for c in self.fields["outcome"].choices if c[0] not in {"PENDING", "SUPERSEDED"}
        ]
        self.fields["decided_on"].required = True

    def clean(self):
        data = super().clean()
        # return_treatment's rule, shown on the field to fill in.
        if data.get("outcome") == "APPROVED" and not data.get("document"):
            self.add_error("document", gettext("Approval requires PDF document."))
        return data


class OrderedColumnsField(forms.Field):
    widget = forms.HiddenInput

    def to_python(self, value):
        if isinstance(value, list):
            return value
        return [v for v in (value or "").split(",") if v]

    def prepare_value(self, value):
        return ",".join(value) if isinstance(value, list) else value


class GRCReportForm(StyledModelForm):
    layout_sections = (
        {
            "title": gettext_lazy("Report data"),
            "fields": (
                "semver",
                "kind",
                "unit",
                "cadence",
                "period_start",
                "period_end",
                "as_of",
                "due_date",
                "recipients",
            ),
        },
        {
            "title": gettext_lazy("Risk filters (optional)"),
            "fields": ("filter_status", "filter_unit", "filter_owner"),
            "secondary": True,
        },
        {"title": gettext_lazy("Reuse this report"), "fields": ("save_profile",), "secondary": True},
    )

    @property
    def report_layout(self):
        """The PDF layout is rendered alongside the column editor, exactly once."""
        from core.form_presentation import form_layout

        layout = form_layout(self)
        for section in layout["sections"]:
            section["fields"] = [field for field in section["fields"] if field.name != "layout"]
        layout["sections"] = [section for section in layout["sections"] if section["fields"]]
        return layout

    field_descriptions = {
        "cadence": gettext_lazy("Choose the frequency of reporting."),
        "as_of": gettext_lazy("Set the deadline for the data available for consolidation."),
        "recipients": gettext_lazy("Identify the bodies and areas that receive the report."),
        "layout": gettext_lazy("Choose landscape table or tokens with text continuity."),
        "columns": gettext_lazy("Select and order information from both formats."),
        "filter_status": gettext_lazy("Filter the risks by status."),
        "filter_unit": gettext_lazy("Restrict the risks for the unit responsible."),
        "filter_owner": gettext_lazy("Restrict the risks for the owner."),
        "save_profile": gettext_lazy("Give a name to reuse periodicity, recipients, filters and columns."),
    }

    columns = OrderedColumnsField(label=gettext_lazy("Selected columns"))
    filter_status = forms.ChoiceField(
        label=gettext_lazy("Risk status"),
        required=False,
        choices=[
            ("", gettext_lazy("All")),
            *RiskStatus.choices,
        ],
    )
    filter_unit = forms.ModelChoiceField(
        label=gettext_lazy("Unit responsible for risk"),
        queryset=OrganizationUnit.objects.all(),
        required=False,
    )
    filter_owner = forms.ModelChoiceField(
        label=gettext_lazy("Risk owner"),
        queryset=get_user_model().objects.filter(is_active=True, is_superuser=False),
        required=False,
    )
    save_profile = forms.CharField(
        label=gettext_lazy("Save as template (optional name)"), required=False, max_length=220
    )

    class Meta:
        model = GRCReport
        fields = [
            "semver",
            "kind",
            "unit",
            "cadence",
            "period_start",
            "period_end",
            "as_of",
            "due_date",
            "recipients",
            "layout",
            "columns",
        ]
        labels = {
            "kind": gettext_lazy("Reporting type"),
            "unit": gettext_lazy("Unit"),
            "cadence": gettext_lazy("Frequency"),
            "layout": gettext_lazy("PDF presentation"),
        }
        widgets = {
            f: forms.DateInput(attrs={"type": "date"})
            for f in ["period_start", "period_end", "as_of", "due_date"]
        }

    def __init__(self, *args, actor=None, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields["unit"].queryset = OrganizationUnit.objects.filter(
            pk__in=[
                u.pk
                for u in (OrganizationUnit.objects.all() if actor else OrganizationUnit.objects.none())
                if can_report(actor, kind="PERFORMANCE", unit_id=u.pk)
            ]
        )
        self.actor = actor
        if not self.initial.get("columns"):
            self.initial["columns"] = DEFAULT_COLUMNS
        for name in ("status", "unit", "owner"):
            self.initial.setdefault(f"filter_{name}", self.instance.filters.get(name, ""))

    def clean(self):
        data = super().clean()

        kind = data.get("kind", "RISKS")
        if not can_report(self.actor, kind=kind, unit_id=getattr(data.get("unit"), "pk", None)):
            raise forms.ValidationError(gettext("You do not have full access to the selected scope."))
        if kind == "RISKS":
            self.instance.program = RiskManagementProgram.objects.get(code="RISCOS-TI")
            if data.get("unit"):
                self.add_error("unit", gettext("Use the unit filter to restrict the organizational report."))
        else:
            self.instance.program = None
        self.instance.filters = {
            name: str(getattr(data.get(f"filter_{name}"), "pk", data.get(f"filter_{name}")))
            for name in ("status", "unit", "owner")
            if data.get(f"filter_{name}")
        }
        return data

    def _post_clean(self):
        super()._post_clean()
        if not self.errors:
            try:
                validate_parameters(self.instance)
            except forms.ValidationError as exc:
                # The column editor and the period fields show their own error; the rest are form-wide.
                code = getattr(exc, "code", None)
                self.add_error(code if code in {"columns", "period_end", "as_of"} else None, exc)
        # The view sets the template outside the form, so ModelForm skips this constraint.
        if (
            not self.errors
            and self.instance.profile_id
            and GRCReport.objects.filter(
                profile_id=self.instance.profile_id,
                period_start=self.instance.period_start,
                version=self.instance.version,
            )
            .exclude(pk=self.instance.pk)
            .exists()
        ):
            self.add_error(
                "period_start", gettext("A report from this template already exists for this period.")
            )

    @property
    def customized(self):
        """Whether the presentation holds values other than the defaults the page restores."""
        if not (self.is_bound or self.instance.pk):
            return False
        columns = self["columns"].value()
        columns = columns.split(",") if isinstance(columns, str) else list(columns or [])
        kind = self["kind"].value() or "RISKS"
        defaults = DEFAULT_COLUMNS if kind == "RISKS" else list(PERFORMANCE_COLUMNS)
        return columns != defaults or (
            "layout" in self.fields and self["layout"].value() not in (None, "", "AUTO")
        )


class CorrespondenceForm(StyledModelForm):
    field_descriptions = {
        "authority": gettext_lazy("Identify the receiving body or sender."),
        "document": gettext_lazy("Attach the PDF that proves external communication."),
    }

    class Meta:
        model = GRCReportCorrespondence
        fields = ["direction", "authority", "reference", "occurred_on", "notes", "document", "task"]
        widgets = {"occurred_on": forms.DateInput(attrs={"type": "date"})}

    def __init__(self, *args, actor=None, **kwargs):
        super().__init__(*args, **kwargs)
        from work.models import Task
        from work.permissions import task_queryset_for_user

        self.fields["task"].queryset = task_queryset_for_user(actor) if actor else Task.objects.none()


class ActionPlanFields(forms.Form):
    """The 5W2H the task or finding action does not carry (Metodologia 6.4.3; ISO 31000 6.5.3)."""

    PLAN_FIELDS = ("addresses", "rationale", "approach", "location", "deliverable", "planned_cost")

    addresses = forms.ModelChoiceField(
        label=gettext_lazy("Cause or consequence addressed"),
        queryset=RiskFactor.objects.none(),
        required=False,
    )
    rationale = forms.CharField(
        label=gettext_lazy("Why"), widget=forms.Textarea(attrs={"rows": 2}), required=False
    )
    approach = forms.CharField(
        label=gettext_lazy("How"), widget=forms.Textarea(attrs={"rows": 2}), required=False
    )
    location = forms.CharField(label=gettext_lazy("Where"), max_length=220, required=False)
    deliverable = forms.CharField(label=gettext_lazy("Expected deliverable"), max_length=300, required=False)
    planned_cost = MoneyFormField(
        label=gettext_lazy("Planned cost (how much)"),
        max_digits=20,
        decimal_places=4,
        required=False,
        localize=True,
        min_value=0,
    )

    def limit_plan_fields(self, risk):
        self.fields["addresses"].queryset = risk.factors.all()

    def plan_values(self) -> dict:
        return {name: self.cleaned_data.get(name) for name in self.PLAN_FIELDS if name in self.cleaned_data}


class TreatmentTaskForm(ActionPlanFields):
    title = forms.CharField(label=gettext_lazy("Mitigation action"), max_length=240)
    description = forms.CharField(
        label=gettext_lazy("Description"), widget=forms.Textarea(attrs={"rows": 3}), required=False
    )
    assignee = forms.ModelChoiceField(label=gettext_lazy("Owner"), queryset=get_user_model().objects.none())
    due_date = forms.DateField(
        label=gettext_lazy("Deadline"), widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
    )

    def __init__(self, *args, risk, **kwargs):
        super().__init__(*args, **kwargs)
        from work.permissions import eligible_users

        # The owner works the mitigation task: task execute in the risk unit (add_treatment_task).
        self.fields["assignee"].queryset = eligible_users(
            {risk.unit_id}, capability=CapabilityCode.TASKS_MANAGE, action="execute"
        )
        self.fields["assignee"].label_from_instance = picker_label
        self.limit_plan_fields(risk)
        # Who, what and when first, then the rest of the plan.
        self.order_fields(["title", "description", "assignee", "due_date"])


class ContingencyPlanForm(StyledModelForm):
    class Meta:
        model = RiskContingencyPlan
        fields = ["title", "trigger", "actions", "owner", "reserved_amount", "continuity_plan"]
        widgets = {
            "trigger": forms.Textarea(attrs={"rows": 2}),
            "actions": forms.Textarea(attrs={"rows": 4}),
        }

    def __init__(self, *args, risk=None, **kwargs):
        super().__init__(*args, **kwargs)
        from core.holder_forms import holderize
        from governance.models import ContinuityPlan
        from governance.services.risks import eligible_risk_owners

        unit_id = (
            risk.unit_id
            if risk is not None
            else (self.instance.risk.unit_id if getattr(self.instance, "risk_id", None) else None)
        )
        self.fields["owner"].queryset = (
            eligible_risk_owners(unit_id) if unit_id is not None else get_user_model().objects.none()
        )
        self.fields["owner"].required = True
        self.fields["owner"].label_from_instance = picker_label
        holderize(self, "owner", grant=(CapabilityCode.GOVERNANCE_MANAGE, "update", str(unit_id or "")))
        self.fields["continuity_plan"].queryset = (
            ContinuityPlan.objects.filter(unit_id=unit_id)
            if unit_id is not None
            else ContinuityPlan.objects.none()
        )


class ActionReviewForm(StyledModelForm):
    class Meta:
        model = RiskActionReview
        fields = [
            "period_end",
            "outcome",
            "evidence",
            "evidence_url",
            "process_reference",
            "notes",
            "complement_required",
            "new_due_date",
            "actual_cost",
        ]
        widgets = {
            "period_end": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "new_due_date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "notes": forms.Textarea(attrs={"rows": 2}),
            "complement_required": forms.Textarea(attrs={"rows": 2}),
        }
        help_texts = {
            "evidence": gettext_lazy(
                "PDF of the deliverable. A delivered action needs a file or an address."
            ),
            "new_due_date": gettext_lazy(
                "Only for an undelivered or incomplete action: the renegotiated deadline replaces the task's."
            ),
        }


class SharedTreatmentActionForm(ActionPlanFields):
    finding_action = forms.ModelChoiceField(
        label=gettext_lazy("Corrective action"),
        queryset=FindingAction.objects.none(),
        widget=forms.Select(attrs={"class": "ui-select"}),
    )

    def __init__(self, *args, risk, actor, **kwargs):
        from governance.services.institutional_risks import shareable_finding_actions

        super().__init__(*args, **kwargs)
        self.fields["finding_action"].queryset = shareable_finding_actions(risk, actor)
        self.fields["finding_action"].label_from_instance = (
            lambda item: f"{item.finding.display_title} · {item.title}"
        )
        self.limit_plan_fields(risk)
        self.order_fields(["finding_action"])


class GRCReportProfileForm(GRCReportForm):
    save_profile = None
    layout_sections = (
        {
            "title": gettext_lazy("Template data"),
            "fields": ("name", "kind", "unit", "cadence", "recipients", "active"),
        },
        {
            "title": gettext_lazy("Risk filters (optional)"),
            "fields": ("filter_status", "filter_unit", "filter_owner"),
            "secondary": True,
        },
    )

    class Meta(GRCReportForm.Meta):
        model = GRCReportProfile
        fields = ["name", "kind", "unit", "cadence", "recipients", "active", "columns"]
        labels = {
            "name": gettext_lazy("Template name"),
            "kind": gettext_lazy("Reporting type"),
            "unit": gettext_lazy("Unit"),
            "cadence": gettext_lazy("Frequency"),
            "active": gettext_lazy("Generate pending items in the coming periods"),
        }

    def _post_clean(self):
        StyledModelForm._post_clean(self)
        if not self.errors:
            from django.utils import timezone

            values = {
                field: getattr(self.instance, field)
                for field in ["program", "unit", "kind", "cadence", "columns", "filters"]
            }
            report = GRCReport(**values, period_start=timezone.localdate(), period_end=timezone.localdate())
            try:
                validate_parameters(report)
            except forms.ValidationError as exc:
                self.add_error("columns" if getattr(exc, "code", None) == "columns" else None, exc)
