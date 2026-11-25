"""Versioned, source-neutral classifications and acquisition references."""

import hashlib
import json
from decimal import Decimal

from babel.core import get_global
from babel.numbers import get_currency_precision
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.utils.translation import gettext, pgettext_lazy
from django.utils.translation import gettext_lazy as _

from core.models import TimeStampedUUIDModel
from governance.acquisition_fields import AcquisitionMoneyField


def validate_currency_amount(currency, value, places=None):
    """A non-negative amount in a valid currency, with at most ``places`` decimals (default: the currency's)."""
    if currency and (currency not in get_global("all_currencies") or currency != currency.upper()):
        raise ValidationError({"currency": _("Supply a valid uppercase currency code.")})
    if value is None:
        return
    if not currency or currency not in get_global("all_currencies") or currency != currency.upper():
        raise ValidationError({"currency": _("Supply a valid uppercase currency code.")})
    if value.is_finite() and value < 0:
        raise ValidationError(_("The amount cannot be negative."))
    places = get_currency_precision(currency) if places is None else places
    if not value.is_finite() or value != value.quantize(Decimal(1).scaleb(-places)):
        raise ValidationError(_("The amount has invalid precision for its currency."))


class AcquisitionNature(models.TextChoices):
    GOODS = "GOODS", _("Goods")
    SERVICES = "SERVICES", _("Services")
    MIXED = "MIXED", _("Mixed")


class AcquisitionCatalog(TimeStampedUUIDModel):
    identifier = models.SlugField(unique=True)
    name = models.CharField(max_length=250)
    source = models.CharField(max_length=1000, blank=True)
    nature = models.CharField(max_length=12, choices=AcquisitionNature.choices)
    history_years = models.PositiveSmallIntegerField(
        default=5, validators=[MinValueValidator(1), MaxValueValidator(100)]
    )
    current_version = models.ForeignKey(
        "AcquisitionCatalogVersion", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )

    class Meta:
        ordering = ["name", "pk"]

    def clean(self):
        super().clean()
        if self.current_version_id:
            if self.current_version.catalog_id != self.pk:
                raise ValidationError({"current_version": _("Current version must belong to this catalog.")})
            if (
                self.current_version.state != AcquisitionVersionState.PUBLISHED
                or not self.current_version.published_at
            ):
                raise ValidationError({"current_version": _("Current version must be published.")})

    def __str__(self):
        return self.name


class AcquisitionImportProfile(TimeStampedUUIDModel):
    name = models.CharField(max_length=150, unique=True)
    mapping = models.JSONField(default=dict)

    def __str__(self):
        return self.name


class AcquisitionVersionState(models.TextChoices):
    QUEUED = "QUEUED", _("Queued")
    PROCESSING = "PROCESSING", _("Processing")
    INVALID = "INVALID", _("Invalid")
    READY = "READY", _("Ready to publish")
    PUBLISHED = "PUBLISHED", _("Published")


class VersionQuerySet(models.QuerySet):
    MUTABLE_FIELDS = {"compatibility_running", "compatibility_cursor", "compatibility_count", "updated_at"}

    def update(self, **kwargs):
        if set(kwargs) - self.MUTABLE_FIELDS and self.filter(published_at__isnull=False).exists():
            raise ValidationError(_("Published catalog content is immutable."))
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, *args, **kwargs):
        objs = list(objs)
        if set(fields) - self.MUTABLE_FIELDS and (
            any(o.published_at for o in objs)
            or AcquisitionCatalogVersion.objects.filter(
                pk__in={o.pk for o in objs}, published_at__isnull=False
            ).exists()
        ):
            raise ValidationError(_("Published catalog content is immutable."))
        return super().bulk_update(objs, fields, *args, **kwargs)

    def delete(self):
        if self.filter(published_at__isnull=False).exists():
            raise ValidationError(_("Published catalog content is immutable."))
        return super().delete()


