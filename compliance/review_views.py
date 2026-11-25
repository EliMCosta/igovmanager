from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext, gettext_lazy, ngettext
from django.views.decorators.http import require_POST

from compliance.models import (
    AssessmentState,
    BaselineRevision,
    BaselineState,
    ControlTest,
    ControlTestRevision,
    FindingAction,
    FindingSeverity,
)
from compliance.permissions import (
    can_create_finding_action,
    can_export_program,
    can_manage_program,
    can_review_program,
    ensure_program_access,
    scoped_assessments,
    scoped_findings,
)
from compliance.services import dispositions, procedures
from compliance.view_helpers import login_required
from governance.forms import FieldlessErrorsMixin


class RevisionForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from core.semver_forms import configure_version_form

        configure_version_form(self)

    class Meta:
        model = ControlTestRevision
        fields = ["semver", *list(procedures.CONTENT)]
        labels = {
            "name": gettext_lazy("Name"),
            "objective": gettext_lazy("Objective"),
            "procedure": gettext_lazy("Procedure"),
            "expected_result": gettext_lazy("Expected result"),
        }
        widgets = {
            f: forms.Textarea(attrs={"rows": 3, "class": "ui-input"})
            for f in procedures.CONTENT
            if f != "name"
        }


@login_required
def test_revisions(request, pk):
    test = get_object_or_404(ControlTest.objects.select_related("program_control__baseline__program"), pk=pk)
    program = test.program_control.baseline.program
    ensure_program_access(request.user, program)
    draft = test.revisions.filter(state__in=["DRAFT", "RETURNED"]).first()
    form = RevisionForm(
        request.POST if request.POST.get("action") == "draft" else None,
        instance=draft or ControlTestRevision(test=test),
        initial={f: getattr(draft or test, f) for f in procedures.CONTENT},
    )
    if request.method == "POST":
        try:
            action = request.POST.get("action")
            if action == "draft" and form.is_valid():
                procedures.draft_revision(test, request.user, **form.cleaned_data)
            elif action in {"submit", "approve", "return"}:
                revision = get_object_or_404(test.revisions, pk=request.POST.get("revision"))
                if action == "submit":
                    reviewer_id = request.POST.get("reviewer", "")
                    reviewer = (
                        get_user_model().objects.filter(pk=reviewer_id).first()
                        if reviewer_id.isdecimal()
                        else None
                    )
                    if reviewer is None:
                        raise ValidationError(gettext("Select the reviewer."))
                    procedures.submit_revision(revision, request.user, reviewer)
                else:
                    procedures.review_revision(
                        revision,
                        request.user,
                        approve=action == "approve",
                        notes=request.POST.get("notes", ""),
                    )
            else:
                raise ValidationError(gettext("Check the procedure data."))
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        else:
            return redirect("compliance:test-revisions", pk=pk)
    reviewers = [
        u
        for u in get_user_model()
        .objects.filter(is_active=True, is_superuser=False)
        .exclude(pk=request.user.pk)
        if can_review_program(u, program)
    ]
    return render(
        request,
        "grc/test_revisions.html",
        {
            "test": test,
            "procedure_compatible": bool(procedures.approved_procedure(test)),
            "reuses": test.reuses.select_related("source_revision", "adopted_by"),
            "form": form,
            "revisions": test.revisions.select_related("author", "reviewer"),
            "reviewers": reviewers,
            "is_superseded": test.program_control.baseline.state == BaselineState.SUPERSEDED,
            "can_manage": (
                can_manage_program(request.user, program)
                and test.program_control.baseline.state != BaselineState.SUPERSEDED
            ),
        },
    )


