from django.db import migrations
from django.db.models import Value
from django.db.models.functions import Concat, Substr

OLD = "/manage/acquisition-"
NEW = "/manage/portfolio/acquisition-"


def move(old, new):
    def run(apps, schema_editor):
        apps.get_model("core", "Notification").objects.filter(link__startswith=old).update(
            link=Concat(Value(new), Substr("link", len(old) + 1))
        )

    return run


class Migration(migrations.Migration):
    dependencies = [("core", "0027_notification_about")]

    operations = [migrations.RunPython(move(OLD, NEW), move(NEW, OLD))]
