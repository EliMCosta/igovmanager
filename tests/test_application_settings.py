from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import close_old_connections, connection
from django.urls import reverse

from core.auth import LDAPBackend
from core.models import (
    AccessRole,
    AssignmentSource,
    AuditEvent,
    BackgroundJob,
    Capability,
    Role,
    RoleAssignment,
    SegregationRule,
    UserIdentity,
)
from governance.models import GovernanceBody, ServiceType
from integrations.models import ExternalEntityType, ExternalMapping, GLPIConnection, GLPIVersion


@pytest.mark.django_db
def test_settings_navigation_uses_only_new_web_paths(client, user_factory):
    admin = user_factory(role=Role.ADMIN, unit=None)
    client.force_login(admin)

    assert reverse("management:settings-overview") == "/management/settings/"
    assert reverse("management:integration-list") == "/management/settings/integrations/"
    assert reverse("management:reference-value-list") == "/management/settings/lists/"
    assert client.get("/management/cadastros/").status_code == 404
    assert client.get("/management/integrations/").status_code == 404

    body = client.get(reverse("management:settings-overview")).content.decode()
    assert "Usuários" in body
    assert "Papéis e permissões" in body
    assert "Integrações" in body


@pytest.mark.django_db
def test_custom_role_grants_only_its_capability_and_unit_scope(client, unit, other_unit, user_factory):
    role = AccessRole.objects.create(
        code="SERVICE_EDITOR_LOCAL",
        name="Editor local de serviços",
        description="Mantém serviços somente na unidade atribuída.",
    )
    role.capabilities.add(
        Capability.objects.get(pk="portfolio.services.read"),
        Capability.objects.get(pk="portfolio.services.create"),
    )
    user = user_factory(role=None)
    RoleAssignment.objects.create(user=user, role=role, unit=unit)
    client.force_login(user)

    service_page = client.get(reverse("management:service-list")).content.decode()
    process_page = client.get(reverse("management:process-list")).content.decode()
    assert "Novo serviço" in service_page
    assert "Novo processo" not in process_page

    allowed = client.post(
        "/api/v1/services/",
        {
            "name": "Serviço permitido",
            "service_type": ServiceType.BUSINESS,
            "description": "No escopo",
            "unit": str(unit.pk),
            "criticality": "MEDIUM",
            "lifecycle": "ACTIVE",
        },
        content_type="application/json",
    )
    forbidden = client.post(
        "/api/v1/services/",
        {
            "name": "Serviço fora do escopo",
            "service_type": ServiceType.BUSINESS,
            "description": "Fora do escopo",
            "unit": str(other_unit.pk),
            "criticality": "MEDIUM",
            "lifecycle": "ACTIVE",
        },
        content_type="application/json",
    )
    unrelated = client.post(
        "/api/v1/processes/",
        {"code": "PROC-X", "name": "Processo não autorizado", "unit": str(unit.pk)},
        content_type="application/json",
    )

    assert allowed.status_code == 201
    assert forbidden.status_code == 403
    assert unrelated.status_code == 403

    role.active = False
    role.save(update_fields=["active", "updated_at"])
    denied_after_deactivation = client.post(
        "/api/v1/services/",
        {
            "name": "Serviço após desativação",
            "service_type": ServiceType.BUSINESS,
            "description": "Não deve ser criado",
            "unit": str(unit.pk),
            "criticality": "MEDIUM",
            "lifecycle": "ACTIVE",
        },
        content_type="application/json",
    )
    assert denied_after_deactivation.status_code == 403
    assert RoleAssignment.objects.filter(user=user, role=role, unit=unit).exists()


@pytest.mark.django_db
def test_responsible_api_creates_exactly_one_identity_record(client, user_factory):
    admin = user_factory(role=Role.ADMIN, unit=None)
    client.force_login(admin)

    response = client.post(
        "/api/v1/settings/users/",
        {
            "username": "api-reference-user",
            "first_name": "Usuário",
            "last_name": "de referência",
            "email": "reference@example.test",
            "is_active": True,
        },
        content_type="application/json",
    )

    assert response.status_code == 201
    created_user = get_user_model().objects.get(username="api-reference-user")
    assert UserIdentity.objects.filter(user=created_user).count() == 1


