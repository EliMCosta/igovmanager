"""Re-encrypt recoverable credentials using the first configured key."""

from django.apps import apps
from django.core.management.base import BaseCommand
from django.db import connection, transaction
from django.utils import timezone

from core.encryption import PREFIX, EncryptedTextField, decrypt, key_ring
from core.mfa import MFA_ENROLLMENT_SECRET_SESSION_KEY


class Command(BaseCommand):
    help = "Rotate encrypted credentials in bounded transactions; safe to resume after interruption."

    def handle(self, *args, **options):
        count = 0
        ring = key_ring()
        quote = connection.ops.quote_name
        for model in apps.get_models():
            fields = [field for field in model._meta.concrete_fields if isinstance(field, EncryptedTextField)]
            if not fields:
                continue
            # Select only IDs outside the per-row lock; secrets never enter command output.
            for pk in model.objects.values_list("pk", flat=True).iterator(chunk_size=100):
                with transaction.atomic():
                    row = model.objects.select_for_update().filter(pk=pk).first()
                    if row is None:
                        continue
                    table = quote(model._meta.db_table)
                    pk_column = quote(model._meta.pk.column)
                    db_pk = model._meta.pk.get_db_prep_value(pk, connection)
                    with connection.cursor() as cursor:
                        for field in fields:
                            column = quote(field.column)
                            # quoted model identifiers, bound values.
                            cursor.execute(f"SELECT {column} FROM {table} WHERE {pk_column} = %s", [db_pk])  # nosec B608
                            value = cursor.fetchone()[0]
                            if value:
                                rotated = PREFIX + ring.rotate(value[len(PREFIX) :].encode()).decode()
                                cursor.execute(
                                    # quoted model identifiers, bound values.
                                    f"UPDATE {table} SET {column} = %s WHERE {pk_column} = %s",  # nosec B608
                                    [rotated, db_pk],
                                )
                    count += 1
        from django.contrib.sessions.backends.db import SessionStore
        from django.contrib.sessions.models import Session

        codec = SessionStore()
        for pk in (
            Session.objects.filter(expire_date__gt=timezone.now())
            .values_list("pk", flat=True)
            .iterator(chunk_size=100)
        ):
            with transaction.atomic():
                session = Session.objects.select_for_update().filter(pk=pk).first()
                if session is None:
                    continue
                data = session.get_decoded()
                pending = data.get(MFA_ENROLLMENT_SECRET_SESSION_KEY)
                if not isinstance(pending, dict) or not pending.get("secret"):
                    continue
                value = pending["secret"]
                decrypt(value)  # Authenticate the versioned envelope before rotation.
                pending["secret"] = PREFIX + ring.rotate(value[len(PREFIX) :].encode()).decode()
                session.session_data = codec.encode(data)
                session.save(update_fields=["session_data"])
                count += 1
        self.stdout.write(f"Rotated {count} credential records.")
