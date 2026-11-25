"""A simplified process managed from its page: its model as a list of steps, its versions and their
publication by the owner (``bpm.steps_draft``, ``save_steps``, ``publish``, ``request_publication``)."""

import re
from uuid import UUID

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.forms import formset_factory
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.text import slugify
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_http_methods

from core.holders import holds
from core.models import OrganizationUnit
from core.permissions import authorized_queryset, has_action_capability
from governance.bpm_models import ProcessBaselineAdoption
from governance.models import ITProcess
from governance.services import bpm, bpm_steps, bpms_compile, bpms_summary
from governance.services.bpmn_ids import display_code
from work.forms import StyledFormMixin
from work.models import TaskTemplate

# Step numbers (their row) or codes; blank: the row before; "-": right after the start (flows' convention).
PREDECESSORS_HELP = gettext_lazy(
    'Step numbers (as the rows are shown) or codes separated by commas. Blank: previous step. "-": starts '
    "with the process."
)


def current_draft(user, process):
    """The draft TO BE ``bpm.steps_draft`` would edit, if there is one already: that of the open improvement
    or simplified edit, while it is in analysis or design."""
    cycle = bpm.visible(user).filter(process=process).exclude(state__in=bpm.TERMINAL).first()
    if cycle is None or cycle.state not in {"ANALYZE", "DESIGN"}:
        return None
    return cycle.revisions.filter(purpose="TO_BE", state="DRAFT").order_by("-created_at").first()


def step_rows(process, xml):
    """(rows, responsibilities, problems) of a model as the steps table reads it: who performs each step, its
    unit and duration in words, the steps it follows and its rules; the problems say why it is not a list of
    steps."""
    steps, responsibilities, problems, _frame = bpm_steps.steps_from_xml(xml)
    graph = bpms_compile.compiled(xml, unit=None)[0] if steps else None
    names = bpms_summary.record_names(graph) if graph else {}
    by_code = {step["code"]: (number, step["name"]) for number, step in enumerate(steps, 1)}
    rows = []
    for number, step in enumerate(steps, 1):
        decision = step["decision"]
        rows.append(
            {
                "number": number,
                "ident": step["code"],
                "code": display_code(process, step["code"]),
                "name": step["name"],
                "performer": _("Who starts")
                if step["performer"] == "starter"  # as the editor offers it
                else bpms_summary.performer_text(step["performer"], names) or "—",
                "unit": names["unit"].get(step["unit"], step["unit"]) if step["unit"] else _("Process unit"),
                "duration": bpms_summary.WORKING_DAYS % {"count": step["duration"]}
                if step["duration"] is not None
                else "—",
                "after": [by_code.get(code, (code, code)) for code in step["predecessors"]],
                "decision": names["field"].get((step["template"], decision), decision) if decision else "",
                "evidence": step["evidence_required"],
                "separate_from": [by_code.get(code, (code, code))[1] for code in step["separate_from"]],
            }
        )
    return rows, responsibilities, problems


def model_context(user, process, cycles, adoption, can_edit):
    """The process page's #model and #versions sections: the draft (else the version in force) as steps or
    why it isn't a list of steps, and what the user may do with the draft."""
    draft = current_draft(user, process)
    shown = draft or (adoption.revision if adoption else None)
    context = {
        "draft": draft,
        "shown": shown,
        "can_edit": can_edit,
        "grouping": process.classification_level in GROUPING,
    }
    if shown:
        context["rows"], _responsibilities, context["problems"] = step_rows(process, shown.xml)
        # A model that is not a list of steps is drawn; a reference process's page already draws its own.
        # ponytail: the viewer takes one diagram per page, so a reference process's model is drawn only in the
        # modeler; a viewer instance per root if both are wanted here.
        if context["problems"] and not process.reference_key:
            context["viewer"] = {"xml": shown.xml, "editable": False}
    if draft:
        cycle = draft.cycle
        context["author"] = bpm.may_edit(user, cycle)
        context["owner"] = holds(user, process, "owner")
        if context["author"] or context["owner"]:
            # Why the owner could not publish it: then it is submitted for review, by the owner or an author.
            context["reasons"] = bpm.publish_eligibility(process.owner, draft)
    adoptions = ProcessBaselineAdoption.objects.filter(process=process, revision__cycle__in=cycles)
    context["history"] = adoptions.select_related("revision", "accepted_by")
    return {"steps_model": context}


