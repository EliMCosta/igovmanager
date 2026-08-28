from __future__ import annotations

from django import forms
from django.contrib.auth.forms import AuthenticationForm
from django.core.exceptions import ValidationError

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
        "invalid": "Informe exatamente os 6 dígitos do autenticador.",
        "min_length": "Informe exatamente os 6 dígitos do autenticador.",
        "max_length": "Informe exatamente os 6 dígitos do autenticador.",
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
    totp = forms.RegexField(
        label="Código TOTP — conta local de contingência",
        help_text=(
            "Informe os 6 dígitos se o MFA da conta administrativa local já estiver configurado. "
            "No primeiro acesso e no acesso institucional, deixe em branco."
        ),
        **TOTP_FIELD_KWARGS,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs.setdefault("class", "form-control")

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
                    "O cadastro do MFA exige uma redefinição administrativa explícita."
                )
            return
        if not verify_and_consume_totp(user, self.cleaned_data.get("totp", "")):
            clear_totp_verification(self.request, user)
            raise ValidationError("Código TOTP inválido.")
        defer_totp_verification(self.request, user)


class TotpSetupForm(forms.Form):
    totp = forms.RegexField(
        label="Código de confirmação",
        help_text="Informe o código de 6 dígitos exibido pelo aplicativo autenticador.",
        **TOTP_FIELD_KWARGS,
    )

    def __init__(self, *args, secret: str, **kwargs):
        super().__init__(*args, **kwargs)
        self.secret = secret
        self.fields["totp"].required = True
        for field in self.fields.values():
            field.widget.attrs.setdefault("class", "form-control")

    def clean_totp(self) -> str:
        value = self.cleaned_data["totp"]
        self.matched_counter = matching_totp_counter(self.secret, value)
        if self.matched_counter is None:
            raise ValidationError("Código TOTP inválido. Verifique o relógio do dispositivo.")
        return value
