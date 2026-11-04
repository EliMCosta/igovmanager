from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext, gettext_lazy

from core.forms import picker_label
from core.models import AuditEvent
from governance.models import Publication, PublicationCorrectionRequest
from governance.services import publication_corrections as domain
from governance.services.publication_sources import (
    _can_open_publication_source,
    can_correct_source,
    publication_source,
    source_url,
)


class CorrectionForm(forms.Form):
    description = forms.CharField(label=gettext_lazy("Correction requested"), widget=forms.Textarea)
    assignee = forms.ModelChoiceField(
        label=gettext_lazy("Responsible for correction"), queryset=get_user_model().objects.none()
    )

    def __init__(self, *args, publication, **kwargs):
        super().__init__(*args, **kwargs)
        choices = domain.eligible_correctors(publication)
        self.fields["assignee"].queryset = get_user_model().objects.filter(
            pk__in=[person.pk for person in choices]
        )
        self.fields["assignee"].label_from_instance = picker_label
        if not choices:
            self.fields["assignee"].help_text = gettext(
                "No active person has access to correct this source. Ask the responsible unit to designate an authorized person."
            )
        source = publication_source(publication)
        owner_id = getattr(source, "owner_id", None)
        if owner_id in {person.pk for person in choices}:
            self.initial["assignee"] = owner_id


@login_required
def create(request, publication_pk):
    publication = get_object_or_404(Publication, pk=publication_pk)
    if not domain.can_request_correction(request.user, publication):
        raise PermissionDenied
    active = publication.correction_requests.filter(state__in=["OPEN", "ANSWERED"]).first()
    if active:
        return redirect("management:publication-correction-detail", pk=active.pk)
    form = CorrectionForm(request.POST or None, publication=publication)
    if request.method == "POST" and form.is_valid():
        try:
            item = domain.request_correction(publication, request.user, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, gettext("Correction requested."))
            return redirect("management:publication-correction-detail", pk=item.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext("Request source correction"),
            "submit_label": gettext("Request source correction"),
            "cancel_url": reverse("management:publication-detail", args=[publication.pk]),
        },
    )


@login_required
def detail(request, pk):
    item = get_object_or_404(
        PublicationCorrectionRequest.objects.select_related("publication", "requested_by", "assignee"), pk=pk
    )
    if not domain.can_view_request(request.user, item):
        raise PermissionDenied
    source = publication_source(item.publication)
    editor = domain.can_manage_correction(request.user, item.publication)
    responder = item.assignee_id == request.user.pk and can_correct_source(request.user, source)
    response_text = ""
    if request.method == "POST":
        assignee = None
        if request.POST.get("action") == "reassign":
            try:
                assignee = get_user_model().objects.filter(pk=request.POST.get("assignee")).first()
            except (ValueError, TypeError):
                pass
        try:
            domain.transition_correction(
                item,
                request.user,
                action=request.POST.get("action"),
                text=request.POST.get("text", ""),
                assignee=assignee,
                version=request.POST.get("version", ""),
            )
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
            response_text = request.POST.get("text", "")
            item.refresh_from_db()
        else:
            messages.success(request, gettext("Correction request updated."))
            return redirect("management:publication-correction-detail", pk=item.pk)
    return render(
        request,
        "management/publication_correction_detail.html",
        {
            "correction": item,
            "can_manage_correction": editor,
            "can_answer": responder and item.state == "OPEN",
            "response_text": response_text,
            "publication_label": item.publication.title if editor else "",
            "source_label": str(source)
            if source is not None and _can_open_publication_source(request.user, source)
            else "",
            "source_url": source_url(source)
            if source is not None and _can_open_publication_source(request.user, source)
            else "",
            "correctors": domain.eligible_correctors(item.publication)
            if editor and item.state in {"OPEN", "ANSWERED"}
            else [],
            "history": AuditEvent.objects.filter(
                object_type=item._meta.label_lower,
                object_id=str(item.pk),
                action__startswith="WORKFLOW_EDITORIAL_CORRECTION_",
            )
            .select_related("actor")
            .order_by("id"),
        },
    )