@pytest.mark.django_db
def test_access_administration_is_global_and_default_roles_are_editable(client, unit, user_factory):
    delegated_role = AccessRole.objects.create(
        code="SETTINGS_OPERATOR",
        name="Operador de configurações",
        description="Administra unidades, sem administrar acessos.",
    )
    delegated_role.capabilities.add(Capability.objects.get(pk="settings.units.read"))
    delegated = user_factory(role=None)
    RoleAssignment.objects.create(user=delegated, role=delegated_role, unit=None)
    client.force_login(delegated)

    assert client.get("/api/v1/settings/units/").status_code == 200
    assert client.get("/api/v1/settings/roles/").status_code == 403
    assert client.get(reverse("management:user-list")).status_code == 403

    admin = user_factory(role=Role.ADMIN, unit=None)
    client.force_login(admin)
    roles = client.get("/api/v1/settings/roles/")
    assert roles.status_code == 200
    changed = client.patch(
        f"/api/v1/settings/roles/{Role.ADMIN}/",
        {"name": "Administrador de acessos"},
        content_type="application/json",
    )
    assert changed.status_code == 200
    assert changed.json()["code"] == Role.ADMIN


@pytest.mark.django_db
def test_access_role_api_normalizes_code_before_uniqueness_validation(client, user_factory):
    admin = user_factory(role=Role.ADMIN, unit=None)
    client.force_login(admin)
    payload = {
        "code": "CUSTOM_REVIEWER",
        "name": "Revisor personalizado",
        "description": "Papel usado para validar a normalização do código.",
        "active": True,
        "capabilities": [],
    }

    created = client.post("/api/v1/settings/roles/", payload, content_type="application/json")
    duplicate = client.post(
        "/api/v1/settings/roles/",
        {**payload, "code": " custom_reviewer "},
        content_type="application/json",
    )

    assert created.status_code == 201
    assert duplicate.status_code == 400
    assert AccessRole.objects.filter(code="CUSTOM_REVIEWER").count() == 1


@pytest.mark.django_db
def test_access_role_code_is_immutable_on_the_instance_that_created_it():
    role = AccessRole.objects.create(
        code="STABLE_CODE",
        name="Papel de código estável",
        description="Valida a imutabilidade após a primeira gravação.",
    )
    role.code = "RENAMED_CODE"

    with pytest.raises(ValidationError, match="imutável"):
        role.save()
    assert AccessRole.objects.filter(pk="STABLE_CODE").exists()
    assert not AccessRole.objects.filter(pk="RENAMED_CODE").exists()


@pytest.mark.django_db
def test_inactive_custom_role_does_not_qualify_a_governance_body_chair(unit, user_factory):
    role = AccessRole.objects.create(
        code="BODY_MEMBER",
        name="Membro de instância",
        description="Permite atuação na unidade enquanto estiver ativo.",
    )
    role.capabilities.add(
        Capability.objects.get(pk="governance.strategy.read"),
        Capability.objects.get(pk="governance.strategy.create"),
    )
    user = user_factory(role=None)
    RoleAssignment.objects.create(user=user, role=role, unit=unit)
    body = GovernanceBody(
        code="BODY-1",
        name="Instância de teste",
        unit=unit,
        mandate="Validar a elegibilidade por escopo.",
        chair=user,
    )
    body.full_clean()

    role.active = False
    role.save(update_fields=["active", "updated_at"])

    with pytest.raises(ValidationError, match="deve atuar no escopo"):
        body.full_clean()


