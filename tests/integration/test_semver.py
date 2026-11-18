import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.urls import reverse

from core.models import Role
from core.semver import INITIAL_VERSION, automatic, parse, suggest, validate
from governance.models import RiskPolicy


@pytest.mark.parametrize("value", ["0.0.0", "1.2.3", "1.0.0-alpha.1", "1.0.0-beta.2", "1.0.0-rc.10"])
def test_valid_versions(value):
    validate(value)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "1",
        "1.0",
        "v1.0.0",
        "01.0.0",
        "1.0.0-alpha",
        "1.0.0-alpha.0",
        "1.0.0-alpha.01",
        "1.0.0-preview.1",
        "1.0.0+build",
        "1.0.0\n",
        " 1.0.0",
    ],
)
def test_invalid_versions(value):
    with pytest.raises(ValidationError):
        validate(value)


def test_suggestions_and_precedence():
    assert automatic([]) == INITIAL_VERSION
    assert suggest("1.2.3", change="major") == "2.0.0"
    assert suggest("1.2.3", change="minor") == "1.3.0"
    assert suggest("1.2.3") == "1.2.4"
    assert suggest("1.0.0-alpha.2", change="phase", existing=["1.0.0-alpha.10"]) == "1.0.0-alpha.11"
    assert suggest("1.0.0-rc.1", change="phase", phase="") == "1.0.0"
    assert (
        parse("1.0.0-alpha.2")
        < parse("1.0.0-alpha.10")
        < parse("1.0.0-beta.1")
        < parse("1.0.0-rc.1")
        < parse("1.0.0")
    )
    assert suggest("1.2.3", existing=["2.0.0"]) == "1.2.4"


@pytest.mark.django_db
def test_policy_identity_and_database_guards():
    row = RiskPolicy.objects.first()
    assert row.semver == "0.0.1"
    with pytest.raises(ValidationError):
        row.semver = "1.0.0"
        row.save()
    with pytest.raises(IntegrityError), transaction.atomic():
        RiskPolicy.objects.filter(pk=row.pk).update(semver="1.0.0")
    with pytest.raises(IntegrityError), transaction.atomic():
        RiskPolicy.objects.filter(pk=row.pk).update(semver="invalid")


@pytest.mark.django_db
def test_all_business_tables_have_format_and_scope_constraints():
    from django.db import connection

    scopes = {
        "governance_planningfoundationrevision": ("cycle_id",),
        "governance_ictplanrevision": ("plan_id",),
        "governance_guidingdocumentrevision": ("document_id",),
        "governance_riskpolicy": (),
        "governance_processmodelrevision": ("version_process_id",),
        "governance_grcreport": ("version_series",),
        "governance_publishedsnapshot": ("publication_id",),
        "compliance_baselinerevision": ("program_id",),
        "compliance_controltestrevision": ("test_id",),
        "compliance_externalauditdiligenceresponse": ("diligence_id",),
        "compliance_findingresponse": ("finding_id",),
    }
    with connection.cursor() as cursor:
        for table, scope in scopes.items():
            constraints = connection.introspection.get_constraints(cursor, table)
            assert any(
                name.endswith("semver_format") and data["check"] for name, data in constraints.items()
            ), table
            assert any(
                name.endswith("semver_unique")
                and data["unique"]
                and set(data["columns"]) == {*scope, "semver"}
                for name, data in constraints.items()
            ), table


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_automatic_and_explicit_policy_versions():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections

    template = RiskPolicy.objects.first() or RiskPolicy()
    values = {
        f.attname: getattr(template, f.attname)
        for f in template._meta.concrete_fields
        if not f.primary_key and f.name not in {"created_at", "updated_at", "version", "semver", "state"}
    }

    def attempt(number, version, barrier):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            policy = RiskPolicy(**values, version=number, semver=version, state="DRAFT")
            policy.save()
            return policy.semver
        except ValidationError:
            return "conflict"
        finally:
            close_old_connections()

    barrier = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda args: attempt(*args), [(100, "1.0.0", barrier), (101, "1.0.0", barrier)])
        )
    assert sorted(results) == ["1.0.0", "conflict"]
    barrier = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda args: attempt(*args), [(102, "", barrier), (103, "", barrier)]))
    assert sorted(results, key=parse) == ["1.0.1", "1.0.2"]


@pytest.mark.django_db
def test_policy_form_numbers_the_business_version_itself(client, user_factory):
    from governance.forms import RiskPolicyForm

    defaults = RiskPolicy()
    fields = [
        "appetite_level",
        "capacity_level",
        "escalation_level",
        "review_interval_months",
        "effective_from",
        "next_review",
    ]
    cells = {f"level_matrix_{cell.replace(',', '_')}": level for cell, level in defaults.level_matrix.items()}
    form = RiskPolicyForm(
        data={**{name: getattr(defaults, name) for name in fields}, **cells, "version": 9999}
    )
    assert form.is_valid(), form.errors
    assert form.fields["version"].widget.is_hidden
    assert form.fields["semver"].widget.is_hidden
    assert not form.fields["semver"].required
    policy = form.save()
    validate(policy.semver)  # numbered automatically
    assert policy.version != 9999
    client.force_login(user_factory(role=Role.GOVERNANCE_MANAGER))
    page = client.get(reverse("management:risk-policy-list")).content.decode()
    assert f"<strong>{policy.version}</strong>" in page
    assert policy.semver not in page


@pytest.mark.django_db
def test_explicit_choice_replaces_an_unreserved_automatic_suggestion():
    policy = RiskPolicy(version=300)
    policy.full_clean()
    policy.semver = "3.0.0"
    policy.save()
    assert RiskPolicy.objects.get(pk=policy.pk).semver == "3.0.0"
