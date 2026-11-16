from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from uuid import UUID

from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Max

from compliance.models import (
    BaselineRevision,
    BaselineState,
    ComplianceProgram,
    ControlCadence,
    ControlTest,
    ExecutionMode,
    ProgramStatus,
    ResponsibilityKind,
)
from compliance.permissions import can_execute_program, can_manage_program, can_review_program
from compliance.services.procedures import approved_procedure, draft_revision
from compliance.services.programs import rebuild_baseline_controls
from compliance.services.workflow import start_campaign
from core.models import (
    AccessRole,
    AuditEvent,
    Capability,
    CapabilityCode,
    OrganizationUnit,
    Position,
    RoleAssignment,
    SegregationRule,
)
from core.permissions import has_action_capability
from core.sod import lock_access_changes
from core.unit_scope import resolve_unit_scope
from work.project_services import lock_graph

PROFILES = ("owner", "reviewer", "coord", "risk")


def read_manifest(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if (
            data["schema_version"] != 1
            or data["scope_unit"] != "COTIN"
            or data["control"]["code"] != "IAC-10"
            or data["control"]["release"] != "2026.3"
            or data["control"]["review_days"] != 90
        ):
            raise ValueError("use o dataset IAC-10 da COTIN para SCF 2026.3 e periodicidade de 90 dias")
        for key, division in zip(PROFILES, ("DISEG", "DIGTI", "DIGTI", "DIRAU"), strict=True):
            row = data["personas"][key]
            if row["division"] != division or row["scope_unit"] != "COTIN":
                raise ValueError(f"lotação ou escopo inválido para {key}")
            codes = row["capabilities"]
            if not isinstance(codes, list) or not codes or not all(isinstance(code, str) for code in codes):
                raise ValueError(f"lista de capacidades inválida para {key}")
            if not isinstance(row["access_role"], str) or not isinstance(row["username"], str):
                raise ValueError(f"papel ou usuário inválido para {key}")
        if len({data["personas"][key]["access_role"] for key in PROFILES}) != len(PROFILES):
            raise ValueError("use um papel distinto para cada função")
        procedures = data["procedures"]
        if not isinstance(procedures, list) or not procedures:
            raise ValueError("informe ao menos um procedimento de teste em procedures")
        for index, procedure in enumerate(procedures):
            for key in ("title", "objective", "steps", "expected"):
                if not isinstance(procedure[key], str) or not procedure[key].strip():
                    raise ValueError(f"preencha procedures[{index}].{key}")
        if len({procedure["title"].strip() for procedure in procedures}) != len(procedures):
            raise ValueError("use um título distinto para cada procedimento")
        for field in (data["program"]["code"], data["program"]["name"], data["campaign"]):
            if not isinstance(field, str) or not field.strip():
                raise ValueError("preencha o código e o nome do programa e o nome da campanha")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise CommandError(f"Dataset inválido ({path}): {exc}") from exc
    return data


def load_people(data, scope):
    people = {}
    lotacoes = resolve_unit_scope(scope).query("unit_id")
    for key in PROFILES:
        row = data["personas"][key]
        user = get_user_model().objects.filter(username=row["username"], is_active=True).first()
        if (
            user is None
            or user.is_superuser
            or getattr(getattr(user, "identity_metadata", None), "technical_account", False)
        ):
            raise CommandError(f"Use o login ativo da conta pessoal de {row['name']} no dataset.")
        if not Position.objects.filter(
            lotacoes, occupant=user, active=True, unit__active=True, unit__code=row["division"]
        ).exists():
            raise CommandError(
                f"Confira a lotação de {user.username} na {row['division']}, vinculada à COTIN."
            )
        people[key] = user
    if len({user.pk for user in people.values()}) != len(PROFILES):
        raise CommandError("Use contas distintas para avaliação, revisão, coordenação e risco.")
    return people


def install_grants(data, people, scope, changes):
    lock_access_changes()
    roles = []
    for key, user in people.items():
        row = data["personas"][key]
        codes = set(row["capabilities"])
        capabilities = list(Capability.objects.filter(pk__in=codes))
        if codes != {cap.pk for cap in capabilities}:
            raise CommandError(f"Há capacidades do papel {row['access_role']} ausentes no catálogo.")
        role, created = AccessRole.objects.get_or_create(
            code=row["access_role"], defaults={"name": f"IAC-10 COTIN · {row['role']}"}
        )
        if created:
            role.capabilities.set(capabilities)
            AuditEvent.append(
                action="settings.role.created", object_type="AccessRole", object_id=role.code, source="SYSTEM"
            )
        elif not role.active or set(role.capabilities.values_list("pk", flat=True)) != codes:
            raise CommandError(
                f"O papel {role.code} existente diverge do dataset. Confira o cadastro de acesso."
            )
        roles.append(role)
        assignment, assigned = RoleAssignment.objects.get_or_create(user=user, role=role, unit=scope)
        if assigned:
            AuditEvent.append(
                action="settings.role-assignment.created",
                object_type="RoleAssignment",
                object_id=str(assignment.pk),
                source="SYSTEM",
            )
        if created or assigned:
            changes.append(f"Concessão {role.code} para {user.username} na COTIN")
    # The four functions stay with distinct people after the load, through the SoD matrix.
    for index, role_a in enumerate(roles):
        for role_b in roles[index + 1 :]:
            low, high = sorted((role_a.pk, role_b.pk))
            rule = SegregationRule.objects.filter(role_a_id=low, role_b_id=high).first()
            if rule is None:
                rule = SegregationRule(
                    role_a_id=low,
                    role_b_id=high,
                    reason="IAC-10 COTIN: avaliação, revisão, coordenação e risco ficam com pessoas distintas.",
                )
                rule.save()
                AuditEvent.append(
                    action="settings.segregation.created",
                    object_type="SegregationRule",
                    object_id=str(rule.pk),
                    source="SYSTEM",
                    after={"role_a": low, "role_b": high, "reason": rule.reason, "active": True},
                )
                changes.append(f"Incompatibilidade {low} × {high}")
            elif not rule.active:
                raise CommandError(
                    f"A incompatibilidade {low} × {high} está inativa. Confira a matriz de segregação."
                )


def verify_grants(people, program, scope):
    owner, reviewer, coord, risk = (people[key] for key in PROFILES)
    scope_id = str(scope.pk)

    def manages_risk(user):
        return has_action_capability(user, CapabilityCode.GOVERNANCE_MANAGE, "update", unit_id=scope_id)

    from compliance.permissions import can_coordinate_findings, can_export_program, can_view_program

    if not (
        can_execute_program(owner, program)
        and can_review_program(reviewer, program, action="approve")
        and can_manage_program(coord, program, action="create")
        and manages_risk(risk)
        and can_view_program(risk, program)
        and can_export_program(owner, program)
        and can_export_program(reviewer, program)
        and can_coordinate_findings(owner, program, action="create")
        and can_coordinate_findings(owner, program, action="execute")
        and can_coordinate_findings(coord, program)
        and has_action_capability(coord, CapabilityCode.GOVERNANCE_MANAGE, "read", unit_id=scope_id)
    ):
        raise CommandError(
            "As concessões efetivas não permitem executar, revisar, abrir campanha e tratar risco."
        )
    if (
        can_manage_program(owner, program, action="create")
        or any(can_execute_program(user, program) for user in (reviewer, coord, risk))
        or any(can_review_program(user, program, action="approve") for user in (owner, coord, risk))
        or any(manages_risk(user) for user in (owner, reviewer, coord))
        or any(can_coordinate_findings(user, program) for user in (owner, reviewer, risk))
    ):
        raise CommandError(
            "As concessões efetivas misturam os papéis validados. Confira os acessos existentes."
        )


def select_baseline(data, scope, people, options, changes):
    if options["linha_base"]:
        return BaselineRevision.objects.select_related("program", "release", "parent_revision").get(
            pk=options["linha_base"],
            program__unit=scope,
            program__code=data["program"]["code"],
        )

    parent = BaselineRevision.objects.select_related("program", "release").get(
        pk=options["revisao_institucional"], state=BaselineState.ACTIVE, program__unit__isnull=True
    )
    if not parent.release.is_builtin or parent.release.version != "2026.3":
        raise CommandError("A revisão institucional precisa usar o SCF 2026.3 embutido.")
    if not parent.controls.filter(control__code="IAC-10").exists():
        raise CommandError("Inclua o IAC-10 pela configuração oficial da linha de base institucional.")
    program, created = ComplianceProgram.objects.get_or_create(
        code=data["program"]["code"],
        unit=scope,
        defaults={"name": data["program"]["name"], "parent": parent.program},
    )
    if program.parent_id != parent.program_id or program.status == ProgramStatus.ARCHIVED:
        raise CommandError("O programa da COTIN está arquivado ou adota outro programa institucional.")
    if created:
        program.full_clean()
        changes.append(f"Programa {program.code}")
    matches = list(
        program.baselines.exclude(state=BaselineState.SUPERSEDED).filter(parent_revision=parent)[:2]
    )
    if len(matches) > 1:
        raise CommandError("Há mais de uma revisão local que adota essa origem. Informe --linha-base.")
    if matches:
        return matches[0]
    revision = (program.baselines.aggregate(last=Max("revision"))["last"] or 0) + 1
    baseline = BaselineRevision(
        program=program,
        release=parent.release,
        parent_revision=parent,
        revision=revision,
        created_by=people["coord"],
    )
    baseline.full_clean()
    baseline.save()
    changes.append(f"Linha de base rascunho {baseline.pk}")
    return baseline


def prepare_item(baseline, people, maturity, changes):
    owner, reviewer = people["owner"], people["reviewer"]
    item = baseline.controls.filter(control__code="IAC-10").first()
    if item is None and baseline.state == BaselineState.DRAFT:
        if not (
            baseline.parent_revision.controls.filter(control__code="IAC-10").exists()
            or baseline.requirements.filter(controls__code="IAC-10").exists()
            or baseline.direct_controls.filter(control__code="IAC-10").exists()
        ):
            raise CommandError("Inclua IAC-10 na origem institucional ou na configuração da linha de base.")
        rebuild_baseline_controls(baseline)
        item = baseline.controls.filter(control__code="IAC-10").first()
        changes.append("Controles da linha de base rascunho materializados a partir das fontes cadastradas")
    if item is None:
        raise CommandError("IAC-10 não consta da linha de base selecionada.")
    target = item.target_maturity if maturity is None else maturity
    if target is None:
        raise CommandError("Informe --maturidade-alvo com o valor aprovado para IAC-10.")
    fields = {
        "owner_id": owner.pk,
        "default_reviewer_id": reviewer.pk,
        "execution_mode": ExecutionMode.LOCAL,
        "cadence": ControlCadence.QUARTERLY,
        "target_maturity": target,
    }
    update = {field: value for field, value in fields.items() if getattr(item, field) != value}
    accountable = item.responsibilities.filter(responsibility=ResponsibilityKind.ACCOUNTABLE).first()
    responsible = item.responsibilities.filter(
        user=owner, responsibility=ResponsibilityKind.RESPONSIBLE
    ).exists()
    if update or not responsible or not accountable or accountable.user_id != owner.pk:
        if baseline.state != BaselineState.DRAFT:
            raise CommandError(
                "A linha de base ativa diverge da configuração solicitada. Use uma revisão de rascunho."
            )
        for field, value in update.items():
            setattr(item, field, value)
        item.save()
        if accountable and accountable.user_id != owner.pk:
            accountable.user = owner
            accountable.full_clean()
            accountable.save(update_fields=["user"])
        changes.append("IAC-10 configurado com execução local e revisão independente")
    return item


def prepare_procedures(data, item, people, changes):
    """One control test per dataset procedure; the control may have one or more."""
    return [prepare_procedure(procedure, item, people, changes) for procedure in data["procedures"]]


def prepare_procedure(procedure, item, people, changes):
    content = {
        "name": procedure["title"],
        "objective": procedure["objective"],
        "procedure": procedure["steps"],
        "expected_result": procedure["expected"],
    }
    tests = list(item.tests.filter(name=content["name"])[:2])
    if len(tests) > 1:
        raise CommandError(f"Há mais de um procedimento com o título {content['name']!r}.")
    if tests:
        test = tests[0]
        if not test.active or test.default_executor_id != people["owner"].pk:
            raise CommandError("Confira a atividade e o avaliador do procedimento cadastrado.")
    else:
        test = ControlTest(program_control=item, default_executor=people["owner"], **content)
        test.full_clean()
        test.save()
        changes.append(f"Procedimento criado {test.pk}")
    approved = approved_procedure(test)
    if approved and all(getattr(approved, key) == value for key, value in content.items()):
        return "APPROVED"
    pending = list(test.revisions.filter(state__in=["DRAFT", "RETURNED", "REVIEW"])[:2])
    if pending:
        revision = pending[0]
        if (
            len(pending) != 1
            or revision.author_id != people["coord"].pk
            or any(getattr(revision, key) != value for key, value in content.items())
        ):
            raise CommandError("Já há uma revisão em andamento diferente da carga. Confira o procedimento.")
        return revision.state
    if approved:
        raise CommandError(
            "O conteúdo aprovado diverge do dataset. Abra uma revisão explícita do procedimento."
        )
    revision = draft_revision(test, people["coord"], **content)
    changes.append(f"Revisão de procedimento em rascunho {revision.pk}")
    return revision.state


def open_campaign(data, baseline, item, procedure_states, people, options, changes):
    program = baseline.program
    name = options["campanha"] or data["campaign"]
    if baseline.state != BaselineState.ACTIVE or program.current_baseline_id != baseline.pk:
        raise CommandError("Ative a linha de base pelas etapas normais antes de abrir a campanha.")
    if any(state != "APPROVED" for state in procedure_states):
        reviewer = data["personas"]["reviewer"]["name"]
        raise CommandError(
            f"Envie o procedimento para {reviewer} e conclua a revisão antes de abrir a campanha."
        )
    campaigns = list(program.campaigns.filter(name=name)[:2])
    if campaigns:
        campaign = campaigns[0]
        matches = campaign.assessments.filter(
            program_control=item, executor=people["owner"], reviewer=people["reviewer"]
        )
        if (
            len(campaigns) != 1
            or campaign.baseline_id != baseline.pk
            or not matches.exists()
            or campaign.assessments.exclude(program_control=item).exists()
            or campaign.starts_on != options["inicio"]
            or campaign.due_date != options["prazo"]
        ):
            raise CommandError(
                "A campanha existente diverge do escopo, do período ou dos responsáveis informados."
            )
        return campaign
    campaign = start_campaign(
        program=program,
        name=name,
        starts_on=options["inicio"],
        due_date=options["prazo"],
        actor=people["coord"],
        reviewer=people["reviewer"],
        controls=[item],
    )
    changes.append(f"Campanha aberta para IAC-10 {campaign.pk}")
    return campaign


class Command(BaseCommand):
    help = "Prepara o IAC-10 e os acessos validados da COTIN. Sem --aplicar, simula e reverte a carga."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dataset",
            type=Path,
            default=Path(__file__).resolve().parents[2] / "cotin_iac10.json",
        )
        target = parser.add_mutually_exclusive_group(required=True)
        target.add_argument("--linha-base", type=UUID, help="UUID da linha de base local a configurar.")
        target.add_argument(
            "--revisao-institucional", type=UUID, help="UUID da revisão institucional ativa a adotar."
        )
        parser.add_argument("--maturidade-alvo", type=int, choices=range(6))
        parser.add_argument("--aplicar", action="store_true", help="Persiste a carga após a validação.")
        parser.add_argument(
            "--abrir-campanha", action="store_true", help="Abre campanha com o IAC-10 após aprovação."
        )
        parser.add_argument("--campanha", help="Nome da campanha para a etapa de abertura.")
        parser.add_argument("--inicio", type=date.fromisoformat)
        parser.add_argument("--prazo", type=date.fromisoformat)

    def handle(self, *args, **options):
        if options["abrir_campanha"]:
            if not options["linha_base"] or not options["inicio"] or not options["prazo"]:
                raise CommandError("Para abrir a campanha, informe --linha-base, --inicio e --prazo.")
        elif any(options[field] for field in ("inicio", "prazo", "campanha")):
            raise CommandError("Use --inicio, --prazo e --campanha com --abrir-campanha.")

        data = read_manifest(options["dataset"])
        changes = []
        try:
            with transaction.atomic():
                lock_graph()
                scope = OrganizationUnit.objects.get(code=data["scope_unit"], active=True)
                people = load_people(data, scope)
                install_grants(data, people, scope, changes)
                baseline = select_baseline(data, scope, people, options, changes)
                if (
                    baseline.program.status == ProgramStatus.ARCHIVED
                    or baseline.state == BaselineState.SUPERSEDED
                    or not baseline.release.is_builtin
                    or baseline.release.version != "2026.3"
                ):
                    raise CommandError("Use linha de base local do SCF 2026.3 em programa vigente.")
                baseline.full_clean()
                verify_grants(people, baseline.program, scope)
                item = prepare_item(baseline, people, options["maturidade_alvo"], changes)
                states = prepare_procedures(data, item, people, changes)
                campaign = None
                if options["abrir_campanha"]:
                    campaign = open_campaign(data, baseline, item, states, people, options, changes)
                if options["aplicar"] and changes:
                    AuditEvent.append(
                        action="COTIN_IAC10_LOAD",
                        object_type=baseline._meta.label_lower,
                        object_id=str(baseline.pk),
                        source="SYSTEM",
                        metadata={"alteracoes": changes},
                    )
                if not options["aplicar"]:
                    transaction.set_rollback(True)
        except ObjectDoesNotExist as exc:
            raise CommandError("Confira a unidade COTIN e os UUIDs das revisões informadas.") from exc
        except (ValidationError, PermissionDenied) as exc:
            raise CommandError(
                "; ".join(getattr(exc, "messages", None) or [str(exc) or "Ação sem permissão."])
            ) from exc

        status = "APLICADO" if options["aplicar"] else "SIMULAÇÃO REVERTIDA"
        self.stdout.write(
            f"{status} | linha de base {baseline.pk} | IAC-10 {item.pk} | procedimentos {', '.join(states)}"
        )
        if campaign:
            self.stdout.write(f"Campanha {campaign.name} | {campaign.pk}")
        self.stdout.write("\n".join(changes) if changes else "Configuração já presente.")