@pytest.mark.django_db
def test_scoped_role_assignment_web_audit_serializes_unit(client, unit, user_factory):
    admin = user_factory(role=Role.ADMIN, unit=None)
    target = user_factory(role=None)
    client.force_login(admin)

    created = client.post(
        reverse("management:role-assignment-create"),
        {"user": target.pk, "role": Role.VIEWER, "unit": str(unit.pk)},
    )

    assert created.status_code == 302
    assignment = RoleAssignment.objects.get(
        user=target,
        role=Role.VIEWER,
        unit=unit,
        source=AssignmentSource.LOCAL,
    )
    saved_event = AuditEvent.objects.get(
        action="settings.role-assignment.saved",
        object_id=str(assignment.pk),
    )
    assert saved_event.after["unit"] == str(unit.pk)

    removed = client.post(reverse("management:role-assignment-delete", args=[assignment.pk]))

    assert removed.status_code == 302
    assert not RoleAssignment.objects.filter(pk=assignment.pk).exists()
    removed_event = AuditEvent.objects.get(
        action="settings.role-assignment.removed",
        object_id=str(assignment.pk),
    )
    assert removed_event.before["unit"] == str(unit.pk)


@pytest.mark.django_db
def test_integration_manager_can_open_mapping_details(client, user_factory):
    role = AccessRole.objects.create(
        code="INTEGRATION_MANAGER",
        name="Gestor de integrações",
        description="Configura e opera integrações sem outras permissões.",
    )
    role.capabilities.add(
        Capability.objects.get(pk="settings.integrations.read"),
        Capability.objects.get(pk="settings.integrations.execute"),
    )
    user = user_factory(role=None)
    RoleAssignment.objects.create(user=user, role=role, unit=None)
    connection = GLPIConnection.objects.create(
        name="GLPI de teste",
        base_url="https://glpi.example.test",
        version=GLPIVersion.V11,
    )
    mapping = ExternalMapping.objects.create(
        connection=connection,
        entity_type=ExternalEntityType.CI,
        external_type="Computer",
        external_id="123",
    )
    client.force_login(user)

    assert client.get(reverse("management:integration-list")).status_code == 200
    assert client.get(reverse("management:integration-mapping-detail", args=[mapping.pk])).status_code in {
        403,
        404,
    }

    sync_response = client.post(reverse("management:integration-sync", args=[connection.pk]))
    sync_job = BackgroundJob.objects.get(job_type="glpi.sync_connection")

    assert sync_response.status_code == 302
    assert client.get(reverse("management:job-detail", args=[sync_job.pk])).status_code in {403, 404}


@pytest.mark.django_db
def test_role_assignment_api_uses_stable_code_and_ldap_assignment_is_read_only(client, unit, user_factory):
    admin = user_factory(role=Role.ADMIN, unit=None)
    ldap_user = user_factory(role=None)
    assignment = RoleAssignment.objects.create(
        user=ldap_user,
        role=Role.VIEWER,
        unit=unit,
        source=AssignmentSource.LDAP,
    )
    client.force_login(admin)

    payload = client.get(f"/api/v1/settings/assignments/{assignment.pk}/").json()
    assert payload["role"] == Role.VIEWER
    assert client.delete(f"/api/v1/settings/assignments/{assignment.pk}/").status_code == 403
    assert RoleAssignment.objects.filter(pk=assignment.pk).exists()


@pytest.mark.django_db
def test_ldap_map_accepts_active_custom_role_and_fails_without_partial_update(settings, unit, user_factory):
    role = AccessRole.objects.create(
        code="LDAP_CUSTOM",
        name="Papel LDAP personalizado",
        description="Papel sincronizável pelo código estável.",
    )
    role.capabilities.add(
        Capability.objects.get(pk="portfolio.services.read"),
        Capability.objects.get(pk="portfolio.services.create"),
    )
    user = user_factory(role=None)
    settings.LDAP_GROUP_ROLE_MAP = {"govtic-custom": {"role": role.code, "unit": unit.code}}

    LDAPBackend._sync_roles(user, ["govtic-custom"])
    assignment = RoleAssignment.objects.get(user=user, source=AssignmentSource.LDAP)
    assert assignment.role_id == role.code
    assert assignment.unit == unit

    role.active = False
    role.save(update_fields=["active", "updated_at"])
    with pytest.raises(ImproperlyConfigured, match="inexistente ou inativo"):
        LDAPBackend._sync_roles(user, ["govtic-custom"])
    assert RoleAssignment.objects.filter(pk=assignment.pk).exists()