class StepForm(StyledFormMixin, forms.Form):
    code = forms.CharField(required=False, widget=forms.HiddenInput)
    due_in = forms.CharField(required=False, widget=forms.HiddenInput)  # as the model writes it
    name = forms.CharField(label=gettext_lazy("Step"), max_length=200)
    performer = forms.ChoiceField(label=gettext_lazy("Performer"))
    unit = forms.ChoiceField(label=gettext_lazy("Unit"), required=False)
    duration = forms.IntegerField(
        label=gettext_lazy("Planned duration (working days)"), min_value=1, max_value=3650, required=False
    )
    due_days = forms.IntegerField(
        label=gettext_lazy("Due in (working days)"),
        min_value=0,
        required=False,
        help_text=gettext_lazy("The deadline of the step's task. Optional."),
    )
    predecessors = forms.CharField(
        label=gettext_lazy("Depends on"), required=False, max_length=400, help_text=PREDECESSORS_HELP
    )
    template = forms.ChoiceField(label=gettext_lazy("Task template"), required=False)
    decision = forms.ChoiceField(label=gettext_lazy("Decision field"), required=False)
    separate_from = forms.MultipleChoiceField(
        label=gettext_lazy("Someone other than who performed"), required=False
    )
    evidence_required = forms.BooleanField(label=gettext_lazy("Evidence required"), required=False)
    description = forms.CharField(
        label=gettext_lazy("Description"), required=False, widget=forms.Textarea(attrs={"rows": 2})
    )

    def __init__(self, *args, choices, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ("performer", "unit", "template", "decision"):
            self.fields[name].choices = choices[name]
        code = self.initial.get("code")
        self.fields["separate_from"].choices = [row for row in choices["steps"] if row[0] != code]
        self.fields["separate_from"].widget.attrs["size"] = 3
        self.fields_by_template = choices["fields_by_template"]
        self._style_fields()

    def clean(self):
        cleaned = super().clean()
        template, decision = cleaned.get("template"), cleaned.get("decision")
        saved = (self.initial.get("template"), self.initial.get("decision"))
        if (
            decision
            and decision not in self.fields_by_template.get(template, ())
            and (template, decision) != saved
        ):
            self.add_error("decision", _("Choose a choice field of the step's task template."))
        return cleaned


class ResponsibilityForm(StyledFormMixin, forms.Form):
    key = forms.RegexField(r"^[a-z][a-z0-9_]*$", max_length=80, required=False, widget=forms.HiddenInput)
    name = forms.CharField(label=gettext_lazy("Responsibility"), max_length=200)
    default = forms.ChoiceField(label=gettext_lazy("Default pool"), required=False)

    def __init__(self, *args, choices, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["default"].choices = choices["pools"]
        self._style_fields()

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get("key") and cleaned.get("name"):  # from the name, once: performers name the key
            key = re.sub(r"[^a-z0-9]+", "_", slugify(cleaned["name"])).strip("_")[:78]
            if not key:
                cleaned["key"] = "r_1"
            elif key[:1].isalpha():
                cleaned["key"] = key
            else:
                cleaned["key"] = f"r_{key}"[:80]
        return cleaned


class MarginForm(StyledFormMixin, forms.Form):
    margin = forms.IntegerField(
        label=gettext_lazy("Safety margin (working days)"),
        min_value=0,
        max_value=3650,
        required=False,
        help_text=gettext_lazy(
            "Working days kept between the end of the steps and the target date of the record the process runs for."
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._style_fields()


ResponsibilityFormSet = formset_factory(ResponsibilityForm, extra=1, can_delete=True)


def editor_choices(user, process, steps, responsibilities):
    """The choices of the editor's selects, from what the modeler's Execution properties offer."""
    from governance.bpm_views import execution_choices

    offered = execution_choices(user, process)
    templates = offered["templates"]
    fields = offered["fields"]
    choice_fields = {
        template: [(key, label) for key, label, kind, _options in rows if kind == "CHOICE"]
        for template, rows in fields.items()
    }
    names = dict(templates)
    performers = [
        ("", _("Select…")),
        (
            _("In the process"),
            [("starter", _("Who starts")), ("owner", _("Process owner"))]
            + [
                (f"binding:{item['key']}", _("Set when starting · {name}").format(name=item["name"]))
                for item in responsibilities
            ],
        ),
        (_("People"), [(f"user:{pk}", label) for pk, label in offered["users"]]),
        (_("Positions"), [(f"position:{pk}", label) for pk, label in offered["positions"]]),
        (_("Role pools"), [(f"role:{pk}", label) for pk, label in offered["task_roles"]]),
        (_("Capability pools"), [(f"capability:{code}", label) for code, label in offered["capabilities"]]),
    ]
    pools = [("", _("None"))] + [
        (f"role:{pk}", f"{_('Role')} · {label}") for pk, label in offered["task_roles"]
    ]
    pools += [
        (f"capability:{code}", f"{_('Capability')} · {label}") for code, label in offered["capabilities"]
    ]
    unit_names = {
        str(row.pk): str(row)
        for row in OrganizationUnit.objects.filter(pk__in=_ids(s["unit"] for s in steps))
    }
    template_names = {
        str(pk): name
        for pk, name in TaskTemplate.objects.filter(pk__in=_ids(s["template"] for s in steps)).values_list(
            "pk", "name"
        )
    }
    # A value the model names that is not offered (an expression, someone who left, an inactive template or a
    # field of one) stays as it is, so saving never drops it.
    return {
        "performer": _keep(performers, {step["performer"] for step in steps}),
        "unit": _keep(
            [("", _("Process unit")), *map(tuple, offered["units"])],
            {step["unit"] for step in steps},
            lambda value: unit_names.get(value, value),
        ),
        "template": _keep(
            [("", _("None")), *map(tuple, templates)],
            {step["template"] for step in steps},
            lambda value: template_names.get(value, value),
        ),
        "decision": _keep(
            [("", _("None"))]
            + [(names.get(template, template), rows) for template, rows in choice_fields.items() if rows],
            {step["decision"] for step in steps},
        ),
        "fields_by_template": {
            template: {key for key, _label in rows} for template, rows in choice_fields.items()
        },
        "steps": [(step["code"], f"{number}. {step['name']}") for number, step in enumerate(steps, 1)],
        "pools": _keep(pools, {item.get("default") or "" for item in responsibilities}),
    }


def _ids(values):
    """The values that can be primary keys, for a lookup that a malformed id must not break."""
    found = []
    for value in values:
        try:
            found.append(UUID(value))
        except (TypeError, ValueError):
            if str(value).isascii() and str(value).isdigit():
                found.append(int(value))
    return found


def _keep(choices, values, label=str):
    """``choices`` with a "Current" group of the ``values`` they don't offer."""
    offered = {
        value
        for value, text in choices
        for value in ([row[0] for row in text] if isinstance(text, (list, tuple)) else [value])
    }
    kept = sorted(value for value in values if value and value not in offered)
    return [*choices, (_("Current"), [(value, label(value)) for value in kept])] if kept else choices


def _due_days(due_in):
    """A due time the editor shows in working days (P3D, P2W), else None."""
    match = re.fullmatch(r"P(\d+)([DW])", due_in or "")
    return int(match[1]) * (5 if match[2] == "W" else 1) if match else None


def _initial(steps):
    number = {step["code"]: index for index, step in enumerate(steps, 1)}
    return [
        {
            **{
                key: step[key]
                for key in ("code", "name", "performer", "unit", "duration", "due_in", "template")
            },
            **{key: step[key] for key in ("decision", "separate_from", "evidence_required", "description")},
            "due_days": _due_days(step["due_in"]),
            "predecessors": ", ".join(str(number.get(code, code)) for code in step["predecessors"]) or "-",
        }
        for step in steps
    ]


def _clean_responsibilities(forms, deleted=()):
    """Validate responsibility keys: reject duplicate explicit keys and disambiguate generated ones."""
    active = []
    explicit_seen = set()
    valid = True
    for form in forms:
        if form in deleted:
            continue
        if not form.is_valid():
            valid = False
            continue
        if not form.cleaned_data.get("name"):
            continue
        raw_key = (form.data.get(form.add_prefix("key")) or "").strip() if form.is_bound else ""
        key = form.cleaned_data["key"]
        if raw_key:
            if key in explicit_seen:
                form.add_error("name", _("Each responsibility must have a distinct key."))
                valid = False
                continue
            explicit_seen.add(key)
        active.append((form, bool(raw_key)))
    seen = set(explicit_seen)
    kept = []
    for form, explicit in active:
        key = form.cleaned_data["key"]
        if not explicit and key in seen:
            suffix = 2
            base = key[:74]
            while f"{base}_{suffix}" in seen:
                suffix += 1
            key = f"{base}_{suffix}"
            form.cleaned_data["key"] = key
        seen.add(key)
        kept.append(
            {
                field: form.cleaned_data[field]
                for field in ("key", "name", "default")
                if form.cleaned_data.get(field)
            }
        )
    return kept, valid


def _rows(process, forms, current, deleted=()):
    """The steps of the bound step ``forms``, or None after putting errors on their rows: numbers become the
    codes of their rows (a new row is ``Step_<n>`` until saved), blank follows the row before."""
    kept = [
        (index, form)
        for index, form in enumerate(forms, 1)
        if form.cleaned_data.get("name") and form not in deleted
    ]
    if not kept:
        return None
    raw_codes = {index: form.cleaned_data.get("code", "") for index, form in kept}
    explicit_codes = set()
    valid = True
    for index, form in kept:
        explicit_code = raw_codes[index]
        if explicit_code:
            if explicit_code not in current:
                form.add_error("code", _("Unknown step {code}.").format(code=explicit_code))
                valid = False
            elif explicit_code in explicit_codes:
                form.add_error("code", _("Step codes must be unique."))
                valid = False
            explicit_codes.add(explicit_code)
    codes = {}
    taken = set(explicit_codes)
    next_new = 1
    for index, _form in kept:
        explicit_code = raw_codes[index]
        if explicit_code:
            codes[index] = explicit_code
        else:
            while f"Step_{next_new}" in taken:
                next_new += 1
            codes[index] = f"Step_{next_new}"
            taken.add(codes[index])
            next_new += 1
    known = set(codes.values())
    prefix = f"{process.code}."
    steps, previous = [], None
    for index, form in kept:
        data, code = form.cleaned_data, codes[index]
        text = data.get("predecessors", "").strip()
        predecessors = []
        if text == "-":
            pass
        elif not text:
            predecessors = [previous] if previous else []
        else:
            for token in (part.strip() for part in text.split(",")):
                if not token:
                    continue
                found = (
                    codes.get(int(token))
                    if token.isascii() and token.isdigit()
                    else token.removeprefix(prefix)
                )
                if found not in known:
                    form.add_error(
                        "predecessors",
                        _("Step {code} depends on unknown step {predecessor}.").format(
                            code=index, predecessor=token
                        ),
                    )
                    valid = False
                    break
                predecessors.append(found)
        separate_from = list(data.get("separate_from") or ())
        for other in separate_from:
            if other == code or other not in known:
                form.add_error(
                    "separate_from",
                    _("Step {code} cannot require separation from unknown step {other}.").format(
                        code=index, other=other
                    ),
                )
                valid = False
                break
        due_days, due_in = data["due_days"], data["due_in"]
        old = current.get(raw_codes[index], {})
        steps.append(
            {
                "code": code,
                "name": data["name"],
                "performer": data["performer"],
                "unit": data["unit"],
                "duration": data["duration"],
                # A due time in months (written in the modeler) stays unless days are typed.
                "due_in": f"P{due_days}D"
                if due_days is not None
                else (due_in if _due_days(due_in) is None else ""),
                "template": data["template"],
                # Presets and the manual kind are set in the modeler; a new template drops the presets.
                "presets": old.get("presets", {}) if old.get("template") == data["template"] else {},
                "predecessors": predecessors,
                "description": data["description"],
                "decision": data["decision"],
                "separate_from": separate_from,
                "evidence_required": data["evidence_required"],
                "manual": old.get("manual", False),
            }
        )
        previous = code
    return steps if valid else None


def submitted_steps(user, process, steps, responsibilities, values):
    """(steps, responsibilities, errors) of the API's ``values`` (``ProcessStepsInputSerializer``) for a draft
    whose model has ``steps`` and ``responsibilities``, checked by the editor's forms against what it offers.
    errors name, row by row, the fields each form refused; the steps are None when there are any."""
    choices = editor_choices(user, process, steps, responsibilities)
    duties = [ResponsibilityForm(item, choices=choices) for item in values["responsibilities"]]
    kept, _duties_valid = _clean_responsibilities(duties)
    # A responsibility added in the same request may already perform its steps.
    existing_keys = {item["key"] for item in responsibilities}
    added = [(f"binding:{item['key']}", item["name"]) for item in kept if item["key"] not in existing_keys]
    if added:
        choices["performer"] = [
            *choices["performer"],
            (_("In the process"), added),
        ]
    initial = {row["code"]: row for row in _initial(steps)}
    current = {step["code"]: step for step in steps}
    prefix = f"{process.code}."
    count = len(values["steps"])
    codes = {item.get("code", "").removeprefix(prefix) for item in values["steps"]} - {""}
    forms = []
    for number, item in enumerate(values["steps"], 1):
        code = item.get("code", "").removeprefix(prefix)
        before = item.get("predecessors")
        data = {
            **item,
            "code": code,
            "due_in": current.get(code, {}).get("due_in", ""),
            # The editor's text: blank follows the row before, "-" starts with the process.
            "predecessors": "" if before is None else ", ".join(before) or "-",
            "separate_from": [ref.removeprefix(prefix) for ref in item.get("separate_from", ())],
        }
        form = StepForm(data, initial=initial.get(code, {}), choices=choices)
        form.is_valid()  # the checks below join the form's own errors, so one answer names them all
        if code and code not in current:
            form.add_error("code", _("Unknown step {code}.").format(code=code))
        for ref in (ref.removeprefix(prefix) for ref in before or ()):
            if not (ref.isascii() and ref.isdigit() and 0 < int(ref) <= count or ref in codes):
                message = _("Step {code} depends on unknown step {predecessor}.")
                form.add_error("predecessors", message.format(code=number, predecessor=ref))
                break
        forms.append(form)
    rows = _rows(process, forms, current) if all([form.is_valid() for form in forms]) else None
    errors = {
        name: [_messages(form) for form in group]
        for name, group in (("steps", forms), ("responsibilities", duties))
        if any(form.errors for form in group)
    }
    return (None if errors else rows), kept, errors


def _messages(form):
    return {
        field: [error["message"] for error in rows] for field, rows in form.errors.get_json_data().items()
    }


def steps_payload(user, process, *, choices=False):
    """What the API shows of the process's steps: those of its draft, else of the version in force; why they
    are not a list of steps; and what keeps the owner from publishing the draft without review. With
    ``choices``, also what the editor offers ``user`` (``_offered``), when they may edit the steps."""
    draft = current_draft(user, process)
    baseline = bpm.latest_baseline(process)
    if baseline and not bpm.visible(user).filter(pk=baseline.cycle_id).exists():
        baseline = None
    shown = draft or baseline
    steps, responsibilities, problems, frame = (
        bpm_steps.steps_from_xml(shown.xml) if shown else ([], [], [], {})
    )
    # Who could save the steps now: the draft's editors, else whoever may open one in the process unit.
    editor = choices and (
        bpm.may_edit(user, draft.cycle)
        if draft
        else process.classification_level not in GROUPING
        and has_action_capability(user, bpm.CAP, "update", unit_id=str(process.unit_id))
    )
    return {
        "draft": {
            "id": str(draft.pk),
            "version": draft.version,
            "semver": draft.semver,
            "url": reverse("management:process-steps", args=[process.pk]),
        }
        if draft
        else None,
        "in_force": baseline.semver if baseline else None,
        "steps": [
            {
                **step,
                "display_code": display_code(process, step["code"]),
                "due_days": _due_days(step["due_in"]),
            }
            for step in steps
        ],
        "responsibilities": responsibilities,
        "margin": frame.get("margin") or 0,
        "problems": problems,
        "publish_blockers": bpm.publish_eligibility(process.owner, draft) if draft else [],
        **({"choices": _offered(user, process, steps, responsibilities)} if choices and editor else {}),
    }


def _offered(user, process, steps, responsibilities):
    """The editor's choices as [{value, label, group?}] lists, but the hundreds of capability pools, which are
    only their codes (capability:<code>); role and capability pools are also what a responsibility's default
    takes. A template lists the choice fields that may record a step's decision."""
    choices = editor_choices(user, process, steps, responsibilities)

    def rows(options):
        found = []
        for value, label in options:
            if isinstance(label, (list, tuple)):
                found += [{"value": item, "label": str(text), "group": str(value)} for item, text in label]
            elif value:
                found.append({"value": value, "label": str(label)})
        return found

    performers = rows(choices["performer"])
    return {
        "performers": [row for row in performers if not row["value"].startswith("capability:")],
        "capability_pools": [
            row["value"].removeprefix("capability:")
            for row in performers
            if row["value"].startswith("capability:")
        ],
        "units": rows(choices["unit"]),
        "templates": [
            {**row, "decision_fields": sorted(choices["fields_by_template"].get(row["value"], ()))}
            for row in rows(choices["template"])
        ],
    }


# Levels that group processes and run nothing themselves: no steps.
GROUPING = {ITProcess.ClassificationLevel.CATEGORY, ITProcess.ClassificationLevel.PROCESS_GROUP}


@login_required
@require_http_methods(["GET", "POST"])
def process_steps(request, pk):
    """The steps editor of the process's draft; its POST operations: open (the draft, created when there is
    none), save, publish (the owner), request (ask the owner to publish) and discard (a simplified edit)."""
    process = get_object_or_404(
        authorized_queryset(ITProcess.objects.select_related("unit", "owner"), request.user), pk=pk
    )
    detail = reverse("management:process-detail", args=[process.pk])
    operation = request.POST.get("operation") if request.method == "POST" else None
    if request.method == "POST" and operation not in {"open", "save", "publish", "request", "discard"}:
        return HttpResponseBadRequest()
    if process.classification_level in GROUPING:  # whatever draft it holds is edited in the modeler
        messages.error(request, _("Categories and process groups have no steps."))
        return redirect(detail + "#model")
    if operation == "open":
        try:
            bpm.steps_draft(request.user, process)
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
            return redirect(detail + "#model")
        return redirect("management:process-steps", pk=process.pk)
    draft = current_draft(request.user, process)
    if draft is None:
        messages.info(request, _("Choose Edit steps to start editing the steps of this process."))
        return redirect(detail + "#model")
    if operation in {"publish", "request", "discard"}:
        return _decide(request, process, draft, operation, detail)
    steps, responsibilities, problems, frame = bpm_steps.steps_from_xml(draft.xml)
    editable = not problems and bpm.may_edit(request.user, draft.cycle)
    if operation == "save" and not editable and not problems:
        raise PermissionDenied(_("You cannot perform this process action in the participating units."))
    formset = responsibility_formset = margin_form = None
    error = None
    if editable:
        choices = editor_choices(request.user, process, steps, responsibilities)
        data = request.POST if operation == "save" else None
        responsibility_formset = ResponsibilityFormSet(
            data, prefix="responsibilities", initial=responsibilities, form_kwargs={"choices": choices}
        )
        kept_responsibilities, responsibilities_valid = [], True
        if operation == "save":
            if responsibility_formset.is_valid():
                kept_responsibilities, responsibilities_valid = _clean_responsibilities(
                    responsibility_formset.forms, responsibility_formset.deleted_forms
                )
                existing_keys = {item["key"] for item in responsibilities}
                added = [
                    (f"binding:{item['key']}", _("Set when starting · {name}").format(name=item["name"]))
                    for item in kept_responsibilities
                    if item["key"] not in existing_keys
                ]
                if added:
                    in_process_label = _("In the process")
                    choices["performer"] = [
                        (label, [*items, *added]) if label == in_process_label else (label, items)
                        for label, items in choices["performer"]
                    ]
            else:
                responsibilities_valid = False
        # Rows for eight steps in one save without scripts (two blank ones at least); Add step adds more.
        step_formset = formset_factory(StepForm, extra=max(2, 8 - len(steps)), can_delete=True)
        formset = step_formset(
            data, prefix="steps", initial=_initial(steps), form_kwargs={"choices": choices}
        )
        margin_form = MarginForm(data, prefix="process", initial={"margin": frame.get("margin") or 0})
        if operation == "save":
            steps_valid = formset.is_valid()
            margin_valid = margin_form.is_valid()
            if steps_valid and responsibilities_valid and margin_valid:
                current = {step["code"]: step for step in steps}
                rows = _rows(process, formset.forms, current, formset.deleted_forms)
                if rows is None:
                    if not any(form.errors for form in formset.forms):
                        error = _("Add at least one step.")
                else:
                    try:
                        version = int(request.POST.get("version", ""))
                        bpm.save_steps(
                            request.user,
                            draft,
                            steps=rows,
                            responsibilities=kept_responsibilities,
                            version=version,
                            margin=margin_form.cleaned_data["margin"] or 0,
                        )
                    except ValueError:
                        error = _("Invalid model request.")
                    except ValidationError as exc:
                        error = " ".join(exc.messages)
                    else:
                        messages.success(request, _("Steps saved."))
                        return redirect("management:process-steps", pk=process.pk)
    from governance.bpm_views import model_problems

    rows, _responsibilities, _problems = step_rows(process, draft.xml)
    return render(
        request,
        "management/process_steps.html",
        {
            "process": process,
            "draft": draft,
            "rows": rows,
            "problems": problems,
            "formset": formset,
            "responsibility_formset": responsibility_formset,
            "margin_form": margin_form,
            "error": error,
            "compile_problems": [] if problems else (model_problems(draft) or []),
            "rearranged": editable and bpm_steps.rearranged(draft.xml),
            "editor_config": {"xml": draft.xml, "editable": False},
        },
    )


def _decide(request, process, draft, operation, detail):
    previous = None
    bpm.require(request.user, draft.cycle, "execute" if operation == "publish" else "update")
    try:
        if operation == "publish":
            from governance.services import bpms_engine

            previous = bpms_engine.live_deployment(process)
            note = request.POST.get("note", "")
            revision = bpm.publish(
                request.user, draft, version=int(request.POST.get("version", "0")), note=note
            )
            messages.success(request, _("Version %(version)s is in force.") % {"version": revision.semver})
            if previous and previous.project_use:
                messages.info(
                    request,
                    _("The new version is not offered to projects yet: make it available under Execution."),
                )
        elif operation == "request":
            bpm.request_publication(request.user, draft)
            messages.success(request, _("The process owner was asked to publish the steps."))
        else:
            cycle = draft.cycle
            if not cycle.light:
                raise ValidationError(_("Only a simplified edit is discarded here."))
            bpm.transition(
                request.user,
                cycle,
                "cancel",
                evidence=_("Simplified edit discarded."),
                version=int(request.POST.get("version", "0")),
            )
            messages.success(request, _("Simplified edit discarded."))
    except ValidationError as exc:
        messages.error(request, " ".join(getattr(exc, "messages", None) or [str(exc)]))
    except ValueError:
        messages.error(request, _("Invalid model request."))
    return redirect(detail + "#versions")
