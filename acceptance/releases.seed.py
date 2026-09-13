"""Isolated release acceptance fixture; execute with manage.py shell."""

import json
import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.utils import timezone

from core.models import AccessRole, Capability, OrganizationUnit, RoleAssignment
from governance.models import ChangeAssessment, Product, ReferenceValue, Service
from governance.release_api import upload_artifact
from governance.release_models import (
    DeploymentTarget,
    Release,
    ReleaseItem,
    ReleaseStage,
    StageItem,
    TechnicalDocument,
    VersionDependency,
)
from governance.services.releases import accept_delivery, approve_version, confirm_baseline, create_version
from integrations.release_models import ReleaseExecutor
from work.release_models import ReleaseDelivery, VersionProject
from work.services import create_project

suffix = uuid.uuid4().hex[:8]
unit = OrganizationUnit.objects.create(code=f"REL-{suffix}", name="Aceite de releases")
actor = get_user_model().objects.create_user(username=f"release-{suffix}", password="ReleaseDemo!2026")
role = AccessRole.objects.create(code=f"RELEASE-{suffix}", name="Gestão de releases — aceite")
role.capabilities.set(Capability.objects.exclude(category="SETTINGS"))
RoleAssignment.objects.create(user=actor, role=role, unit=unit)
reviewer = get_user_model().objects.create_user(
    username=f"release-reviewer-{suffix}", password="ReleaseDemo!2026"
)
RoleAssignment.objects.create(user=reviewer, role=role, unit=unit)
product = Product.objects.create(
    name="Produto X",
    description="Plataforma de atendimento",
    purpose="Atender ao cidadão",
    expected_results="Serviços digitais disponíveis",
    unit=unit,
    owner=actor,
)
service = Service.objects.create(
    name="Serviços Online",
    description="Atendimento digital ao cidadão",
    service_type="BUSINESS",
    unit=unit,
    owner=actor,
)
old = create_version(actor=actor, target=product, label="1.0")
old = approve_version(actor=reviewer, version=old)
new = create_version(actor=actor, target=product, label="2.0", origin=old)
new.content["description"] = "Plataforma com novos serviços digitais"
new.save()
new = approve_version(actor=reviewer, version=new)
manual = TechnicalDocument.objects.create(
    code=f"MAN-{suffix}", title="Manual dos Serviços Online", unit=unit, owner=actor
)
manual_version = create_version(actor=actor, target=manual, label="edição 2")
manual_version = upload_artifact(
    actor=actor,
    version=manual_version,
    upload=SimpleUploadedFile("manual.txt", b"Manual dos Servicos Online"),
)
manual_version = approve_version(actor=reviewer, version=manual_version)
sv = create_version(actor=actor, target=service, label="2.0")
VersionDependency.objects.create(source=sv, accepted_version=new)
VersionDependency.objects.create(source=sv, accepted_version=manual_version, relation="DOCUMENTED_BY")
sv = approve_version(actor=reviewer, version=sv)
project = create_project(
    actor=actor,
    code=f"X2-{suffix}",
    title="Evolução do Produto X",
    description="Entregar a versão 2.0 e integrar os Serviços Online",
    manager=actor,
    unit=unit,
    planned_start=timezone.localdate(),
    planned_end=timezone.localdate() + timedelta(days=30),
    products=[product],
)
link = VersionProject.objects.create(version=new, project=project)
VersionProject.objects.create(version=sv, project=project)
task = project.tasks.get(structure_type="PACKAGE")
task.status = "DONE"
task.save()
delivery = ReleaseDelivery.objects.create(contribution=link, task=task)
accept_delivery(actor=actor, delivery=delivery, notes="Entrega verificada pela equipe do projeto")
executor = ReleaseExecutor.objects.create(
    unit=unit,
    name="Executor de aceite",
    endpoint="https://executor.example/deploy",
    secret="release-acceptance-secret-32-characters",
)
change_type, _ = ReferenceValue.objects.get_or_create(
    kind="CHANGE_TYPE", code="RELEASE_ACCEPTANCE", defaults={"label": "Mudança normal"}
)
start, end = timezone.now() - timedelta(minutes=1), timezone.now() + timedelta(hours=2)
change = ChangeAssessment.objects.create(
    title="Lançar Produto X 2.0",
    description="Implantação em piloto e disponibilização geral",
    unit=unit,
    owner=actor,
    change_type=change_type,
    planned_start=start,
    planned_end=end,
    likelihood=1,
)
change.target_nodes.set([product.topology_node, service.topology_node])
# This fixture represents an independently approved change; approval workflow has its own regression tests.
change.status = "APPROVED"
change.save()
release = Release.objects.create(
    code=f"REL-{suffix}",
    title="Serviços Online 2.0",
    unit=unit,
    owner=actor,
    justification="Ampliar o atendimento digital",
    acceptance_criteria="Serviços e testes funcionais aprovados",
    communication="Avisar suporte e usuários em cada etapa",
    deployment_plan="Homologar, implantar no piloto e ampliar ao público geral",
    rollback_plan="Restaurar a versão anterior após decisão do responsável",
)
items = [ReleaseItem.objects.create(release=release, version=v) for v in (new, sv, manual_version)]
stages = []
targets = []
for position, environment, audience, title in [
    (1, "TEST", "Geral", "Homologação"),
    (2, "PRODUCTION", "Piloto", "Piloto controlado"),
    (3, "PRODUCTION", "Geral", "Disponibilização geral"),
]:
    target = DeploymentTarget.objects.create(unit=unit, environment=environment, audience=audience)
    confirm_baseline(actor=actor, target=target, version=old, notes="Inventário inicial: X 1.0 instalado")
    stage = ReleaseStage.objects.create(
        release=release,
        position=position,
        title=title,
        target=target,
        executor=executor,
        change=change if environment == "PRODUCTION" else None,
        planned_start=start,
        planned_end=end,
    )
    for item in items:
        StageItem.objects.create(stage=stage, item=item)
    stages.append(str(stage.pk))
    targets.append(str(target.pk))
client = Client()
client.force_login(actor)
print(
    json.dumps(
        {
            "session": client.session.session_key,
            "actor": actor.pk,
            "release": str(release.pk),
            "stages": stages,
            "targets": targets,
            "old": str(old.pk),
            "project": str(project.pk),
            "version": str(new.pk),
            "product": str(product.pk),
            "suffix": suffix,
        }
    )
)
