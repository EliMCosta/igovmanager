import re
from decimal import Decimal
from pathlib import Path

import pytest
from babel.messages.pofile import read_po
from django.conf import settings
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import translation

from core.localization import format_money, organization_locale, validate_money
from core.models import OrganizationUnit, Role, UserIdentity
from governance.forms import GovernanceProfileForm
from governance.models import Contract, ContractAssignment, ContractInstrument, GovernanceSettings, Supplier
from tests.support.releases import release_actor as release_actor
from tests.support.releases import release_reviewer as release_reviewer
from tests.support.releases import release_setup as release_setup

pytestmark = [pytest.mark.django_db, pytest.mark.locale]


def test_public_language_form_is_cacheable_and_fetches_private_csrf_tokens():
    from django.test import Client

    first, second = Client(enforce_csrf_checks=True), Client(enforce_csrf_checks=True)
    for browser in (first, second):
        public = browser.get("/")
        assert public.status_code == 200
        assert "csrftoken" not in public.cookies
        assert b'name="csrfmiddlewaretoken"' not in public.content
        assert b'data-csrf-url="/account/csrf/"' in public.content
    assert first.post(reverse("set-language"), {"language": "es"}).status_code == 403
    token_response = first.get(reverse("csrf-token"))
    assert "no-store" in token_response["Cache-Control"]
    token = token_response.json()["token"]
    assert second.get(reverse("csrf-token")).status_code == 200
    assert first.post(reverse("csrf-token"), {"csrfmiddlewaretoken": token}).status_code == 405
    assert (
        second.post(reverse("set-language"), {"language": "es", "csrfmiddlewaretoken": token}).status_code
        == 403
    )
    assert (
        first.post(reverse("set-language"), {"language": "es", "csrfmiddlewaretoken": token}).status_code
        == 302
    )
    assert first.get("/")["Content-Language"] == "es"


def test_institutional_defaults_and_currency_independence():
    profile = GovernanceSettings.load()
    assert profile.default_language == "en"
    assert profile.currency == ""
    assert not profile.require_tax_id
    profile.default_language = "es"
    profile.save()
    assert profile.currency == ""


def test_foreign_tax_identifiers_and_country_uniqueness():
    supplier = Supplier.objects.create(legal_name="International supplier", tax_id="AB-123", tax_country="US")
    assert supplier.tax_id == "AB-123"
    Supplier.objects.create(legal_name="Another country", tax_id="AB-123", tax_country="ES")
    duplicate = Supplier(legal_name="Duplicate", tax_id="AB-123", tax_country="US")
    with pytest.raises(ValidationError):
        duplicate.full_clean()
    with pytest.raises(ValidationError, match="country"):
        Supplier.objects.create(legal_name="Missing country", tax_id="ABC")
    for country in ("XX", "XA", "XB", "EU", "UN"):
        with pytest.raises(ValidationError):
            Supplier.objects.create(legal_name="Invalid country", tax_country=country)
    Supplier.objects.create(legal_name="No identifier")


def test_contract_requirements_are_independent():
    supplier = Supplier.objects.create(legal_name="Supplier")
    unit = OrganizationUnit.objects.create(code="IT", name="IT")
    contract = Contract.objects.create(number="1", year=2026, object="Services", supplier=supplier, unit=unit)
    ContractAssignment.objects.create(contract=contract, role="MANAGER", name="Manager")
    baseline = contract.quality_issues()
    assert "tax identifier" not in baseline
    profile = GovernanceSettings.load()
    profile.require_tax_id = True
    profile.save()
    assert "tax identifier" in contract.quality_issues()
    assert len(contract.quality_issues()) == len(baseline) + 1


@pytest.mark.parametrize(
    "currency,valid,invalid",
    [("JPY", "123", "123.1"), ("BRL", "123.45", "123.456"), ("KWD", "123.456", "123.4567")],
)
def test_currency_precision(currency, valid, invalid):
    profile = GovernanceSettings.load()
    profile.currency = currency
    profile.save()
    with organization_locale(profile, language="en"):
        validate_money(Decimal(valid))
        with pytest.raises(ValidationError):
            validate_money(Decimal(invalid))
        assert format_money(Decimal(valid))


def test_blank_currency_formats_a_bare_number():
    profile = GovernanceSettings.load()
    profile.currency = ""
    profile.save()
    with organization_locale(profile, language="pt-br"):
        assert format_money(Decimal("2400000")) == "2.400.000,00"


def test_currency_cannot_relabel_existing_values():
    supplier = Supplier.objects.create(legal_name="Supplier")
    unit = OrganizationUnit.objects.create(code="IT", name="IT")
    contract = Contract.objects.create(number="1", year=2026, object="Services", supplier=supplier, unit=unit)
    ContractInstrument.objects.create(
        contract=contract, instrument_type="ORIGINAL", sequence=0, value=Decimal("123.45")
    )
    profile = GovernanceSettings.load()
    # The first choice is free even with recorded values; only a later change would relabel them.
    profile.currency = "BRL"
    profile.save()
    profile.currency = "USD"
    with pytest.raises(ValidationError, match="Currency cannot change"):
        profile.save()
    assert GovernanceSettings.load().currency == "BRL"


