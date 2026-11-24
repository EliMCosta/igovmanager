from django.db import migrations

from core.database_protection import ensure_identity_triggers


def repair_existing_rows(apps, schema_editor):
    alias = schema_editor.connection.alias
    configs = apps.get_model("core", "EmailServiceConfiguration").objects.using(alias)
    # Earlier installations stored generated presets in the override column.
    presets = {
        "RESEND": "https://api.resend.com/emails",
        "SENDGRID": "https://api.sendgrid.com/v3/mail/send",
        "BREVO": "https://api.brevo.com/v3/smtp/email",
        "POSTMARK": "https://api.postmarkapp.com/email",
    }
    for provider, endpoint in presets.items():
        configs.filter(api_provider=provider, api_endpoint=endpoint).update(api_endpoint="")
    for pk, domain in configs.filter(api_provider="MAILGUN").values_list("pk", "api_domain"):
        configs.filter(pk=pk, api_endpoint=f"https://api.mailgun.net/v3/{domain}/messages").update(
            api_endpoint=""
        )
    # Previous diagnostics did not identify which revision had been tested.
    configs.update(last_test_ok=None, last_tested_at=None, last_test_error="")

    notifications = apps.get_model("core", "Notification").objects.using(alias)
    for prefix, event in (
        ("planning-monitoring-submit:", "PLANNING_WORKFLOW"),
        ("planning-monitoring-decision:", "PLANNING_WORKFLOW"),
        ("planning-campaign-closing:", "PLANNING_DEADLINE"),
    ):
        notifications.filter(dedup_key__istartswith=prefix).update(event_type=event)
    for prefix, category in (
        ("version-", "WORK"),
        ("acquisition", "CONTRACTS"),
        ("triage-risk", "COMPLIANCE"),
        ("verify-correction", "COMPLIANCE"),
    ):
        notifications.filter(dedup_key__istartswith=prefix).update(category=category)


class Migration(migrations.Migration):
    dependencies = [("core", "0010_email_service_and_event_preferences")]
    operations = [
        ensure_identity_triggers(),
        migrations.RunPython(repair_existing_rows, migrations.RunPython.noop),
    ]
