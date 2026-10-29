from __future__ import annotations

import csv
import hashlib
import io
from datetime import timedelta
from decimal import Decimal
from itertools import pairwise
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.core.management.base import CommandError
from django.urls import reverse

import tests.support.synthetic_data as synthetic
from compliance.models import (
    AssessmentState,
    CatalogImportStatus,
    ControlAssessment,
    ControlResponsibility,
    ResponsibilityKind,
    SCFCatalogImport,
)
from config.settings import env_json_object
from core.models import (
    AssignmentSource,
    AuditEvent,
    BackgroundJob,
    JobStatus,
    Role,
    RoleAssignment,
    TotpEnrollmentAuthorization,
    UserIdentity,
    UserIdentitySource,
)
from governance.models import (
    Contract,
    ContractObligation,
    ICTPlanRevisionState,
    ICTStrategicObjectiveVersion,
    ObligationStatus,
    PlanningArtifactKind,
    PlanningArtifactState,
    PlanningCycle,
    PlanningFoundationState,
    PlanningGuidingDocument,
    PlanningNeedAlignment,
    PlanningNeedCampaignState,
    Publication,
    PublicationState,
    Supplier,
)
from governance.services.planning import generate_plan_artifacts
from integrations.models import GLPIConnection, GLPIVersion
from tests.support.acceptance import ACCEPTANCE_ADMIN_USERNAME as ACCEPTANCE_ADMIN_USERNAME
from tests.support.acceptance import ACCEPTANCE_OPERATOR_USERNAME as ACCEPTANCE_OPERATOR_USERNAME
from tests.support.acceptance import CONTINGENCY_ADMIN_USERNAME as CONTINGENCY_ADMIN_USERNAME
from tests.support.acceptance import DENIED_DIRECTORY_USERNAME as DENIED_DIRECTORY_USERNAME
from tests.support.acceptance import DIRECTORY_IDENTITIES as DIRECTORY_IDENTITIES
from tests.support.acceptance import _bootstrap_contingency_admin as _bootstrap_contingency_admin
from tests.support.acceptance import _bootstrap_operator as _bootstrap_operator
from tests.support.acceptance import _bootstrap_units_and_role_admin as _bootstrap_units_and_role_admin
from tests.support.acceptance import _materialize_directory_users as _materialize_directory_users
from tests.support.acceptance import require_acceptance_mode as require_acceptance_mode
from tests.support.acceptance import strict_env_bool as strict_env_bool
from tests.support.paths import REPO_ROOT as REPO_ROOT


def small_scf_csv() -> bytes:
    headers = [
        "SCF Domain",
        "SCF Control",
        "SCF #",
        "Secure Controls Framework (SCF) Control Description",
        "Conformity Validation Cadence",
        "Evidence Request List (ERL) #",
        "SCF Control Question",
        "Relative Control Weighting",
        "PPTDF Applicability",
        "NIST CSF Function Grouping",
        "Possible Solutions & Considerations - Micro-Small Business",
        "Possible Solutions & Considerations - Small Business",
        "Possible Solutions & Considerations - Medium Business",
        "Possible Solutions & Considerations - Large Business",
        "Possible Solutions & Considerations - Enterprise",
        "SCRM Focus - Tier 1 Strategic",
        "SCRM Focus - Tier 2 Operational",
        "SCRM Focus - Tier 3 Tactical",
        "SCR-CMM Level 0",
        "SCR-CMM Level 1",
        "SCR-CMM Level 2",
        "SCR-CMM Level 3",
        "SCR-CMM Level 4",
        "SCR-CMM Level 5",
        "SCF Community Derived",
        "SCF Profile Example",
        "ISO 27001\nInternational standard",
        "Minimum Security Requirements",
        "Risk Threat Summary",
        "Control Threat Summary",
        "Risk R-01",
        "Threat MT-01",
        "Errata 2026.2",
    ]
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=headers)
    writer.writeheader()
    for index, code in enumerate(("GOV-01", "PES-07", *reversed(synthetic.SMOKE_CONTROLS)), start=1):
        writer.writerow(
            {
                "SCF Domain": code.split("-")[0],
                "SCF Control": f"Synthetic control {index}",
                "SCF #": code,
                "Secure Controls Framework (SCF) Control Description": "Valid description",
                "Conformity Validation Cadence": "Quarterly",
                "Evidence Request List (ERL) #": f"ERL-{index:02d}",
                "SCF Control Question": "Is the control implemented?",
                "Relative Control Weighting": "5",
                "PPTDF Applicability": "People",
                "NIST CSF Function Grouping": "Govern",
                "Possible Solutions & Considerations - Micro-Small Business": "Solution",
                "Possible Solutions & Considerations - Small Business": "Solution",
                "Possible Solutions & Considerations - Medium Business": "Solution",
                "Possible Solutions & Considerations - Large Business": "Solution",
                "Possible Solutions & Considerations - Enterprise": "Solution",
                "SCRM Focus - Tier 1 Strategic": "x",
                "SCR-CMM Level 0": "Nonexistent",
                "SCR-CMM Level 1": "Initial",
                "SCR-CMM Level 2": "Repeatable",
                "SCR-CMM Level 3": "Defined",
                "SCR-CMM Level 4": "Measured",
                "SCR-CMM Level 5": "Optimized",
                "SCF Community Derived": "SCF-C",
                "SCF Profile Example": "P-01",
                "ISO 27001\nInternational standard": "A.5.1",
                "Risk Threat Summary": "Risk R-01",
                "Control Threat Summary": "Threat MT-01",
                "Risk R-01": "x",
                "Threat MT-01": "x",
            }
        )
    return ("\ufeff" + output.getvalue()).encode()