@pytest.mark.django_db
def test_deactivated_ldap_user_loses_existing_session(client, user_factory):
    user = user_factory(role=Role.VIEWER)
    client.force_login(user, backend="core.auth.LDAPBackend")
    assert client.get(reverse("management:dashboard")).status_code == 200

    user.is_active = False
    user.save(update_fields=["is_active"])

    response = client.get(reverse("management:dashboard"))

    assert response.status_code == 302
    assert response.url.startswith(reverse("login"))


def _authenticate_directory_user(settings, *, username: str, attributes: dict, result_code=0):
    settings.LDAP_URI = "ldap://directory.example.test"
    settings.LDAP_USER_BASE_DN = "ou=users,dc=example,dc=test"
    settings.LDAP_GROUP_BASE_DN = ""
    service_connection = MagicMock()
    service_connection.search.return_value = True
    service_connection.result = {"result": result_code}
    attributes = dict(attributes)
    uid = attributes.get("uid") or [username]
    attributes.setdefault(settings.LDAP_SUBJECT_ATTRIBUTE, [f"uuid-{uid[0]}"])
    service_connection.entries = [
        SimpleNamespace(
            entry_dn=f"uid={uid[0]},ou=users,dc=example,dc=test",
            entry_attributes_as_dict=attributes,
        )
    ]
    service_connection.open.return_value = None
    service_connection.closed = False
    service_connection.start_tls.return_value = True
    service_connection.bind.return_value = True
    bind_connection = MagicMock()
    bind_connection.open.return_value = None
    bind_connection.closed = False
    bind_connection.start_tls.return_value = True
    bind_connection.bind.return_value = True

    with (
        patch("core.auth.Server"),
        patch("core.auth.Connection", side_effect=[service_connection, bind_connection]),
    ):
        return LDAPBackend().authenticate(
            None,
            username=username,
            password="valid-directory-password",
        )


@pytest.mark.django_db
def test_ldap_login_preserves_other_sessions_while_refreshing_identity(client, settings):
    user = _authenticate_directory_user(settings, username="ana", attributes={"uid": ["ana"]})
    assert not user.has_usable_password()
    original_password = user.password
    client.force_login(user, backend="core.auth.LDAPBackend")
    assert client.get(reverse("management:help")).status_code == 200

    refreshed = _authenticate_directory_user(
        settings, username="ana", attributes={"uid": ["ana"], "givenName": ["Ana atualizada"]}
    )

    assert refreshed.pk == user.pk
    assert refreshed.first_name == "Ana atualizada"
    assert not refreshed.has_usable_password()
    assert refreshed.password == original_password
    assert client.get(reverse("management:help")).status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize("result_code", [3, 4])
def test_ldap_login_rejects_partial_user_search(settings, result_code):
    user = _authenticate_directory_user(
        settings, username="partial", attributes={"uid": ["partial"]}, result_code=result_code
    )
    assert user is None
    assert not get_user_model().objects.filter(username="partial").exists()


@pytest.mark.django_db
def test_ldap_connections_skip_schema_attribute_name_checks(settings):
    settings.LDAP_URI = "ldap://directory.example.test"
    settings.LDAP_USER_BASE_DN = "ou=users,dc=example,dc=test"
    settings.LDAP_GROUP_BASE_DN = ""
    service_connection = MagicMock()
    service_connection.search.return_value = True
    service_connection.result = {"result": 0}
    service_connection.server = SimpleNamespace(
        schema=SimpleNamespace(
            attribute_types={
                "uid": object(),
                "givenName": object(),
                "sn": object(),
                "mail": object(),
                "cn": object(),
                "entryUUID": object(),
            }
        )
    )
    service_connection.entries = [
        SimpleNamespace(
            entry_dn="uid=ana,ou=users,dc=example,dc=test",
            entry_attributes_as_dict={
                "uid": ["ana"],
                "givenName": ["Ana"],
                "sn": ["Admin"],
                "entryUUID": ["uuid-ana"],
            },
        )
    ]
    service_connection.open.return_value = None
    service_connection.closed = False
    service_connection.start_tls.return_value = True
    service_connection.bind.return_value = True
    bind_connection = MagicMock()
    bind_connection.open.return_value = None
    bind_connection.closed = False
    bind_connection.start_tls.return_value = True
    bind_connection.bind.return_value = True

    with (
        patch("core.auth.Server"),
        patch(
            "core.auth.Connection",
            side_effect=[service_connection, bind_connection],
        ) as connection_cls,
    ):
        user = LDAPBackend().authenticate(None, username="ana", password="valid-directory-password")

    assert user is not None
    assert connection_cls.call_count == 2
    assert all(call.kwargs.get("check_names") is False for call in connection_cls.call_args_list)
    requested = service_connection.search.call_args.kwargs["attributes"]
    assert "uid" in requested
    assert "sAMAccountName" not in requested