class AcquisitionCatalogVersion(TimeStampedUUIDModel):
    objects = VersionQuerySet.as_manager()
    catalog = models.ForeignKey(AcquisitionCatalog, on_delete=models.PROTECT, related_name="versions")
    source_file = models.FileField(upload_to="acquisition-catalogs/%Y/%m/")
    source_name = models.CharField(max_length=255)
    source_hash = models.CharField(max_length=64)
    profile_snapshot = models.JSONField()
    profile_hash = models.CharField(max_length=64, default="", editable=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    state = models.CharField(
        max_length=16, choices=AcquisitionVersionState.choices, default=AcquisitionVersionState.QUEUED
    )
    processed_rows = models.PositiveIntegerField(default=0)
    report = models.JSONField(default=dict)
    published_at = models.DateTimeField(null=True, blank=True)
    cutoff_date = models.DateField(null=True, blank=True)
    compatibility_running = models.BooleanField(default=False)
    compatibility_cursor = models.UUIDField(null=True, blank=True)
    compatibility_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["-created_at", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["catalog", "source_hash", "profile_hash"], name="acq_version_hash_unique"
            )
        ]

    @property
    def fatal_messages(self) -> list[str]:
        """Why the import stopped, in the reader's language (recipes render in it; plain text is translated)."""
        from core.localization import render_text

        report = self.report or {}
        nodes = report.get("fatal_i18n") or ([report["fatal"]] if report.get("fatal") else [])
        return [render_text(node, gettext(node) if isinstance(node, str) else "") for node in nodes]

    @property
    def report_errors(self) -> list[dict]:
        """Row errors with their message in the reader's language."""
        from core.localization import render_text

        result = []
        for error in (self.report or {}).get("errors", []):
            fallback = gettext(error.get("message", ""))
            if "message_i18n" in error:
                nodes = error["message_i18n"]
                if isinstance(nodes, list):
                    rendered = "; ".join(
                        render_text(node, gettext(node) if isinstance(node, str) else "") for node in nodes
                    )
                else:
                    rendered = render_text(nodes, fallback)
                message = rendered or fallback
            else:
                message = fallback
            result.append({**error, "message": message})
        return result

    def save(self, *args, **kwargs):
        self.profile_hash = hashlib.sha256(
            json.dumps(self.profile_snapshot, sort_keys=True).encode()
        ).hexdigest()
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if old.published_at and any(
                getattr(old, name) != getattr(self, name)
                for name in (
                    "catalog_id",
                    "source_file",
                    "source_name",
                    "source_hash",
                    "profile_snapshot",
                    "profile_hash",
                    "processed_rows",
                    "report",
                    "created_by_id",
                    "state",
                    "published_at",
                    "cutoff_date",
                )
            ):
                raise ValidationError(_("Published catalog content is immutable."))
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.published_at or type(self).objects.filter(pk=self.pk, published_at__isnull=False).exists():
            raise ValidationError(_("Published catalog content is immutable."))
        return super().delete(*args, **kwargs)


class CatalogContentQuerySet(models.QuerySet):
    def bulk_create(self, objs, *args, **kwargs):
        objs = list(objs)
        if AcquisitionCatalogVersion.objects.filter(
            pk__in={o.version_id for o in objs}, published_at__isnull=False
        ).exists():
            raise ValidationError(_("Published catalog content is immutable."))
        return super().bulk_create(objs, *args, **kwargs)

    def bulk_update(self, objs, fields, *args, **kwargs):
        objs = list(objs)
        pks = {o.pk for o in objs}
        version_ids = {o.version_id for o in objs if o.version_id}
        if (
            AcquisitionCatalogVersion.objects.filter(pk__in=version_ids, published_at__isnull=False).exists()
            or self.model.objects.filter(pk__in=pks, version__published_at__isnull=False).exists()
        ):
            raise ValidationError(_("Published catalog content is immutable."))
        return super().bulk_update(objs, fields, *args, **kwargs)

    def _ensure_mutable(self):
        if self.filter(version__published_at__isnull=False).exists():
            raise ValidationError(_("Published catalog content is immutable."))

    def update(self, **kwargs):
        self._ensure_mutable()
        return super().update(**kwargs)

    def delete(self):
        self._ensure_mutable()
        return super().delete()


class CatalogContent(TimeStampedUUIDModel):
    version = models.ForeignKey(AcquisitionCatalogVersion, on_delete=models.PROTECT)
    objects = CatalogContentQuerySet.as_manager()

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if self.version.published_at:
            raise ValidationError(_("Published catalog content is immutable."))
        if not self._state.adding:
            type(self).objects.filter(pk=self.pk)._ensure_mutable()
        self.clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.version.published_at:
            raise ValidationError(_("Published catalog content is immutable."))
        return super().delete(*args, **kwargs)