def test_acceptance_guards_reject_unsafe_or_malformed_flags(monkeypatch):
    monkeypatch.delenv("ACCEPTANCE_MODE", raising=False)
    with pytest.raises(CommandError, match="ACCEPTANCE_MODE=true"):
        require_acceptance_mode()
    monkeypatch.setenv("ACCEPTANCE_MODE", "true")
    require_acceptance_mode()

    monkeypatch.setenv("LOAD_SYNTHETIC_DATA", "yes")
    with pytest.raises(CommandError, match="exactly true or false"):
        strict_env_bool("LOAD_SYNTHETIC_DATA", default=True)
    monkeypatch.setenv("LOAD_SYNTHETIC_DATA", "false")
    assert strict_env_bool("LOAD_SYNTHETIC_DATA", default=True) is False


def test_acceptance_compose_defaults_to_complete_automatic_initialization():
    project_root = REPO_ROOT
    compose = (project_root / "compose.acceptance.yml").read_text(encoding="utf-8")
    initializer = (project_root / "deploy/acceptance/init.sh").read_text(encoding="utf-8")
    bundled_catalog = project_root / "fixtures/scf.csv"

    assert "${ACCEPTANCE_SCF_SOURCE:-./fixtures/scf.csv}:/fixtures/scf.csv:ro,z" in compose
    assert "SCF_CSV_PATH: /fixtures/scf.csv" in compose
    with bundled_catalog.open("rb") as source:
        assert hashlib.file_digest(source, "sha256").hexdigest() == synthetic.EXPECTED_SCF_SHA256
    assert "python manage.py check" in initializer
    assert "python manage.py makemigrations --check --dry-run" in initializer
    assert "python manage.py migrate --noinput" in initializer
    assert "python manage.py migrate --check" in initializer
    assert initializer.index("python manage.py migrate --noinput") < initializer.index(
        "python manage.py bootstrap_acceptance"
    )
    assert "service_completed_successfully" not in compose
    assert compose.count("build: .") == 1
    assert 'test: ["CMD-SHELL", "test -f /app/staticfiles/.acceptance-initialized"]' in compose
    assert 'test: ["CMD-SHELL", "test -f /tmp/acceptance-bootstrap-complete"]' in compose
    assert 'test: ["CMD-SHELL", "test -s /ca/root.crt"]' in compose
    # GLPI's TLS proxy is healthy only once its chain verifies against its own root.
    assert "--no-check-certificate" not in compose
    assert '"--cacert", "/data/caddy/pki/authorities/local/root.crt", "https://glpi-tls.local/"' in compose