@pytest.mark.django_db
def test_inactive_ldap_user_cannot_bypass_deactivation_with_case_variant(
    settings,
    user_factory,
):
    user = user_factory(role=None, username="Directory.User")
    user.is_active = False
    user.save(update_fields=["is_active"])

    authenticated = _authenticate_directory_user(
        settings,
        username="DIRECTORY.USER",
        attributes={"uid": ["directory.user"]},
    )

    assert authenticated is None
    assert get_user_model().objects.filter(username__iexact="directory.user").count() == 1


@pytest.mark.django_db
def test_ldap_login_does_not_link_existing_local_mail_alias(settings, user_factory):
    existing = user_factory(role=Role.VIEWER, username="alice@org.test")

    authenticated = _authenticate_directory_user(
        settings,
        username="alice@org.test",
        attributes={
            "sAMAccountName": ["alice"],
            "uid": ["alice"],
            "mail": ["alice@org.test"],
            "givenName": ["Alice"],
            "sn": ["Silva"],
        },
    )

    assert authenticated is not None
    assert authenticated.pk != existing.pk
    assert authenticated.username == "alice"
    assert get_user_model().objects.filter(username__iexact="alice").count() == 1
    assert get_user_model().objects.filter(username__iexact="alice@org.test").count() == 1


@pytest.mark.django_db
def test_ldap_login_denies_when_directory_identity_matches_multiple_users(settings, user_factory):
    user_factory(role=None, username="alice")
    user_factory(role=None, username="alice.uid")

    authenticated = _authenticate_directory_user(
        settings,
        username="alice@org.test",
        attributes={
            "sAMAccountName": ["alice"],
            "uid": ["alice.uid"],
            "mail": ["alice@org.test"],
        },
    )

    assert authenticated is None
    assert get_user_model().objects.filter(username__in=["alice", "alice.uid"]).count() == 2


@pytest.mark.django_db
def test_role_assignment_api_rolls_back_when_semantic_audit_fails(client, unit, user_factory):
    admin = user_factory(role=Role.ADMIN, unit=None)
    target = user_factory(role=None)
    client.force_login(admin)

    with patch.object(
        AuditEvent,
        "append",
        side_effect=[None, RuntimeError("audit unavailable")],
    ):
        with pytest.raises(RuntimeError, match="audit unavailable"):
            client.post(
                "/api/v1/settings/assignments/",
                {"user": target.pk, "role": Role.VIEWER, "unit": str(unit.pk)},
                content_type="application/json",
            )

    assert not RoleAssignment.objects.filter(
        user=target,
        role=Role.VIEWER,
        unit=unit,
    ).exists()


@pytest.mark.django_db
def test_access_role_web_rolls_back_when_semantic_audit_fails(client, user_factory):
    admin = user_factory(role=Role.ADMIN, unit=None)
    client.force_login(admin)

    with patch.object(
        AuditEvent,
        "append",
        side_effect=[None, RuntimeError("audit unavailable")],
    ):
        with pytest.raises(RuntimeError, match="audit unavailable"):
            client.post(
                reverse("management:access-role-create"),
                {
                    "code": "ROLLBACK_ROLE",
                    "name": "Papel sujeito a rollback",
                    "description": "Não deve persistir sem auditoria semântica.",
                    "active": True,
                    "capabilities": [],
                },
            )

    assert not AccessRole.objects.filter(pk="ROLLBACK_ROLE").exists()


