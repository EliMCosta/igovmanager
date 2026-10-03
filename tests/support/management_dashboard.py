"""Helpers shared by the management dashboard tests."""

from __future__ import annotations

from django.urls import reverse

from governance.models import ReferenceValue


def _reference(kind: str, code: str) -> ReferenceValue:
    return ReferenceValue.objects.get(kind=kind, code=code)


def _kpi(response, label: str) -> dict:
    return next(item for item in response.context["kpis"] if item["label"] == label)


def _select_unit(client, unit, *, next_url=None):
    return client.post(
        reverse("management:unit-scope-select"),
        {
            "unit": str(unit.pk) if unit else "",
            "next": next_url or reverse("management:index"),
        },
    )
