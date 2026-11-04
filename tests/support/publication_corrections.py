import pytest

from core.models import Role
from governance.models import Service, ServiceType
from governance.services.publication import prepare_draft


@pytest.fixture
def editorial_case(unit, other_unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    other_owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=other_unit)
    for user, name in (
        (editor, "Gina Editorial"),
        (owner, "Davi Serviços"),
        (other_owner, "Lia Outra unidade"),
    ):
        user.first_name = name
        user.save(update_fields=["first_name"])
    source = Service.objects.create(
        name="Authorized public service",
        slug="editorial-correction",
        description="Original content",
        service_type=ServiceType.BUSINESS,
        unit=unit,
        owner=owner,
    )
    publication = prepare_draft(source, editor)
    return editor, owner, other_owner, source, publication
