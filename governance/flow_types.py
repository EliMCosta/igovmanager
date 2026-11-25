"""Governance records that run flows on their default process (see work.flow_types)."""

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy

from core.models import CapabilityCode
from core.permissions import scope_queryset
from work.flow_types import register_flow_type


class ProcurementFlow:
    code = "procurement"
    reference_process_key = "procurement-flow"
    label = gettext_lazy("Procurement")
    operate_capability = CapabilityCode.PLANNING_MANAGE
    unit_field = "demand__unit_id"

    @property
    def model(self):
        from governance.models import PlanningProcurement

        return PlanningProcurement

    def target_date(self, subject):
        contract = subject.demand.source_contract
        return contract.current_end_date if contract else None

    def unit_id(self, subject):
        return str(subject.demand.unit_id)

    def url(self, subject):
        return reverse("management:planning-value-detail", args=["procurements", subject.pk])

    def visible_subjects(self, user):
        from governance.services.planning_value import visible

        # A restricted demand's procurement stays with the readers the demand names.
        return visible(user, self.model)

    def can_view(self, *, user, subject):
        return self.visible_subjects(user).filter(pk=subject.pk).exists()

    def is_open(self, subject):
        # Steps after the award (e.g. follow-up) keep running once the procurement is contracted.
        return subject.state != "CANCELLED"

    def on_start(self, run, *, actor):
        return None

    def on_cancel(self, run, *, actor):
        return None

    def on_complete(self, run, *, actor):
        return None

    def recipients(self, subject):
        return {subject.demand.owner}

    def pending_start(self, until):
        return None


class ContractRenewalFlow:
    code = "contract-renewal"
    reference_process_key = "contract-renewal"
    label = gettext_lazy("Contract renewal")
    operate_capability = CapabilityCode.CONTRACTS_MANAGE
    unit_field = "unit_id"

    @property
    def model(self):
        from governance.models import Contract

        return Contract

    def target_date(self, subject):
        return subject.current_end_date

    def unit_id(self, subject):
        return str(subject.unit_id)

    def url(self, subject):
        return reverse("management:contract-detail", args=[subject.pk])

    def visible_subjects(self, user):
        return scope_queryset(self.model.objects.all(), user)

    def can_view(self, *, user, subject):
        return self.visible_subjects(user).filter(pk=subject.pk).exists()

    def is_open(self, subject):
        from governance.models import ContractRenewalDecision

        # Not renewing (with or without a new procurement) leaves no renewal to run.
        return subject.active and subject.renewal_decision not in {
            ContractRenewalDecision.WILL_NOT_RENEW,
            ContractRenewalDecision.NEW_PROCUREMENT,
        }

    def startable(self, subject):
        """Offered only when on_start would accept it: a "Renew" decision on a running term in its window."""
        return bool(subject.current_end_date) and not self.start_blocker(subject)

    def start_blocker(self, subject):
        """Why a dated term cannot start now (shown where the start would be); empty when it can."""
        from governance.models import ContractRenewalDecision
        from governance.models.contracts import renewal_window_message, renewal_window_open
        from work.flows import completed_for

        end = subject.current_end_date
        if completed_for(self.code, subject.pk, end):
            return gettext(
                "A renewal flow has already completed for this contract term. Record the addendum before starting another."
            )
        if not end:
            return ""
        if end < timezone.localdate():
            return gettext("The term has ended; an expired contract cannot be renewed.")
        if not renewal_window_open(end):
            return renewal_window_message(start=True)
        # The flow prepares a renewal already decided (on an approved evaluation): it never replaces the decision.
        if subject.renewal_decision != ContractRenewalDecision.RENEW:
            return gettext("Record the renewal decision before starting the flow.")
        return ""

    def on_start(self, run, *, actor):
        from governance.models import ContractRenewalDecision
        from governance.models.contracts import renewal_window_message, renewal_window_open

        # The existing renewal state reads this date: the contract shows as "Renewal" from now on.
        contract = self.model.objects.get(pk=run.subject_id)
        # Checked at start only: running flows survive a late-recorded extension.
        if not contract.current_end_date:
            raise ValidationError(gettext("Record the contract term before starting the renewal flow."))
        if contract.current_end_date < run.started_on:
            raise ValidationError(gettext("The term has ended; an expired contract cannot be renewed."))
        if not renewal_window_open(contract.current_end_date, run.started_on):
            raise ValidationError(renewal_window_message(start=True))
        if contract.renewal_decision != ContractRenewalDecision.RENEW:
            raise ValidationError(gettext("Record the renewal decision before starting the flow."))
        if contract.renewal_started_at is None:
            contract.renewal_started_at = run.started_on
            contract.save(update_fields=["renewal_started_at", "updated_at"])

    def on_cancel(self, run, *, actor):
        self._clear_renewal_start(run)

    def on_complete(self, run, *, actor):
        """Nothing to undo: the contract stays "renewing" until an addendum extends the term.

        Contract.recalculate then starts the next cycle; clearing the date here reopened the start alert.
        """

    def next_action(self, subject, user):
        """After the flow, the contract's own next action (the addendum that extends the term)."""
        from governance.services.contracts import contract_next_action

        return contract_next_action(subject, user)

    def _clear_renewal_start(self, run):
        # Only clear the date this run set; an earlier manual date stays.
        contract = self.model.objects.filter(pk=run.subject_id, renewal_started_at=run.started_on).first()
        if contract is not None:
            contract.renewal_started_at = None
            contract.save(update_fields=["renewal_started_at", "updated_at"])

    def recipients(self, subject):
        from governance.services.contracts import current_renewal_recipients

        return current_renewal_recipients(subject)

    def pending_start(self, until):
        from governance.models import ContractRenewalDecision

        # active=True already excludes closed contracts. Undecided ones decide first, then start the flow;
        # a decision not to renew means no start alert.
        return (
            self.model.objects.filter(
                active=True,
                renewal_started_at__isnull=True,
                renewal_decision__in=[ContractRenewalDecision.UNDECIDED, ContractRenewalDecision.RENEW],
                current_end_date__gte=timezone.localdate(),
                current_end_date__lte=until,
            )
            .select_related("supplier")
            .order_by("current_end_date", "pk")
        )


def register():
    register_flow_type(ProcurementFlow())
    register_flow_type(ContractRenewalFlow())
