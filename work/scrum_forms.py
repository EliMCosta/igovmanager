from django import forms
from django.utils.translation import gettext_lazy

from .forms import StyledFormMixin, StyledModelForm
from .models import Sprint, Task


class BacklogForm(StyledFormMixin, forms.Form):
    title = forms.CharField(label=gettext_lazy("Title"), max_length=240, required=False)
    description = forms.CharField(
        label=gettext_lazy("Description"), required=False, widget=forms.Textarea(attrs={"rows": 3})
    )
    acceptance_criteria = forms.CharField(
        label=gettext_lazy("Acceptance criteria"), required=False, widget=forms.Textarea(attrs={"rows": 3})
    )
    delivery_id = forms.ModelChoiceField(
        label=gettext_lazy("Existing delivery"), queryset=Task.objects.none(), required=False
    )
    story_points = forms.IntegerField(
        label=gettext_lazy("Story points"),
        min_value=0,
        max_value=1000,
        required=False,
        help_text=gettext_lazy("Relative size estimate; drives sprint capacity, burndown and velocity."),
    )

    def __init__(self, *args, instance, actor, existing=False, **kwargs):
        self.existing = existing
        self.instance = instance
        super().__init__(*args, **kwargs)
        if existing:
            from .permissions import can_manage_task, task_queryset_for_user

            candidates = task_queryset_for_user(actor).filter(
                project=instance.project, structure_type="PACKAGE", backlog_entry__isnull=True
            )
            self.fields["delivery_id"].queryset = candidates.filter(
                pk__in=[t.pk for t in candidates if can_manage_task(actor, t)]
            )
            self.fields["delivery_id"].required = True
            for field in ("title", "description", "acceptance_criteria"):
                del self.fields[field]
        else:
            del self.fields["delivery_id"]
            self.fields["title"].required = True
            if instance.delivery_id:
                for field in self.fields:
                    self.fields[field].initial = getattr(instance, field)

    def clean_delivery_id(self):
        return self.cleaned_data["delivery_id"].pk


class SprintForm(StyledModelForm):
    class Meta:
        model = Sprint
        fields = ["title", "goal", "start_date", "end_date", "capacity_points"]
        widgets = {
            "goal": forms.Textarea(attrs={"rows": 3}),
            "start_date": forms.DateInput(attrs={"type": "date"}),
            "end_date": forms.DateInput(attrs={"type": "date"}),
        }