class AcquisitionClassification(CatalogContent):
    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="children"
    )
    code = models.TextField()
    name = models.TextField()
    label = models.CharField(max_length=150)
    depth = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(10)])
    path = models.JSONField(default=list)
    path_hash = models.CharField(max_length=64)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["version", "path_hash"], name="acq_class_path_unique"),
            models.CheckConstraint(condition=models.Q(depth__gte=1, depth__lte=10), name="acq_class_depth"),
        ]

    def clean(self):
        if self.parent_id == self.pk:
            raise ValidationError(_("A classification cannot be its own parent."))
        if self.parent_id and (
            self.parent.version_id != self.version_id or self.parent.depth + 1 != self.depth
        ):
            raise ValidationError(_("Invalid classification parent or depth."))
        if not self.parent_id and self.depth != 1:
            raise ValidationError(_("A root classification must have depth one."))


class AcquisitionCatalogItem(CatalogContent):
    classification = models.ForeignKey(AcquisitionClassification, on_delete=models.PROTECT)
    code = models.TextField()
    description = models.TextField()
    normalized_code = models.TextField()
    normalized_description = models.TextField()
    nature = models.CharField(max_length=12, choices=AcquisitionNature.choices)
    selectable = models.BooleanField(default=True)
    metadata = models.JSONField(default=dict)

    class Meta:
        ordering = ["normalized_code", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["version", "normalized_code"], name="acq_item_code_unique")
        ]

    def clean(self):
        if self.classification_id and self.classification.version_id != self.version_id:
            raise ValidationError(_("Classification belongs to another version."))

    def __str__(self):
        return f"{self.code} — {self.description}"


class LimitState(models.TextChoices):
    # Neutral for a quantity and a value alike (R5-FIN-04).
    UNKNOWN = "UNKNOWN", pgettext_lazy("acquisition limit", "Not provided")
    NONE = "NONE", _("Not stipulated")
    DEFINED = "DEFINED", _("Defined")


class AcquisitionBounds(models.Model):
    unit = models.CharField(max_length=60, blank=True)
    minimum_state = models.CharField(max_length=10, choices=LimitState.choices, default=LimitState.UNKNOWN)
    minimum_quantity = models.DecimalField(max_digits=24, decimal_places=6, null=True, blank=True)
    maximum_state = models.CharField(max_length=10, choices=LimitState.choices, default=LimitState.UNKNOWN)
    maximum_quantity = models.DecimalField(max_digits=24, decimal_places=6, null=True, blank=True)
    amount_state = models.CharField(max_length=10, choices=LimitState.choices, default=LimitState.UNKNOWN)
    maximum_amount = AcquisitionMoneyField(max_digits=20, decimal_places=4, null=True, blank=True)
    currency = models.CharField(max_length=3, blank=True)

    class Meta:
        abstract = True

    def clean(self):
        super().clean()
        self.unit = (self.unit or "").strip()
        for state, field in (
            ("minimum_state", "minimum_quantity"),
            ("maximum_state", "maximum_quantity"),
            ("amount_state", "maximum_amount"),
        ):
            value = getattr(self, field)
            if (getattr(self, state) == "DEFINED") != (value is not None):
                raise ValidationError({field: _("Supply a value only when the limit is defined.")})
            if value is not None and not value.is_finite():
                raise ValidationError({field: _("Supply a finite value.")})
            if value is not None and value < 0:
                raise ValidationError({field: _("The limit cannot be negative.")})
        if (
            self.minimum_quantity is not None
            and self.maximum_quantity is not None
            and self.minimum_quantity > self.maximum_quantity
        ):
            raise ValidationError(_("The minimum cannot exceed the maximum."))
        if (self.minimum_quantity is not None or self.maximum_quantity is not None) and not self.unit:
            raise ValidationError({"unit": _("A unit is required for quantities.")})
        validate_currency_amount(self.currency, self.maximum_amount)


BOUND_FIELDS = (
    "unit",
    "minimum_state",
    "minimum_quantity",
    "maximum_state",
    "maximum_quantity",
    "amount_state",
    "maximum_amount",
    "currency",
)


QUALIFICATION_FIELDS = (
    "specification",
    "quantity_rationale",
    "estimated_unit_price",
    "delivery_terms",
    "warranty_terms",
    "expense_nature",
    "sustainability_criteria",
)


