from __future__ import annotations

import os

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.mfa import enrollment_authorizations
from core.models import AuditEvent, TotpCredential, TotpEnrollmentAuthorization


class Command(BaseCommand):
    help = "Create or update the local emergency administrator account."

    def add_arguments(self, parser):
        parser.add_argument(
            "--reset-mfa",
            action="store_true",
            help="Remove the TOTP credential and require enrollment at the next login.",
        )

    def handle(self, *args, **options):
        username = os.getenv("LOCAL_ADMIN_USERNAME", "admin")
        password = os.getenv("LOCAL_ADMIN_PASSWORD", "")
        if not password or len(password) < 14:
            raise CommandError("LOCAL_ADMIN_PASSWORD must contain at least 14 characters.")

        reset_mfa = options["reset_mfa"]
        user_model = get_user_model()
        with transaction.atomic():
            user, created = user_model.objects.get_or_create(username=username)
            user = user_model.objects.select_for_update().get(pk=user.pk)
            credential_exists = TotpCredential.objects.filter(user=user).exists()
            enrollment_authorized = enrollment_authorizations(user).exists()
            if not (created or credential_exists or enrollment_authorized or reset_mfa):
                raise CommandError(
                    "The existing account does not have MFA configured. "
                    "Use --reset-mfa to explicitly authorize new enrollment."
                )

            user.is_staff = True
            user.is_superuser = True
            user.is_active = True
            user.set_password(password)
            user.save()

            if reset_mfa:
                TotpCredential.objects.filter(user=user).delete()
                AuditEvent.append(
                    action="MFA_TOTP_RESET",
                    object_type="auth.user",
                    object_id=str(user.pk),
                    source="SYSTEM",
                    metadata={
                        "username": username,
                        "credential_existed": credential_exists,
                    },
                )

            if reset_mfa or created:
                TotpEnrollmentAuthorization.objects.filter(user=user).delete()
                TotpEnrollmentAuthorization.objects.create(user=user)
            elif credential_exists:
                TotpEnrollmentAuthorization.objects.filter(user=user).delete()
            enrollment_authorized = enrollment_authorizations(user).exists()

            AuditEvent.append(
                action="EMERGENCY_ADMIN_CONFIGURED",
                object_type="auth.user",
                object_id=str(user.pk),
                source="SYSTEM",
                metadata={
                    "username": username,
                    "created": created,
                    "mfa_reset": reset_mfa,
                    "mfa_enrollment_authorized": enrollment_authorized,
                },
            )

        if reset_mfa:
            mfa_status = "MFA reset; enroll an authenticator at the next login."
        elif credential_exists:
            mfa_status = "The existing MFA credential was preserved."
        else:
            mfa_status = "Enroll an authenticator at the first login."
        self.stdout.write(self.style.SUCCESS(f"Local administrator '{username}' configured. {mfa_status}"))