def test_ldap_role_map_file_is_exclusive_validated_and_required_to_be_an_object(monkeypatch, tmp_path):
    role_map = tmp_path / "roles.json"
    role_map.write_text('{"group": "VIEWER"}', encoding="utf-8")
    monkeypatch.delenv("LDAP_GROUP_ROLE_MAP", raising=False)
    monkeypatch.setenv("LDAP_GROUP_ROLE_MAP_FILE", str(role_map))
    assert env_json_object("LDAP_GROUP_ROLE_MAP", file_name="LDAP_GROUP_ROLE_MAP_FILE") == {"group": "VIEWER"}

    monkeypatch.setenv("LDAP_GROUP_ROLE_MAP", '{"inline": "ADMIN"}')
    with pytest.raises(ImproperlyConfigured, match="not both"):
        env_json_object("LDAP_GROUP_ROLE_MAP", file_name="LDAP_GROUP_ROLE_MAP_FILE")
    monkeypatch.delenv("LDAP_GROUP_ROLE_MAP", raising=False)
    role_map.write_text("[]", encoding="utf-8")
    with pytest.raises(ImproperlyConfigured, match="JSON object"):
        env_json_object("LDAP_GROUP_ROLE_MAP", file_name="LDAP_GROUP_ROLE_MAP_FILE")


@pytest.mark.django_db
def test_acceptance_creates_password_admin_and_contingency_with_totp_enrollment(monkeypatch):
    monkeypatch.setenv("ACCEPTANCE_ADMIN_PASSWORD", "GovTicDemo!2026")
    monkeypatch.setenv("ACCEPTANCE_CONTINGENCY_PASSWORD", "GovTicDemo!2026")
    units, admin = _bootstrap_units_and_role_admin()
    _bootstrap_contingency_admin()

    assert set(units) == {"ORG", "TIC", "ADM"}
    assert admin.username == ACCEPTANCE_ADMIN_USERNAME
    assert admin.check_password("GovTicDemo!2026")
    assert not admin.is_superuser
    assert RoleAssignment.objects.filter(user=admin, role=Role.ADMIN, unit=None).exists()
    assert UserIdentity.objects.get(user=admin).source == UserIdentitySource.REFERENCE

    contingency = get_user_model().objects.get(username=CONTINGENCY_ADMIN_USERNAME)
    assert contingency.is_superuser and contingency.is_staff
    assert contingency.check_password("GovTicDemo!2026")
    assert TotpEnrollmentAuthorization.objects.filter(user=contingency).exists()

    # A restart after the enrollment window renews it while nothing is enrolled...
    from django.utils import timezone

    from core.models import TotpCredential

    TotpEnrollmentAuthorization.objects.filter(user=contingency).update(expires_at=timezone.now())
    _bootstrap_contingency_admin()
    assert TotpEnrollmentAuthorization.objects.filter(
        user=contingency, expires_at__gt=timezone.now()
    ).exists()
    # ...and keeps an enrolled authenticator.
    TotpEnrollmentAuthorization.objects.filter(user=contingency).delete()
    credential = TotpCredential.objects.create(
        user=contingency, secret="JBSWY3DPEHPK3PXP", confirmed_at=timezone.now()
    )
    _bootstrap_contingency_admin()
    assert TotpCredential.objects.filter(pk=credential.pk).exists()


@pytest.mark.django_db
def test_acceptance_operator_has_explicit_permissions_without_admin_bypass(monkeypatch, client):
    from core.permissions import has_action_capability

    monkeypatch.setenv("ACCEPTANCE_MODE", "true")
    _, admin = _bootstrap_units_and_role_admin()
    _bootstrap_operator()
    _bootstrap_operator()
    operator = get_user_model().objects.get(username=ACCEPTANCE_OPERATOR_USERNAME)
    assert not operator.is_superuser and not operator.is_staff
    assert RoleAssignment.objects.filter(user=operator).count() == 1
    assert has_action_capability(operator, "portfolio.services.manage", "read")
    assert not has_action_capability(admin, "portfolio.services.manage", "read")
    client.force_login(operator)
    assert client.get(reverse("service-list")).status_code == 200
    client.force_login(admin)
    assert client.get(reverse("service-list")).status_code == 403


@pytest.mark.django_db
def test_acceptance_operator_cannot_be_provisioned_outside_acceptance(monkeypatch):
    monkeypatch.setenv("ACCEPTANCE_MODE", "false")
    with pytest.raises(CommandError, match="ACCEPTANCE_MODE"):
        _bootstrap_operator()
    assert not get_user_model().objects.filter(username=ACCEPTANCE_OPERATOR_USERNAME).exists()


