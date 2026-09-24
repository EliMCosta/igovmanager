import pytest
from django.core.management import CommandError, call_command


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"GOVTIC_PUBLIC_URL": ""}, "GOVTIC_PUBLIC_URL"),
        ({"GOVTIC_PUBLIC_URL": "http://gov.example"}, "GOVTIC_PUBLIC_URL"),
        (
            {"EMAIL_BACKEND": "django.core.mail.backends.smtp.EmailBackend", "EMAIL_HOST": "localhost"},
            "SMTP_HOST",
        ),
    ],
)
def test_production_check_rejects_unusable_email_configuration(settings, overrides, expected):
    settings.GOVTIC_PUBLIC_URL = "https://gov.example"
    settings.EMAIL_HOST = "smtp.gov.example"
    for name, value in overrides.items():
        setattr(settings, name, value)
    with pytest.raises(CommandError) as error:
        call_command("production_check", "--offline")
    assert expected in str(error.value)
    settings.GOVTIC_PUBLIC_URL = "https://gov.example"
    settings.EMAIL_HOST = "smtp.gov.example"
    with pytest.raises(CommandError) as error:
        call_command("production_check", "--offline")
    assert expected not in str(error.value)
