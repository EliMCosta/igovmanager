from __future__ import annotations

import os

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.mfa import enrollment_authorizations
from core.models import AuditEvent, TotpCredential, TotpEnrollmentAuthorization


class Command(BaseCommand):
    help = "Cria ou atualiza a conta administrativa local de contingência."

    def add_arguments(self, parser):
        parser.add_argument(
            "--reset-mfa",
            action="store_true",
            help="Remove a credencial TOTP e exige novo cadastro no próximo acesso.",
        )

    def handle(self, *args, **options):
        username = os.getenv("LOCAL_ADMIN_USERNAME", "admin")
        password = os.getenv("LOCAL_ADMIN_PASSWORD", "")
        if not password or len(password) < 14:
            raise CommandError("LOCAL_ADMIN_PASSWORD deve ter ao menos 14 caracteres.")

        reset_mfa = options["reset_mfa"]
        user_model = get_user_model()
        with transaction.atomic():
            user, created = user_model.objects.get_or_create(username=username)
            user = user_model.objects.select_for_update().get(pk=user.pk)
            credential_exists = TotpCredential.objects.filter(user=user).exists()
            enrollment_authorized = enrollment_authorizations(user).exists()
            if not (created or credential_exists or enrollment_authorized or reset_mfa):
                raise CommandError(
                    "A conta existente não possui MFA configurado. "
                    "Use --reset-mfa para autorizar explicitamente um novo cadastro."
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
            mfa_status = "MFA redefinido; cadastre o autenticador no próximo acesso."
        elif credential_exists:
            mfa_status = "A credencial MFA existente foi preservada."
        else:
            mfa_status = "Cadastre o autenticador no primeiro acesso."
        self.stdout.write(self.style.SUCCESS(f"Administrador local '{username}' configurado. {mfa_status}"))
