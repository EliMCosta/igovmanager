import uuid

from django import forms
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from core.localization import organization_settings
from governance.acquisition_models import (
    BOUND_FIELDS,
    QUALIFICATION_FIELDS,
    AcquisitionAcceptance,
    AcquisitionCatalog,
    AcquisitionConsumption,
    AcquisitionContractCeiling,
    AcquisitionImportProfile,
    AcquisitionItem,
    AcquisitionOperation,
    AcquisitionSupplyTerms,
)
from governance.forms import FieldlessErrorsMixin, StyledModelForm
from governance.services import acquisition_execution as execution
from governance.services import acquisitions as service


class AcquisitionModelForm(StyledModelForm):
    field_labels = {
        "history_years": _("History (years)"),
        "minimum_state": _("Minimum quantity status"),
        "minimum_quantity": _("Minimum quantity"),
        "maximum_state": _("Maximum quantity status"),
        "maximum_quantity": _("Maximum quantity"),
        "amount_state": _("Amount status"),
        "maximum_amount": _("Maximum amount"),
        "reference_date": _("Reference date"),
        "quantity": _("Quantity"),
        "evidence": _("Evidence"),
        "effective_on": _("Effective date"),
        "currency": _("Currency"),
    }
    # The shared description speaks of the installation setting, not of this record's amounts.
    field_descriptions = {"currency": ""}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "currency" not in self.fields:
            return
        default = self.default_currency()
        if not self.initial.get("currency"):
            self.initial["currency"] = default
        if default and default == single_currency():
            self.fields["currency"].widget = forms.HiddenInput()

    def default_currency(self):
        return organization_settings().currency

    def clean(self):
        values = super().clean()
        # An amount is in the installation currency unless another one is typed.
        if "currency" in self.fields and not values.get("currency"):
            values["currency"] = self.default_currency()
        return values


def single_currency():
    """The installation currency when no acquisition record uses another one; otherwise ''."""
    currency = organization_settings().currency
    others = (
        model.objects.exclude(currency__in=["", currency]).exists()
        for model in (
            AcquisitionItem,
            AcquisitionSupplyTerms,
            AcquisitionContractCeiling,
            AcquisitionConsumption,
        )
    )
    return "" if not currency or any(others) else currency