@pytest.mark.django_db
def test_matrix_change_rejects_users_who_already_hold_both_roles(client, user_factory):
    admin = user_factory(role=Role.ADMIN, unit=None)
    auditor = user_factory(role=Role.AUDITOR, unit=None)
    role = AccessRole.objects.create(
        code="AUDITOR_CUSTOM_ROLE",
        name="Papel adicional do auditor",
        description="Papel adicional sujeito à matriz editável.",
    )
    RoleAssignment.objects.create(user=auditor, role=role, unit=None)
    client.force_login(admin)
    response = client.post(
        "/api/v1/settings/segregation/",
        {
            "role_a": Role.AUDITOR,
            "role_b": role.code,
            "reason": "Separar auditoria da operação.",
            "active": True,
        },
        content_type="application/json",
    )

    assert response.status_code == 409
    assert response.json()["error"]["detail"]["users"] == [auditor.username]
    assert not SegregationRule.objects.filter(role_a=Role.AUDITOR, role_b=role).exists()


@pytest.mark.django_db
def test_incompatible_role_cannot_be_reactivated_through_api(client, user_factory):
    admin = user_factory(role=Role.ADMIN, unit=None)
    auditor = user_factory(role=Role.AUDITOR, unit=None)
    role = AccessRole.objects.create(
        code="INACTIVE_INCOMPATIBLE_ROLE",
        name="Papel incompatível inativo",
        active=False,
    )
    SegregationRule.objects.create(
        role_a=AccessRole.objects.get(pk=Role.AUDITOR),
        role_b=role,
        reason="Separar auditoria da operação.",
    )
    RoleAssignment.objects.create(user=auditor, role=role, unit=None)
    client.force_login(admin)

    response = client.patch(
        f"/api/v1/settings/roles/{role.code}/",
        {"active": True},
        content_type="application/json",
    )

    assert response.status_code == 409
    assert response.json()["error"]["detail"]["users"] == [auditor.username]
    role.refresh_from_db()
    assert not role.active


@pytest.mark.django_db
def test_incompatibility_applies_across_distinct_units(client, unit, other_unit, user_factory):
    admin = user_factory(role=Role.ADMIN, unit=None)
    auditor = user_factory(role=Role.AUDITOR, unit=None)
    role = AccessRole.objects.create(
        code="UNIT_INCOMPATIBLE_ROLE",
        name="Papel incompatível em outra unidade",
    )
    SegregationRule.objects.create(
        role_a=AccessRole.objects.get(pk=Role.AUDITOR),
        role_b=role,
        reason="A incompatibilidade vale para a pessoa inteira.",
    )
    auditor.role_assignments.update(unit=unit)
    client.force_login(admin)

    response = client.post(
        "/api/v1/settings/assignments/",
        {
            "user": auditor.pk,
            "role": role.code,
            "unit": str(other_unit.pk),
        },
        content_type="application/json",
    )

    assert response.status_code == 409
    assert response.json()["error"]["detail"]["users"] == [auditor.username]
    assert not RoleAssignment.objects.filter(user=auditor, role=role).exists()


@pytest.mark.django_db(transaction=True)
def test_concurrent_incompatible_assignments_never_both_persist(user_factory):
    if connection.vendor != "postgresql":
        pytest.skip("A serialização concorrente é validada no PostgreSQL.")
    # Transactional tests flush data between cases, including the editable matrix.
    SegregationRule.objects.get_or_create(
        role_a_id=Role.EDITOR,
        role_b_id=Role.PUBLISHER,
        defaults={"reason": "Separate preparation from publication."},
    )
    user = user_factory(role=None)
    barrier = Barrier(2)

    def assign(role):
        close_old_connections()
        try:
            barrier.wait()
            RoleAssignment.objects.create(user_id=user.pk, role=role, unit=None)
        except ValidationError:
            return "conflict"
        finally:
            close_old_connections()
        return "created"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(assign, (Role.EDITOR, Role.PUBLISHER)))

    assert sorted(results) == ["conflict", "created"]
    assert RoleAssignment.objects.filter(user=user).count() == 1
