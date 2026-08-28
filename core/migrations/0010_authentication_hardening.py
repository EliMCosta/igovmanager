from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0009_guiding_documents_and_strategic_cascade"),
    ]

    operations = [
        migrations.CreateModel(
            name="AuthenticationThrottle",
            fields=[
                ("key", models.CharField(editable=False, max_length=64, primary_key=True, serialize=False)),
                ("failures", models.PositiveIntegerField(default=0)),
                ("window_started_at", models.DateTimeField()),
                ("blocked_until", models.DateTimeField(blank=True, null=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
        ),
        migrations.AddField(
            model_name="totpcredential",
            name="last_counter",
            field=models.BigIntegerField(default=-1, editable=False),
        ),
        migrations.AddField(
            model_name="useridentity",
            name="provider",
            field=models.CharField(blank=True, max_length=255),
        ),
        migrations.AddField(
            model_name="useridentity",
            name="subject",
            field=models.CharField(blank=True, max_length=255),
        ),
        migrations.AddConstraint(
            model_name="useridentity",
            constraint=models.UniqueConstraint(
                condition=models.Q(("subject", ""), _negated=True),
                fields=("provider", "subject"),
                name="uniq_directory_identity_subject",
            ),
        ),
        migrations.AddIndex(
            model_name="authenticationthrottle",
            index=models.Index(fields=["blocked_until"], name="auth_throttle_block_idx"),
        ),
    ]