class CatalogForm(AcquisitionModelForm):
    field_descriptions = {
        "source": _("Name the organization or system that supplies this catalog."),
        "nature": _("Choose whether the catalog classifies goods, services, or both."),
        "history_years": _(
            "Years of historical acquisition items considered when checking compatibility with a published catalog version."
        ),
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        field = self.fields["nature"]
        field.choices = [
            (value, label if value else _("Select a classification")) for value, label in field.choices
        ]
        if self.instance and not self.instance._state.adding:
            self.fields["identifier"].disabled = True
            self.fields["nature"].disabled = True

    class Meta:
        model = AcquisitionCatalog
        fields = ["identifier", "name", "source", "nature", "history_years"]


class CatalogCommandForm(FieldlessErrorsMixin, forms.Form):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.style_fields()

    def style_fields(self):
        for field in self.fields.values():
            field.widget.attrs.setdefault(
                "class",
                "ui-choice"
                if isinstance(field.widget, forms.CheckboxInput)
                else "ui-select"
                if isinstance(field.widget, forms.Select)
                else "ui-input",
            )


BINARY_SIGNATURES = (
    b"%PDF-",
    b"PK\x03\x04",
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF8",
    b"\x7fELF",
    b"\xd0\xcf\x11\xe0",
)


class UploadForm(CatalogCommandForm):
    profile = forms.ModelChoiceField(
        AcquisitionImportProfile.objects.order_by("name"), label=_("Import profile")
    )
    file = forms.FileField(
        label=_("CSV file"),
        widget=forms.ClearableFileInput(attrs={"accept": ".csv,text/csv"}),
    )

    def clean_file(self):
        uploaded = self.cleaned_data["file"]
        name = (getattr(uploaded, "name", "") or "").lower()
        if name and not name.endswith(".csv"):
            raise forms.ValidationError(_("Send a file in CSV format."))
        head = uploaded.read(1024)
        uploaded.seek(0)
        if any(head.startswith(sig) for sig in BINARY_SIGNATURES) or (
            b"\x00" in head and not head.startswith((b"\xff\xfe", b"\xfe\xff"))
        ):
            raise forms.ValidationError(_("The uploaded file does not appear to be a CSV text file."))
        return uploaded


class ProfileForm(CatalogCommandForm):
    layout_sections = (
        {
            "title": _("Basic columns"),
            "fields": ("name", "encoding", "delimiter", "code", "description", "metadata_columns"),
        },
        {
            "title": _("Nature and status"),
            "fields": (
                "nature",
                "nature_default",
                "goods_value",
                "services_value",
                "status",
                "active_values",
                "inactive_values",
                "selectable_default",
            ),
        },
        {
            "title": _("Classification levels (1–3)"),
            "fields": tuple(
                f"level_{n}_{key}"
                for n in range(1, 4)
                for key in ("label", "code", "name", "strip_decimal_zero")
            ),
        },
        {
            "title": _("Additional classification levels (4–10)"),
            "secondary": True,
            "fields": tuple(
                f"level_{n}_{key}"
                for n in range(4, 11)
                for key in ("label", "code", "name", "strip_decimal_zero")
            ),
        },
    )
    name = forms.CharField(label=_("Profile name"), max_length=150)
    encoding = forms.ChoiceField(
        label=_("Encoding"),
        choices=[
            ("utf-8-sig", "UTF-8"),
            ("utf-16", "UTF-16"),
            ("cp1252", "Windows-1252"),
            ("iso-8859-1", "ISO-8859-1"),
        ],
    )
    delimiter = forms.CharField(label=_("Delimiter"), max_length=1, initial=";", strip=False)
    code = forms.CharField(label=_("Item code column"))
    description = forms.CharField(label=_("Item description column"))
    nature = forms.CharField(label=_("Nature column"), required=False)
    nature_default = forms.ChoiceField(
        label=_("Default nature"), choices=[("GOODS", _("Goods")), ("SERVICES", _("Services"))]
    )
    goods_value = forms.CharField(label=_("Source value for goods"), initial="GOODS", required=False)
    services_value = forms.CharField(label=_("Source value for services"), initial="SERVICES", required=False)
    status = forms.CharField(label=_("Status column"), required=False)
    active_values = forms.CharField(
        label=_("Selectable source values (one per line)"),
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
    )
    inactive_values = forms.CharField(
        label=_("Inactive source values (one per line)"),
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
    )
    selectable_default = forms.BooleanField(
        label=_("Selectable when the source has no status column"), required=False, initial=True
    )
    metadata_columns = forms.CharField(
        label=_("Additional metadata columns (one per line)"),
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, profile=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._extra_nature_values = {}
        for n in range(1, 11):
            for key, label in [("label", _("Label")), ("code", _("Code column")), ("name", _("Name column"))]:
                self.fields[f"level_{n}_{key}"] = forms.CharField(
                    label=f"{_('Level')} {n} — {label}", required=False
                )
            self.fields[f"level_{n}_strip_decimal_zero"] = forms.BooleanField(
                label=f"{_('Level')} {n} — {_('Remove a trailing .0 from codes')}", required=False
            )
        self.style_fields()
        if profile:
            mapping = profile.mapping
            encoding = mapping.get("encoding")
            if encoding and encoding not in {choice[0] for choice in self.fields["encoding"].choices}:
                self.fields["encoding"].choices = [*self.fields["encoding"].choices, (encoding, encoding)]
            self.initial.update({key: value for key, value in mapping.items() if key in self.fields})
            self.initial["name"] = profile.name
            self.initial["metadata_columns"] = "\n".join(mapping.get("metadata", []))
            self.initial["active_values"] = "\n".join(
                k for k, v in mapping.get("status_values", {}).items() if v
            )
            self.initial["inactive_values"] = "\n".join(
                k for k, v in mapping.get("status_values", {}).items() if not v
            )
            seen_nature = set()
            for key, value in mapping.get("nature_values", {}).items():
                field_name = "goods_value" if value == "GOODS" else "services_value"
                if field_name not in seen_nature:
                    self.initial[field_name] = key
                    seen_nature.add(field_name)
                else:
                    self._extra_nature_values[key] = value
            for n, level in enumerate(mapping["levels"], 1):
                self.initial.update({f"level_{n}_{k}": v for k, v in level.items()})

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        mapping = {
            key: data[key]
            for key in (
                "encoding",
                "delimiter",
                "code",
                "description",
                "nature",
                "nature_default",
                "status",
                "selectable_default",
            )
        }
        active = [line.strip() for line in data["active_values"].splitlines() if line.strip()]
        inactive = [line.strip() for line in data["inactive_values"].splitlines() if line.strip()]
        if set(active) & set(inactive):
            raise forms.ValidationError(_("A source status cannot be both selectable and inactive."))
        mapping["status_values"] = {**dict.fromkeys(active, True), **dict.fromkeys(inactive, False)}
        goods = data["goods_value"].strip()
        services = data["services_value"].strip()
        if goods and services and goods == services:
            raise forms.ValidationError(_("Goods and services must use distinct source values."))
        nature_values = dict(self._extra_nature_values)
        if goods:
            nature_values[goods] = "GOODS"
        if services:
            nature_values[services] = "SERVICES"
        mapping["nature_values"] = nature_values
        mapping["metadata"] = [line.strip() for line in data["metadata_columns"].splitlines() if line.strip()]
        mapping["levels"] = []
        for n in range(1, 11):
            level = {key: data[f"level_{n}_{key}"] for key in ("label", "code", "name", "strip_decimal_zero")}
            if any(level.values()):
                mapping["levels"].append(level)
        data["mapping"] = service.validate_profile(mapping)
        return data


class ItemForm(AcquisitionModelForm):
    field_descriptions = {"reference_date": _("Date the price and quantities refer to.")}

    class Meta:
        model = AcquisitionItem
        fields = ["description", "reference_date", *BOUND_FIELDS, *QUALIFICATION_FIELDS]
        widgets = {"reference_date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")}


class ExecutionForm(AcquisitionModelForm):
    request_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid.uuid4)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.is_bound:
            self.initial["request_key"] = uuid.uuid4()
        self.fields["effective_on"].widget = forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
        if "instrument" in self.fields:
            contract_id = (
                self.instance.item.contract_id
                if hasattr(self.instance, "item")
                else self.instance.contract_id
            )
            self.fields["instrument"].queryset = self.fields["instrument"].queryset.filter(
                contract_id=contract_id
            )

    def clean(self):
        values = super().clean()
        if not values.get("request_key"):
            raise forms.ValidationError(_("Reload the form to obtain a valid confirmation key."))
        return values


