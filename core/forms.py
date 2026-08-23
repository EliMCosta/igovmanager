from __future__ import annotations

import pyotp
from django import forms
from django.conf import settings
from django.contrib.auth.forms import AuthenticationForm
from django.core.exceptions import ValidationError


class TotpAuthenticationForm(AuthenticationForm):
    totp = forms.RegexField(
        regex=r"^\d{6}$",
        label="Código TOTP — conta local de contingência",
        help_text=(
            "Informe os 6 dígitos do autenticador somente para a conta administrativa local; "
            "deixe em branco no acesso institucional."
        ),
        required=False,
        min_length=6,
        max_length=6,
        error_messages={
            "invalid": "Informe exatamente os 6 dígitos do autenticador.",
            "min_length": "Informe exatamente os 6 dígitos do autenticador.",
            "max_length": "Informe exatamente os 6 dígitos do autenticador.",
        },
        widget=forms.TextInput(
            attrs={
                "autocomplete": "one-time-code",
                "inputmode": "numeric",
                "pattern": "[0-9]{6}",
            }
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs.setdefault("class", "form-control")

    def confirm_login_allowed(self, user) -> None:
        super().confirm_login_allowed(user)
        if user.is_superuser and user.has_usable_password():
            if not settings.LOCAL_ADMIN_TOTP_SECRET:
                raise ValidationError("A conta administrativa local exige LOCAL_ADMIN_TOTP_SECRET.")
            if not pyotp.TOTP(settings.LOCAL_ADMIN_TOTP_SECRET).verify(
                self.cleaned_data.get("totp", ""), valid_window=1
            ):
                raise ValidationError("Código TOTP inválido.")