class DispositionForm(FieldlessErrorsMixin, forms.Form):
    severity = forms.ChoiceField(
        label=gettext_lazy("Severity"),
        choices=[("", gettext_lazy("Select…"))]
        + [(value, label) for value, label in FindingSeverity.choices if value != FindingSeverity.UNTRIAGED],
        help_text=gettext_lazy("Classify the exposure and justify its priority in the reason below."),
    )
    action = forms.ModelChoiceField(
        label=gettext_lazy("Existing action"), queryset=FindingAction.objects.none(), required=False
    )

    decision = forms.ChoiceField(
        label=gettext_lazy("Destination"),
        choices=[
            ("", gettext_lazy("Select…")),
            ("CORRECT", gettext_lazy("Correct execution")),
            ("REPLAN", gettext_lazy("Review planning")),
            ("KEEP", gettext_lazy("Keep planning")),
        ],
    )
    rationale = forms.CharField(label=gettext_lazy("Reason"), widget=forms.Textarea(attrs={"rows": 3}))
    title = forms.CharField(label=gettext_lazy("Action"), max_length=240, required=False)
    description = forms.CharField(
        label=gettext_lazy("Work to perform"),
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text=gettext_lazy(
            "Address the immediate defect and its cause. Include resources, proof of success and recurrence prevention."
        ),
    )
    owner = forms.ModelChoiceField(
        label=gettext_lazy("Owner"), queryset=get_user_model().objects.none(), required=False
    )
    due_date = forms.DateField(
        label=gettext_lazy("Deadline"),
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        help_text=gettext_lazy(
            "The action plan establishes the finding deadline if none is set. Extending an agreed deadline requires a justified extension."
        ),
    )

    def __init__(self, *args, actor, finding, **kwargs):
        super().__init__(*args, **kwargs)
        if finding.severity != FindingSeverity.UNTRIAGED:
            self.initial.setdefault("severity", finding.severity)
            if self.is_bound and "severity" not in self.data:
                self.data = self.data.copy()
                self.data["severity"] = finding.severity
        from compliance.forms import _active_users_for_program
        from core.forms import picker_label
        from core.holder_forms import holderize
        from core.models import CapabilityCode

        actions = finding.actions.exclude(status="CANCELLED")
        self.fields["action"].queryset = actions
        if not self.is_bound:
            candidates = list(actions.values_list("pk", flat=True)[:2])
            if len(candidates) == 1:
                self.initial.setdefault("action", candidates[0])
                self.fields["action"].help_text = gettext(
                    "The existing action is selected. Clear the selection to create a new action."
                )
        # The action is created by create_finding_action, whose owner needs findings create.
        self.fields["owner"].queryset = _active_users_for_program(
            finding.program, CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, "create"
        )
        self.fields["owner"].label_from_instance = picker_label
        self.proposal = finding.assessment.correction_proposal if finding.assessment_id else {}
        if self.proposal and not self.is_bound:
            for name in ("title", "description", "owner", "due_date"):
                self.initial.setdefault(name, self.proposal.get(name))
        holderize(
            self,
            "owner",
            grant=(CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, "create", str(finding.program.unit_id or "")),
        )
        self.has_actions = actions.exists()
        if not self.has_actions:
            self.fields["action"].widget = forms.HiddenInput()
        if not can_manage_program(actor, finding.program):
            self.fields["decision"].choices = [
                choice for choice in self.fields["decision"].choices if choice[0] != "REPLAN"
            ]
        if self.is_bound and (self.data.get("decision") == "KEEP" or self.data.get("action")):
            # Existing actions and KEEP need no new assignment; ignore the hidden proposal fields.
            unused = ["title", "description", "owner", "due_date"]
            if self.data.get("decision") == "KEEP":
                unused.append("action")
            self.data = self.data.copy()
            for name in unused:
                self.data[name] = ""


