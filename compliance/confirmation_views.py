from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext, gettext_lazy

from compliance.permissions import downloadable_evidence, scoped_findings
from compliance.services.confirmation import can_confirm_correction, confirm_correction
from compliance.view_helpers import login_required


class ConfirmationForm(forms.Form):
    result = forms.ChoiceField(
        label=gettext_lazy("Decision"),
        choices=[
            ("PASS", gettext_lazy("Confirm correction")),
            ("FAIL", gettext_lazy("Return for correction")),
        ],
        widget=forms.Select(attrs={"class": "ui-select"}),
    )
    notes = forms.CharField(
        label=gettext_lazy("Evidence review and conclusion"),
        help_text=gettext_lazy(
            "Identify the evidence, scope and checks performed, including correction of the cause. Confirm or return with reasons. Request targeted tests when evidence is insufficient; a complete new campaign is not mandatory."
        ),
        widget=forms.Textarea(attrs={"class": "ui-input", "rows": 4}),
    )


@login_required
def finding_confirm(request, pk):
    finding = get_object_or_404(scoped_findings(request.user).select_related("program"), pk=pk)
    if not can_confirm_correction(request.user, finding):
        raise PermissionDenied
    form = ConfirmationForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            confirm_correction(finding, request.user, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(
                request,
                gettext("Correction confirmed.")
                if form.cleaned_data["result"] == "PASS"
                else gettext("Correction returned with the reviewer's explanation."),
            )
            return redirect("compliance:finding-detail", pk=pk)
    if request.method == "POST" and request.POST.get("inline") == "1":
        from compliance.views import finding_detail

        return finding_detail(request, pk, confirmation_form=form)
    actions = (
        finding.actions.exclude(status="CANCELLED")
        .prefetch_related("evidence")
        .select_related("completed_by")
    )
    evidence = [item for action in actions for item in action.evidence.all()]
    return render(
        request,
        "compliance/finding_confirm.html",
        {
            "finding": finding,
            "actions": actions,
            "form": form,
            "title": gettext("Confirm correction"),
            "cancel_url": reverse("compliance:finding-detail", args=[pk]),
            "downloadable_evidence": downloadable_evidence(request.user, evidence),
        },
    )
