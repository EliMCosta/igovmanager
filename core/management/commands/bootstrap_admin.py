from __future__ import annotations

import os

import pyotp
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from core.models import AuditEvent


class Command(BaseCommand):
    help = "Cria ou atualiza a conta administrativa local de contingência."

    def handle(self, *args, **options):
        username = os.getenv("LOCAL_ADMIN_USERNAME", "admin")
        password = os.getenv("LOCAL_ADMIN_PASSWORD", "")
        secret = os.getenv("LOCAL_ADMIN_TOTP_SECRET", "")
        if not password or len(password) < 14:
            raise CommandError("LOCAL_ADMIN_PASSWORD deve ter ao menos 14 caracteres.")
        if not secret:
            raise CommandError(
                "LOCAL_ADMIN_TOTP_SECRET é obrigatório. Gere um com: "
                f"{pyotp.random_base32.__module__}.random_base32()"
            )
        user_model = get_user_model()
        user, _ = user_model.objects.get_or_create(username=username)
        user.is_staff = True
        user.is_superuser = True
        user.is_active = True
        user.set_password(password)
        user.save()
        AuditEvent.append(
            action="EMERGENCY_ADMIN_CONFIGURED",
            object_type="auth.user",
            object_id=str(user.pk),
            metadata={"username": username},
        )
        self.stdout.write(self.style.SUCCESS(f"Administrador local '{username}' configurado."))
