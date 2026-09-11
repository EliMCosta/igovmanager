"""Read models for the planning workspace; writes remain in domain services."""

from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from core.models import CapabilityCode
from core.permissions import scope_queryset
from governance import models as m
from governance.forms import FIELD_LABELS
from governance.services import planning as domain

TABS = (
    ("overview", "Visão geral"),
    ("preparation", "Preparação"),
    ("needs", "Necessidades"),
    ("plan", "Plano"),
    ("execution", "Acompanhamento"),
    ("versions", "Histórico e publicação"),
)
SECTIONS = (
    ("strategy", "Estratégia"),
    ("actions", "Metas e ações"),
    ("resources", "Recursos e riscos"),
    ("approvals", "Revisar e submeter"),
)


def suggest_content_defaults(form, parent, actor):
    """Prepare reviewable defaults only for a new, unsubmitted planning record."""
    if form.is_bound or not form.instance._state.adding:
        return
    cycle = parent.cycle if isinstance(parent, m.PlanningFoundationRevision) else parent.plan.cycle

    def suggest(name, value, explanation):
        if name not in form.fields or value is None or form.initial.get(name) not in (None, ""):
            return
        form.initial[name] = value
        field = form.fields[name]
        field.help_text = f"{field.help_text} {explanation} Revise antes de salvar.".strip()

    context = None
    for name in ("document_revision", "strategic_objective", "goal", "action"):
        field = form.fields.get(name)
        if field is None:
            continue
        choices = field.queryset
        if hasattr(choices.model, "visibility") and not domain.can_view_cycle(actor, cycle, restricted=True):
            choices = choices.exclude(visibility=m.PlanningVisibility.RESTRICTED)
        selected = form.initial.get(name)
        if selected:
            # URL context must pass the same scope validation as a submitted choice.
            try:
                candidate = field.clean(selected)
            except ValidationError:
                form.initial.pop(name, None)
                continue
            if not choices.filter(pk=candidate.pk).exists():
                form.initial.pop(name, None)
                continue
        elif field.required:
            candidates = list(choices[:2])
            candidate = candidates[0] if len(candidates) == 1 else None
            if candidate:
                suggest(name, candidate.pk, "Única opção disponível neste contexto.")
        else:
            candidate = None
        if name in ("strategic_objective", "goal", "action"):
            context = candidate

    if isinstance(form.instance, m.PlanningGoal) and context is not None:
        deadline = min(context.target_date, parent.end_date)
        if deadline >= parent.start_date:
            suggest("target_date", deadline, "Prazo sugerido a partir do objetivo e da vigência do plano.")
    elif isinstance(form.instance, m.PlanningAction) and context is not None:
        suggest("planned_start", parent.start_date, "Início sugerido a partir da vigência do plano.")
        suggest("planned_end", context.target_date, "Prazo sugerido a partir da meta.")
    elif isinstance(form.instance, m.PlanningMilestone) and context is not None:
        suggest("due_date", context.planned_end, "Prazo sugerido a partir da ação.")
    if context is not None and "owner" in form.fields and context.owner.is_active:
        suggest("owner", context.owner_id, "Responsável sugerido a partir do vínculo selecionado.")


GROUPS = {
    "preparation": (
        ("referencia", m.PlanningReferenceDocument, "Referências"),
        ("principio", m.PlanningPrinciple, "Princípios e diretrizes"),
        ("secao-base", m.PlanningFoundationSection, "Seções complementares"),
    ),
    "needs": (
        ("swot", m.PlanningSWOTItem, "Análise SWOT"),
        ("secao-base", m.PlanningFoundationSection, "Seções do diagnóstico"),
    ),
    "strategy": (
        ("tema", m.PlanningStrategicTheme, "Temas"),
        ("secao-plano", m.PlanningPlanSection, "Textos complementares"),
    ),
    "actions": (
        ("anexo", m.PlanningAnnex, "Anexos temáticos"),
        ("proposta-melhoria", m.PlanningImprovementProposal, "Propostas de melhoria recebidas"),
        ("compromisso", m.PlanningManagementCommitment, "Compromissos de controles e continuidade"),
        ("meta", m.PlanningGoal, "Metas"),
        ("acao", m.PlanningAction, "Ações"),
        ("marco", m.PlanningMilestone, "Marcos"),
    ),
    "resources": (
        ("pessoal", m.PlanningPersonnelAction, "Pessoal"),
        ("orcamento", m.PlanningBudgetItem, "Orçamento"),
        ("risco", m.PlanningRisk, "Riscos"),
        ("fator-critico", m.PlanningCriticalSuccessFactor, "Fatores críticos de sucesso"),
    ),
}


