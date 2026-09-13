from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("work", "0016_migrate_project_configuration")]
    operations = [
        migrations.RemoveConstraint(model_name="project", name="work_project_approach_manager_role"),
        migrations.RemoveField(model_name="project", name="product_manager"),
        migrations.AlterField(
            model_name="project",
            name="approach",
            field=models.CharField(
                choices=[("TRADITIONAL", "Traditional"), ("SCRUM", "Agile")],
                default="TRADITIONAL",
                max_length=16,
                verbose_name="Approach",
            ),
        ),
        migrations.AddConstraint(
            model_name="project",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("approach", "TRADITIONAL"), ("manager_role", "PROJECT_MANAGER")),
                    models.Q(
                        ("approach", "SCRUM"),
                        ("manager_role__in", ["SCRUM_MASTER", "TECHNICAL_LEAD"]),
                    ),
                    _connector="OR",
                ),
                name="work_project_approach_manager_role",
            ),
        ),
    ]
