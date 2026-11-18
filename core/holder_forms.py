"""One picker for an assignment: a person, a position (whoever occupies it) or a role in a unit.

``holderize(form, "owner")`` turns the form's person field into that picker, offering the people it already
offers, the positions they occupy and the roles they hold in units. Its value is a user or a ``Holder``;
``HolderFormMixin`` writes it to a model form's instance (``owner`` + ``owner_holder``).
"""

from __future__ import annotations

from django import forms
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.utils.translation import gettext, gettext_lazy

from .models import AccessRole, Holder, OrganizationUnit, Position, RoleAssignment


def _position_label(position, occupant_label) -> str:
    label = str(Holder(position=position))
    occupant = position.occupant
    return f"{label} ({occupant_label(occupant)})" if occupant else f"{label} ({gettext('vacant')})"


def parse_holder(value: str, *, roles: bool = True) -> Holder:
    """ "position:<uuid>" or "role:<code>:<unit uuid>" as a Holder; ValidationError otherwise."""
    kind, _, reference = str(value).partition(":")
    try:
        if kind == "position":
            return Holder.objects.get_or_create(position=Position.objects.get(pk=reference, active=True))[0]
        if kind == "role" and roles:
            role, _, unit = reference.partition(":")
            return Holder.objects.get_or_create(
                role=AccessRole.objects.get(pk=role, active=True),
                unit=OrganizationUnit.objects.get(pk=unit, active=True),
            )[0]
    except (
        ValueError,
        ValidationError,
        Position.DoesNotExist,
        AccessRole.DoesNotExist,
        OrganizationUnit.DoesNotExist,
    ):
        pass
    raise ValidationError(gettext_lazy("Select a valid position or role."), code="invalid_choice")


class HolderChoiceField(forms.ChoiceField):
    """Values "<user pk>", "position:<uuid>", "role:<code>:<unit uuid>"; cleans to a user or a Holder."""

    @property
    def queryset(self):
        return self.users

    def __init__(
        self,
        users,
        *,
        current=None,
        label_from_instance=str,
        roles=True,
        grant=None,
        head_users=None,
        **kwargs,
    ):
        """``grant`` = (capability, action, unit id): only roles granting it there are offered."""
        self.head_users = head_users
        self.users, self.roles, self.grant = users, roles, grant
        current_holder = current if isinstance(current, Holder) else None
        self.current_holder = current_holder
        # Built when rendered or validated: constructing the form reads nothing.
        super().__init__(choices=lambda: self._holder_choices(current_holder, label_from_instance), **kwargs)

    def _holder_choices(self, current_holder, label_from_instance):
        users = list(self.users)
        user_ids = [user.pk for user in users]
        positions = Position.objects.filter(active=True, occupant_id__in=user_ids)
        acting_labels = {}
        if self.head_users is not None:
            from .holders import resolve_position

            eligible = {user.pk: user for user in self.head_users}
            heads = Position.objects.filter(active=True, leadership="HEAD").select_related("unit", "occupant")
            for head in heads:
                acting = eligible.get(resolve_position(head))
                if acting:
                    acting_labels[head.pk] = f"{Holder(position=head)} ({label_from_instance(acting)})"
            positions = positions | Position.objects.filter(pk__in=acting_labels)
        if current_holder and current_holder.position_id:
            positions = positions | Position.objects.filter(pk=current_holder.position_id)
        positions = positions.select_related("unit", "occupant", "career_position", "function").order_by(
            "unit__code", "leadership", "career_position__name"
        )
        pairs = (
            set(
                RoleAssignment.objects.filter(
                    user_id__in=user_ids, unit__isnull=False, unit__active=True, role__active=True
                )
                .values_list("role_id", "unit_id")
                .distinct()
            )
            if self.roles
            else set()
        )
        roles = {role.pk: role for role in AccessRole.objects.filter(pk__in={role for role, _ in pairs})}
        units = {
            unit.pk: unit for unit in OrganizationUnit.objects.filter(pk__in={unit for _, unit in pairs})
        }
        if self.grant and self.grant[2] is not None:
            from .holders import role_grants

            pairs = {
                (role, unit)
                for role, unit in pairs
                if role_grants(Holder(role=roles[role], unit=units[unit]), *self.grant)
            }
        if current_holder and current_holder.role_id:
            pairs.add((current_holder.role_id, current_holder.unit_id))
            roles[current_holder.role_id] = current_holder.role
            units[current_holder.unit_id] = current_holder.unit
        role_choices = sorted(
            (
                (
                    f"role:{role}:{unit}",
                    gettext("{role} in {unit}").format(role=roles[role].display_name, unit=units[unit].code),
                )
                for role, unit in pairs
            ),
            key=lambda choice: choice[1],
        )
        choices = [("", "---------")]
        choices.append((gettext("People"), [(str(user.pk), label_from_instance(user)) for user in users]))
        if positions:
            choices.append(
                (
                    gettext("Positions"),
                    [
                        (
                            f"position:{p.pk}",
                            acting_labels.get(p.pk) or _position_label(p, label_from_instance),
                        )
                        for p in positions
                    ],
                )
            )
        if role_choices:
            choices.append((gettext("Roles"), role_choices))
        return choices

    def clean(self, value):
        value = super().clean(value)
        if not value:
            return None
        if self.current_holder and value == holder_value(self.current_holder):
            return self.current_holder  # kept as is, even if its position or role was deactivated since
        kind, _, reference = value.partition(":") if not value.isdigit() else ("user", "", value)
        try:
            if kind == "user":
                return self.users.get(pk=reference)
            if kind == "position":
                return Holder.objects.get_or_create(position=Position.objects.get(pk=reference, active=True))[
                    0
                ]
            if kind == "role" and self.roles:
                role, _, unit = reference.partition(":")
                return Holder.objects.get_or_create(
                    role=AccessRole.objects.get(pk=role, active=True),
                    unit=OrganizationUnit.objects.get(pk=unit, active=True),
                )[0]
        except (
            ValueError,
            ValidationError,
            Position.DoesNotExist,
            AccessRole.DoesNotExist,
            OrganizationUnit.DoesNotExist,
            get_user_model().DoesNotExist,
        ):
            pass
        raise ValidationError(gettext_lazy("Select a valid choice."), code="invalid_choice")