@pytest.mark.django_db
def test_acceptance_financial_people_are_scoped_separate_and_idempotent(monkeypatch):
    from core.models import CapabilityCode
    from core.permissions import has_action_capability
    from tests.support.acceptance import FINANCIAL_PERSONAS, _bootstrap_financial_personas

    monkeypatch.setenv("ACCEPTANCE_MODE", "true")
    monkeypatch.setenv("ACCEPTANCE_ADMIN_PASSWORD", "GovTicDemo!2026")
    units, _ = _bootstrap_units_and_role_admin()
    _bootstrap_financial_personas(units)
    _bootstrap_financial_personas(units)
    for username, _, _, role, scope in FINANCIAL_PERSONAS:
        user = get_user_model().objects.get(username=username)
        assert user.check_password("GovTicDemo!2026")
        assert not user.is_superuser and not user.is_staff
        assert not UserIdentity.objects.get(user=user).technical_account
        assert set(user.role_assignments.values_list("role_id", "unit__code")) == {
            (role, code) for code in scope
        }
        own = (
            CapabilityCode.FINANCIAL_PAY if role == Role.PAYMENT_OFFICER else CapabilityCode.FINANCIAL_EXECUTE
        )
        other = (
            CapabilityCode.FINANCIAL_EXECUTE if role == Role.PAYMENT_OFFICER else CapabilityCode.FINANCIAL_PAY
        )
        for code in ("ADM", "TIC", "ORG"):
            assert has_action_capability(user, own, "create", unit_id=str(units[code].pk)) == (code in scope)
            assert not has_action_capability(user, other, "create", unit_id=str(units[code].pk))


def test_acceptance_financial_people_require_acceptance_mode(monkeypatch):
    from tests.support.acceptance import _bootstrap_financial_personas

    monkeypatch.delenv("ACCEPTANCE_MODE", raising=False)
    with pytest.raises(CommandError, match="ACCEPTANCE_MODE"):
        _bootstrap_financial_personas({})


@pytest.mark.django_db
def test_all_directory_personas_materialize_and_inconsistent_identity_is_denied(monkeypatch):
    units, _admin = _bootstrap_units_and_role_admin()
    users = {}
    for identity in DIRECTORY_IDENTITIES:
        user = get_user_model().objects.create_user(username=identity.username)
        for role, unit_code in identity.assignments:
            RoleAssignment.objects.create(
                user=user,
                role=role,
                unit=units.get(unit_code),
                source=AssignmentSource.LDAP,
            )
        users[identity.username] = user

    authenticate = MagicMock(side_effect=lambda _request, username, password: users.get(username))
    monkeypatch.setattr("tests.support.acceptance.LDAPBackend.authenticate", authenticate)
    assert set(_materialize_directory_users()) == {item.username for item in DIRECTORY_IDENTITIES}
    assert authenticate.call_count == len(DIRECTORY_IDENTITIES) + 1

    inconsistent = get_user_model().objects.create_user(username=DENIED_DIRECTORY_USERNAME)
    authenticate.side_effect = lambda _request, username, password: (
        inconsistent if username == DENIED_DIRECTORY_USERNAME else users.get(username)
    )
    with pytest.raises(CommandError, match="should have been refused"):
        _materialize_directory_users()


def test_glpi_named_fixture_is_reused_before_create():
    client = MagicMock()
    client.list.return_value = [{"id": 41, "name": "[ACE] Existing"}]
    assert synthetic._glpi_named(client, "Computer", "[ACE] Existing", {}) == "41"
    client.create.assert_not_called()

    client.list.return_value = []
    client.create.return_value = {"id": 42}
    assert synthetic._glpi_named(client, "Computer", "[ACE] New", {}) == "42"
    client.create.assert_called_once_with("Computer", {"name": "[ACE] New"})


@pytest.mark.django_db
def test_acceptance_glpi_mapping_is_explicit_and_cannot_be_rebound():
    connection = GLPIConnection.objects.create(
        name="GLPI explicit acceptance",
        base_url="https://glpi.example/",
        version=GLPIVersion.V10,
        app_token="app-token",
        user_token="user-token",
    )
    first = Supplier.objects.create(legal_name="Explicitly linked supplier")
    second = Supplier.objects.create(legal_name="Competing supplier")

    mapping = synthetic._bind_acceptance_mapping(
        connection,
        synthetic.ExternalEntityType.SUPPLIER,
        "Supplier",
        "41",
        first.pk,
    )

    assert mapping.local_id == first.pk
    with pytest.raises(CommandError, match="another local link"):
        synthetic._bind_acceptance_mapping(
            connection,
            synthetic.ExternalEntityType.SUPPLIER,
            "Supplier",
            "41",
            second.pk,
        )
    mapping.refresh_from_db()
    assert mapping.local_id == first.pk