@login_required
def finding_disposition(request, pk):
    from core.module_access import availability_for_request, require_modules

    finding = get_object_or_404(scoped_findings(request.user), pk=pk)
    if not can_create_finding_action(request.user, finding):
        raise PermissionDenied(
            gettext("Only the finding owner, coordinating findings in its program, decides its destination.")
        )
    request.finding_navigation_source = (
        "compliance-external-reports" if finding.external_report_id else "compliance-assessments"
    )
    form = DispositionForm(request.POST or None, actor=request.user, finding=finding)
    if request.method == "POST" and form.is_valid():
        if form.cleaned_data["decision"] == "REPLAN":
            require_modules(request, "compliance-programs")
        try:
            dispositions.decide_disposition(finding, request.user, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            return redirect("compliance:finding-detail", pk=pk)
    if not availability_for_request(request).enabled("compliance-programs"):
        form.fields["decision"].choices = [
            choice for choice in form.fields["decision"].choices if choice[0] != "REPLAN"
        ]
    if request.method == "POST" and request.POST.get("inline") == "1":
        from compliance.views import finding_detail

        return finding_detail(request, pk, disposition_form=form)
    return render(
        request,
        "grc/disposition.html",
        {"finding": finding, "form": form, "disposition": getattr(finding, "disposition", None)},
    )


@login_required
@require_POST
@transaction.atomic
def request_rta(request, pk):
    a = get_object_or_404(scoped_assessments(request.user), pk=pk, state=AssessmentState.APPROVED)
    if not can_export_program(request.user, a.campaign.program):
        raise PermissionDenied
    from compliance.services.reports import create_rta

    create_rta(a, request.user)
    messages.success(request, gettext("RTA requested. The file will be available in Compliance reports."))
    return redirect("compliance:report-list")


@login_required
def baseline_procedures(request, pk):
    """Prepare procedures for a whole baseline: generate SCF drafts, submit and approve in bulk."""
    from core.bulk import report_bulk, run_bulk, selected_ids
    from core.models import CapabilityCode
    from core.review import reviewer_queryset

    baseline = get_object_or_404(BaselineRevision.objects.select_related("program"), pk=pk)
    program = baseline.program
    ensure_program_access(request.user, program)
    reviewers = reviewer_queryset(
        roles=(CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,),
        unit_id=program.unit_id,
        exclude_user_ids=[request.user.pk],
    )
    revisions = ControlTestRevision.objects.filter(test__program_control__baseline=baseline).select_related(
        "test__program_control__control", "author", "reviewer"
    )
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "generate":
            try:
                created = procedures.generate_draft_procedures(baseline, request.user)
            except ValidationError as exc:
                messages.error(request, " ".join(exc.messages))
            except PermissionDenied:
                messages.error(request, gettext("You are not allowed to create procedures in this program."))
            else:
                messages.success(
                    request,
                    ngettext(
                        "%(count)s draft procedure created from SCF.",
                        "%(count)s draft procedures created from SCF.",
                        len(created),
                    )
                    % {"count": len(created)},
                )
        elif action in {"submit", "approve"}:
            chosen = list(revisions.filter(pk__in=selected_ids(request)))
            if action == "submit":
                reviewer_id = request.POST.get("reviewer", "")
                reviewer = (
                    next((u for u in reviewers if str(u.pk) == reviewer_id), None) if reviewer_id else None
                )
                outcome = run_bulk(
                    chosen, lambda revision: procedures.submit_revision(revision, request.user, reviewer)
                )
            else:
                outcome = run_bulk(
                    chosen, lambda revision: procedures.review_revision(revision, request.user, approve=True)
                )
            report_bulk(
                request, outcome, label=lambda revision: f"{revision.test.program_control.control.code}"
            )
        else:
            raise PermissionDenied
        return redirect("compliance:baseline-procedures", pk=baseline.pk)
    can_manage = (
        can_manage_program(request.user, program, action="create")
        and baseline.state != BaselineState.SUPERSEDED
    )
    untested = procedures.controls_without_active_test(baseline)
    drafts = list(
        revisions.filter(state__in=["DRAFT", "RETURNED"], author=request.user).order_by(
            "test__program_control__control__code"
        )
    )
    return render(
        request,
        "compliance/baseline_procedures.html",
        {
            "baseline": baseline,
            "reused_tests": baseline.controls.filter(tests__reuses__isnull=False)
            .select_related("control")
            .prefetch_related("tests__approved_revision", "tests__reuses__adopted_by")
            .distinct(),
            "drafts": drafts,
            "reviews": revisions.filter(state="REVIEW", reviewer=request.user).order_by(
                "test__program_control__control__code"
            ),
            "reviewers": list(reviewers) if drafts else [],
            "can_manage": can_manage,
            "untested_count": untested.count() if can_manage else 0,
        },
    )
