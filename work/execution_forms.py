"""Native activity picker with searchable, scoped origin metadata."""

from django import forms
from django.utils.translation import gettext

from core.forms import picker_label


def activity_origin(task):
    # A synced task with no module domain (a flow step) is filtered by its origin instead.
    if task.source_managed and task.domain_label:
        return f"module:{task.domain}", task.domain_label
    return task.origin, task.get_origin_display()


class ActivitySelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        if task := getattr(value, "instance", None):
            option["attrs"]["data-origin-key"] = activity_origin(task)[0]
        return option


def activity_label(task):
    """Title · origin · assignee · status: tells apart activities with the same title."""
    return " · ".join(
        [
            task.display_title,
            activity_origin(task)[1],
            picker_label(task.assignee) if task.assignee_id else gettext("Unassigned"),
            task.get_status_display(),
        ]
    )


class ActivityChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, task):
        return activity_label(task)
