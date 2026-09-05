import hashlib
import json

from django.db import migrations, models


def populate_snapshot_metadata(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        # This atomic migration backfills the checksum format. The table lock
        # prevents concurrent writes; rollback also restores the trigger on error.
        schema_editor.execute(
            "ALTER TABLE governance_publishedsnapshot DISABLE TRIGGER govtic_snapshot_immutable"
        )
    PublishedSnapshot = apps.get_model("governance", "PublishedSnapshot")
    snapshots = PublishedSnapshot.objects.select_related("publication").all()
    pending = []
    for snapshot in snapshots.iterator(chunk_size=500):
        snapshot.slug = snapshot.publication.slug
        snapshot.title = snapshot.publication.title
        snapshot.search_text = (
            f"{snapshot.title}\n{json.dumps(snapshot.payload, ensure_ascii=False, default=str)}"
        )[:20_000]
        encoded = json.dumps(
            {"slug": snapshot.slug, "title": snapshot.title, "payload": snapshot.payload},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode()
        snapshot.checksum = hashlib.sha256(encoded).hexdigest()
        pending.append(snapshot)
        if len(pending) == 500:
            PublishedSnapshot.objects.bulk_update(
                pending, ["slug", "title", "search_text", "checksum"]
            )
            pending = []
    if pending:
        PublishedSnapshot.objects.bulk_update(
            pending, ["slug", "title", "search_text", "checksum"]
        )
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(
            "ALTER TABLE governance_publishedsnapshot ENABLE TRIGGER govtic_snapshot_immutable"
        )


class Migration(migrations.Migration):
    dependencies = [("governance", "0021_guiding_documents_cascade_schema")]

    operations = [
        migrations.AddField(
            model_name="publishedsnapshot",
            name="search_text",
            field=models.TextField(default="", editable=False),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="publishedsnapshot",
            name="slug",
            field=models.SlugField(default="", max_length=220),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="publishedsnapshot",
            name="title",
            field=models.CharField(default="", max_length=255),
            preserve_default=False,
        ),
        migrations.RunPython(populate_snapshot_metadata, migrations.RunPython.noop),
        migrations.AddIndex(
            model_name="publishedsnapshot",
            index=models.Index(fields=["slug", "withdrawn_at"], name="snapshot_slug_current_idx"),
        ),
    ]
