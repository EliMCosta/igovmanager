from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("work", "0006_migrate_backlog_deliveries")]
    operations = [
        migrations.AlterField(
            model_name="backlogitem",
            name="delivery",
            field=models.OneToOneField(
                on_delete=django.db.models.deletion.PROTECT, related_name="backlog_entry", to="work.task"
            ),
        ),
        migrations.RemoveField(model_name="task", name="backlog_item"),
        migrations.RemoveField(model_name="backlogitem", name="title"),
        migrations.RemoveField(model_name="backlogitem", name="description"),
        migrations.RemoveField(model_name="backlogitem", name="acceptance_criteria"),
    ]