class AcquisitionItem(AcquisitionBounds, TimeStampedUUIDModel):
    need = models.ForeignKey(
        "governance.PlanningNeed",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="acquisition_items",
    )
    source_item = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="derived_items"
    )
    contract = models.ForeignKey(
        "governance.Contract",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="acquisition_items",
    )
    action = models.ForeignKey(
        "governance.PlanningAction",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="acquisition_items",
    )
    lot = models.ForeignKey(
        "governance.ProcurementLot",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="acquisition_items",
    )
    original_item = models.ForeignKey(
        AcquisitionCatalogItem, on_delete=models.PROTECT, related_name="acquisitions"
    )
    planned_item = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="contractual_items"
    )
    predecessor = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="successors"
    )
    description = models.TextField(blank=True)
    reference_date = models.DateField()
    specification = models.TextField(_("Specification and requirements"), blank=True)
    quantity_rationale = models.TextField(_("Quantity rationale"), blank=True)
    estimated_unit_price = AcquisitionMoneyField(
        _("Estimated unit price"), max_digits=20, decimal_places=4, null=True, blank=True
    )
    delivery_terms = models.TextField(_("Delivery location, schedule and conditions"), blank=True)
    warranty_terms = models.TextField(_("Warranty terms"), blank=True)
    expense_nature = models.CharField(
        _("Expense classification"),
        max_length=60,
        blank=True,
        help_text=_(
            "Expense nature code such as 3.3.90.40; its prefix sets the economic class (CAPEX/OPEX)."
        ),
    )
    sustainability_criteria = models.TextField(_("Sustainability criteria"), blank=True)

    class Meta:
        ordering = ["-reference_date", "pk"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(contract__isnull=False, action__isnull=True, need__isnull=True, lot__isnull=True)
                    | models.Q(
                        contract__isnull=True, action__isnull=False, need__isnull=True, lot__isnull=True
                    )
                    | models.Q(
                        contract__isnull=True, action__isnull=True, need__isnull=False, lot__isnull=True
                    )
                    | models.Q(
                        contract__isnull=True, action__isnull=True, need__isnull=True, lot__isnull=False
                    )
                ),
                name="acq_item_exactly_one_parent",
            )
        ]

    @transaction.atomic
    def save(self, *args, **kwargs):
        self._ensure_parent_open()
        self.full_clean()
        return super().save(*args, **kwargs)

    @transaction.atomic
    def delete(self, *args, **kwargs):
        self._ensure_parent_open()
        return super().delete(*args, **kwargs)

    def clean(self):
        super().clean()
        if self.estimated_unit_price is not None:
            # A unit price may be finer than the currency (a price per page); only totals are rounded to it.
            validate_currency_amount(
                self.currency,
                self.estimated_unit_price,
                places=self._meta.get_field("estimated_unit_price").decimal_places,
            )
        if sum(bool(v) for v in (self.contract_id, self.action_id, self.need_id, self.lot_id)) != 1:
            raise ValidationError(_("Select exactly one need, action, lot or contract."))
        if self.source_item_id and (not self.action_id or not self.source_item.need_id):
            raise ValidationError(_("An action source must be a need item."))
        if self.planned_item_id and (
            not self.contract_id or not (self.planned_item.action_id or self.planned_item.lot_id)
        ):
            raise ValidationError(_("The source must be a planning or lot acquisition item."))
        if (
            self.planned_item_id
            and self.planned_item.lot_id
            and self.planned_item.lot.contract_id != self.contract_id
        ):
            raise ValidationError(_("The source lot must be awarded to this contract."))
        if not self._state.adding:
            original = type(self).objects.get(pk=self.pk)
            if any(
                getattr(original, k) != getattr(self, k)
                for k in (
                    "original_item_id",
                    "contract_id",
                    "action_id",
                    "need_id",
                    "lot_id",
                    "source_item_id",
                    "planned_item_id",
                    "predecessor_id",
                )
            ):
                raise ValidationError(_("Acquisition provenance is immutable."))

    def _ensure_parent_open(self):
        from work.project_services import lock_graph

        lock_graph()
        if self.contract_id:
            from governance.models import Contract
            from governance.services.contracts import ensure_contract_open

            ensure_contract_open(Contract.objects.select_for_update().get(pk=self.contract_id))
        if self.action_id:
            from governance.models import ICTPlanRevision

            revision = ICTPlanRevision.objects.select_for_update().get(pk=self.action.plan_revision_id)
            if revision.state not in ("DRAFT", "RETURNED"):
                raise ValidationError(_("The contents of this plan cannot be changed in this state."))
        if self.need_id:
            from governance.models import PlanningNeed
            from governance.services.planning_access import ensure_need_campaign_collecting

            need = PlanningNeed.objects.select_for_update().select_related("campaign").get(pk=self.need_id)
            if need.state not in ("DRAFT", "RETURNED"):
                raise ValidationError(_("The contents of this need cannot be changed in this state."))
            # Cloning into a new cycle creates a DRAFT campaign before it opens for collection.
            if not (self._state.adding and self.predecessor_id and need.campaign.state == "DRAFT"):
                ensure_need_campaign_collecting(need.campaign, need=need)
        if self.lot_id:
            from governance.models import PlanningProcurement, ProcurementLot

            procurement_id = (
                ProcurementLot.objects.filter(pk=self.lot_id).values_list("procurement_id", flat=True).get()
            )
            procurement = PlanningProcurement.objects.select_for_update().get(pk=procurement_id)
            lot = ProcurementLot.objects.select_for_update().get(pk=self.lot_id)
            if lot.state != "OPEN" or procurement.state not in ("PLANNED", "PREPARATION"):
                raise ValidationError(_("Organize lot items before supplier selection."))


