import json

from django import forms
from django.utils.translation import gettext_lazy as _

from governance.forms import StyledModelForm
from governance.models import PlanningAction


class GoalSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        if hasattr(value, "instance"):
            goal = value.instance
            field = (
                "strategic_objective"
                if goal.strategic_objective_id
                else "tactical_objective"
                if goal.tactical_objective_id
                else "operational_objective"
            )
            level = {
                "strategic_objective": "STRATEGIC",
                "tactical_objective": "TACTICAL",
                "operational_objective": "OPERATIONAL",
            }[field]
            option["attrs"]["data-objective"] = f"{level}:{getattr(goal, f'{field}_id')}"
        return option


class PlanningActionForm(StyledModelForm):
    alignment_level = forms.ChoiceField(
        label=_("Alignment level"),
        required=False,
        choices=[
            ("STRATEGIC", _("Strategic")),
            ("TACTICAL", _("Tactical")),
            ("OPERATIONAL", _("Operational")),
        ],
    )
    alignment_objective = forms.ChoiceField(label=_("Objective"), required=False)

    class Meta:
        model = PlanningAction
        exclude = ["plan_revision", "predecessor_action"]

    class Media:
        js = ["js/action-alignment.js"]

    def solution_choices(self):
        """Render scoped alternatives for switching; POST querysets still validate membership."""
        names = ("needs", "goal", "contributing_goals")
        choices = {name: list(self.fields[name].choices) for name in names}
        solutions = self.fields["solution"].queryset
        allowed = {str(pk): {name: [] for name in names} for pk in solutions.values_list("pk", flat=True)}
        for name in names:
            for pk, solution_id in (
                self.fields[name].queryset.filter(solutions__in=solutions).values_list("pk", "solutions__pk")
            ):
                allowed[str(solution_id)][name].append(str(pk))
        self.fields["solution"].widget.attrs.update(
            {
                "data-solution-choices": json.dumps(allowed),
                "data-cleared": _(
                    "Incompatible links removed: %(items)s. Select needs and goals of the chosen solution."
                ),
            }
        )
        for name in names:
            self.fields[name].error_messages["invalid_choice"] = _(
                "Select needs and goals belonging to the action's solution."
            )
        return choices

    def configure_alignment(self):
        levels = (
            ("STRATEGIC", "objective"),
            ("TACTICAL", "tactical_objective"),
            ("OPERATIONAL", "operational_objective"),
        )
        options = [("", _("Select…"))]
        allowed = []
        for level, name in levels:
            if name not in self.fields:
                continue
            field = self.fields[name]
            field.required = False
            field.widget = forms.HiddenInput()
            objectives = list(field.queryset)
            pk = getattr(self.instance, f"{name}_id") or self.initial.get(name)
            # Only a level with an objective to choose: picking an empty one dropped the alignment (R12-PLAN-01).
            if not objectives and not pk:
                continue
            allowed.append(level)
            options.extend((f"{level}:{obj.pk}", str(obj)) for obj in objectives)
            if pk:
                self.initial["alignment_level"] = level
                self.initial["alignment_objective"] = f"{level}:{pk}"
        self.fields["alignment_level"].choices = [
            (key, title) for key, title in self.fields["alignment_level"].choices if key in allowed
        ]
        self.fields["alignment_objective"].choices = options
        self.fields["alignment_level"].widget.attrs["data-cleared"] = _(
            "The objective and the principal goal belong to another level: choose them again."
        )
        self.fields["goal"].widget = GoalSelect(attrs=self.fields["goal"].widget.attrs)
        self.fields["goal"].widget.choices = self.fields["goal"].choices
        self.fields["goal"].label = _("Principal goal")
        self.order_fields(["code", "title", "alignment_level", "alignment_objective", "goal"])

    def clean(self):
        data = super().clean()
        selected = data.get("alignment_objective")
        if selected:
            level, pk = selected.split(":", 1)
            if data.get("alignment_level") != level:
                self.add_error("alignment_objective", _("Select an objective at the chosen level."))
                return data
            for key, name in (
                ("STRATEGIC", "objective"),
                ("TACTICAL", "tactical_objective"),
                ("OPERATIONAL", "operational_objective"),
            ):
                if name in self.fields:
                    data[name] = self.fields[name].queryset.get(pk=pk) if level == key else None
        elif data.get("alignment_level"):
            # A level left without its objective would keep the previous one and drop the goal (R12-PLAN-01).
            self.add_error("alignment_objective", _("Select an objective at the chosen level."))
        if macro := data.get("strategic_action"):
            # The same window the plan submission checks, refused on the dates (R10-PLAN-01); a window the
            # strategic draft in preparation moves to fit is accepted, the plan then asks to approve that
            # draft first (R11-PLAN-01).
            from core.localization import localized_date
            from governance.services.planning import strategic_draft_copy, strategic_window_overruns

            start, end = data.get("planned_start"), data.get("planned_end")
            if overruns := strategic_window_overruns(start, end, macro):
                draft, copy = strategic_draft_copy(macro)
                if copy is None or strategic_window_overruns(start, end, copy):
                    message = _("Strategic action %(code)s runs from %(start)s to %(end)s.") % {
                        "code": macro.code,
                        "start": localized_date(macro.planned_start),
                        "end": localized_date(macro.planned_end),
                    }
                    if copy is not None:
                        message += " " + _(
                            "Strategic revision %(revision)s in preparation sets %(start)s to %(end)s."
                        ) % {
                            "revision": draft.revision,
                            "start": localized_date(copy.planned_start),
                            "end": localized_date(copy.planned_end),
                        }
                    for name in overruns:
                        self.add_error(name, message)
        return data
