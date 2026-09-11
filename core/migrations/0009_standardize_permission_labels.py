from django.db import migrations


LABELS = {
    "Gerenciar programas e baselines": "Gerenciar programas e linhas de base",
    "Configurar programas, baselines, campanhas e controles.": "Configurar programas, linhas de base, campanhas e controles.",
    "Criar, distribuir e reatribuir tarefas e configurar pools.": "Criar, distribuir e reatribuir tarefas e configurar filas de tarefas.",
}
ACTIONS = (
    "read",
    "create",
    "update",
    "delete",
    "execute",
    "approve",
    "publish",
    "import",
    "export",
    "assign",
    "reassign",
    "review",
)


def update_labels(apps, schema_editor, replacements):
    catalog = apps.get_model("core", "Capability").objects.using(schema_editor.connection.alias)
    # Only application-owned, exact labels are changed; identities and role links are untouched.
    for old, new in replacements.items():
        for field in ("name", "description"):
            catalog.filter(**{field: old}).update(**{field: new})
        for action in ACTIONS:
            catalog.filter(name=f"{old} — {action}").update(name=f"{new} — {action}")


def forwards(apps, schema_editor):
    update_labels(apps, schema_editor, LABELS)


def backwards(apps, schema_editor):
    update_labels(apps, schema_editor, {new: old for old, new in LABELS.items()})


class Migration(migrations.Migration):
    dependencies = [("core", "0008_protect_late_model_identifiers")]
    operations = [migrations.RunPython(forwards, backwards)]
