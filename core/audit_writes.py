"""Audit ORM bulk writes using the same transactional boundary as normal saves."""

from functools import wraps

from django.db import IntegrityError, router, transaction


def audited(model):
    from core.signals import should_audit

    return should_audit(model())


class AuditQuerySetMixin:
    def update(self, **kwargs):
        if not audited(self.model):
            return super().update(**kwargs)
        from django.contrib.auth import get_user_model

        from core.audit import serialize_instance
        from core.models import AuditEvent
        from core.signals import audit_save

        with transaction.atomic(using=self.db):
            if self.model is get_user_model():
                # Same lock order as an audited user save (see core.signals.capture_before).
                AuditEvent.lock_trail()
            before = {
                obj.pk: serialize_instance(obj) for obj in self.select_for_update(of=("self",)).iterator()
            }
            count = super().update(**kwargs)
            for obj in self.model._base_manager.using(self.db).filter(pk__in=before).iterator():
                obj._audit_before = before[obj.pk]
                audit_save(self.model, obj, using=self.db)
            return count

    def update_or_create(self, defaults=None, create_defaults=None, **kwargs):
        from django.contrib.auth import get_user_model

        if self.model is not get_user_model():
            return super().update_or_create(defaults, create_defaults, **kwargs)
        from core.models import AuditEvent

        with transaction.atomic(using=self.db):
            # Django locks the row before save(); take the audit lock first, as capture_before does.
            AuditEvent.lock_trail()
            return super().update_or_create(defaults, create_defaults, **kwargs)

    def delete(self):
        if not self.model._meta.auto_created or not audited(self.model):
            return super().delete()
        from core.signals import audit_delete

        with transaction.atomic(using=self.db):
            previous = list(self.select_for_update(of=("self",)))
            result = super().delete()
            for obj in previous:
                audit_delete(self.model, obj, using=self.db)
            return result

    def bulk_create(
        self,
        objs,
        batch_size=None,
        ignore_conflicts=False,
        update_conflicts=False,
        update_fields=None,
        unique_fields=None,
    ):
        if not audited(self.model):
            return super().bulk_create(
                objs,
                batch_size=batch_size,
                ignore_conflicts=ignore_conflicts,
                update_conflicts=update_conflicts,
                update_fields=update_fields,
                unique_fields=unique_fields,
            )
        if update_conflicts:
            raise ValueError("Audited upserts must use update_or_create()")
        # Individual insert savepoints distinguish inserted rows from ignored
        # conflicts, including models with database-generated primary keys.
        objs = list(objs)
        with transaction.atomic(using=self.db):
            for obj in objs:
                obj._prepare_related_fields_for_save(operation_name="bulk_create")
                try:
                    with transaction.atomic(using=self.db):
                        obj.save_base(using=self.db, force_insert=True)
                        if self.model._meta.auto_created:
                            from core.signals import audit_save

                            audit_save(self.model, obj, created=True, using=self.db)
                except IntegrityError as exc:
                    cause = exc.__cause__
                    unique_violation = getattr(cause, "sqlstate", None) == "23505" or getattr(
                        cause, "sqlite_errorname", ""
                    ) in {"SQLITE_CONSTRAINT_UNIQUE", "SQLITE_CONSTRAINT_PRIMARYKEY"}
                    table = getattr(getattr(cause, "diag", None), "table_name", None)
                    own_conflict = table == self.model._meta.db_table or str(cause).startswith(
                        f"UNIQUE constraint failed: {self.model._meta.db_table}."
                    )
                    if not ignore_conflicts or not unique_violation or not own_conflict:
                        raise
        return objs


def install_audit_boundaries(apps):
    """Only live audited model classes are changed; migration models stay untouched."""
    for model in apps.get_models(include_auto_created=True):
        if not audited(model):
            continue
        for manager in {*model._meta.managers, model._base_manager, model._default_manager}:
            original = manager._queryset_class
            if not issubclass(original, AuditQuerySetMixin):
                manager._queryset_class = type(
                    f"Audited{original.__name__}", (AuditQuerySetMixin, original), {}
                )
        if getattr(model.save_base, "_govtic_atomic_audit", False):
            continue
        original_save = model.save_base

        @wraps(original_save)
        def save_base(self, *args, _save=original_save, **kwargs):
            using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
            with transaction.atomic(using=using):
                return _save(self, *args, **kwargs)

        save_base._govtic_atomic_audit = True
        model.save_base = save_base