def test_language_account_cookie_header_and_reset(client, user_factory):
    profile = GovernanceSettings.load()
    profile.default_language = "en"
    profile.save()
    response = client.get(reverse("login"), HTTP_ACCEPT_LANGUAGE="es")
    assert response.headers["Content-Language"] == "es"
    response = client.post(reverse("set-language"), {"language": "pt-br", "next": reverse("login")})
    assert response.status_code == 302
    assert client.get(reverse("login"), HTTP_ACCEPT_LANGUAGE="es").headers["Content-Language"] == "pt-br"
    user = user_factory(role=Role.ADMIN)
    UserIdentity.objects.filter(user=user).update(preferred_language="en")
    client.force_login(user)
    assert client.get(reverse("management:index")).headers["Content-Language"] == "en"
    client.post(reverse("set-language"), {"language": "default"})
    assert (
        client.get(reverse("management:index"), HTTP_ACCEPT_LANGUAGE="es").headers["Content-Language"] == "en"
    )
    assert translation.get_language() == settings.LANGUAGE_CODE


def test_reject_invalid_language_and_external_redirect(client):
    response = client.post(reverse("set-language"), {"language": "zz"})
    assert response.status_code == 400
    response = client.post(reverse("set-language"), {"language": "es", "next": "https://example.org"})
    assert response.headers["Location"] == "/"


def test_profile_form_exposes_localization():
    form = GovernanceProfileForm(instance=GovernanceSettings.load())
    assert {"currency", "default_language", "time_zone", "require_tax_id"} <= set(form.fields)


@pytest.mark.parametrize("language,title", [("en", "Language"), ("es", "Idioma"), ("pt-br", "Idioma")])
def test_main_pages_and_javascript_catalog_in_each_language(client, user_factory, language, title):
    from core.models import AccessRole, Capability, RoleAssignment

    user = user_factory(role=None)
    role = AccessRole.objects.create(code="LOCALIZATION_REVIEW", name="Custom role")
    role.capabilities.set(Capability.objects.all())
    RoleAssignment.objects.create(user=user, role=role)
    UserIdentity.objects.filter(user=user).update(preferred_language=language)
    client.force_login(user)
    routes = [
        "management:settings-overview",
        "management:governance-profile-edit",
        "management:supplier-list",
        "management:supplier-create",
        "management:contract-list",
        "management:project-list",
        "compliance:program-list",
        "compliance:campaign-list",
        "compliance:report-list",
        "management:planning-list",
        "management:publication-list",
        "management:export-list",
    ]
    for route in routes:
        response = client.get(reverse(route))
        assert response.status_code == 200, (language, route, response.status_code)
        assert response.headers["Content-Language"] == language
        assert title in response.content.decode()
        assert set(response.headers["Vary"].split(", ")) >= {"Cookie", "Accept-Language"}
    response = client.get(reverse("javascript-catalog"))
    assert response.status_code == 200 and response.headers["Content-Language"] == language
    assert "django.catalog" in response.content.decode()


def test_money_model_form_localized_input_and_no_silent_rounding():
    from django.forms import modelform_factory

    Form = modelform_factory(ContractInstrument, fields=["value"])
    profile = GovernanceSettings.load()
    for language, value in [
        ("en", "1234.56"),
        ("es", "1234,56"),
        ("pt-br", "1234,56"),
        ("en", "1,234.56"),
        ("es", "1.234,56"),
        ("pt-br", "1.234,56"),
    ]:
        with organization_locale(profile, language=language):
            form = Form(data={"value": value})
            assert form.is_valid(), form.errors
            assert form.cleaned_data["value"] == Decimal("1234.56")
            assert not Form(data={"value": value + "7"}).is_valid()
    with organization_locale(profile, language="pt-br"):
        stored = Form(instance=ContractInstrument(value=Decimal("220000.0000")))
        assert stored["value"].value() == Decimal("220000.00")  # Currency places, not storage places.
        assert 'value="220000,00"' in str(stored["value"])


@pytest.mark.parametrize(("language", "value"), [("en", "9" * 26 + ",5"), ("pt-br", "9" * 27 + ".5")])
def test_oversized_grouped_money_amount_is_a_field_error(language, value):
    from django.forms import modelform_factory

    Form = modelform_factory(ContractInstrument, fields=["value"])
    with organization_locale(GovernanceSettings.load(), language=language):
        form = Form(data={"value": value})
        assert not form.is_valid()
        assert form.errors["value"]


def test_notification_recipient_language_and_worker_context(user_factory, mailoutbox):
    from django.utils.translation import gettext_lazy

    from core.models import Notification
    from governance.jobs import send_notification_email

    user = user_factory(role=None)
    user.email = "recipient@example.org"
    user.save()
    UserIdentity.objects.filter(user=user).update(preferred_language="es")
    with organization_locale(language="en"):
        notification = Notification.objects.create(
            recipient=user,
            title=gettext_lazy("Contracts"),
            message=gettext_lazy("Settings"),
            dedup_key="locale-test",
        )
    notification.refresh_from_db()
    assert (notification.title, notification.message) == ("Contratos", "Configuración")
    # The screen follows the reader's session language; the e-mail keeps the recipient's preference.
    with translation.override("en"):
        assert (notification.display_title, notification.display_message) == ("Contracts", "Settings")
    with translation.override("pt-br"):
        assert notification.display_message == "Configurações"
    with translation.override("pt-br"):
        send_notification_email({"notification_id": str(notification.pk)})
        assert translation.get_language() == "pt-br"
    assert mailoutbox[0].subject.endswith("] Contratos")
    assert "Configuración" in mailoutbox[0].body


def test_export_captures_and_reuses_locale(user_factory):
    import csv
    import io

    from governance.models import ExportRequest
    from governance.services.exports import generate_export

    user = user_factory(role=Role.CONTRACT_MANAGER)
    profile = GovernanceSettings.load()
    profile.currency = "KWD"
    profile.time_zone = "Asia/Kuwait"
    profile.save()
    with organization_locale(profile, language="es"):
        export = ExportRequest.objects.create(requested_by=user, format="CSV")
    assert export.parameters["locale"] == {"language": "es", "currency": "KWD", "time_zone": "Asia/Kuwait"}
    profile.default_language = "pt-br"
    profile.save()
    with translation.override("en"):
        generate_export(export)
        assert translation.get_language() == "en"
    rows = list(csv.reader(io.StringIO(bytes(export.content).decode("utf-8-sig")), delimiter=";"))
    assert rows[0][0] == "Contrato"