@pytest.mark.django_db
def test_matching_dataset_marker_is_reused_and_stale_marker_fails(monkeypatch):
    admin = get_user_model().objects.create_user(username="admin.local")
    AuditEvent.append(
        action=synthetic.DATASET_ACTION,
        object_type="acceptance.dataset",
        object_id=synthetic.DATASET_OBJECT_ID,
        actor=admin,
        metadata={"dataset_version": synthetic.DATASET_VERSION},
    )
    monkeypatch.setenv("ACCEPTANCE_MODE", "true")
    monkeypatch.setattr(synthetic, "verify_synthetic_data", lambda: {"services": 4})
    assert synthetic.load_synthetic_data("unused.csv") == {
        "created": False,
        "counts": {"services": 4},
    }

    monkeypatch.setattr(
        synthetic,
        "verify_synthetic_data",
        MagicMock(side_effect=CommandError("records are missing")),
    )
    with pytest.raises(CommandError, match="load is incomplete.*down -v"):
        synthetic.load_synthetic_data("unused.csv")

    monkeypatch.setattr(synthetic, "DATASET_VERSION", "next-review-version")
    with pytest.raises(CommandError, match="down -v"):
        synthetic.load_synthetic_data("unused.csv")


@pytest.mark.django_db(transaction=True)
def test_local_seed_failure_rolls_back_all_domain_rows(monkeypatch):
    get_user_model().objects.create_user(username="admin.local")
    monkeypatch.setenv("ACCEPTANCE_MODE", "true")
    monkeypatch.setattr(synthetic, "_validate_scf", lambda _path: b"fixture")

    def import_then_fail(*_args):
        Supplier.objects.create(legal_name="Should roll back")
        return SimpleNamespace(version="2026.2", source_hash="hash")

    monkeypatch.setattr(synthetic, "_import_catalog", import_then_fail)
    monkeypatch.setattr(synthetic, "_seed_domain", MagicMock(side_effect=RuntimeError("induced")))
    with pytest.raises(RuntimeError, match="induced"):
        synthetic.load_synthetic_data("fixture.csv")
    assert not Supplier.objects.filter(legal_name="Should roll back").exists()


