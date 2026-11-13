from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.utils.translation import gettext
from django.views.decorators.http import require_POST

from .discussion import add_record_comment, can_comment, follow_record, link, record_for
from .forms import CommentForm


@login_required
@require_POST
def record_comment(request: HttpRequest, pk, kind: str) -> HttpResponse:
    record = record_for(request.user, kind, pk)
    if not can_comment(request.user, kind, record):
        raise PermissionDenied(gettext("You are not allowed to comment on this record."))
    form = CommentForm(request.POST)
    if form.is_valid():
        comment = add_record_comment(
            actor=request.user, kind=kind, record=record, body=form.cleaned_data["body"]
        )
        messages.success(request, gettext("Comment added."))
        if comment.unnotified_mentions:
            messages.warning(
                request,
                gettext("Not notified (unknown user or no access to this record): %(names)s")
                % {"names": ", ".join(f"@{name}" for name in comment.unnotified_mentions)},
            )
    else:
        messages.error(request, gettext("Write a comment."))
    return redirect(link(kind, record))


@login_required
@require_POST
def record_follow(request: HttpRequest, pk, kind: str) -> HttpResponse:
    record = record_for(request.user, kind, pk)
    follow_record(
        actor=request.user, kind=kind, record=record, enabled=request.POST.get("enabled", "1") == "1"
    )
    messages.success(request, gettext("Monitoring updated."))
    return redirect(link(kind, record))
