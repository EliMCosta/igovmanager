from django.db import migrations

from work.routine_protection import protect_calendar_history


class Migration(migrations.Migration):
    dependencies = [("work", "0001_initial")]
    operations = [protect_calendar_history()]