def holder_value(value) -> str:
    if isinstance(value, Holder):
        if value.position_id:
            return f"position:{value.position_id}"
        return f"role:{value.role_id}:{value.unit_id}"
    pk = getattr(value, "pk", value)
    return pk or ""


def holderize(form, *names: str, roles: bool = True, grant=None, head_users=None) -> None:
    """Turn each person field ``name`` of ``form`` into a person / position / role picker; with ``grant``
    (capability, action, unit id) only the roles granting it in that unit are offered."""
    instance = getattr(form, "instance", None)
    for name in names:
        field = form.fields[name]
        current = None
        if instance is not None:
            current = getattr(instance, f"{name}_holder", None) or getattr(instance, f"{name}_id", None)
        current = current or form.initial.get(name)
        new = HolderChoiceField(
            field.queryset,
            current=current,
            label_from_instance=getattr(field, "label_from_instance", str),
            required=field.required,
            label=field.label,
            help_text=field.help_text,
            roles=roles,
            grant=grant,
            head_users=head_users,
        )
        new.widget.attrs.update(field.widget.attrs)
        form.fields[name] = new
        form.initial[name] = holder_value(current)


class HolderFormMixin:
    """Writes picker values to the model form's instance: ``name`` gets the person who answers,
    ``name_holder`` the position or role (None for a person). ``cleaned_data[name]`` keeps the picked
    user or Holder, which services take as is (``core.holders.set_assignee``)."""

    def _post_clean(self):
        from .holders import set_assignee

        picked = {}
        for name, field in self.fields.items():
            if not isinstance(field, HolderChoiceField) or name not in getattr(self, "cleaned_data", {}):
                continue
            picked[name] = value = self.cleaned_data.pop(name)
            set_assignee(self.instance, name, value)
            person = getattr(self.instance, f"{name}_id")
            if (
                isinstance(value, Holder)
                and value.position_id
                and person
                and not field.users.filter(pk=person).exists()
                and not (
                    field.head_users is not None
                    and value.position.leadership == "HEAD"
                    and field.head_users.filter(pk=person).exists()
                )
            ):
                self.add_error(None, gettext("Whoever occupies this position can't take this on here."))
        try:
            super()._post_clean()  # construct_instance leaves the picked fields as set above
        finally:
            self.cleaned_data.update(picked)


