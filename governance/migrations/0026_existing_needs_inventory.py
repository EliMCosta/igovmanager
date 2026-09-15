from django.db import migrations


def backfill_inventory(apps, schema_editor):
    Need = apps.get_model("governance", "PlanningNeed")
    Demand = apps.get_model("governance", "PlanningDemand")
    alias = schema_editor.connection.alias
    identities = {}
    # Annual revisions already identify corresponding needs by cycle, unit and code.
    # Use the latest request as the continuing description; preserve every historical entry and snapshot.
    for need in (
        Need.objects.using(alias)
        .select_related("campaign__foundation")
        .order_by("-campaign__foundation__revision", "-created_at", "pk")
        .iterator()
    ):
        key = (need.campaign.foundation.cycle_id, need.unit_id, need.code)
        if key not in identities:
            demand = Demand.objects.using(alias).create(
                unit_id=need.unit_id,
                owner_id=need.requester_id,
                requester_id=need.requester_id,
                title=need.title,
                category=need.category,
                description=need.description,
                justification=need.justification,
                expected_outcome=need.expected_outcome,
                visibility=need.visibility,
            )
            identities[key] = demand.pk
        Need.objects.using(alias).filter(pk=need.pk).update(inventory_item_id=identities[key])
    planned = Need.objects.using(alias).filter(planning_actions__plan_revision__state="APPROVED")
    Demand.objects.using(alias).filter(pk__in=planned.values("inventory_item_id")).update(state="PLANNED")


class Migration(migrations.Migration):
    dependencies = [("governance", "0025_planning_value_flow")]
    operations = [migrations.RunPython(backfill_inventory, migrations.RunPython.noop)]
