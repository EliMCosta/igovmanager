from django.db import migrations
from django.utils import timezone


def forward(apps, schema_editor):
    Program = apps.get_model("governance", "RiskManagementProgram")
    Risk = apps.get_model("governance", "GovernanceRisk")
    Origin = apps.get_model("governance", "RiskInstitutionalOrigin")
    Finding = apps.get_model("compliance", "ComplianceFinding")
    program, _ = Program.objects.get_or_create(code="RISCOS-TI")
    now = timezone.now()
    for finding in Finding.objects.filter(assessment__state="APROVADA").select_related("assessment").iterator():
        assessment = finding.assessment
        if assessment.snapshot.get("classification") != "MCR":
            continue
        if assessment.result not in {"PARCIAL", "NAO_CONFORME"} and not assessment.test_runs.filter(result="FAIL").exists():
            continue
        for risk in finding.risks.all():
            Risk.objects.filter(pk=risk.pk, program__isnull=True).update(program=program, institutional_id=f"RTI-{risk.pk.hex}", institutionalized_at=now)
            Origin.objects.get_or_create(risk=risk, finding=finding, defaults={"confirmed_at": assessment.approved_at})


class Migration(migrations.Migration):
    dependencies = [("governance", "0036_institutional_risk_management"), ("compliance", "0013_assessment_risks_binary_tests")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
