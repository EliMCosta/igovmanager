from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.http import require_POST

from compliance.models import ControlTest, ControlTestRevision
from compliance.permissions import (
    can_export_program,
    can_manage_program,
    can_review_program,
    ensure_program_access,
    scoped_assessments,
    scoped_findings,
)
from compliance.services import dispositions, procedures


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
                    reviewer = get_object_or_404(get_user_model(), pk=request.POST.get("reviewer"))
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
        for u in get_user_model().objects.filter(is_active=True).exclude(pk=request.user.pk)
        if can_review_program(u, program)
    ]
    return render(
        request,
        "grc/test_revisions.html",
        {
            "test": test,
            "form": form,
            "revisions": test.revisions.select_related("author", "reviewer"),
            "reviewers": reviewers,
            "can_manage": can_manage_program(request.user, program),
        },
    )


class DispositionForm(forms.Form):
    decision = forms.ChoiceField(
        label=gettext_lazy("Destination"),
        choices=[
            ("CORRECT", gettext_lazy("Correct execution")),
            ("REPLAN", gettext_lazy("Review Planning")),
            ("KEEP", gettext_lazy("Keep Planning")),
        ],
    )
    rationale = forms.CharField(label=gettext_lazy("Reason"), widget=forms.Textarea(attrs={"rows": 3}))
    title = forms.CharField(label=gettext_lazy("Action"), required=False)
    owner = forms.ModelChoiceField(
        label=gettext_lazy("Owner"), queryset=get_user_model().objects.filter(is_active=True), required=False
    )
    due_date = forms.DateField(
        label=gettext_lazy("Time limit"), required=False, widget=forms.DateInput(attrs={"type": "date"})
    )

    def __init__(self, *args, actor, finding, **kwargs):
        super().__init__(*args, **kwargs)
        if not can_manage_program(actor, finding.program):
            self.fields["decision"].choices = [
                choice for choice in self.fields["decision"].choices if choice[0] != "REPLAN"
            ]


@login_required
def finding_disposition(request, pk):
    from core.module_access import availability_for_request, require_modules

    finding = get_object_or_404(scoped_findings(request.user), pk=pk)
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
    return render(
        request,
        "grc/disposition.html",
        {"finding": finding, "form": form, "disposition": getattr(finding, "disposition", None)},
    )


@login_required
@require_POST
@transaction.atomic
def request_rta(request, pk):
    a = get_object_or_404(scoped_assessments(request.user), pk=pk, state="APROVADA")
    if not can_export_program(request.user, a.campaign.program):
        raise PermissionDenied
    from compliance.services.reports import create_rta

    create_rta(a, request.user)
    messages.success(request, gettext("RTA requested. The file will be available in Exports and reports."))
    return redirect("compliance:report-list")


@login_required
def baseline_procedures(request, pk):
    """Prepare procedures for a whole baseline: generate SCF drafts, submit and approve in bulk."""
    from compliance.models import BaselineRevision
    from core.bulk import report_bulk, run_bulk, selected_ids

    baseline = get_object_or_404(BaselineRevision.objects.select_related("program"), pk=pk)
    program = baseline.program
    ensure_program_access(request.user, program)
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
            else:
                messages.success(
                    request,
                    gettext("{value0} draft procedures created from SCF.").format(value0=len(created)),
                )
        elif action in {"submit", "approve"}:
            chosen = list(revisions.filter(pk__in=selected_ids(request)))
            if action == "submit":
                reviewer = get_user_model().objects.filter(pk=request.POST.get("reviewer") or None).first()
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
    reviewers = [
        u
        for u in get_user_model().objects.filter(is_active=True).exclude(pk=request.user.pk)
        if can_review_program(u, program)
    ]
    can_manage = can_manage_program(request.user, program)
    untested = baseline.controls.filter(tests__isnull=True)
    if program.unit_id:
        untested = untested.filter(execution_mode="LOCAL")
    return render(
        request,
        "compliance/baseline_procedures.html",
        {
            "baseline": baseline,
            "drafts": revisions.filter(state__in=["DRAFT", "RETURNED"], author=request.user).order_by(
                "test__program_control__control__code"
            ),
            "reviews": revisions.filter(state="REVIEW", reviewer=request.user).order_by(
                "test__program_control__control__code"
            ),
            "reviewers": reviewers,
            "can_manage": can_manage,
            "untested_count": untested.count() if can_manage else 0,
        },
    )
