from django.apps import AppConfig


class ComplianceConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "compliance"

    def ready(self) -> None:
        from compliance import signals  # noqa: F401

    def production_check(self, *, offline: bool = False) -> list[str]:
        from compliance.services.scf_loader import check_scf_catalogs

        return check_scf_catalogs(offline=offline)
