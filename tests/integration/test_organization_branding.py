import io
from datetime import date

import pytest
from django.conf import settings as django_settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils.formats import date_format
from PIL import Image

from core.models import GovernanceSettings, Role


def _image(fmt="PNG", size=(64, 64)):
    buffer = io.BytesIO()
    Image.new("RGB", size, (21, 101, 192)).save(buffer, fmt)
    return buffer.getvalue()


def _profile_payload(**extra):
    profile = GovernanceSettings.load()
    return {
        "organization_name": "City of Example",
        "default_language": profile.default_language,
        "time_zone": profile.time_zone,
        "currency": "EUR",
        "payment_term_days": profile.payment_term_days,
        **extra,
    }


@pytest.mark.django_db
def test_logo_upload_shows_in_every_shell_and_is_served_with_cache(client, user_factory, tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    client.force_login(user_factory(role=Role.ADMIN))
    edit = reverse("management:governance-profile-edit")
    # A PNG named .jpg is stored under the format Pillow found.
    upload = SimpleUploadedFile("emblem.jpg", _image(), content_type="image/jpeg")
    response = client.post(edit, _profile_payload(logo=upload))
    assert response.status_code == 302, response.context["form"].errors
    logo = GovernanceSettings.load().logo
    assert logo.name.startswith("branding/logo") and logo.name.endswith(".png")

    # Saving the profile again without a new file keeps the logo.
    assert client.post(edit, _profile_payload()).status_code == 302
    assert GovernanceSettings.load().logo.name == logo.name

    served = client.get(reverse("organization-logo"))
    assert served.status_code == 200
    assert served["Content-Type"] == "image/png"
    assert "public" in served["Cache-Control"]

    source = f'src="{reverse("organization-logo")}?v={logo.name}"'
    management = client.get(reverse("management:organization")).content.decode()
    assert source in management and "<strong>City of Example</strong>" in management
    client.logout()
    login = client.get(reverse("login")).content.decode()
    assert source in login.split("<main", 1)[0]
    assert source in login.split("<footer", 1)[1]
    assert client.get(reverse("organization-logo")).status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("name", "content", "content_type"),
    [
        (
            "logo.svg",
            b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
            "image/svg+xml",
        ),
        ("logo.gif", _image("GIF"), "image/gif"),
        ("large.png", _image() + b"\0" * (512 * 1024), "image/png"),
        ("wide.png", _image(size=(2400, 64)), "image/png"),
    ],
    ids=["svg", "gif", "over-512-kib", "over-2048-px"],
)
def test_logo_rejects_vector_unlisted_and_oversized_images(
    client, user_factory, tmp_path, settings, name, content, content_type
):
    settings.MEDIA_ROOT = tmp_path
    client.force_login(user_factory(role=Role.ADMIN))
    response = client.post(
        reverse("management:governance-profile-edit"),
        _profile_payload(logo=SimpleUploadedFile(name, content, content_type=content_type)),
    )
    assert response.status_code == 200
    assert "logo" in response.context["form"].errors
    assert not GovernanceSettings.load().logo


@pytest.mark.django_db
def test_without_a_logo_the_shells_show_the_name_initial(client, user_factory):
    GovernanceSettings.load()
    GovernanceSettings.objects.update(organization_name="City of Example")
    client.force_login(user_factory())
    page = client.get(reverse("management:organization")).content.decode()
    assert '<span class="brand-mark" aria-hidden="true">C</span>' in page
    assert "<strong>City of Example</strong>" in page
    assert client.get(reverse("organization-logo")).status_code == 404


@pytest.mark.django_db
@pytest.mark.locale("en-gb")
def test_british_english_is_offered_with_day_first_dates(client, user_factory):
    assert ("en-gb", "English (United Kingdom)") in django_settings.LANGUAGES
    assert date_format(date(2026, 9, 30), "SHORT_DATE_FORMAT") == "30/09/2026"
    client.force_login(user_factory())
    assert client.get(reverse("management:organization"))["Content-Language"] == "en-gb"
