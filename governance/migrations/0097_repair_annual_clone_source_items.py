from django.db import migrations
from django.db.models import F


def repair_source_items(apps, schema_editor):
    """Point action item copies of an annual review at the copy of their need item (S07-02).

    The review copied the needs but left each action item copy on the previous cycle's need item. The
    right one descends from it and belongs to a need of the copied action; a row with no such item, or
    with several, is left as it is. Returns (repaired, ambiguous).
    """
    AcquisitionItem = apps.get_model("governance", "AcquisitionItem")
    repaired = ambiguous = 0
    # Only pointers the copy carried over from the item it was copied from, to a need the action lacks.
    carried = (
        AcquisitionItem.objects.filter(
            action__isnull=False, source_item__isnull=False, source_item=F("predecessor__source_item")
        )
        .exclude(action__needs=F("source_item__need"))
        .values_list("pk", flat=True)
    )
    for pk in list(carried):
        item = AcquisitionItem.objects.select_related("action", "source_item").get(pk=pk)
        needs = set(item.action.needs.values_list("pk", flat=True))
        matches = []
        for candidate in AcquisitionItem.objects.filter(need_id__in=needs, predecessor__isnull=False):
            cursor, seen = candidate, {candidate.pk}
            while cursor.predecessor_id and cursor.predecessor_id not in seen:
                if cursor.predecessor_id == item.source_item_id:
                    matches.append(candidate.pk)
                    break
                seen.add(cursor.predecessor_id)
                cursor = AcquisitionItem.objects.get(pk=cursor.predecessor_id)
        if len(matches) == 1:
            AcquisitionItem.objects.filter(pk=item.pk).update(source_item_id=matches[0])
            repaired += 1
        else:
            ambiguous += 1
    return repaired, ambiguous


class Migration(migrations.Migration):
    dependencies = [("governance", "0096_procurement_reference_excludes_cancelled")]

    operations = [migrations.RunPython(repair_source_items, migrations.RunPython.noop)]
