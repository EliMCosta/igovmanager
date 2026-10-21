"""An institutional strategic plan (PEI) with an objective (OEI) and its indicators, shared by the
institutional target tests and the measurement-history migration test."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.utils import timezone

from core.models import Role
from governance.models import (
    GovernanceBody,
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentSourceKind,
    GuidingDocumentVisibility,
    IndicatorDirection,
    IndicatorManagementLevel,
    IndicatorNature,
    IndicatorPeriodicity,
    InstitutionalObjective,
    InstitutionalObjectiveVersion,
    PerformanceIndicator,
    ReferenceValue,
    ReferenceValueKind,
)

TARGET_VALUE = Decimal("90.0000")


def unit_measure() -> ReferenceValue:
    return ReferenceValue.objects.get(kind=ReferenceValueKind.INDICATOR_UNIT, code="PERCENT")


def future_year(value, years: int):
    try:
        return value.replace(year=value.year + years)
    except ValueError:
        return value.replace(year=value.year + years, day=28)


@pytest.fixture
def pei(user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, username="pei.manager")
    today = timezone.localdate()
    january = today.replace(month=1, day=1)
    body = GovernanceBody.objects.create(
        code="CONS-PEI",
        name="Board of Directors",
        mandate="Approve the strategic plan.",
        chair=manager,
    )
    document = GuidingDocument.objects.create(
        code="PEI-2026",
        kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
        owner=manager,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    revision = GuidingDocumentRevision.objects.create(
        document=document,
        revision=1,
        title="Strategic Plan 2026–2030",
        summary="Institutional strategic plan.",
        mission="Provide solutions that develop the organization.",
        vision="Be a national reference in public management.",
        values="Integrity\nInnovation\nTransparency",
        issuer="Senior management",
        reference="PEI-2026-R1",
        jurisdiction="Institutional",
        approval_body=body,
        published_on=today,
        effective_from=january,
        effective_to=future_year(january, 4).replace(month=12, day=31),
        next_review=future_year(today, 1),
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://planning.example.invalid/pei-2026",
        created_by=manager,
    )
    return document, revision, manager


@pytest.fixture
def oei(pei):
    document, revision, _ = pei
    identity = InstitutionalObjective.objects.create(document=document, code="OEI-01")
    version = InstitutionalObjectiveVersion.objects.create(
        objective=identity,
        document_revision=revision,
        title="Provide integrated technology solutions",
        description="Strategic technology guideline.",
        expected_outcome="Integrated and measurable digital services.",
    )
    return identity, version


def institutional_indicator(identity, manager, *, code="IE01") -> PerformanceIndicator:
    return PerformanceIndicator.objects.create(
        code=code,
        name="Percentage of agreed deliveries completed",
        description="Completed deliveries over agreed deliveries in the fiscal year.",
        owner=manager,
        institutional_objective=identity,
        unit_of_measure=unit_measure(),
        management_level=IndicatorManagementLevel.STRATEGIC,
        nature=IndicatorNature.OUTCOME,
        direction=IndicatorDirection.AT_LEAST,
        target_value=TARGET_VALUE,
        periodicity=IndicatorPeriodicity.ANNUAL,
        calculation_method="Completed deliveries / agreed deliveries x 100.",
    )