def test_public_cache_does_not_reuse_another_language(client):
    first = client.get("/", HTTP_ACCEPT_LANGUAGE="en")
    other = client.get("/", HTTP_ACCEPT_LANGUAGE="es", HTTP_IF_NONE_MATCH=first.headers["ETag"])
    assert other.status_code == 200
    assert first.headers["ETag"] != other.headers["ETag"]
    assert "Last-Modified" not in first.headers
    repeat = client.get("/", HTTP_ACCEPT_LANGUAGE="es", HTTP_IF_NONE_MATCH=other.headers["ETag"])
    assert repeat.status_code == 304


def test_public_csv_cache_validators_follow_language(client, monkeypatch):
    from datetime import UTC, datetime

    from governance import public_views

    monkeypatch.setattr(
        public_views, "_public_corpus_last_modified", lambda: datetime(2026, 1, 1, tzinfo=UTC)
    )
    url = reverse("public:contracts-csv")
    first = client.get(url, HTTP_ACCEPT_LANGUAGE="en")
    first_content = b"".join(first.streaming_content)
    other = client.get(url, HTTP_ACCEPT_LANGUAGE="es", HTTP_IF_NONE_MATCH=first.headers["ETag"])
    assert other.status_code == 200
    assert b"".join(other.streaming_content) != first_content
    assert other.headers["ETag"] != first.headers["ETag"]
    assert "Last-Modified" not in first.headers
    assert "Last-Modified" not in other.headers
    repeat = client.get(url, HTTP_ACCEPT_LANGUAGE="es", HTTP_IF_NONE_MATCH=other.headers["ETag"])
    assert repeat.status_code == 304
    modified_since = client.get(
        url, HTTP_ACCEPT_LANGUAGE="es", HTTP_IF_MODIFIED_SINCE="Thu, 01 Jan 2026 00:00:00 GMT"
    )
    assert modified_since.status_code == 200
    modified_since.close()


@pytest.mark.parametrize("days", [-1, 30])
def test_renewal_alerts_follow_each_recipient_language(user_factory, days):
    from datetime import timedelta

    from django.utils import timezone

    from core.models import Notification
    from governance.services.contracts import schedule_renewal_alerts

    supplier = Supplier.objects.create(legal_name="Supplier")
    unit = OrganizationUnit.objects.create(code="IT", name="IT")
    contract = Contract.objects.create(
        number="1",
        year=2026,
        object="Services",
        supplier=supplier,
        unit=unit,
        current_end_date=timezone.localdate() + timedelta(days=days),
    )
    recipients = {}
    for language in ("en", "es", "pt-br"):
        user = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
        UserIdentity.objects.filter(user=user).update(preferred_language=language)
        ContractAssignment.objects.create(contract=contract, role="MANAGER", name=language, user=user)
        recipients[language] = user
    with organization_locale(language="en"):
        assert schedule_renewal_alerts()["created"] == 3
        assert schedule_renewal_alerts()["created"] == 0
    for language, user in recipients.items():
        with translation.override(language):
            expected = (
                translation.ngettext(
                    "Contract {value0} expired {value1} day ago",
                    "Contract {value0} expired {value1} days ago",
                    abs(days),
                )
                if days < 0
                else translation.ngettext(
                    "Contract {value0} expires in {value1} day",
                    "Contract {value0} expires in {value1} days",
                    days,
                )
            ).format(value0=contract.display_number, value1=abs(days))
        assert Notification.objects.get(recipient=user).title == expected


def test_installed_catalogs_have_complete_translations():
    import subprocess
    from pathlib import Path

    for path in Path("locale").rglob("*.po"):
        result = subprocess.run(
            ["msgattrib", "--untranslated", "--no-obsolete", str(path)],
            capture_output=True,
            text=True,
            check=True,
        )
        assert not result.stdout.strip(), path
        result = subprocess.run(
            ["msgattrib", "--only-fuzzy", "--no-obsolete", str(path)],
            capture_output=True,
            text=True,
            check=True,
        )
        assert not result.stdout.strip(), path
        subprocess.run(["msgfmt", "--check-format", "-o", "/dev/null", str(path)], check=True)


def test_snapshot_labels_and_custom_reference_values_are_preserved():
    from core.models import GovernanceSettings
    from governance.models import ReferenceValue
    from governance.snapshot_choices import snapshot_choice_label

    original = {"status": "Andamento normal"}
    for language in ["en", "es", "pt-br"]:
        with organization_locale(language=language):
            assert snapshot_choice_label(original["status"], "ContractStatus")
    assert original == {"status": "Andamento normal"}
    field = ReferenceValue(kind="INDICATOR_UNIT", code="CURRENCY", label="R$")
    assert field.display_label == "Currency"
    GovernanceSettings.objects.update(currency="EUR")
    assert field.display_label == "EUR"
    field.label = "My custom unit"
    assert field.display_label == "My custom unit"


