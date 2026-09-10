from django.db import migrations


def install(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute("""
        CREATE FUNCTION work_preserve_project_evidence() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'Project evidence is immutable; append a correction or a new baseline';
        END;
        $$ LANGUAGE plpgsql;
        CREATE TRIGGER work_baseline_immutable BEFORE UPDATE OR DELETE ON work_schedulebaseline
        FOR EACH ROW EXECUTE FUNCTION work_preserve_project_evidence();
        CREATE TRIGGER work_checkin_immutable BEFORE UPDATE OR DELETE ON work_okrcheckin
        FOR EACH ROW EXECUTE FUNCTION work_preserve_project_evidence();
    """)


def uninstall(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute("""
        DROP TRIGGER IF EXISTS work_checkin_immutable ON work_okrcheckin;
        DROP TRIGGER IF EXISTS work_baseline_immutable ON work_schedulebaseline;
        DROP FUNCTION IF EXISTS work_preserve_project_evidence();
    """)


class Migration(migrations.Migration):
    dependencies = [("work", "0001_initial")]
    operations = [migrations.RunPython(install, uninstall)]