@pytest.mark.slow
@pytest.mark.django_db
def test_small_scf_fixture_seeds_representative_domain_invariants(client, monkeypatch, tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path / "media"
    monkeypatch.setenv("ACCEPTANCE_ADMIN_PASSWORD", "GovTicDemo!2026")
    _units, admin = _bootstrap_units_and_role_admin()
    role_sets = {
        "bruno.governanca": [Role.GOVERNANCE_MANAGER, Role.VIEWER],
        "carla.conformidade": [Role.COMPLIANCE_MANAGER, Role.VIEWER],
        "diego.arquiteto": [Role.SERVICE_ARCHITECT, Role.GOVERNANCE_MANAGER],
        "elena.contratos": [Role.CONTRACT_MANAGER],
        "felipe.fiscal": [Role.CONTRACT_INSPECTOR],
        "gina.editorial": [Role.EDITOR],
        "helena.publicacao": [Role.PUBLISHER],
        "joao.multifuncao": [
            Role.SERVICE_ARCHITECT,
            Role.CONTRACT_MANAGER,
            Role.PUBLISHER,
        ],
        "katia.tic": [Role.SERVICE_ARCHITECT, Role.CONTRACT_MANAGER, Role.EDITOR, Role.VIEWER],
    }
    for username, roles in role_sets.items():
        user = get_user_model().objects.create_user(username=username)
        for role in roles:
            RoleAssignment.objects.create(user=user, role=role)

    source = small_scf_csv()
    digest = hashlib.sha256(source).hexdigest()
    parsed = synthetic.parse_scf_csv(source)
    monkeypatch.setattr(synthetic, "EXPECTED_SCF_SHA256", digest)
    monkeypatch.setattr(
        synthetic,
        "EXPECTED_SCF_SUMMARY",
        {key: parsed.summary[key] for key in synthetic.EXPECTED_SCF_SUMMARY},
    )
    source_path = tmp_path / "scf-2026.2.csv"
    source_path.write_bytes(source)
    content = synthetic._validate_scf(source_path)
    release = synthetic._import_catalog(content, source_path.name, admin)
    context = synthetic._seed_domain(release)

    assert PlanningCycle.objects.count() == 1
    assert context.planning_cycle.code == synthetic.CURRENT_PLANNING_CODE
    assert context.planning_cycle.title == "ICT Planning 2026–2027"
    assert context.planning_plan.title == "IT Plans 2026–2027"
    assert context.institutional_plan_revision.document.kind == "INSTITUTIONAL_PLAN"
    assert context.institutional_objective_version.code == "OEI-01"
    seeded_objective = ICTStrategicObjectiveVersion.objects.get(objective__code="ACE-OBJ-01")
    revision = seeded_objective.plan_revision
    assert revision.state == ICTPlanRevisionState.APPROVED
    assert seeded_objective.title == "Improve digital service reliability"
    assert context.planning_plan.current_revision_id == revision.pk
    assert context.planning_cycle.current_foundation_id == revision.foundation_id
    assert revision.foundation.state == PlanningFoundationState.READY
    assert revision.foundation.need_campaign.state == PlanningNeedCampaignState.CONSOLIDATED
    assert revision.approved_by_id != revision.submitted_by_id
    assert set(revision.decisions.values_list("gate", flat=True)) == {"COMMITTEE_APPRAISAL", "FINAL_DRAFT"}
    assert all(decision.snapshot_hash == revision.content_hash for decision in revision.decisions.all())
    assert len(revision.snapshot_sha256) == 64
    assert set(revision.snapshot) == {"restricted", "internal", "public"}
    assert revision.snapshot["public"]["objectives"][0]["code"] == "ACE-OBJ-01"
    periods = list(revision.monitoring_periods.order_by("period_start"))
    assert len(periods) > 1
    assert periods[0].period_start == revision.start_date
    assert periods[-1].period_end == revision.end_date
    assert all(
        following.period_start == previous.period_end + timedelta(days=1)
        for previous, following in pairwise(periods)
    )
    client.force_login(context.users["bruno.governanca"])
    monitoring_response = client.get(
        reverse("management:planning-cycle-detail", args=[context.planning_cycle.pk]),
        {"tab": "execution"},
    )
    assert monitoring_response.status_code == 200
    assert (
        reverse("management:planning-monitoring-detail", args=[periods[0].pk])
        in monitoring_response.content.decode()
    )
    generated = generate_plan_artifacts(revision)
    assert set(generated) == {
        PlanningArtifactKind.GENERATED_INTERNAL,
        PlanningArtifactKind.GENERATED_PUBLIC,
    }
    for artifact in revision.artifacts.all():
        assert artifact.state == PlanningArtifactState.READY
        with artifact.file.open("rb") as content:
            assert content.read(5) == b"%PDF-"
    assert PlanningGuidingDocument.objects.filter(
        foundation__cycle=context.planning_cycle,
        document_revision=context.institutional_plan_revision,
    ).exists()
    assert PlanningNeedAlignment.objects.filter(
        institutional_objective_version=context.institutional_objective_version,
        need__campaign__foundation__cycle=context.planning_cycle,
    ).exists()
    assert RoleAssignment.objects.filter(
        user__username="katia.tic",
        unit__code="TIC",
        role__capabilities__code="governance.planning.create",
    ).exists()
    assert set(context.services) == {"cidadao", "integracao", "protocolo", "cluster"}
    expected_codes = {
        "TPM-08",
        "TPM-05",
        "PES-07.3",
        "IAC-16",
        "IAC-19",
        "IAC-20",
        "IAC-21",
        "VPM-01",
        "VPM-06",
        "TDA-06",
    }
    from compliance.models import ComplianceFinding, ProgramControl
    from governance.models import GovernanceRisk

    unit_controls = ProgramControl.objects.filter(baseline__program__code="ACE-TIC")
    assert set(unit_controls.values_list("control__code", flat=True)) == expected_codes
    assert unit_controls.filter(inherited=True).count() == 4
    for control in unit_controls:
        assert control.risk_links.count() == 1
        assert "SOP" in control.implementation_guidance
        assert "KRI" in control.tests.get().expected_result
    assert set(context.risk.program_controls.values_list("control__code", flat=True)) == {
        "TPM-08",
        "TPM-05",
        "PES-07.3",
    }
    assert GovernanceRisk.objects.count() == 4
    assert ComplianceFinding.objects.get(reference="ACH-ACE-001").risks.get().code == "ACE-RISK-02"
    assert (
        ControlAssessment.objects.get(state=AssessmentState.APPROVED).program_control.control.code == "IAC-16"
    )
    assert Contract.objects.count() == 5
    assert context.processes["parent"].next_review < context.today
    assert ContractObligation.objects.filter(status=ObligationStatus.NONCOMPLIANT).exists()
    assert set(ControlAssessment.objects.values_list("state", flat=True)) >= {
        AssessmentState.APPROVED,
        AssessmentState.RETURNED,
    }
    assert set(ControlResponsibility.objects.values_list("responsibility", flat=True)) >= set(
        ResponsibilityKind.values
    )
    assert set(Publication.objects.values_list("state", flat=True)) >= {
        PublicationState.DRAFT,
        PublicationState.REVIEW,
        PublicationState.RETURNED,
        PublicationState.PUBLISHED,
    }
    assert not BackgroundJob.objects.filter(status=JobStatus.DEAD).exists()
    assert SCFCatalogImport.objects.get().status == CatalogImportStatus.COMPLETED

    synthetic._verify_execution_data()
    from governance.models import PlanningBudgetExecution, PlanningImprovement
    from work.models import Project, TaskStatus

    project = Project.objects.get(code="ACE-PRJ-01")
    action = project.planning_action_links.get().action
    original_scope = action.execution_scope
    type(action).objects.filter(pk=action.pk).update(execution_scope="")
    with pytest.raises(CommandError, match="Execution planning is not ready"):
        synthetic._verify_execution_data()
    type(action).objects.filter(pk=action.pk).update(execution_scope=original_scope)
    solution = action.solution
    type(solution).objects.filter(pk=solution.pk).update(state="DRAFT")
    with pytest.raises(CommandError, match="Execution planning is not ready"):
        synthetic._verify_execution_data()
    type(solution).objects.filter(pk=solution.pk).update(state="SELECTED")
    synthetic._verify_execution_data()
    assert project.planning_action_links.get().action.plan_revision_id == revision.pk
    assert project.institutional_objective_id == context.institutional_objective_version.objective_id
    assert set(project.tasks.values_list("status", flat=True)) == set(TaskStatus.values)
    assert project.tasks.filter(assignee=None, required_role=Role.SERVICE_ARCHITECT).count() == 1
    assert project.tasks.filter(attachments__isnull=False).exists()
    assert client.get(reverse("management:project-detail", args=[project.pk])).status_code == 200
    for task in project.tasks.all():
        assert client.get(reverse("management:task-detail", args=[task.pk])).status_code == 200
    from work.project_models import TaskDependency

    client.force_login(context.users["bruno.governanca"])
    for seeded_project in Project.objects.filter(code__startswith="ACE-PRJ-"):
        assert seeded_project.tasks.filter(structure_type="PACKAGE").count() >= 2
        assert seeded_project.tasks.filter(structure_type="MILESTONE").exists()
        assert seeded_project.tasks.filter(parent__isnull=False).count() >= 5
        assert not seeded_project.tasks.filter(origin="MANUAL", acceptance_criteria="").exists()
        assert seeded_project.charter.scope
        assert seeded_project.stakeholders.count() == 3
        assert seeded_project.costs.get().delivery.structure_type == "PACKAGE"
        assert seeded_project.project_risks.get().response
        assert seeded_project.change_requests.get().state == "PENDING"
        assert seeded_project.schedule_baselines.get(title="Reference acceptance schedule").snapshot
        assert TaskDependency.objects.filter(predecessor__project=seeded_project).count() >= 3
        for view, extra_args in (
            ("project-workspace", ["work"]),
            ("project-schedule", []),
            ("project-records", ["costs"]),
        ):
            assert (
                client.get(reverse(f"management:{view}", args=[seeded_project.pk, *extra_args])).status_code
                == 200
            )
        for workspace_view, enabled in (
            ("gantt", seeded_project.gantt_enabled),
            ("kanban", seeded_project.kanban_enabled),
        ):
            response = client.get(
                reverse("management:project-workspace", args=[seeded_project.pk, workspace_view])
            )
            assert response.status_code == (200 if enabled else 404)
    client.force_login(context.users["bruno.governanca"])
    software = Project.objects.get(code="ACE-PRJ-03")
    assert software.approach == "SCRUM" and software.scrum_enabled
    assert software.manager_role == "SCRUM_MASTER"
    assert software.manager == context.users["bruno.governanca"]
    assert list(software.product_managers) == [context.users["katia.tic"]]
    assert software.backlog_items.count() == 8
    assert software.tasks.filter(structure_type="ACTIVITY").count() == 16
    assert set(software.tasks.filter(structure_type="ACTIVITY").values_list("status", flat=True)) == set(
        TaskStatus.values
    )
    assert software.sprints.filter(state="PLANNED").count() == 2
    active_sprint = software.sprints.get(state="ACTIVE")
    assert active_sprint.items.filter(allocated=True).count() == 3
    assert active_sprint.items.filter(allocated=True, item__state="DONE").count() == 1
    closed_sprint = software.sprints.get(state="CLOSED")
    assert not closed_sprint.items.filter(allocated=True).exists()
    assert closed_sprint.items.get().result["outcome"] == "DONE"
    response = client.get(
        reverse("management:project-workspace", args=[software.pk, "backlog"]), {"view": "kanban"}
    )
    assert response.status_code == 200
    assert len(response.context["columns"]) == 4
    assert len(response.context["columns"][0]["cards"]) == 2
    assert response.context["columns"][1]["id"] == str(active_sprint.pk)
    assert (
        client.get(
            reverse("management:project-scrum-detail", args=[software.pk, "sprints", closed_sprint.pk])
        ).status_code
        == 200
    )
    Project.objects.filter(pk=software.pk).update(scrum_enabled=False)
    with pytest.raises(CommandError, match="Scrum software"):
        synthetic._verify_execution_data()
    Project.objects.filter(pk=software.pk).update(scrum_enabled=True)
    assert project.tasks.filter(parent__parent__isnull=False).exists()
    assert set(TaskDependency.objects.values_list("dependency_type", flat=True)) == {"FS", "SS"}
    milestone = project.tasks.get(structure_type="MILESTONE")
    original_structure = milestone.structure_type
    project.tasks.filter(pk=milestone.pk).update(structure_type="ACTIVITY")
    with pytest.raises(CommandError, match="Detailed planning incomplete"):
        synthetic._verify_execution_data()
    project.tasks.filter(pk=milestone.pk).update(structure_type=original_structure)

    period = revision.monitoring_periods.get(state="APPROVED")
    assert period.indicator_measurements.get().measurement.source_reference == "MON-ACE-001"
    assert period.decisions.get().snapshot_hash == period.content_hash
    later_period = revision.monitoring_periods.filter(period_start__gt=period.period_end).first()
    assert later_period is not None
    revision.monitoring_periods.filter(pk=later_period.pk).update(state="APPROVED")
    synthetic._verify_execution_data()

    revision.monitoring_periods.filter(pk=period.pk).update(state="OPEN")
    with pytest.raises(CommandError, match="reuse the approved performance measurement"):
        synthetic._verify_execution_data()
    revision.monitoring_periods.filter(pk=period.pk).update(state="APPROVED")

    assert revision.foundation.work_end < revision.start_date
    assert revision.foundation.need_campaign.ends_on <= revision.foundation.work_end
    assert context.institutional_plan_revision.effective_from <= revision.foundation.work_start
    assert all(
        contract.year == contract.instruments.get(sequence=0).signed_at.year
        for contract in context.contracts.values()
    )
    improvement = PlanningImprovement.objects.get()
    assert improvement.task.assignee_id == improvement.owner_id
    assert improvement.task.due_date == improvement.due_date
    PlanningImprovement.objects.filter(pk=improvement.pk).update(due_date=context.today)
    with pytest.raises(CommandError, match="PDCA action differs"):
        synthetic._verify_execution_data()
    PlanningImprovement.objects.filter(pk=improvement.pk).update(due_date=improvement.due_date)
    PlanningBudgetExecution.objects.filter(period=period).update(committed_amount=Decimal("100001"))
    with pytest.raises(CommandError, match="exceeds the planned amount"):
        synthetic._verify_execution_data()


def test_acceptance_pdf_contains_readable_scenario_content():
    from pypdf import PdfReader

    document = synthetic._pdf_upload("demo.pdf", title="ACH-ACE-001", content="Quarterly access review.")
    text = "\n".join(page.extract_text() for page in PdfReader(document).pages)
    assert "ACH-ACE-001" in text
    assert "Quarterly access review." in text
    assert "no official validity" in text


@pytest.mark.django_db
def test_smoke_rejects_catalog_without_required_controls():
    from compliance.models import SCFCatalogRelease

    release = SCFCatalogRelease.objects.create(
        version="test",
        source_hash="0" * 64,
        imported_by=get_user_model().objects.create_user(username="importer"),
    )
    with pytest.raises(CommandError, match="Smoke-test controls missing"):
        synthetic._smoke_controls(release)