@pytest.mark.parametrize("original", ["On track", "En plazo", "Em dia", "ON_TRACK"])
@pytest.mark.parametrize("language", ["en", "es", "pt-br"])
def test_historical_renewal_labels_use_current_wording(original, language):
    from governance.models import RenewalState
    from governance.snapshot_choices import snapshot_choice_code, snapshot_choice_label

    with organization_locale(language=language):
        assert snapshot_choice_code(original, "RenewalState") == RenewalState.ON_TRACK
        assert snapshot_choice_label(original, "RenewalState") == RenewalState.ON_TRACK.label
        assert snapshot_choice_code(str(RenewalState.NEW_PROCUREMENT.label), "RenewalState") == (
            RenewalState.NEW_PROCUREMENT
        )


def test_money_scale_does_not_invalidate_historical_approval():
    from governance.services.pdca import same_action_definition

    old = {"cost": "123.45", "title": "Original title"}
    assert same_action_definition(old, {"cost": "123.4500", "title": "Original title"})
    assert not same_action_definition(old, {"cost": "123.46", "title": "Original title"})
    assert old["cost"] == "123.45"


@pytest.mark.parametrize(
    "flag,issue",
    [
        ("require_procurement_reference", "procurement reference"),
        ("require_technical_reviewer", "technical reviewer"),
        ("require_administrative_reviewer", "administrative reviewer"),
    ],
)
def test_additional_contract_requirements_are_independent(flag, issue):
    supplier = Supplier.objects.create(legal_name="Supplier")
    unit = OrganizationUnit.objects.create(code="IT", name="IT")
    contract = Contract.objects.create(number="1", year=2026, object="Service", supplier=supplier, unit=unit)
    before = contract.quality_issues()
    profile = GovernanceSettings.load()
    setattr(profile, flag, True)
    profile.save()
    assert issue in contract.quality_issues()
    assert len(contract.quality_issues()) == len(before) + 1
    setattr(profile, flag, False)
    profile.save()
    assert contract.quality_issues() == before


def test_unacceptable_browser_language_falls_back_to_organization(client):
    profile = GovernanceSettings.load()
    profile.default_language = "es"
    profile.save()
    assert client.get(reverse("login"), HTTP_ACCEPT_LANGUAGE="pt-BR;q=0").headers["Content-Language"] == "es"


def test_supplier_api_accepts_international_and_optional_identification(client, user_factory):
    user = user_factory(role=Role.CONTRACT_MANAGER)
    client.force_login(user)
    payload = {"legal_name": "Global supplier", "tax_id": "AB-123-X", "tax_country": "US"}
    response = client.post("/api/v1/portfolio/suppliers/", payload, content_type="application/json")
    assert response.status_code == 201, response.content
    assert response.json()["tax_id"] == "AB-123-X"
    assert "cnpj" not in response.json()
    duplicate = client.post("/api/v1/portfolio/suppliers/", payload, content_type="application/json")
    assert duplicate.status_code == 400
    payload["tax_country"] = "ES"
    assert (
        client.post("/api/v1/portfolio/suppliers/", payload, content_type="application/json").status_code
        == 201
    )
    assert (
        client.post(
            "/api/v1/portfolio/suppliers/",
            {"legal_name": "Optional identification"},
            content_type="application/json",
        ).status_code
        == 201
    )


def test_glpi_resource_identifiers_are_independent_of_language():
    from integrations.glpi import COMPATIBILITY_ITEM_TYPES
    from integrations.sync import SYNC_RESOURCES, webhook_entity

    with translation.override("es"):
        assert "Supplier" in COMPATIBILITY_ITEM_TYPES
        assert ("SUPPLIER", "Supplier") in SYNC_RESOURCES
        assert webhook_entity("Supplier") == ("SUPPLIER", "Supplier")


def test_all_template_module_routes_remain_valid():
    import re
    from pathlib import Path

    from django.template.loader import get_template

    from core.module_access import html_requirements

    for path in Path("templates").rglob("*.html"):
        get_template(str(path.relative_to("templates")))
        for route in re.findall(
            r"""{% module_link ['"]((?:management|compliance):[^'"]+)['"]""", path.read_text()
        ):
            html_requirements(*route.split(":"))


def test_glpi_keeps_locally_confirmed_tax_country():
    from unittest.mock import Mock

    from integrations.models import GLPIConnection
    from integrations.sync import sync_external_item

    connection = GLPIConnection.objects.create(
        name="Review", base_url="https://glpi.example/", supplier_tax_country="BR"
    )
    remote = {"id": 7, "name": "Supplier", "registration_number": "AB-123"}
    mapping = sync_external_item(connection, Mock(), "SUPPLIER", "Supplier", remote)
    supplier = Supplier.objects.get(pk=mapping.local_id)
    supplier.tax_country = "US"
    supplier.save()
    sync_external_item(connection, Mock(), "SUPPLIER", "Supplier", {**remote, "name": "Updated supplier"})
    supplier.refresh_from_db()
    assert supplier.tax_country == "US"


@pytest.mark.parametrize("language", ["en", "es", "pt-br"])
def test_mfa_enrollment_and_language_switch_preserve_security(client, user_factory, language):
    from core.models import TotpEnrollmentAuthorization

    admin = user_factory(superuser=True)
    UserIdentity.objects.filter(user=admin).update(preferred_language=language)
    TotpEnrollmentAuthorization.objects.create(user=admin)
    client.force_login(admin)
    response = client.get(reverse("totp-setup"))
    assert response.status_code == 200
    assert response.headers["Content-Language"] == language
    assert f'<html lang="{language}">' in response.content.decode()
    response = client.post(reverse("set-language"), {"language": "es", "next": reverse("totp-setup")})
    assert response.status_code == 302
    assert UserIdentity.objects.get(user=admin).preferred_language == "es"
    assert client.get(reverse("management:index")).url == reverse("totp-setup")


