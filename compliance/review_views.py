from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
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
    class Meta:
        model = ControlTestRevision
        fields = list(procedures.CONTENT)
        labels = {
            "name": "Nome",
            "objective": "Objetivo",
            "procedure": "Procedimento",
            "expected_result": "Resultado esperado",
        }
        widgets = {
            f: forms.Textarea(attrs={"rows": 3, "class": "form-control"})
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
                raise ValidationError("Confira os dados do procedimento.")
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
        label="Destinação",
        choices=[
            ("CORRECT", "Corrigir execução"),
            ("REPLAN", "Revisar planejamento"),
            ("KEEP", "Manter planejamento"),
        ],
    )
    rationale = forms.CharField(label="Justificativa", widget=forms.Textarea(attrs={"rows": 3}))
    title = forms.CharField(label="Providência", required=False)
    owner = forms.ModelChoiceField(
        label="Responsável", queryset=get_user_model().objects.filter(is_active=True), required=False
    )
    due_date = forms.DateField(label="Prazo", required=False, widget=forms.DateInput(attrs={"type": "date"}))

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
    messages.success(request, "RTA solicitado. O arquivo estará disponível em Exportações e relatórios.")
    return redirect("compliance:report-list")