def cycle_url(cycle, tab="overview", *, revision=None, section=None, foundation=None):
    params = {"tab": tab}
    if revision:
        params["revision"] = str(getattr(revision, "pk", revision))
    if foundation:
        params["foundation"] = str(getattr(foundation, "pk", foundation))
    if section:
        params["section"] = section
    return (
        reverse("management:planning-cycle-detail", args=[getattr(cycle, "pk", cycle)])
        + "?"
        + urlencode(params)
    )


def visible(queryset, user, cycle):
    return domain._visible(
        queryset, public=False, restricted=domain.can_view_cycle(user, cycle, restricted=True)
    )


def managers(user, cycle):
    try:
        domain.ensure_cycle_manager(user, cycle)
        return True
    except PermissionDenied:
        return False


def recorders(user, cycle, body):
    result = []
    candidates = (
        get_user_model()
        .objects.filter(is_active=True)
        .filter(Q(pk__in=body.members.values("pk")) | Q(pk=body.chair_id))
    )
    for candidate in candidates:
        try:
            domain._validate_decision_recorder(candidate, user, cycle, body)
        except ValidationError:
            continue
        result.append(candidate)
    return result


def editable_foundation(foundation, phase):
    if not foundation:
        return False
    states = (
        {"PREPARATION_DRAFT", "PREPARATION_RETURNED"}
        if phase == "preparation"
        else {"DIAGNOSIS_DRAFT", "INVENTORY_RETURNED"}
    )
    return foundation.state in states


def related_items(item, field, user, cycle):
    queryset = getattr(item, field).all()
    names = {f.name for f in queryset.model._meta.fields}
    if "visibility" in names:
        queryset = visible(queryset, user, cycle)
    if "unit" in names:
        queryset = scope_queryset(queryset, user)
    return queryset


def relation_links(item, user, cycle):
    links = []
    names = {f.name for f in item._meta.many_to_many}
    for field, route in (
        ("services", "service-detail"),
        ("products", "product-detail"),
        ("applications", "application-detail"),
        ("configuration_items", "configuration-item-detail"),
        ("processes", "process-detail"),
        ("contracts", "contract-detail"),
        ("governance_risks", "risk-detail"),
        ("linked_indicators", "indicator-detail"),
    ):
        if field in names:
            links.extend(
                (str(target), reverse("management:" + route, args=[target.pk]))
                for target in related_items(item, field, user, cycle)
            )
    return links


def content_groups(key, parent, user, cycle, editable):
    result = []
    if not parent:
        return result
    for kind, model, title in GROUPS.get(key, ()):
        if isinstance(parent, m.ICTPlanRevision):
            if parent.plan.kind == "PETI" and key in {"actions", "resources"}:
                continue
            if parent.plan.kind == "PDTI" and kind == "tema":
                continue
        field = "foundation" if key in {"preparation", "needs"} else "plan_revision"
        rows = []
        items = model.objects.filter(**{field: parent})
        if kind == "compromisso" and not domain.can_view_cycle(user, cycle, restricted=True):
            items = items.exclude(action__visibility="RESTRICTED").exclude(
                action__annex__visibility="RESTRICTED"
            )
        if kind == "secao-base":
            items = (
                items.filter(template_section__phase="DIAGNOSIS")
                if key == "needs"
                else items.exclude(template_section__phase="DIAGNOSIS")
            )
        for item in visible(items, user, cycle):
            values = []
            excluded = {
                "id",
                "created_at",
                "updated_at",
                "sort_order",
                "visibility",
                "foundation",
                "plan_revision",
                "predecessor_action",
                "code",
                "title",
            }
            for f in item._meta.fields:
                if f.name in excluded:
                    continue
                value = getattr(
                    item, "get_" + f.name + "_display", lambda field=f, obj=item: getattr(obj, field.name)
                )()
                if f.is_relation and value is not None:
                    allowed = f.related_model.objects.filter(pk=value.pk)
                    related_fields = {field.name for field in f.related_model._meta.fields}
                    if "visibility" in related_fields:
                        allowed = visible(allowed, user, cycle)
                    if "unit" in related_fields:
                        allowed = scope_queryset(allowed, user)
                    if not allowed.exists():
                        continue
                if value is not None and value != "":
                    values.append((FIELD_LABELS.get(f.name, str(f.verbose_name).capitalize()), str(value)))
            for f in item._meta.many_to_many:
                values.append(
                    (
                        FIELD_LABELS.get(f.name, str(f.verbose_name).capitalize()),
                        ", ".join(str(x) for x in related_items(item, f.name, user, cycle)) or "—",
                    )
                )
            rows.append(
                {
                    "item": item,
                    "title": getattr(item, "title", None)
                    or getattr(item, "category", None)
                    or getattr(item, "code", None)
                    or str(item),
                    "values": values,
                    "links": relation_links(item, user, cycle),
                    "linked_risk_visible": bool(
                        kind == "risco"
                        and item.linked_risk_id
                        and scope_queryset(
                            m.GovernanceRisk.objects.filter(pk=item.linked_risk_id), user
                        ).exists()
                    ),
                }
            )
        result.append(
            {
                "kind": kind,
                "title": title,
                "rows": rows,
                "parent": parent,
                "editable": editable,
                "creatable": kind != "proposta-melhoria",
                "deletable": kind != "proposta-melhoria",
                "query": "?phase=diagnosis" if kind == "secao-base" and key == "needs" else "",
            }
        )
    return result


