from __future__ import annotations

import tarfile

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command

from core.models import GovernanceSettings
from deploy.restore_media import _safe_parts
from integrations.models import GLPIConnection, GLPIVersion


@pytest.mark.parametrize(
    ("name", "entry_type"),
    [
        (".", tarfile.REGTYPE),
        ("./", tarfile.REGTYPE),
        ("./.", tarfile.DIRTYPE),
        ("./.", tarfile.REGTYPE),
    ],
)
def test_restore_media_rejects_empty_path_parts_with_value_error(name, entry_type):
    member = tarfile.TarInfo(name)
    member.type = entry_type
    with pytest.raises(ValueError, match="Invalid path in media archive"):
        _safe_parts(member)


def test_governance_settings_alert_days_rejects_booleans():
    profile = GovernanceSettings(alert_days=[True, 30])
    with pytest.raises(ValidationError) as exc:
        profile.clean()
    assert "alert_days" in exc.value.message_dict


def test_production_check_runs_app_config_hooks(monkeypatch):
    seen: list[bool] = []

    def fake_hook(*, offline: bool = False) -> list[str]:
        seen.append(offline)
        return ["App-level catalog integrity check failed"]

    monkeypatch.setattr(apps.get_app_config("core"), "production_check", fake_hook, raising=False)

    with pytest.raises(CommandError) as exc:
        call_command("production_check", "--offline")

    assert seen == [True]
    assert "App-level catalog integrity check failed" in str(exc.value)


def test_glpi_connection_clean_reports_invalid_supplier_tax_country_under_own_field(settings):
    settings.GLPI_ALLOWED_ORIGINS = {"https://glpi.example.gov"}
    connection = GLPIConnection(
        name="GLPI Primary",
        base_url="https://glpi.example.gov/apirest.php",
        supplier_tax_country="ZZ",
        version=GLPIVersion.V10,
        app_token="app-token-secret",
        user_token="user-token-secret",
    )
    with pytest.raises(ValidationError) as exc:
        connection.clean()
    assert "supplier_tax_country" in exc.value.message_dict
    assert "tax_country" not in exc.value.message_dict