def test_ldap_refresh_preserves_account_language(client, settings):
    from tests.support.application_settings import _authenticate_directory_user

    user = _authenticate_directory_user(settings, username="locale-user", attributes={"uid": ["locale-user"]})
    UserIdentity.objects.filter(user=user).update(preferred_language="es")
    refreshed = _authenticate_directory_user(
        settings, username="locale-user", attributes={"uid": ["locale-user"], "givenName": ["Updated"]}
    )
    assert refreshed.pk == user.pk
    assert UserIdentity.objects.get(user=user).preferred_language == "es"
    client.force_login(user, backend="core.auth.LDAPBackend")
    assert (
        client.get(reverse("management:help"), HTTP_ACCEPT_LANGUAGE="en").headers["Content-Language"] == "es"
    )


def test_request_timezone_and_language_are_restored(client):
    from django.utils import timezone

    profile = GovernanceSettings.load()
    profile.time_zone = "Asia/Tokyo"
    profile.default_language = "es"
    profile.save()
    with timezone.override("UTC"), translation.override("en"):
        response = client.get(reverse("login"))
        assert response.headers["Content-Language"] == "es"
        assert response.context["locale_config"]["timeZone"] == "Asia/Tokyo"
        assert timezone.get_current_timezone_name() == "UTC"
        assert translation.get_language() == "en"


def test_plan_approval_hash_preserves_historical_money_scale(monkeypatch):
    from copy import deepcopy

    from governance.services import planning

    historical = {
        "plan": {},
        "actions": [{"estimated_cost": "123.45"}],
        "budget": [{"planned_amount": "123.45"}],
    }
    original = deepcopy(historical)
    monkeypatch.setattr(planning, "plan_payload", lambda revision, *, live=True: historical)
    assert planning._plan_content_hash(None) == planning._hash(historical)
    assert historical == original
    current = {
        "plan": {},
        "actions": [{"estimated_cost": Decimal("123.4500")}],
        "budget": [{"planned_amount": Decimal("123.4500")}],
    }
    monkeypatch.setattr(planning, "plan_payload", lambda revision, *, live=True: current)
    assert planning._plan_content_hash(None) == planning._hash(historical)


def test_notification_choice_labels_follow_recipient_language(user_factory):
    from django.utils.text import format_lazy

    from core.localization import localized_choice_label
    from core.models import Notification

    user = user_factory(role=None)
    UserIdentity.objects.filter(user=user).update(preferred_language="es")
    contract = Contract(status="SUSPENDED")
    expected = {}
    for language in ("es", "pt-br"):
        with translation.override(language):
            expected[language] = contract.get_status_display().lower()
    with organization_locale(language="en"):
        notification = Notification.objects.create(
            recipient=user,
            title="Contract",
            message=format_lazy("{}", localized_choice_label(contract, "status", lower=True)),
            dedup_key="localized-choice",
        )
    assert notification.message == expected["es"]
    contract.status = "CLOSED"  # The recipe keeps the label chosen when the notice was created.
    with translation.override("pt-br"):
        assert notification.display_message == expected["pt-br"] != expected["es"]
        assert notification.display_title == "Contract"


def test_freeze_text_round_trip_and_fallback():
    import json
    from datetime import date
    from decimal import Decimal

    from django.utils import text
    from django.utils.translation import gettext_lazy, ngettext_lazy

    from core import localization
    from core.localization import freeze_text, localized_date, localized_number, render_text

    # Pins the private Django helper behind format_lazy (see the ponytail comment in core.localization).
    assert localization._format_lazy is text._format_lazy
    value = text.format_lazy(
        "{}: {} · {} · {}",
        gettext_lazy("Delayed diligence"),
        text.format_lazy(
            ngettext_lazy("Need collection closes in {days} day", "Need collection closes in {days} days", 2),
            days=2,
        ),
        localized_date(date(2026, 3, 4)),
        localized_number(Decimal("1234.5000")),
    )
    node = json.loads(json.dumps(freeze_text(value)))
    with translation.override("en"):
        assert (
            render_text(node, "stored")
            == str(value)
            == ("Delayed diligence: Need collection closes in 2 days · 03/04/2026 · 1,234.5")
        )
    with translation.override("pt-br"):
        assert render_text(node, "stored") == str(value)
        assert "04/03/2026 · 1.234,5" in str(value) and "Diligência atrasada" in str(value)
    assert freeze_text("User text") == "User text"
    assert render_text({"fn": "format", "args": ["{missing}"]}, "stored") == "stored"
    assert render_text({"fn": "unknown"}, "stored") == "stored"
    assert render_text(None, "stored") == "stored"


def test_thawed_recipe_freezes_back_with_its_lowercase_label():
    from django.utils.text import format_lazy
    from django.utils.translation import gettext_lazy

    from core.localization import freeze_text, render_text, thaw_text
    from work.models import Task, TaskStatus

    # A choice label lowered inside a recipe stays translatable after a thaw and a new freeze.
    task = Task(status=TaskStatus.DONE)
    node = freeze_text(
        format_lazy(
            gettext_lazy("Mitigation action {value0}: {value1}"), value0=_lower_status(task), value1="R-1"
        )
    )
    again = freeze_text(thaw_text(node, "stored"))
    assert again["kwargs"]["value0"]["fn"] == "lower"
    with translation.override("pt-br"):
        assert render_text(again, "stored") == render_text(node, "stored")
        assert render_text(again, "stored").startswith("Ação de mitigação ")
    assert thaw_text(None, "stored") == "stored"


def _lower_status(task):
    from core.localization import localized_choice_label

    return localized_choice_label(task, "status", lower=True)


