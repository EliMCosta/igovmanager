from django import template
from django.urls import reverse
from django.utils import timezone

from core.localization import localized_date, stored_text

register = template.Library()


@register.inclusion_tag("management/_release_relations.html", takes_context=True)
def release_relations(context, obj):
    from governance.release_api import scoped
    from governance.release_models import ReleaseStage
    from work.release_services import project_release_rows

    request = context.get("request")
    if not request or not obj:
        return {}
    if obj._meta.label_lower == "work.project":
        rows = project_release_rows(request.user, {obj.pk})
    elif obj._meta.label_lower == "governance.changeassessment":
        rows = [
            {
                "title": str(stage),
                "url": reverse("management:release-record", kwargs={"kind": "stages", "pk": stage.pk}),
                "start": stage.planned_start,
                "start_label": str(localized_date(timezone.localtime(stage.planned_start))),
                "state_label": stage.get_state_display(),
                "blockers": [stored_text(stage.blocker)] if stage.blocker else [],
            }
            for stage in scoped(request.user, ReleaseStage).filter(change=obj).select_related("release")
        ]
    else:
        rows = []
    return {"release_rows": rows, "request": request}
