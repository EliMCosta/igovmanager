from django.core.exceptions import ValidationError
from django.db.models.signals import m2m_changed, post_save
from django.dispatch import receiver
from django.utils.translation import gettext as _

from governance.models import ChangeAssessment
from governance.service_management_models import ChangePolicy
from integrations.operational_models import OperationalRecord


@receiver(m2m_changed, sender=ChangePolicy.allowed_nodes.through)
def protect_policy_scope(sender, instance, action, reverse, pk_set, **kwargs):
    if action not in {"pre_add", "pre_remove", "pre_clear"}:
        return
    policies = (
        ChangePolicy.objects.filter(pk__in=pk_set)
        if reverse and pk_set is not None
        else ChangePolicy.objects.filter(allowed_nodes=instance)
        if reverse
        else ChangePolicy.objects.filter(pk=instance.pk)
    )
    policies = list(policies.select_for_update())
    if any(p.approved_at for p in policies):
        raise ValidationError(_("The scope of an approved policy is immutable."))
    if action == "pre_add":
        from governance.models import TopologyNode

        nodes = [instance] if reverse else list(TopologyNode.objects.filter(pk__in=pk_set))
        if any(node.unit_id != policy.unit_id for policy in policies for node in nodes):
            raise ValidationError(_("Policy targets must belong to the same unit."))


@receiver(post_save, sender=ChangeAssessment)
@receiver(post_save, sender=OperationalRecord)
def queue_operational_reference(sender, instance, raw=False, **kwargs):
    if raw:
        return
    from integrations.operations import queue_change_update

    if sender is ChangeAssessment:
        queue_change_update(instance)
    elif instance.change_id:
        queue_change_update(instance.change)
