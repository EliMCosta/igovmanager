from __future__ import annotations

from django import forms
from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth.forms import AuthenticationForm, PasswordChangeForm
from django.contrib.auth.hashers import check_password
from django.core.exceptions import ValidationError
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.debug import sensitive_variables

from .auth_throttle import (
    check_authentication_throttle,
    clear_authentication_throttle,
    record_authentication_failure,
)
from .mfa import (
    MFA_VERIFIED_USER_REQUEST_ATTR,
    clear_totp_verification,
    defer_totp_verification,
    enrollment_authorizations,
    matching_totp_counter,
    requires_totp,
    verify_and_consume_totp,
)
from .models import ServiceAccount, TotpCredential
from .security_events import security_event


def person_label(user):
    """A person in text and lists: the full name, or the login when there is no name ("" for nobody).

    ponytail: namesakes outside pickers are not told apart; add a namesake lookup if that happens.
    """
    return (user.get_full_name() or user.username) if user else ""


BLANK_CHOICE_LABEL = "---------"


def label_blank_choice(field) -> None:
    """Django names a select's empty choice "---------"; the interface asks to "Select…"."""
    if isinstance(field, forms.ModelChoiceField):
        if field.empty_label == BLANK_CHOICE_LABEL:
            field.empty_label = gettext_lazy("Select…")
    elif isinstance(field, forms.ChoiceField):
        choices = list(field.choices)
        if choices and tuple(choices[0]) == ("", BLANK_CHOICE_LABEL):
            field.choices = [("", gettext_lazy("Select…")), *choices[1:]]


def picker_label(user):
    """People pickers show "Full name (login)", telling namesakes apart."""
    name = user.get_full_name()
    return f"{name} ({user.username})" if name else user.username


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
            if self.errors:
                if "totp" in self.errors:
                    security_event(
                        "MFA_TOTP_FAILED", request=self.request, reason="malformed_code", status=400
                    )
                record_authentication_failure(self.request, username)
                return self.cleaned_data
            cleaned = super().clean()
        except ValidationError:
            record_authentication_failure(self.request, username)
            raise
        user = self.get_user()
        if user is not None and not self.errors:
            if not requires_totp(user) or getattr(self.request, MFA_VERIFIED_USER_REQUEST_ATTR, None) == str(
                user.pk
            ):
                clear_authentication_throttle(self.request, username)
        else:
            record_authentication_failure(self.request, username)
        return cleaned

    def confirm_login_allowed(self, user) -> None:
        super().confirm_login_allowed(user)
        if ServiceAccount.objects.filter(user=user).exists():
            raise ValidationError(gettext("Service accounts cannot sign in; they use API tokens."))
        if not requires_totp(user):
            return
        credential = TotpCredential.objects.filter(user=user).first()
        if credential is None:
            clear_totp_verification(self.request, user)
            if not enrollment_authorizations(user).exists():
                raise ValidationError(
                    gettext("The registration of the MFA requires an explicit administrative redefinition.")
                )
            return
        if not verify_and_consume_totp(user, self.cleaned_data.get("totp", "")):
            self.totp_requested = True  # keeps the collapsed TOTP field open on the login page
            clear_totp_verification(self.request, user)
            security_event(
                "MFA_TOTP_FAILED", request=self.request, actor=user, reason="invalid_code", audit=True
            )
            raise ValidationError(gettext("Invalid TOTP code."))
        defer_totp_verification(self.request, user)


class TotpAdminAuthenticationForm(TotpAuthenticationForm, AdminAuthenticationForm):
    pass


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


PASSWORD_POLICY_HELP_TEXT = gettext_lazy(
    "At least 14 characters; avoid common, all-numeric, or username/email-similar passwords."
)


class LocalPasswordChangeForm(PasswordChangeForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["old_password"].label = gettext_lazy("Current password")
        self.fields["new_password1"].label = gettext_lazy("New password")
        self.fields["new_password1"].help_text = PASSWORD_POLICY_HELP_TEXT
        self.fields["new_password2"].label = gettext_lazy("Confirm new password")
        for field in self.fields.values():
            field.widget.render_value = False
            field.widget.attrs.setdefault("class", "ui-input")

    @sensitive_variables()
    def clean_old_password(self):
        old_password = self.cleaned_data["old_password"]
        # User.check_password() can upgrade the stored hash as a side effect.
        if not check_password(old_password, self.user.password):
            raise ValidationError(self.error_messages["password_incorrect"], code="password_incorrect")
        return old_password

    @sensitive_variables()
    def clean(self):
        cleaned_data = super().clean()
        old_password = cleaned_data.get("old_password")
        new_password = cleaned_data.get("new_password2")
        if old_password and new_password and old_password == new_password:
            self.add_error(
                "new_password2",
                ValidationError(
                    gettext("The new password must be different from the current password."),
                    code="password_unchanged",
                ),
            )
        return cleaned_data