def test_release_reassignment_title_follows_reader(release_setup, user_factory):  # noqa: F811
    from core.models import AccessRole, Notification, RoleAssignment
    from governance.services.releases import approve_release, reassign_release_owner

    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    new_owner = user_factory(role=None)
    RoleAssignment.objects.create(
        user=new_owner, role=AccessRole.objects.get(pk="RELEASE_TEST"), unit=s["target"].unit
    )
    with translation.override("pt-br"):
        reassign_release_owner(s["release"], s["actor"], new_owner, reason="Owner went on leave")
    notification = Notification.objects.get(recipient=new_owner)
    assert notification.dedup_key.startswith(f"release-owner-reassigned:{s['release'].pk}:")
    assert notification.title == "R1: Release reassigned"
    with translation.override("pt-br"):
        assert notification.display_title == "R1: Implantação reatribuída"
    with translation.override("en"):
        assert notification.display_title == "R1: Release reassigned"
    assert notification.display_message == "Owner went on leave"


def _localized_source_spec(unit, user):
    from django.utils.text import format_lazy
    from django.utils.translation import gettext_lazy

    from work.adapters import SourceTaskSpec

    return SourceTaskSpec(
        source_type="governance",
        source_object_id="localized-object",
        responsibility_key="cycle",
        title=format_lazy("{}: {}", gettext_lazy("Manage process improvement cycle"), "Intake"),
        unit_id=str(unit.pk),
        assignee_id=user.pk,
        domain="estrategia",
        snapshot={"domain_key": "estrategia"},
    )


def test_source_task_title_is_stored_once_and_rendered_per_reader(unit, user_factory):
    from work.services import upsert_source_task

    user = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    spec = _localized_source_spec(unit, user)
    with translation.override("en"):
        task, outcome = upsert_source_task(spec)
    assert outcome == "created"
    with translation.override("pt-br"):
        same, outcome = upsert_source_task(spec)
        assert (same.pk, outcome) == (task.pk, "unchanged")
        assert same.display_title == "Gerenciar ciclo de melhoria de processo: Intake"
    assert same.title == "Manage process improvement cycle: Intake"
    with translation.override("en"):
        assert same.display_title == same.title


def test_task_activity_description_follows_reader(unit, user_factory):
    from django.utils.text import format_lazy
    from django.utils.translation import gettext_lazy

    from work.services import _task_activity, upsert_source_task

    user = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    task, _outcome = upsert_source_task(_localized_source_spec(unit, user))
    with translation.override("pt-br"):
        activity = _task_activity(
            task, user, "CHECKLIST_ADDED", format_lazy(gettext_lazy("Item added: {value0}"), value0="Backup")
        )
    assert activity.description == "Item adicionado: Backup"
    with translation.override("en"):
        assert activity.display_description == "Item added: Backup"
    with translation.override("pt-br"):
        assert activity.display_description == "Item adicionado: Backup"


def test_pt_br_and_es_catalogs_translate_the_same_msgids():
    with Path("locale/pt_BR/LC_MESSAGES/django.po").open("rb") as source:
        pt_ids = {
            (message.context, message.id) for message in read_po(source, abort_invalid=True) if message.id
        }
    with Path("locale/es/LC_MESSAGES/django.po").open("rb") as source:
        es_ids = {
            (message.context, message.id) for message in read_po(source, abort_invalid=True) if message.id
        }
    assert pt_ids == es_ids


@pytest.mark.parametrize(
    "language,active_keys,pending_item,pending_items,assignment,archived_status",
    [
        (
            "pt-br",
            "Ativas",
            "1 pendência",
            "{count} pendências",
            "Defina um executor ativo e autorizado para CTRL-1.",
            "Situação no arquivamento: ACTIVE",
        ),
        (
            "es",
            "Activas",
            "1 asunto pendiente",
            "{count} asuntos pendientes",
            "Asigne un ejecutor activo y autorizado para CTRL-1.",
            "Estado al archivar: ACTIVE",
        ),
    ],
)
def test_planning_and_compliance_translations_preserve_parameters_and_context(
    language, active_keys, pending_item, pending_items, assignment, archived_status
):
    with translation.override(language):
        assert translation.pgettext("MCP keys", "Active") == active_keys
        for count in (0, 1, 2):
            translated = translation.ngettext("%(counter)s pending item", "%(counter)s pending items", count)
            assert translated % {"counter": count} == (
                pending_item if count == 1 else pending_items.format(count=count)
            )
        assert (
            translation.gettext("Assign an active, eligible executor for {control}.").format(control="CTRL-1")
            == assignment
        )
        assert (
            translation.gettext("Status at archiving: %(status)s") % {"status": "ACTIVE"} == archived_status
        )