class HolderMultipleChoiceField(forms.MultipleChoiceField):
    """Positions and roles in units (a team's), as "position:<uuid>" / "role:<code>:<unit uuid>"; cleans to
    Holders."""

    def __init__(self, *, current=(), **kwargs):
        super().__init__(choices=lambda: self._holder_choices(list(current)), **kwargs)

    def _holder_choices(self, current):
        positions = Position.objects.filter(active=True) | Position.objects.filter(
            pk__in=[h.position_id for h in current if h.position_id]
        )
        positions = positions.select_related("unit", "occupant", "career_position", "function").order_by(
            "unit__code", "leadership", "career_position__name"
        )
        pairs = set(
            RoleAssignment.objects.filter(unit__isnull=False, role__active=True)
            .values_list("role_id", "unit_id")
            .distinct()
        ) | {(h.role_id, h.unit_id) for h in current if h.role_id}
        roles = {role.pk: role for role in AccessRole.objects.filter(pk__in={role for role, _ in pairs})}
        units = {
            unit.pk: unit for unit in OrganizationUnit.objects.filter(pk__in={unit for _, unit in pairs})
        }
        choices = [
            (
                gettext("Positions"),
                [
                    (
                        f"position:{p.pk}",
                        _position_label(p, lambda user: user.get_full_name() or user.username),
                    )
                    for p in positions
                ],
            ),
            (
                gettext("Roles"),
                sorted(
                    (
                        (
                            f"role:{role}:{unit}",
                            gettext("{role} in {unit}").format(
                                role=roles[role].display_name, unit=units[unit].code
                            ),
                        )
                        for role, unit in pairs
                    ),
                    key=lambda choice: choice[1],
                ),
            ),
        ]
        return choices

    def clean(self, value):
        holders = []
        for item in super().clean(value):
            kind, _, reference = item.partition(":")
            try:
                if kind == "position":
                    holders.append(
                        Holder.objects.get_or_create(position=Position.objects.get(pk=reference))[0]
                    )
                elif kind == "role":
                    role, _, unit = reference.partition(":")
                    holders.append(
                        Holder.objects.get_or_create(
                            role=AccessRole.objects.get(pk=role), unit=OrganizationUnit.objects.get(pk=unit)
                        )[0]
                    )
            except (
                ValueError,
                ValidationError,
                Position.DoesNotExist,
                AccessRole.DoesNotExist,
                OrganizationUnit.DoesNotExist,
            ):
                raise ValidationError(gettext_lazy("Select a valid choice."), code="invalid_choice") from None
        return holders


def add_visibility(form) -> None:
    """The visibility fields of a model form whose model has ``core.visibility.VisibilityFields`` and lists
    ``visibility``, ``visible_units``, ``team_users`` and ``team_holders`` in its Meta.fields."""
    instance = form.instance
    current = (
        instance.team_holders.all() if instance.pk and not instance._state.adding else Holder.objects.none()
    )
    field = form.fields["team_holders"]
    form.fields["team_holders"] = HolderMultipleChoiceField(
        current=current,
        required=False,
        label=field.label,
        help_text=gettext_lazy("Whoever occupies these positions or holds these roles in the unit sees it."),
    )
    if form.instance.pk and not form.instance._state.adding:
        form.initial["team_holders"] = [holder_value(holder) for holder in current]
    form.fields["team_users"].help_text = gettext_lazy(
        "Its responsibles are always on the team; add other people here."
    )
    form.fields["visibility"].required = False  # left out, the record keeps or takes "Its unit"
    form.fields["visible_units"].help_text = gettext_lazy("For “Restricted to specific units”.")
    form.fields["visible_units"].queryset = OrganizationUnit.objects.filter(active=True).order_by("code")
    form.fields["team_users"].queryset = (
        get_user_model()
        .objects.filter(is_active=True, is_superuser=False)
        .order_by("first_name", "last_name", "username")
    )
    for name in ("visible_units", "team_users", "team_holders"):
        form.fields[name].widget.attrs.update({"class": "ui-select", "data-searchable": "true", "size": 6})


def clean_visibility(form, cleaned) -> None:
    from .visibility import visibility_problem

    if not cleaned.get("visibility"):
        cleaned["visibility"] = form.instance.visibility or "UNIT"
    for name, message in visibility_problem(cleaned.get("visibility"), cleaned.get("visible_units")).items():
        form.add_error(name, message)


VISIBILITY_SECTION = {
    "title": gettext_lazy("Visibility"),
    "fields": ("visibility", "visible_units", "team_users", "team_holders"),
    "secondary": True,
}
VISIBILITY_FIELDS = ["visibility", "visible_units", "team_users", "team_holders"]
