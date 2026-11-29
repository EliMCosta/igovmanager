from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.local_accounts import can_change_local_password
from core.mfa import enrollment_authorizations
from core.models import AuditEvent, TotpCredential, TotpEnrollmentAuthorization, lock_user


class Command(BaseCommand):
    help = "Authorize initial TOTP enrollment for an existing local account."

    def add_arguments(self, parser):
        parser.add_argument("username")

    @transaction.atomic
    def handle(self, *args, **options):
        username = options["username"]
        user_model = get_user_model()
        try:
            user = lock_user(user_model.objects.only("pk").get(username=username).pk)
        except user_model.DoesNotExist as exc:
            raise CommandError("No account has that username.") from exc
        if not can_change_local_password(user):
            raise CommandError("Select an active local account that can sign in with a password.")
        if TotpCredential.objects.filter(user=user).exists():
            raise CommandError("This account already has a TOTP credential.")
        if enrollment_authorizations(user).exists():
            self.stdout.write("This account already has an active TOTP enrollment authorization.")
            return
        TotpEnrollmentAuthorization.objects.filter(user=user).delete()
        authorization = TotpEnrollmentAuthorization.objects.create(user=user)
        AuditEvent.append(
            action="MFA_ENROLLMENT_AUTHORIZED",
            object_type="auth.user",
            object_id=str(user.pk),
            source="SYSTEM",
            metadata={"username": user.get_username(), "expires_at": authorization.expires_at.isoformat()},
        )
        self.stdout.write(self.style.SUCCESS(f"TOTP enrollment authorized for {user.get_username()}."))