def workspace(request, cycle):
    user = request.user
    can_manage = managers(user, cycle)
    plans = list(cycle.plans.select_related("current_revision"))
    from work.ppm_services import visible as visible_management_records

    portfolios = {
        obj.planning_plan_id: obj
        for obj in visible_management_records(user, "portfolio").filter(planning_plan__cycle=cycle)
    }
    revisions = list(
        m.ICTPlanRevision.objects.filter(plan__cycle=cycle)
        .select_related("plan", "foundation", "strategic_plan_revision")
        .order_by("-revision", "plan__kind")
    )
    for plan in plans:
        plan.visible_portfolio = portfolios.get(plan.pk)
        plan.has_open_revision = any(
            r.plan_id == plan.pk and r.state in {"DRAFT", "RETURNED", "REVIEW"} for r in revisions
        )
    selected_id = request.GET.get("revision")
    revision = next((r for r in revisions if str(r.pk) == selected_id), None)
    if selected_id and revision is None:
        from django.http import Http404

        raise Http404("Revisão inexistente neste ciclo.")
    if revision is None:
        revision = next((r for r in revisions if r.state in {"DRAFT", "RETURNED", "REVIEW"}), None)
        revision = revision or next((p.current_revision for p in plans if p.current_revision_id), None)
    if revision:
        revision.plan.visible_portfolio = portfolios.get(revision.plan_id)
    foundations = list(cycle.foundation_revisions.all())
    foundation_id = request.GET.get("foundation")
    pending_foundation = next((f for f in foundations if f.state != "READY"), None)
    if (
        not selected_id
        and not foundation_id
        and pending_foundation
        and not any(r.state in {"DRAFT", "RETURNED", "REVIEW"} for r in revisions)
    ):
        revision = None
    foundation = (
        revision.foundation
        if revision and (revision.foundation_id or selected_id)
        else next((f for f in foundations if f.state != "READY"), cycle.current_foundation)
    )
    if foundation_id:
        foundation = next((f for f in foundations if str(f.pk) == foundation_id), None)
        if foundation is None:
            from django.http import Http404

            raise Http404
        if revision and revision.foundation_id != foundation.pk:
            revision = None
    if not foundation or foundation.state in {
        "PREPARATION_DRAFT",
        "PREPARATION_RETURNED",
        "PREPARATION_REVIEW",
    }:
        current_phase = "preparation"
    elif foundation.state in {"DIAGNOSIS_DRAFT", "INVENTORY_RETURNED", "INVENTORY_REVIEW"}:
        current_phase = "needs"
    elif revision and revision.state == "APPROVED":
        current_phase = "execution"
    else:
        current_phase = "plan"
    tab = request.GET.get("tab", current_phase)
    if tab not in dict(TABS):
        tab = "overview"
    section = request.GET.get("section", "strategy")
    if section not in dict(SECTIONS):
        section = "strategy"

    def url(t=tab, sec=None):
        return cycle_url(
            cycle, t, revision=revision, section=sec, foundation=foundation if not revision else None
        )

    editable = bool(can_manage and revision and revision.state in {"DRAFT", "RETURNED"})
    campaign = getattr(foundation, "need_campaign", None) if foundation else None
    needs = (
        list(
            visible(
                campaign.needs.select_related("unit", "requester").prefetch_related(
                    "institutional_alignments__institutional_objective_version", "scores__criterion"
                ),
                user,
                cycle,
            )
        )
        if campaign
        else []
    )
    criteria = list(visible(foundation.priority_criteria.all(), user, cycle)) if foundation else []
    for need in needs:
        need.ui_can_edit = False
        need.ui_can_align = False
        try:
            domain.ensure_need_alignment_editor(user, need)
            need.ui_can_align = True
        except (PermissionDenied, ValidationError):
            pass
        if need.requester_id == user.pk and need.state in {"DRAFT", "RETURNED"}:
            try:
                domain.ensure_need_campaign_collecting(campaign, need=need)
                domain.ensure_need_contributor(user, campaign, need.unit)
                need.ui_can_edit = True
            except (PermissionDenied, ValidationError):
                pass
        scores = {score.criterion_id: score for score in need.scores.all()}
        need.ui_scores = [(criterion, scores.get(criterion.pk)) for criterion in criteria]
        need.ui_links = relation_links(need, user, cycle)
        need.ui_alignments = visible(need.institutional_alignments.all(), user, cycle)
    issues = (
        domain.plan_content_issues(revision)
        if can_manage and revision and revision.foundation_id and revision.state in {"DRAFT", "RETURNED"}
        else []
    )
    objectives = (
        list(
            visible(
                m.ICTStrategicObjectiveVersion.objects.filter(
                    plan_revision=revision.strategic_plan_revision or revision
                ).prefetch_related("institutional_alignments__institutional_objective_version"),
                user,
                cycle,
            )
        )
        if revision
        else []
    )
    indicators = (
        list(visible(domain.applicable_indicator_commitments(revision), user, cycle)) if revision else []
    )
    for objective in objectives:
        objective.ui_links = relation_links(objective, user, cycle)
        objective.ui_alignments = visible(objective.institutional_alignments.all(), user, cycle)
        objective.ui_goals = list(
            visible(
                m.PlanningGoal.objects.filter(plan_revision=revision, strategic_objective=objective),
                user,
                cycle,
            )
        )
        for goal in objective.ui_goals:
            goal.ui_actions = list(visible(goal.actions.prefetch_related("needs"), user, cycle))
            for action in goal.ui_actions:
                action.ui_needs = related_items(action, "needs", user, cycle)
    dispositions = (
        {d.need_id: d for d in m.PlanningNeedDisposition.objects.filter(plan_revision=revision)}
        if revision
        else {}
    )
    disposition_rows = [
        {"need": n, "decision": dispositions.get(n.pk)} for n in needs if n.state == "ACCEPTED"
    ]
    preparation_editable = can_manage and editable_foundation(foundation, "preparation")
    diagnosis_editable = can_manage and editable_foundation(foundation, "needs")
    groups = (
        content_groups(
            tab, foundation, user, cycle, preparation_editable if tab == "preparation" else diagnosis_editable
        )
        if tab in {"preparation", "needs"}
        else content_groups(section, revision, user, cycle, editable)
        if tab == "plan"
        else []
    )
    foundation_issues = []
    if preparation_editable:
        foundation_issues = domain.preparation_issues(foundation)
    elif diagnosis_editable:
        foundation_issues = domain.inventory_issues(foundation)
    foundation_decisions = list(foundation.decisions.all()) if foundation else []
    can_create_need = bool(
        campaign
        and campaign.state == "OPEN"
        and campaign.starts_on <= timezone.localdate() <= campaign.ends_on
        and domain.need_contributor_units(user, campaign).exists()
    )
    prep_recorders = recorders(user, cycle, cycle.preparation_body) if can_manage else []
    inventory_recorders = recorders(user, cycle, cycle.inventory_body) if can_manage else []
    final_recorders = recorders(user, cycle, cycle.final_body) if can_manage else []
    from governance.services.publication import scoped_publications

    publications = scoped_publications(user).filter(
        resource_type="PLAN", resource_id__in=[p.pk for p in plans]
    )
    issue_links = []
    for message in issues:
        target = "approvals"
        if any(word in message for word in ("necessidade", "meta", "ação", "destinação", "PDTI")):
            target = "actions"
        if any(
            word in message for word in ("pessoal", "orçamento", "orçamentário", "riscos", "fatores críticos")
        ):
            target = "resources"
        if any(word in message for word in ("OETIC", "indicador", "alinhamento")):
            target = "strategy"
        destination = url("preparation") if "institucional vigente" in message else url("plan", target)
        issue_links.append((message, destination))
    overview_pending = [
        {"message": message, "owner": cycle.owner, "url": destination} for message, destination in issue_links
    ]
    overview_pending.extend(
        {
            "message": message,
            "owner": cycle.owner,
            "url": url("preparation" if preparation_editable else "needs"),
        }
        for message in foundation_issues
    )
    if campaign and campaign.state in {"OPEN", "CLOSED"}:
        for need in needs:
            if need.state in {"SUBMITTED", "RETURNED"}:
                overview_pending.append(
                    {
                        "message": f"{need.code}: "
                        + (
                            "concluir triagem e alinhamento"
                            if need.state == "SUBMITTED"
                            else "corrigir e reenviar necessidade"
                        ),
                        "owner": cycle.owner if need.state == "SUBMITTED" else need.requester,
                        "url": url("needs") + f"#need-{need.pk}",
                    }
                )
    gate_recorders = (
        prep_recorders
        if preparation_editable
        else inventory_recorders
        if diagnosis_editable
        else final_recorders
        if editable
        else None
    )
    if can_manage and gate_recorders is not None and not gate_recorders:
        overview_pending.append(
            {
                "message": "Configurar um responsável elegível para registrar a decisão; submetente e registrador devem ser pessoas diferentes.",
                "owner": "Administração de acessos e colegiado",
                "url": url(
                    "preparation" if preparation_editable else "needs" if diagnosis_editable else "plan",
                    "approvals",
                ),
            }
        )
    pending_periods = (
        revision.monitoring_periods.filter(
            state__in=["OPEN", "RETURNED", "REVIEW"], period_start__lte=timezone.localdate()
        ).order_by("due_date")
        if revision
        else []
    )
    sources = (
        list(
            visible(
                m.PlanningGuidingDocument.objects.filter(foundation=foundation).select_related(
                    "document_revision__document"
                ),
                user,
                cycle,
            )
        )
        if foundation
        else []
    )
    for source in sources:
        source.ui_stale = (
            source.document_revision.document.current_revision_id != source.document_revision_id
            or bool(
                source.document_revision.effective_to
                and source.document_revision.effective_to < timezone.localdate()
            )
        )
        source.ui_affected_objectives = [
            objective
            for objective in objectives
            if any(
                a.institutional_objective_version.document_revision_id == source.document_revision_id
                for a in objective.institutional_alignments.all()
            )
        ]
    return {
        "overview_pending": overview_pending,
        "pending_periods": pending_periods,
        "publications": publications,
        "issue_links": issue_links,
        "cycle": cycle,
        "foundation": foundation,
        "foundations": foundations,
        "revision": revision,
        "revisions": revisions,
        "plans": plans,
        "tab": tab,
        "current_phase": current_phase,
        "section": section,
        "phase_links": [(k, label, url(k)) for k, label in TABS],
        "section_links": [(k, label, url("plan", k)) for k, label in SECTIONS],
        "can_manage": can_manage,
        "editable": editable,
        "preparation_editable": preparation_editable,
        "diagnosis_editable": diagnosis_editable,
        "triage_actions": (("return", "Devolver"), ("reject", "Rejeitar"), ("merge", "Fundir")),
        "campaign": campaign,
        "needs": needs,
        "criteria": criteria,
        "can_create_need": can_create_need,
        "groups": groups,
        "issues": issues,
        "objectives": objectives,
        "indicators": indicators,
        "disposition_rows": disposition_rows,
        "team_members": visible(
            cycle.team_memberships.filter(active=True).select_related("user", "unit"), user, cycle
        ),
        "guiding_documents": sources,
        "foundation_issues": foundation_issues,
        "foundation_decisions": foundation_decisions,
        "prep_recorders": prep_recorders,
        "inventory_recorders": inventory_recorders,
        "final_recorders": final_recorders,
        "can_approve": domain._has_cycle_capability(user, cycle, CapabilityCode.PLANNING_APPROVE),
        "can_publish": domain._has_cycle_capability(
            user,
            cycle,
            CapabilityCode.PUBLICATIONS_PREPARE,
            action="publish",
        ),
        "plan_url": url("plan", "approvals"),
        "needs_url": url("needs"),
        "preparation_url": url("preparation"),
        "can_view_restricted": domain.can_view_cycle(user, cycle, restricted=True),
    }


