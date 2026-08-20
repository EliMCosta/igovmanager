from __future__ import annotations

import pyotp
from django import forms
from django.conf import settings
from django.contrib.auth.forms import AuthenticationForm
from django.core.exceptions import ValidationError


class TotpAuthenticationForm(AuthenticationForm):
    totp = forms.CharField(
        label="Código TOTP",
        required=False,
        max_length=8,
        widget=forms.TextInput(attrs={"autocomplete": "one-time-code", "inputmode": "numeric"}),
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
