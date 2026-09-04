from django.db import migrations


def recompute_hashes(apps, schema_editor):
    from governance.services.guiding_documents import recompute_review_content_hashes

    recompute_review_content_hashes()


class Migration(migrations.Migration):

    dependencies = [
        ("governance", "0025_pei_identity_themes_and_okr"),
    ]

    operations = [
        migrations.RunPython(recompute_hashes, migrations.RunPython.noop),
    ]