BANNED_MSGIDS = {
    "Found",
    "Winned",
    "Edit integral",
    "Add integral",
    "Edit Flat",
    "Know",
    "Come on in.",
    "Paper:",
    "Track",
    "Engaged",
    "Liquidated",
    "According to",
    "Provisions",
    "Prorogations",
    "Pendence",
    "Justify drive",
    "Edit drive",
    "Kanban Table",
    "Related trends",
    "Conformity trends",
    "No lawsuits.",
    "We are active.",
    "Collect all",
    "Situation Tasks",
    "A knot can't depend on itself.",
    "Mapped fonts and profiles",
    "Class / fonts",
    "Contextual Meta",
    "Check it out.",
    "ed",
    "No pitches.",
    "Liver since",
    "Contraction procedure",
    "Time limit for shares",
    "Financial releases",
    "Update Frame",
    "Lock down the execution of this task?",
    "Elaborated on iGovManager",
    "Use your own attribution and back-to-row actions.",
    "Change us, scopes and relationships.",
    "No fonts mapped.",
    "Invalid font type.",
    "2nd row compliance manager",
    "All situations",
    "Change situation",
    "Situation of renewals",
    "Invalid risk situation.",
    "Control, campaign, program or executable",
    "Select an active decision instance.",
    "Average Maturity Current / Meta",
    "Pending forwardings and diligence",
    "Please inform only the official link.",
    "management:continuity-exercise-edit",
    # English calques of Portuguese in contracts, suppliers and finance (audit 2026-10-17, S12-01/03).
    "Deferred action",
    "Ready by",
    "Approving evaluation",
    "Compromised value",
    "Imped",
    "suppliers prevented",
    "My acting",
    "No enrollment",
    "Release date",
    "Social reason, fantasy name or tax identification",
    "Reviewer of the amended assessment.",
    "Reviewer of the amended plan.",
    "Report the period total before deductions.",
    "Report the last day of the evaluated period.",
    "Report the official contract number.",
    "Measurement allocated for revision: {value0}",
    "Review pending review: {value0}",
    "Closed contracts are read-only; reopen it to make changes.",
    "There is a committed amount not yet recognized of {value0}.",
    "The {value0} line has {value1} fields; {value2} were expected.",
    "Contact service",
    "Scheduling contact",
    "Improvement plan",
    "Measurements shall end within the monitoring period.",
    "All connected measurements shall be approved.",
    "All measurements shall belong to indicators of this contract.",
    "Supplier assessment",
    "Performance assessments",
    "Create an assessment of this contract",
    "Assessment allocated for review: {value0}",
}
# Machine back-translations of Portuguese (achado, vencido, escalada, vínculo, quadro, agrupador...).
BANNED_PATTERNS = [
    r"\bthe find\b",
    r"\b(new|edit|external|original|register|back to) find\b",
    r"\bwinn?(ed|ing)?\b",
    r"\bclimbing\b",
    r"\bbanknote\b",
    r"\blawsuits?\b",
    r"\bEIP\b",
    r"\breassurance reviewer\b",
    r"\bprovisions?\b",
    r"\bprorogations?\b",
    r"\bdrive\b",
    r"\bbonds?\b",
    r"\bpendenc",
    r"\bto-do (queue|line|preview|boxes)\b",
    r"\bachieved (finding|evaluations?)\b",
    r"\b(driving|directing|steering) documents?\b",
    r"\bgroupers?\b",
    r"(?<!time )\bframe\b",
    r"\bunsuccessful\b",
    r"\bcatalogues?\b",
    r"\bprogrammes?\b",
    r"\borganis(ation|ational|e|ed)\b",
    r"\bauthoris",
    r"\bsynchronis",
    r"\benrolment\b",
    r"\bappraisers?\b",
    r"\bfantasy name\b",
    r"\bsocial reason\b",
    r"\bcalculation memory\b",
    r"\bcannot be excluded\b",
]


def test_pt_br_catalog_has_no_false_friend_msgids():
    with Path("locale/pt_BR/LC_MESSAGES/django.po").open("rb") as source:
        msgids = [message.id for message in read_po(source, abort_invalid=True) if message.id]
    msgids = [msgid if isinstance(msgid, str) else msgid[0] for msgid in msgids]
    assert not BANNED_MSGIDS.intersection(msgids)
    offenders = [
        (pattern, msgid) for pattern in BANNED_PATTERNS for msgid in msgids if re.search(pattern, msgid, re.I)
    ]
    assert not offenders


UNCATALOGUED_LITERALS = {
    # Pre-existing: Django's own validation messages and three texts without a catalog entry yet.
    "Planning team",
    "File attached",
    "iGovManager",
    "Select a valid choice. That choice is not one of the available choices.",
    "Select a valid choice. %(value)s is not one of the available choices.",
    "This field is required.",
}


def test_every_literal_passed_to_gettext_has_a_catalog_entry():
    """Renaming a msgid for one feature must not orphan the same text used by another app."""
    with Path("locale/pt_BR/LC_MESSAGES/django.po").open("rb") as source:
        known = {
            message.id
            for message in read_po(source, abort_invalid=True)
            if message.id and not message.context
        }
    known = {msgid if isinstance(msgid, str) else msgid[0] for msgid in known}
    literal = re.compile(r'\bgettext(?:_lazy)?\(\s*"((?:[^"\\]|\\.)*)"\s*[,)]')
    missing = {}
    for app in ("governance", "compliance", "core", "work"):
        for path in Path(app).rglob("*.py"):
            if "migrations" in path.parts:
                continue
            for text in literal.findall(path.read_text()):
                text = text.replace('\\"', '"')
                if text not in known and text not in UNCATALOGUED_LITERALS:
                    missing.setdefault(text, str(path))
    assert not missing
    # The compliance feature keeps the word "assessment" for control assessments.
    assert {"Approved assessments cannot be deleted.", "Returned assessment: {value0}"} <= known


