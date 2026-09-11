from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("work", "0004_project_scrum_enabled_backlogitem_task_backlog_item_and_more")]
    operations = [
        migrations.AddField(
            model_name="backlogitem",
            name="delivery",
            field=models.OneToOneField(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="backlog_entry",
                to="work.task",
            ),
        ),
    ]