class SupplyTermsForm(ExecutionForm):
    class Meta:
        model = AcquisitionSupplyTerms
        fields = [*BOUND_FIELDS, "instrument", "effective_on", "reason", "request_key"]


class ContractCeilingForm(ExecutionForm):
    class Meta:
        model = AcquisitionContractCeiling
        fields = [
            "amount_state",
            "maximum_amount",
            "currency",
            "instrument",
            "effective_on",
            "reason",
            "request_key",
        ]


class OperationForm(ExecutionForm):
    class Meta:
        model = AcquisitionOperation
        fields = ["status", "effective_on", "reason", "request_key"]


class ConsumptionForm(ExecutionForm):
    field_labels = {**ExecutionForm.field_labels, "effective_on": _("Receipt date")}
    field_descriptions = {**ExecutionForm.field_descriptions, "amount": _("Enter the amount received.")}

    def default_currency(self):
        # Receipts are checked against the limits in force, so they take their currency.
        item, day = self.instance.item, timezone.localdate()
        limits = (execution.at(item.supply_terms, day), execution.at(item.contract.acquisition_ceilings, day))
        return next((row.currency for row in limits if row and row.currency), super().default_currency())

    class Meta:
        model = AcquisitionConsumption
        fields = ["quantity", "amount", "currency", "evidence", "effective_on", "reason", "request_key"]


class AcceptanceForm(ExecutionForm):
    field_labels = {**ExecutionForm.field_labels, "effective_on": _("Acceptance date")}

    class Meta:
        model = AcquisitionAcceptance
        fields = ["evidence", "effective_on", "reason", "request_key"]


class ReversalForm(CatalogCommandForm):
    request_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid.uuid4)
    effective_on = forms.DateField(
        label=_("Effective date"), widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
    )
    reason = forms.CharField(label=_("Reason"), widget=forms.Textarea)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.is_bound:
            self.initial["request_key"] = uuid.uuid4()

    def clean(self):
        values = super().clean()
        if not values.get("request_key"):
            raise forms.ValidationError(_("Reload the form to obtain a valid confirmation key."))
        return values