class AcquisitionItemSource(TimeStampedUUIDModel):
    """Planned quantity consolidated into a lot item, possibly across units and needs."""

    item = models.ForeignKey(AcquisitionItem, on_delete=models.CASCADE, related_name="sources")
    source = models.ForeignKey(AcquisitionItem, on_delete=models.PROTECT, related_name="lot_allocations")
    quantity = models.DecimalField(
        _("Quantity"), max_digits=24, decimal_places=6, validators=[MinValueValidator(Decimal("0.000001"))]
    )

    class Meta:
        ordering = ["item", "pk"]
        constraints = [models.UniqueConstraint(fields=["item", "source"], name="acq_item_source_unique")]

    def clean(self):
        if not self.item.lot_id or not self.source.action_id:
            raise ValidationError(_("Lot items consolidate planned action items."))


class AcquisitionCompatibility(TimeStampedUUIDModel):
    class Result(models.TextChoices):
        AUTOMATIC = "AUTOMATIC", _("Automatic")
        PENDING = "PENDING", _("Pending")
        MANUAL = "MANUAL", _("Manual")
        NO_EQUIVALENT = "NO_EQUIVALENT", _("No equivalent")

    acquisition = models.ForeignKey(AcquisitionItem, on_delete=models.PROTECT, related_name="compatibilities")
    version = models.ForeignKey(
        AcquisitionCatalogVersion, on_delete=models.PROTECT, related_name="compatibilities"
    )
    source = models.ForeignKey(AcquisitionCatalogItem, on_delete=models.PROTECT, related_name="+")
    target = models.ForeignKey(
        AcquisitionCatalogItem, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    result = models.CharField(max_length=16, choices=Result.choices)
    reason = models.TextField()
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["acquisition", "version"], name="acq_compatibility_unique")
        ]

    def clean(self):
        super().clean()
        if self.acquisition_id and self.version_id:
            if self.acquisition.original_item.version.catalog_id != self.version.catalog_id:
                raise ValidationError(_("Compatibility version must belong to the acquisition's catalog."))
        if self.source_id and self.version_id:
            if self.source.version.catalog_id != self.version.catalog_id:
                raise ValidationError(_("Compatibility source must belong to the same catalog."))
        if self.target_id and self.version_id:
            if self.target.version_id != self.version_id:
                raise ValidationError({"target": _("Compatibility target must belong to the target version.")})
        if self.result in (self.Result.AUTOMATIC, self.Result.MANUAL) and not self.target_id:
            raise ValidationError({"target": _("A target item is required for this compatibility result.")})
        if self.result in (self.Result.PENDING, self.Result.NO_EQUIVALENT) and self.target_id:
            raise ValidationError({"target": _("No target item is allowed for this compatibility result.")})


ACQUISITION_COMPATIBILITY_RESULTS = AcquisitionCompatibility.Result.choices


class ImmutableAcquisitionQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError(_("Confirmed records are immutable; record a correction."))

    def bulk_update(self, objs, fields, *args, **kwargs):
        raise ValidationError(_("Confirmed records are immutable; record a correction."))

    def delete(self):
        raise ValidationError(_("Confirmed records cannot be deleted."))


