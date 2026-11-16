"""Re-sign sent treatments by the composition of their shared actions; drop orphan origins.

A treatment decision now authorizes which finding actions make up the treatment, not their
title, owner or deadline (institutional_risks.treatment_payload_hash). Referrals keep their
full snapshot; only the stored hash is recomputed from it, so approvals stay valid.
"""

import hashlib
import json

from django.db import migrations


def composition_hash(payload):
    payload = dict(payload)
    payload["shared_actions"] = sorted(str(row["finding_action_id"]) for row in payload["shared_actions"])
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def forwards(apps, schema_editor):
    Referral = apps.get_model("governance", "RiskTreatmentReferral")
    for pk, snapshot in Referral.objects.values_list("pk", "treatment_snapshot").iterator():
        if snapshot and snapshot.get("shared_actions"):
            # update(): referrals are immutable through save().
            Referral.objects.filter(pk=pk).update(treatment_hash=composition_hash(snapshot))
    # An origin whose risk is no longer linked to its finding is stale.
    Origin = apps.get_model("governance", "RiskInstitutionalOrigin")
    Links = apps.get_model("compliance", "ComplianceFinding").risks.through
    linked = set(Links.objects.values_list("compliancefinding_id", "governancerisk_id"))
    stale = [
        pk
        for pk, finding_id, risk_id in Origin.objects.values_list("pk", "finding_id", "risk_id")
        if (finding_id, risk_id) not in linked
    ]
    Origin.objects.filter(pk__in=stale).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("compliance", "0014_findingconfirmation"),
        ("governance", "0018_risk_scenario_labels"),
    ]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
