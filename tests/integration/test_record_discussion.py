import pytest
from django.contrib.messages import get_messages
from django.urls import reverse
from django.utils import timezone

from core.models import AuditEvent, Notification, OrganizationUnit, Role
from governance.models import Contract, GovernanceBody, GovernanceDecision, Supplier
from tests.support import compliance as compliance_cases
from tests.support import planning_workspace as planning_cases
from tests.support.grc_integration import finding_case as _fixture_finding_case
from tests.support.grc_integration import local_baseline as _fixture_local_baseline
from tests.support.risk_governance import create_risk
from work.models import RecordComment, RecordFollower

finding_case = _fixture_finding_case
local_baseline = _fixture_local_baseline
catalog_factory = compliance_cases.catalog_factory
planning_case = planning_cases.planning_case
pytestmark = pytest.mark.django_db


def test_participants_discuss_a_risk_and_its_followers_hear_about_it(client, user_factory, unit):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)
    colleague = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="ana.silva")
    elsewhere = OrganizationUnit.objects.create(code="ADM", name="Administration")
    outsider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=elsewhere, username="bruno")
    reader = user_factory(role=Role.VIEWER, unit=unit)
    RecordFollower.objects.create(kind="risk", record_id=risk.pk, user=reader)

    client.force_login(owner)
    detail = reverse("management:risk-detail", args=[risk.pk])
    comment_url = reverse("management:risk-comment", args=[risk.pk])
    page = client.get(detail).content.decode()
    assert 'id="discussion"' in page and f'action="{comment_url}"' in page

    response = client.post(comment_url, {"body": "Check the fallback with @ana.silva, @bruno and @nobody."})
    assert response.status_code == 302
    assert response["Location"].startswith(detail) and response["Location"].endswith("#discussion")
    assert RecordComment.objects.filter(kind="risk", record_id=risk.pk, author=owner).count() == 1
    assert RecordFollower.objects.filter(kind="risk", record_id=risk.pk, user=owner).exists()
    assert AuditEvent.objects.filter(
        action="COMMENT_ADDED", object_type="governance.governancerisk", object_id=str(risk.pk)
    ).exists()
    assert Notification.objects.get(recipient=colleague).title == "You were mentioned in a discussion"
    followed = Notification.objects.get(recipient=reader)
    assert followed.title == "New comment on a record you follow" and followed.link == f"{detail}#discussion"
    assert followed.category == "GOVERNANCE"
    assert not Notification.objects.filter(recipient=outsider).exists()
    assert "Not notified (unknown user or no access to this record): @bruno, @nobody" in [
        message.message for message in get_messages(response.wsgi_request)
    ]
    assert "Check the fallback with" in client.get(detail).content.decode()


def test_readers_follow_but_do_not_comment_and_outsiders_reach_nothing(client, user_factory, unit):
    risk = create_risk(unit, user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit))
    comment_url = reverse("management:risk-comment", args=[risk.pk])
    follow_url = reverse("management:risk-follow", args=[risk.pk])
    reader = user_factory(role=Role.VIEWER, unit=unit)
    client.force_login(reader)
    page = client.get(reverse("management:risk-detail", args=[risk.pk])).content.decode()
    assert f'action="{follow_url}"' in page and f'action="{comment_url}"' not in page

    client.post(comment_url, {"body": "A reader's remark."})
    assert not RecordComment.objects.exists()
    client.post(follow_url, {"enabled": "1"})
    assert RecordFollower.objects.filter(kind="risk", record_id=risk.pk, user=reader).exists()
    client.post(follow_url, {"enabled": "0"})
    assert not RecordFollower.objects.exists()

    client.force_login(
        user_factory(
            role=Role.GOVERNANCE_MANAGER, unit=OrganizationUnit.objects.create(code="ADM", name="Adm")
        )
    )
    assert client.post(comment_url, {"body": "Hello."}).status_code == 404
    assert client.post(follow_url, {"enabled": "1"}).status_code == 404


def test_contracts_decisions_and_findings_carry_the_discussion(client, user_factory, unit, finding_case):
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    supplier = Supplier.objects.create(
        legal_name="Example Supplier Inc.", tax_id="11222333000181", tax_country="BR"
    )
    contract = Contract.objects.create(number="10", year=2026, object="Support", supplier=supplier, unit=unit)
    client.force_login(manager)
    client.post(reverse("management:contract-comment", args=[contract.pk]), {"body": "Renewal next month."})
    assert RecordComment.objects.filter(kind="contract", record_id=contract.pk).exists()
    page = client.get(reverse("management:contract-detail", args=[contract.pk])).content.decode()
    assert 'id="discussion"' in page and "Renewal next month." in page

    governance = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    body = GovernanceBody.objects.create(
        code="BODY", name="Board", unit=unit, mandate="Test", chair=governance
    )
    decision = GovernanceDecision.objects.create(
        reference="DEC-1",
        title="Adopt the policy",
        unit=unit,
        owner=governance,
        decision_body=body,
        decided_on=timezone.localdate(),
        decision="Adopt",
        rationale="Needed",
    )
    client.force_login(governance)
    page = client.get(reverse("management:decision-detail", args=[decision.pk])).content.decode()
    assert f'action="{reverse("management:decision-comment", args=[decision.pk])}"' in page

    finding, compliance_manager, _reviewer = finding_case
    client.force_login(compliance_manager)
    page = client.get(reverse("compliance:finding-detail", args=[finding.pk])).content.decode()
    assert f'action="{reverse("compliance:finding-comment", args=[finding.pk])}"' in page
    client.post(reverse("compliance:finding-comment", args=[finding.pk]), {"body": "Evidence requested."})
    assert RecordComment.objects.filter(kind="finding", record_id=finding.pk).exists()


def test_comment_notifications_name_the_commenter(client, user_factory, unit):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    owner.first_name, owner.last_name = "Diego", "Architect"
    owner.save()
    risk = create_risk(unit, owner)
    reader = user_factory(role=Role.VIEWER, unit=unit)
    RecordFollower.objects.create(kind="risk", record_id=risk.pk, user=reader)
    client.force_login(owner)
    client.post(reverse("management:risk-comment", args=[risk.pk]), {"body": "Check the fallback."})
    message = Notification.objects.get(recipient=reader).message
    assert " · Diego Architect: Check the fallback." in message and owner.username not in message