class AcquisitionRecord(TimeStampedUUIDModel):
    objects = ImmutableAcquisitionQuerySet.as_manager()
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    reason = models.TextField()
    effective_on = models.DateField()
    request_key = models.UUIDField(unique=True)

    class Meta:
        abstract = True
        ordering = ["effective_on", "created_at", "pk"]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(_("Confirmed records are immutable; record a correction."))
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(_("Confirmed records cannot be deleted."))

    def clean(self):
        super().clean()
        if not self.reason.strip():
            raise ValidationError({"reason": _("A justification is required.")})


class AcquisitionSupplyTerms(AcquisitionBounds, AcquisitionRecord):
    instrument_snapshot = models.JSONField(default=dict, editable=False, blank=True)
    item = models.ForeignKey(AcquisitionItem, on_delete=models.PROTECT, related_name="supply_terms")
    instrument = models.ForeignKey("governance.ContractInstrument", on_delete=models.PROTECT)

    def clean(self):
        super().clean()
        if self.instrument_id and self.item.contract_id != self.instrument.contract_id:
            raise ValidationError(_("The instrument must belong to the item's contract."))
        if not self.unit.strip():
            raise ValidationError({"unit": _("A unit is required.")})


class AcquisitionContractCeiling(AcquisitionRecord):
    contract = models.ForeignKey(
        "governance.Contract", on_delete=models.PROTECT, related_name="acquisition_ceilings"
    )
    instrument = models.ForeignKey("governance.ContractInstrument", on_delete=models.PROTECT)
    amount_state = models.CharField(max_length=10, choices=LimitState.choices)
    maximum_amount = AcquisitionMoneyField(max_digits=20, decimal_places=4, null=True, blank=True)
    currency = models.CharField(max_length=3, blank=True)

    def clean(self):
        super().clean()
        if self.instrument_id and self.instrument.contract_id != self.contract_id:
            raise ValidationError(_("The instrument must belong to the contract."))
        if (self.amount_state == LimitState.DEFINED) != (self.maximum_amount is not None):
            raise ValidationError({"maximum_amount": _("Supply a value only when the ceiling is defined.")})
        validate_currency_amount(self.currency, self.maximum_amount)


class AcquisitionOperation(AcquisitionRecord):
    class Status(models.TextChoices):
        OPEN = "OPEN", _("Open")
        SUSPENDED = "SUSPENDED", _("Suspended")
        CLOSED = "CLOSED", _("Closed")
        CANCELLED = "CANCELLED", _("Cancelled")

    item = models.ForeignKey(AcquisitionItem, on_delete=models.PROTECT, related_name="operations")
    status = models.CharField(max_length=12, choices=Status.choices)


class AcquisitionConsumption(AcquisitionRecord):
    unit = models.CharField(max_length=60, blank=True)
    item = models.ForeignKey(AcquisitionItem, on_delete=models.PROTECT, related_name="consumptions")
    quantity = models.DecimalField(
        max_digits=24, decimal_places=6, validators=[MinValueValidator(Decimal("0.000001"))]
    )
    amount = AcquisitionMoneyField(max_digits=20, decimal_places=4, null=True, blank=True)
    currency = models.CharField(max_length=3, blank=True)
    evidence = models.CharField(max_length=1000)
    reversal_of = models.OneToOneField(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="reversal"
    )

    def clean(self):
        super().clean()
        if not self.item.contract_id:
            raise ValidationError(_("Consumption requires a contractual item."))
        if not (self.evidence or "").strip():
            raise ValidationError({"evidence": _("Evidence is required.")})
        validate_currency_amount(self.currency, self.amount)
        if self.reversal_of_id and (
            self.reversal_of.item_id != self.item_id or self.reversal_of.reversal_of_id
        ):
            raise ValidationError(_("Invalid reversal reference."))


class AcquisitionAcceptance(AcquisitionRecord):
    """Definitive acceptance of a whole provisional receipt; a partial refusal reverses the receipt."""

    receipt = models.OneToOneField(
        AcquisitionConsumption,
        on_delete=models.PROTECT,
        related_name="acceptance",
        verbose_name=_("Provisional receipt"),
    )
    evidence = models.CharField(_("Acceptance evidence"), max_length=1000)

    def clean(self):
        super().clean()
        if not (self.evidence or "").strip():
            raise ValidationError({"evidence": _("Evidence is required.")})
        if self.receipt.reversal_of_id:
            raise ValidationError(_("Accept a receipt, not its reversal."))
        if self.effective_on and self.effective_on < self.receipt.effective_on:
            raise ValidationError(_("The acceptance cannot precede the provisional receipt."))


ACQUISITION_OPERATION_STATUSES = AcquisitionOperation.Status.choices
