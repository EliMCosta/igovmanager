from django.db import migrations

PROFILES = {
    "Generic CSV": {
        "encoding": "utf-8-sig",
        "delimiter": ";",
        "metadata": [],
        "levels": [
            {"label": "Level 1", "code": "level_1_code", "name": "level_1_name"},
            {"label": "Level 2", "code": "level_2_code", "name": "level_2_name"},
            {"label": "Level 3", "code": "level_3_code", "name": "level_3_name"},
            {"label": "Level 4", "code": "level_4_code", "name": "level_4_name"},
            {"label": "Level 5", "code": "level_5_code", "name": "level_5_name"},
            {"label": "Level 6", "code": "level_6_code", "name": "level_6_name"},
            {"label": "Level 7", "code": "level_7_code", "name": "level_7_name"},
            {"label": "Level 8", "code": "level_8_code", "name": "level_8_name"},
            {"label": "Level 9", "code": "level_9_code", "name": "level_9_name"},
            {"label": "Level 10", "code": "level_10_code", "name": "level_10_name"},
        ],
        "selectable_default": True,
        "code": "code",
        "description": "description",
        "nature": "nature",
        "status": "active",
        "status_values": {"true": True, "false": False},
    },
    "CATMAT": {
        "encoding": "utf-8-sig",
        "delimiter": ";",
        "metadata": ["codigoNcm", "aplicaMargemPreferencia", "dataHoraAtualizacao"],
        "levels": [
            {"label": "Group", "code": "codigoGrupo", "name": "nomeGrupo"},
            {"label": "Class", "code": "codigoClasse", "name": "nomeClasse"},
            {"label": "PDM", "code": "codigoPdm", "name": "nomePdm"},
        ],
        "selectable_default": True,
        "code": "codigoItem",
        "description": "descricaoItem",
        "nature_default": "GOODS",
    },
    "CATSER": {
        "encoding": "utf-8-sig",
        "delimiter": ";",
        "metadata": [],
        "levels": [
            {"label": "Group", "code": "codigoGrupo", "name": "nomeGrupo"},
            {"label": "Class", "code": "codigoClasse", "name": "nomeClasse", "strip_decimal_zero": True},
        ],
        "selectable_default": True,
        "code": "codigoServico",
        "description": "nomeServico",
        "nature_default": "SERVICES",
        "status": "statusServico",
        "status_values": {"True": True, "False": False},
    },
}


def seed(apps, schema_editor):
    Profile = apps.get_model("governance", "AcquisitionImportProfile")
    for name, mapping in PROFILES.items():
        Profile.objects.using(schema_editor.connection.alias).get_or_create(
            name=name, defaults={"mapping": mapping}
        )


class Migration(migrations.Migration):
    dependencies = [("governance", "0043_acquisition_catalogs")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