def monitoring_targets(period, kind, user, *, editable_only=False):
    revision = period.plan_revision
    cycle = revision.plan.cycle
    models = {
        "objective": m.ICTStrategicObjectiveVersion,
        "action": m.PlanningAction,
        "budget": m.PlanningBudgetItem,
        "risk": m.PlanningRisk,
    }
    queryset = (
        domain.applicable_indicator_commitments(revision)
        if kind == "indicator"
        else models[kind].objects.filter(plan_revision=revision)
    )
    queryset = visible(queryset, user, cycle)
    if editable_only:
        ids = [
            item.pk
            for item in queryset
            if domain.can_update_monitoring_item(user, cycle, owner_id=monitoring_owner(item, kind))
        ]
        queryset = queryset.filter(pk__in=ids)
    return queryset


def monitoring_owner(item, kind):
    if kind == "indicator":
        return item.indicator.owner_id
    if kind == "budget":
        return item.action.owner_id if item.action_id else item.plan_revision.plan.cycle.owner_id
    return item.owner_id


def monitoring_workspace(period, user, *, mine=False):
    from work.planning import project_references

    cycle = period.plan_revision.plan.cycle
    groups = []
    for kind, label, relation, field in (
        ("objective", "Objetivos", "objective_updates", "objective_version"),
        ("action", "Ações", "action_updates", "action"),
        ("indicator", "Indicadores", "indicator_measurements", "commitment"),
        ("budget", "Orçamento", "budget_updates", "budget_item"),
        ("risk", "Riscos", "risk_updates", "risk"),
    ):
        updates = {getattr(x, field + "_id"): x for x in getattr(period, relation).all()}
        previous_period = (
            period.plan_revision.monitoring_periods.filter(state="APPROVED", period_end__lt=period.period_end)
            .order_by("-period_end")
            .first()
        )
        approved_updates = (
            {getattr(x, field + "_id"): x for x in getattr(previous_period, relation).all()}
            if previous_period
            else {}
        )
        rows = []
        for item in monitoring_targets(period, kind, user):
            update = updates.get(item.pk)
            owner_id = monitoring_owner(item, kind)
            editable = period.state in {"OPEN", "RETURNED"} and domain.can_update_monitoring_item(
                user, cycle, owner_id=owner_id
            )
            if mine and (owner_id != user.pk or update):
                continue
            url = (
                reverse("management:planning-monitoring-update-edit", args=[period.pk, kind, update.pk])
                if update
                else reverse("management:planning-monitoring-update-create", args=[period.pk, kind])
                + "?target="
                + str(item.pk)
            )
            if mine:
                url += ("&" if "?" in url else "?") + "mine=1"
            rows.append(
                {
                    "item": item,
                    "title": (
                        f"{getattr(item, 'code', '')} — {getattr(item, 'title', '')}"
                        if hasattr(item, "title")
                        else f"{item.category} · {item.fiscal_year}"
                        if kind == "budget"
                        else str(item)
                    ),
                    "owner": get_user_model().objects.filter(pk=owner_id).first(),
                    "update": update,
                    "official": update if period.state == "APPROVED" else approved_updates.get(item.pk),
                    "editable": editable,
                    "url": url,
                    "projects": project_references(item, user) if kind == "action" else [],
                }
            )
        groups.append(
            {
                "kind": kind,
                "title": label,
                "required": kind in {"objective", "action", "indicator"},
                "rows": rows,
            }
        )
    can_monitor = False
    try:
        domain.ensure_cycle_monitor(user, cycle)
        can_monitor = True
    except PermissionDenied:
        pass
    return {
        "period": period,
        "monitoring_groups": groups,
        "mine": mine,
        "can_monitor": can_monitor,
        "can_view_restricted": domain.can_view_cycle(user, cycle, restricted=True),
        "can_approve": domain._has_cycle_capability(user, cycle, CapabilityCode.PLANNING_APPROVE),
        "recorders": recorders(user, cycle, cycle.final_body) if can_monitor else [],
        "navigation_period_label": f"{period.period_start:%m/%Y}–{period.period_end:%m/%Y}",
        "back_url": cycle_url(cycle, "execution", revision=period.plan_revision),
    }


def planning_form_sections(form):
    optional_names = {
        "services",
        "products",
        "applications",
        "configuration_items",
        "processes",
        "contracts",
        "governance_risks",
        "linked_indicators",
        "linked_risk",
        "theme",
        "sort_order",
        "funding_source",
        "notes",
        "terms_and_abbreviations",
    }
    main, optional = [], []
    for field in form:
        (optional if field.name in optional_names and not field.field.required else main).append(field)
    result = [{"title": "Dados principais", "fields": main, "secondary": False}]
    if optional:
        result.append(
            {"title": "Vínculos e informações complementares", "fields": optional, "secondary": True}
        )
    return result
