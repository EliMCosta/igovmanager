from __future__ import annotations

from django import forms
from django.contrib.auth.forms import AuthenticationForm
from django.core.exceptions import ValidationError
from django.utils.translation import gettext, gettext_lazy

from .auth_throttle import (
    check_authentication_throttle,
    clear_authentication_throttle,
    record_authentication_failure,
)
from .mfa import (
    clear_totp_verification,
    defer_totp_verification,
    matching_totp_counter,
    requires_totp,
    verify_and_consume_totp,
)
from .models import TotpCredential, TotpEnrollmentAuthorization

TOTP_FIELD_KWARGS = {
    "regex": r"^\d{6}$",
    "required": False,
    "min_length": 6,
    "max_length": 6,
    "error_messages": {
        "invalid": gettext_lazy("Report exactly the 6 digits of the authenticator."),
        "min_length": gettext_lazy("Report exactly the 6 digits of the authenticator."),
        "max_length": gettext_lazy("Report exactly the 6 digits of the authenticator."),
    },
    "widget": forms.TextInput(
        attrs={
            "autocomplete": "one-time-code",
            "inputmode": "numeric",
            "pattern": "[0-9]{6}",
        }
    ),
}


class TotpAuthenticationForm(AuthenticationForm):
    field_presentation = {"totp": {"size": "compact"}}

    totp = forms.RegexField(
        label=gettext_lazy("TOTP code — local contingency account"),
        help_text=(
            gettext_lazy(
                "Please enter the 6 digits if the MFA of the local administrative account is already configured. At first access and organizational access, leave it blank."
            )
        ),
        **TOTP_FIELD_KWARGS,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs.setdefault("class", "ui-input")

    def clean(self):
        username = str(self.data.get("username") or "")
        check_authentication_throttle(self.request, username)
        try:
            cleaned = super().clean()
        except ValidationError:
            record_authentication_failure(self.request, username)
            raise
        clear_authentication_throttle(self.request, username)
        return cleaned

    def confirm_login_allowed(self, user) -> None:
        super().confirm_login_allowed(user)
        if not requires_totp(user):
            return
        credential = TotpCredential.objects.filter(user=user).first()
        if credential is None:
            clear_totp_verification(self.request, user)
            if not TotpEnrollmentAuthorization.objects.filter(user=user).exists():
                raise ValidationError(
                    gettext("The registration of the MFA requires an explicit administrative redefinition.")
                )
            return
        if not verify_and_consume_totp(user, self.cleaned_data.get("totp", "")):
            clear_totp_verification(self.request, user)
            raise ValidationError(gettext("Invalid TOTP code."))
        defer_totp_verification(self.request, user)


class TotpSetupForm(forms.Form):
    field_presentation = {"totp": {"size": "compact"}}

    totp = forms.RegexField(
        label=gettext_lazy("Confirmation code"),
        help_text=gettext_lazy("Enter the 6-digit code displayed by the authenticator application."),
        **TOTP_FIELD_KWARGS,
    )

    def __init__(self, *args, secret: str, **kwargs):
        super().__init__(*args, **kwargs)
        self.secret = secret
        self.fields["totp"].required = True
        for field in self.fields.values():
            field.widget.attrs.setdefault("class", "ui-input")

    def clean_totp(self) -> str:
        value = self.cleaned_data["totp"]
        self.matched_counter = matching_totp_counter(self.secret, value)
        if self.matched_counter is None:
            raise ValidationError(gettext("Invalid TOTP code. Check the device clock."))
        return value