def test_display_values_and_record_names_follow_the_reader_locale():
    from datetime import date

    from django.contrib.auth import get_user_model
    from django.db import models
    from django.template.loader import render_to_string

    from core.localization import display_value
    from governance.models import FinancialEntry, PlanningSWOTItem
    from work.project_models import ProjectCost

    profile = GovernanceSettings.load()
    entry = FinancialEntry._meta
    with organization_locale(profile, language="pt-br"):
        assert display_value(entry.get_field("amount"), Decimal("150000.0000")) == format_money(150000)
        assert "150.000,00" in display_value(entry.get_field("amount"), Decimal("150000.0000"))
        assert display_value(entry.get_field("occurred_on"), date(2027, 2, 1)) == "01/02/2027"
        assert display_value(ContractInstrument._meta.get_field("start_date"), None) is None
        assert display_value(entry.get_field("entry_type"), "PAYMENT") == str(
            dict(entry.get_field("entry_type").flatchoices)["PAYMENT"]
        )
        assert display_value(models.DecimalField(), Decimal("60.00")) == "60"
        assert display_value(models.DecimalField(), Decimal("2.50")) == "2,5"
        assert display_value(models.BooleanField(), True) == "Sim"
        person = get_user_model()(username="bruno.governanca", first_name="Bruno", last_name="Lima")
        assert display_value(models.ForeignKey(get_user_model(), models.PROTECT), person) == "Bruno Lima"
        assert str(ProjectCost(description="Servers", estimated=Decimal("1500.5000"))) == (
            f"Servers · {format_money(Decimal('1500.50'))}"
        )
        pdf = render_to_string(
            "exports/grc_report_pdf.html",
            {"period_start": "2026-11-01", "period_end": "2027-10-31", "as_of": "2027-10-31", "version": 2},
        )
        assert "01/11/2026 a 31/10/2027" in pdf
        assert "Versão 2" in pdf
    with translation.override("en"):
        item = PlanningSWOTItem(kind="STRENGTH", description="Stable team " * 10)
        assert str(item).startswith("Strength: Stable team")
        assert len(str(item)) == len("Strength: ") + 80


def test_model_dates_use_the_native_date_picker():
    from datetime import date

    from django.forms import modelform_factory

    from governance.forms import StyledModelForm

    Form = modelform_factory(ContractInstrument, form=StyledModelForm, fields=["start_date"])
    with organization_locale(GovernanceSettings.load(), language="pt-br"):
        field = str(Form(instance=ContractInstrument(start_date=date(2027, 2, 1)))["start_date"])
    assert 'type="date"' in field
    assert 'value="2027-02-01"' in field


@pytest.mark.locale("pt-br")
def test_short_labels_take_the_sense_of_their_screen(client, user_factory):
    client.force_login(user_factory(role=Role.GOVERNANCE_MANAGER))
    page = client.get(reverse("management:risk-list")).content.decode()
    assert "Revisão" in page and "Revisar" not in page


@pytest.mark.locale("pt-br")
def test_role_names_match_across_role_list_and_role_choices(client, user_factory):
    from core.models import AccessRole

    inspector = AccessRole.objects.get(code=Role.CONTRACT_INSPECTOR)
    assert inspector.display_name == Role.CONTRACT_INSPECTOR.label == "Fiscal de contrato"
    client.force_login(user_factory(role=Role.ADMIN, unit=None))
    response = client.get(reverse("management:access-role-list"))
    assert response.status_code == 200
    page = response.content.decode()
    assert "Fiscal de contrato" in page and "Gestor de orçamento" in page
    assert "Gestor de orçamento e finanças" not in page
    assert "Executor financeiro" in page and "Responsável por pagamentos" in page
    assert "Atribuições" in page


def test_seeded_records_read_in_the_reader_language_until_renamed():
    from governance.grc_models import RiskManagementProgram
    from governance.models import GovernanceBody

    seeded = GovernanceBody(code="EXECUTIVE_MANAGEMENT", name="Alta administração")
    renamed = GovernanceBody(code="EXECUTIVE_MANAGEMENT", name="Executive board")
    program = RiskManagementProgram(code="RISCOS-TI", name="Programa Institucional de Gestão de Riscos de TI")
    with translation.override("en"):
        assert str(seeded) == seeded.display_name == "Executive management"
        assert str(renamed) == "EXECUTIVE_MANAGEMENT — Executive board"
        assert str(program) == "Organizational IT risk management program"
    with translation.override("pt-br"):
        assert str(seeded) == "Alta administração"


ACTION_VERBS = (
    "New|Edit|Add|Create|Delete|Remove|Save|Prepare|Generate|Export|Import|Clear|View|Open|Manage|Configure|Register|"
    "Record|Close|Submit|Review|Approve"
)
TITLE_CASE_ACTION = re.compile(
    rf"""(?:\{{%\s*translate\s+|\b(?:gettext|gettext_lazy|pgettext|pgettext_lazy|_)\(\s*)(["'])"""
    rf"""((?:{ACTION_VERBS}) [A-Z][a-z]+\b[^"']*)\1"""
)
# Proper names keep their capitals after the verb.
PROPER_NAMES = ("Microsoft Project", "MS Project", "Scrum", "Gantt", "Kanban", "Help Center")


def test_action_labels_use_sentence_case():
    root = Path(settings.BASE_DIR)
    offenders = []
    for path in [*root.glob("**/templates/**/*.html"), *root.glob("*/**/*.py")]:
        if {".venv", "node_modules", "tests", "migrations", "artifacts"} & set(path.relative_to(root).parts):
            continue
        for match in TITLE_CASE_ACTION.finditer(path.read_text(encoding="utf-8")):
            if not any(name in match.group(2) for name in PROPER_NAMES):
                offenders.append(f"{path.relative_to(root)}: {match.group(2)}")
    assert offenders == []


@pytest.mark.parametrize("language,currency", [("pt-br", "BRL"), ("en", "USD"), ("es", "EUR")])
def test_breakable_money_preserves_localized_value(language, currency):
    from governance.templatetags.igovmanager import breakable_money

    profile = GovernanceSettings.load()
    profile.currency = currency
    with organization_locale(profile, language=language), translation.override(language):
        value = Decimal("1200000.00")
        formatted = format_money(value)
        rendered = str(breakable_money(value))
        assert rendered.replace("<wbr>", "") == formatted
        assert rendered.count("<wbr>") == (1 if "\u00a0" in formatted else 0)
