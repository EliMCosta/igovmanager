"""Row selection and bulk actions that reuse the per-record service functions.

Each selected record runs the same service call a detail page would, inside its
own savepoint, so one refusal never undoes the rows that succeeded. The caller
reports what worked and lists every row that did not, with the reason.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from uuid import UUID

from django.contrib import messages
from django.core.exceptions import BadRequest, PermissionDenied, ValidationError
from django.db import transaction
from django.http import HttpRequest
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext, ngettext

BULK_SELECTION_LIMIT = 100


@dataclass
class BulkOutcome:
    succeeded: list = field(default_factory=list)
    failed: list[tuple[object, str]] = field(default_factory=list)


def error_text(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        if hasattr(exc, "message_dict"):
            return " ".join(str(message) for values in exc.message_dict.values() for message in values)
        return " ".join(str(message) for message in exc.messages)
    if exc.args and isinstance(exc.args[0], str) and exc.args[0]:
        return exc.args[0]
    return gettext("You are not allowed to change this record.")


def selected_ids(request: HttpRequest, name: str = "ids") -> list[UUID]:
    """Distinct UUIDs posted for the selection, in the order the rows were shown."""
    values = request.POST.getlist(name)
    if len(values) > BULK_SELECTION_LIMIT:
        raise BadRequest(
            gettext("Select at most %(limit)s rows at a time.") % {"limit": BULK_SELECTION_LIMIT}
        )
    result: list[UUID] = []
    for value in values:
        try:
            identifier = UUID(value)
        except ValueError as exc:
            raise BadRequest(gettext("Invalid selection.")) from exc
        if identifier not in result:
            result.append(identifier)
    return result


def run_bulk(items: Iterable, action: Callable[[object], object]) -> BulkOutcome:
    outcome = BulkOutcome()
    for item in items:
        try:
            with transaction.atomic():
                action(item)
        except (ValidationError, PermissionDenied) as exc:
            outcome.failed.append((item, error_text(exc)))
        else:
            outcome.succeeded.append(item)
    return outcome


def report_bulk(request: HttpRequest, outcome: BulkOutcome, *, label: Callable[[object], str] = str) -> None:
    if outcome.succeeded:
        count = len(outcome.succeeded)
        messages.success(
            request,
            ngettext("%(count)s record updated.", "%(count)s records updated.", count) % {"count": count},
        )
    for item, reason in outcome.failed:
        messages.error(
            request,
            gettext("Not updated: %(record)s — %(reason)s") % {"record": label(item), "reason": reason},
        )


def return_url(request: HttpRequest, fallback: str) -> str:
    target = request.POST.get("next", "").strip()
    if target and url_has_allowed_host_and_scheme(
        target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return target
    return reverse(fallback)
