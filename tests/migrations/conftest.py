import pytest


@pytest.fixture
def legacy_catalog_database():
    """Older migration regressions start before system-owned catalog editions existed.

    Only discard the unreferenced builtin test fixture; the tests then construct
    their legacy data and verify the historical migrations with that data intact.
    """
    from tests.support.scf_upgrade import discard_unreferenced_builtin_test_fixture

    discard_unreferenced_builtin_test_fixture()
