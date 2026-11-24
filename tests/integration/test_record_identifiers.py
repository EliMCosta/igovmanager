import uuid

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, models, transaction

from core.identity import ImmutableIdentityModel
from core.models import AccessRole, BackgroundJob, OrganizationUnit
from governance.models import PublishedSnapshot
from governance.serializers import AccessRoleSerializer, CapabilitySerializer, ServiceSerializer

DOMAIN_APPS = {"core", "governance", "work", "compliance", "integrations"}
DOMAIN_MODELS = [model for model in apps.get_models() if model._meta.app_label in DOMAIN_APPS]


@pytest.mark.parametrize("model", DOMAIN_MODELS, ids=lambda model: model._meta.label)
def test_every_domain_record_has_an_automatic_unique_identifier(model):
    assert issubclass(model, ImmutableIdentityModel)
    if model._meta.label_lower in {
        "core.authenticationthrottle",
        "core.moduleconfiguration",
        "core.governancesettings",
        "core.emailserviceconfiguration",
    }:
        # Throttling keys are derived from the login context; settings are a singleton.
        assert not model._meta.pk.editable
        return
    field = model._meta.get_field("id")
    assert field.unique and not field.null
    if isinstance(field, models.AutoField):
        return
    assert isinstance(field, models.UUIDField)
    assert field.default is uuid.uuid4 and not field.editable
    assert model().id != model().id


@pytest.mark.django_db
@pytest.mark.parametrize("load", [False, True])
@pytest.mark.parametrize("replacement", ["new", "existing", "clear"])
def test_saving_changed_uuid_cannot_clone_or_overwrite_a_record(load, replacement):
    original = BackgroundJob.objects.create(job_type="original")
    other = BackgroundJob.objects.create(job_type="other")
    original_id = original.pk
    record = BackgroundJob.objects.only("id").get(pk=original_id) if load else original
    record.pk = {"new": uuid.uuid4(), "existing": other.pk, "clear": None}[replacement]
    record.job_type = "tampered"
    with pytest.raises(ValidationError, match="unchangeable"):
        record.save()
    assert BackgroundJob.objects.count() == 2
    assert BackgroundJob.objects.get(pk=original_id).job_type == "original"
    other.refresh_from_db()
    assert other.job_type == "other"


@pytest.mark.django_db
def test_normal_edits_refresh_and_uuid_string_roundtrip_preserve_identity(unit):
    original = unit.pk
    unit.pk = str(original)
    unit.name = "New name"
    unit.save(update_fields=["name"])
    unit.refresh_from_db()
    assert unit.pk == original and unit.name == "New name"
    unit.delete()
    assert not OrganizationUnit.objects.filter(pk=original).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("bulk", [False, True])
def test_user_identifiers_are_immutable_even_after_bulk_creation(bulk):
    model = get_user_model()
    if bulk:
        user = model.objects.bulk_create([model(username="identity-user")])[0]
    else:
        user = model.objects.create(username="identity-user")
    original = user.pk
    user.pk += 10000
    user.username = "tampered"
    with pytest.raises(ValidationError, match="unchangeable"):
        user.save()
    assert model.objects.get(pk=original).username == "identity-user"
    assert not model.objects.filter(pk=user.pk).exists()


@pytest.mark.django_db
def test_bulk_created_domain_record_keeps_its_identifier():
    job = BackgroundJob.objects.bulk_create([BackgroundJob(job_type="bulk")])[0]
    job.priority = 20
    job.save()
    job.pk = uuid.uuid4()
    with pytest.raises(ValidationError, match="unchangeable"):
        job.save_base()


@pytest.mark.django_db
@pytest.mark.parametrize("field", ["code", "id"])
def test_access_roles_have_automatic_immutable_identifiers(field):
    role = AccessRole.objects.create(code="IDENTITY", name="Role")
    original_id = role.id
    assert isinstance(original_id, uuid.UUID)
    setattr(role, field, "CHANGED" if field == "code" else uuid.uuid4())
    with pytest.raises(ValidationError, match="unchangeable"):
        role.save()
    assert AccessRole.objects.get(code="IDENTITY").id == original_id


@pytest.mark.django_db
@pytest.mark.parametrize("operation", ["queryset", "sql"])
def test_database_rejects_primary_key_mutation(unit, operation):
    original = unit.pk
    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        if operation == "queryset":
            OrganizationUnit.objects.filter(pk=original).update(id=uuid.uuid4())
        else:
            field = OrganizationUnit._meta.pk
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE core_organizationunit SET id = %s WHERE id = %s",
                    [
                        field.get_db_prep_value(uuid.uuid4(), connection),
                        field.get_db_prep_value(original, connection),
                    ],
                )
    assert OrganizationUnit.objects.get(pk=original).name == unit.name


@pytest.mark.django_db
def test_database_rejects_duplicate_and_bulk_changed_access_identifiers():
    role = AccessRole.objects.create(code="ID_FIRST", name="First")
    with pytest.raises(IntegrityError), transaction.atomic():
        AccessRole.objects.bulk_create([AccessRole(code="ID_SECOND", name="Second", id=role.id)])
    role.id = uuid.uuid4()
    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        AccessRole.objects.bulk_update([role], ["id"])
    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        AccessRole.objects.filter(pk=role.pk).update(code="CHANGED")


@pytest.mark.django_db
def test_all_managed_tables_have_database_identity_protection():
    with connection.cursor() as cursor:
        if connection.vendor == "postgresql":
            cursor.execute("""
                SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
                WHERE t.tgname = 'govtic_identity_immutable' AND NOT t.tgisinternal
            """)
        else:
            cursor.execute(
                "SELECT tbl_name FROM sqlite_master WHERE type = 'trigger' AND name LIKE '%_identity_immutable'"
            )
        protected = {row[0] for row in cursor.fetchall()}
    expected = {
        model._meta.db_table
        for model in apps.get_models(include_auto_created=True)
        if model._meta.managed and not model._meta.proxy
    }
    assert expected <= protected


@pytest.mark.parametrize("serializer", [ServiceSerializer, AccessRoleSerializer, CapabilitySerializer])
def test_api_identifiers_are_read_only(serializer):
    assert serializer().fields["id"].read_only


@pytest.mark.django_db
def test_api_generates_role_identifier_and_ignores_injected_replacements():
    supplied = uuid.uuid4()
    serializer = AccessRoleSerializer(data={"code": "API_IDENTITY", "name": "Role", "id": str(supplied)})
    assert serializer.is_valid(), serializer.errors
    role = serializer.save()
    original = role.id
    assert original != supplied
    serializer = AccessRoleSerializer(role, data={"id": str(supplied), "name": "Edited"}, partial=True)
    assert serializer.is_valid(), serializer.errors
    serializer.save()
    role.refresh_from_db()
    assert role.id == original and role.name == "Edited"


@pytest.mark.django_db
def test_database_preserves_user_ids_and_relationship_ids(user_factory):
    user = user_factory()
    original = user.pk
    identity = user.identity_metadata
    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        get_user_model().objects.filter(pk=original).update(id=original + 10000)
    identity.refresh_from_db()
    assert identity.user_id == original
    through = AccessRole.capabilities.through
    relation = through.objects.first()
    assert relation is not None
    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        through.objects.filter(pk=relation.pk).update(id=relation.pk + 10000)


def test_publication_identifier_is_generated_without_calling_save():
    assert isinstance(PublishedSnapshot().pk, uuid.UUID)
