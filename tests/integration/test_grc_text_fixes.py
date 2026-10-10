"""GRC round 4 text fixes: baseline sentences and duplicate error, record counts, evidence and cycle names."""

import pytest
from django.template.loader import render_to_string
from django.urls import reverse

from compliance.models import ComplianceProgram, EvidenceArtifact, EvidenceKind
from core.models import Role
from tests.support import compliance as compliance_cases
from tests.support.compliance import configured_baseline

catalog_factory = compliance_cases.catalog_factory
pytestmark = pytest.mark.django_db


def _draft_baseline(catalog_factory, user_factory):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="TEXTS", name="Texts")
    baseline, _item = configured_baseline(program, release, control, manager)
    return manager, baseline, control


@pytest.mark.locale("pt-br")
def test_adding_a_control_twice_names_the_control_in_the_reader_language(
    client, catalog_factory, user_factory
):
    manager, baseline, control = _draft_baseline(catalog_factory, user_factory)
    client.force_login(manager)
    response = client.post(
        reverse("compliance:baseline-add-direct", args=[baseline.pk]),
        {"control": str(control.pk), "rationale": "Again"},
    )
    assert response.status_code == 200
    assert f"O controle {control.code} já é um controle direto desta baseline." in response.text
    assert baseline.direct_controls.filter(control=control).count() == 1


@pytest.mark.parametrize(
    "sentences",
    [
        pytest.param(
            ("1 controls included, 0 changed and 0 removed.", "0 included, 0 changed and 0 removed."),
            marks=pytest.mark.locale("en"),
        ),
        pytest.param(
            ("1 controles incluídos, 0 alterados e 0 retirados.", "0 incluídos, 0 alterados e 0 retirados."),
            marks=pytest.mark.locale("pt-br"),
        ),
    ],
)
def test_baseline_diff_reads_as_whole_sentences(client, catalog_factory, user_factory, sentences):
    manager, baseline, _control = _draft_baseline(catalog_factory, user_factory)
    client.force_login(manager)
    html = client.get(reverse("compliance:baseline-detail", args=[baseline.pk])).text
    assert all(sentence in html for sentence in sentences)


@pytest.mark.parametrize(
    ("total", "expected"),
    [(1, "1</strong> registro encontrado"), (3, "3</strong> registros encontrados")],
)
@pytest.mark.locale("pt-br")
def test_filter_summary_agrees_with_the_count(total, expected):
    html = render_to_string(
        "management/_filter_summary.html", {"active_filter": "Status: open", "filter_total": total}
    )
    assert expected in html


def test_evidence_is_named_by_its_title():
    assert (
        str(EvidenceArtifact(kind=EvidenceKind.LINK, title="Access review minutes"))
        == "Access review minutes"
    )
