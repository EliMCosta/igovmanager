from django.db import migrations


def forward(apps, schema_editor):
    Test = apps.get_model("compliance", "ControlTest")
    Revision = apps.get_model("compliance", "ControlTestRevision")
    for test in Test.objects.all().iterator():
        Revision.objects.create(test=test, version=1, state="LEGACY", name=test.name, objective=test.objective, procedure=test.procedure, expected_result=test.expected_result)


class Migration(migrations.Migration):
    dependencies = [("compliance", "0014_procedure_reviews_and_dispositions")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
