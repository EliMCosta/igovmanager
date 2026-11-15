# Domain and technical glossary

[Architecture](README.md) · [User stories](user-stories.md) · [Workflows](../workflows/README.md)

| Term | Meaning in iGovManager |
| --- | --- |
| ICT / TIC | Information and communication technology; TIC is retained in institutional terminology and Portuguese translations. |
| PEI | Institutional strategic plan ("organizational plan" in the interface), represented through guiding documents and versioned institutional objectives. |
| IT strategic plan | `ICTPlanKind.STRATEGIC`: the multi-year plan whose IT strategic objectives derive from institutional objectives and carry the key results (generated plan codes use `-STRAT`). |
| IT tactical plan | `ICTPlanKind.TACTICAL`: tactical and operational objectives, their goals and actions, and the needs executed under an approved IT strategic plan revision in separate-plan cycles, one per managerial unit (`ICTPlan.unit`, required) with no overlapping validity for the same unit in a cycle (generated codes use `-TACT-<unit>`). Its strategic revision dependency and validity are validated during the planning lifecycle. |
| Tactical objective | `PlanningTacticalObjective`: breaks an IT strategic objective of the linked strategic revision down in an IT tactical (or consolidated) plan; holds KPIs/KRIs, tactical goals, and programs (`programs`, M2M to `work.Program`). |
| Operational objective | `PlanningOperationalObjective`: breaks a tactical objective down; holds operational KPIs, goals, and optionally aligned plan actions, optionally under one of the tactical objective's programs. |
| Planning cycle | Stable planning identity, scope, formal team, and foundation/plan revision history. |
| Foundation | Versioned preparation, diagnosis, and needs inventory shared by a cycle's plans. |
| Demand | `PlanningDemand`: a unit's problem or opportunity in the continuing demand inventory, independent of any cycle. Triage routes it to operation, an improvement, an existing initiative, or plan investment; adopting it into an open campaign creates an ICT need that keeps a link to it (`PlanningNeed.inventory_item`). |
| ICT need | `PlanningNeed`: an item of a cycle's needs inventory, categorized as information, ICT service, infrastructure, hiring, or ICT staff, aligned to institutional objectives, scored, and accepted. A tactical or consolidated plan covers it with an action (ICT staff needs also with a personnel action) or records a disposition. |
| Consolidated plan | A strategic/tactical plan kind supported alongside cycles with separate IT strategic and tactical plans in the current model. |
| Revision / snapshot | A revision describes versioned source content; a snapshot freezes selected content for a decision, report, or publication. |
| KPI | An indicator's standing level (`target_value`, optional `warning_value`): keeps an operation at its level ("run"). Results are MET, WARNING, or MISSED (`governance/performance.py`). |
| KRI | A key risk indicator: an indicator of nature `RISK`, committed like a KPI on tactical objectives. |
| Process execution | `ProcessExecution`: one observed run of a platform workflow (e.g. a guiding document or plan revision) from draft to approval or discard. Observed from audited operations; it never drives the workflow. |
| Activity occurrence | One stay of an execution in a BPMN activity. A return to the same activity is a new attempt. Stay time is elapsed calendar time, not effort. |
| Process event | `ProcessEvent`: an immutable, audit-backed fact of an execution (started, submitted, returned, approved…). Corrections add a new event. |
| Partial history | Coverage of an execution whose start predates collection. It has no known start or cycle time and is excluded from those measures. |
| Operational measure | A figure calculated automatically from process events over the viewer's authorized scope. It is not an approved institutional result until prepared as a measurement and approved. |
| Key result (KR) | A dated target with a reference (baseline) value over the same indicator catalog: changes a level ("change"). Key results exist only on IT strategic objectives, as plan indicator commitments (commitments on tactical and operational objectives are KPIs/KRIs of that level and are always committed); projects support them through the plan actions they are linked to. Plan commitments and institutional indicator targets compute progress from the baseline, a 0–1 score, and pace through `governance/performance.py`, reading approved indicator measurements. |
| Ambition | A KR is COMMITTED (success at 100%) or ASPIRATIONAL (success at 70%, score 0.7). Pace compares progress with the elapsed share of the period. |
| Guardrail | A KPI of the services, products, applications, configuration items, or processes linked to an IT objective, shown beside its KRs so that a KR does not advance by degrading operations. |
| Monitoring period | Execution reporting and decision records separate from changes to approved planning content. |
| PDCA | Plan, Do, Check, Act: planning annexes/commitments, execution authorization, management review, and improvements. |
| Appropriation | `BudgetAppropriation`: credit authorized for one fiscal year and unit; plan budget items fit within it and commitments consume it. Its authorized amount is the initial amount plus `BudgetMovement` records (supplement, reduction, transfer); the initial amount stays editable, and neither an edit nor a movement can leave the authorized amount below what is committed. |
| Commitment, recognized obligation, payment | `FinancialEntry` types `COMMITMENT`, `SETTLEMENT`, `PAYMENT`: reserving credit for a supplier, recognizing what was delivered, and paying it. Each cannot exceed the previous step for the same contract, or supplier and appropriation. |
| Expense without a contract | A `FinancialEntry` with a supplier, description, and appropriation instead of a contract. |
| Accrual month | `FinancialEntry.accrual_period`: the month in which what a recognized obligation pays for was delivered; the basis of the projected accrual budget. |
| Payment term | `GovernanceSettings.payment_term_days`: days between recognition and expected payment in the projected cash flow; forecast accruals move by whole 30-day months, rounded up. |
| Carried-over commitment | A commitment of an earlier fiscal year still unpaid on 1 January of the year shown. |
| PPM | Project portfolio management, including project relationships, planning alignment, costs, and delivery views. |
| BPM / BPMN | Business process management and its modeling notation. Approved process model revisions and operational cycles are separate records. |
| GRC | Governance, risk, and compliance; related domains with separate authority and evidence requirements. |
| SCF | Secure Controls Framework; versioned control catalogs imported and selected into assurance baselines. |
| Baseline | A frozen reference set, such as a compliance control selection or an architecture capture; meaning depends on its domain. |
| IMR | Instrumento de Medição de Resultado: contract result/performance measurement. |
| RTO / RPO | Recovery time objective / recovery point objective. Targets require measured recovery evidence. |
| Capability / role | A capability authorizes an operation; a role groups capabilities. Assignments can be global or unit-scoped. |
| Active unit | A selected context within authorized units; selecting it does not grant permissions. |
| Read inheritance | An assignment at a unit reads that unit and every unit below it. Other actions (create, update, approve, and so on) still need an assignment at the unit itself or a global one. |
| Direction record | Unit-less direction content (guiding documents and institutional objectives, governance bodies, organizational IT objectives and indicators with their measurements, catalog versions) that every reader of its module reads at any unit. Other unit-less records need a global assignment. |
| Task pool | Work assigned to an eligible role/capability population and claimed under scope rules. |
| Derived task | A task reconciled from another domain; its source controls protected fields and completion semantics. |
| Business service | An IT service that directly supports a business process (ITIL sense), cataloged with availability and recovery targets. Business processes are *supported by* it. Not the service the organization delivers to citizens. |
| Public service | A service the organization delivers to society, as published in its Service Charter (Carta de Serviços, Law 13.460/2017). Architecture elements of this kind link to their Charter entry, which stays authoritative, and are *realized by* business processes. Impact therefore flows CI → IT service → business process → public service. |
| Value stream | End-to-end delivery of value to a beneficiary. Following BIZBOK, a value stream is *enabled by* capabilities (`ENABLED_BY`), not composed of processes; `CONTAINS` remains for existing value stream → process links. |
| Managed service | A service an IT process governs or operates (for example change or incident management over it), stored as `ITProcess.managed_services`. Unlike the services a process *uses* (topology `DEPENDS_ON` edges), it is not a dependency: a managed service's outage does not appear as impact on the process. |
| Topology | Canonical nodes/edges and derived reachability used to describe dependencies and impact. |
| Publication | Editorial review of content leading to an immutable public snapshot, separate from editing the source. |
| Durable job | Database-backed asynchronous work with a lease, attempts, result, retry state, and optional deduplication key. |
| Release | A governed package of versions/stages; distinguish this business domain from deploying a new iGovManager application image. |
| ADR | Architecture decision record: context, accepted decision, consequences, and later supersession. |
| Acceptance environment | Disposable seeded PostgreSQL/LDAP/GLPI/mail/storage stack for integration and browser verification. |
| Plan action | A plan commitment aligned to exactly one strategic, tactical or operational objective; executed by projects, standalone activities, routines, or a combination. Goal is optional. |
| Routine | Independent recurring work with a fixed, versioned calendar and explicit activation; can also execute plan actions. |
| Routine occurrence | One immutable nominal date and schedule version, linked to one ordinary task. Completion does not move the calendar. |
| Project template | `ProjectTemplate`: a global project model with settings, charter texts, a WBS schedule (items, durations, dependencies), stakeholders, risks and estimated costs that a new project starts with; maintained under Portfolio → Projects → Project templates with the record-flows permission, or created inactive from a project with Save as template. |
| Task template | `TaskTemplate`: a global task type with its own custom fields and the defaults of tasks created from it (description, acceptance criteria, kind, priority, estimate, checklist); maintained under Tasks → Task templates with the record-flows permission. Usable for any task, routine, process step or Gantt item. |
| Flow type | A kind of record that runs flows on its default process (`work.flow_types`), such as procurement or contract renewal. Registered in code by the module that owns the record; the platform ships a built-in process for each. |
| Flow template | `FlowTemplate`: the steps of a flow type, with durations in working days, predecessors, responsibility and safety margin; configured in Settings. One active default per type. |
| Flow run | `FlowRun`: one execution of a template for one record, with a frozen copy of the steps (`FlowRunStep`), one task per step, a baseline, and a projected end compared with the target date (on track, at risk, late). |
| Latest start | Target date minus the template's critical path and safety margin, in working days of the institutional calendar: the last day to start a flow and still finish on time. |
| Institutional calendar | `CalendarDay`: non-working (or exceptional working) days used by every flow; project calendars are separate. |

Models and services define precise semantics. Official acronyms, stored enum codes, and user content are preserved even though maintained source documentation is English.

## UI terminology (EN / pt_BR / es)

English source strings were machine-translated and are full of false friends (for example a standalone "Finding" msgid rendered as "Encontrando", the gerund of "to find", instead of the audit noun "Achado"). This table is the reference for the terms most likely to recur across modules; `pt_BR` values follow what the catalog already uses correctly elsewhere for the same concept, `es` values are the natural public-sector Spanish term rather than a literal calque.

| EN | pt_BR | es | Notes |
| --- | --- | --- | --- |
| Finding | Achado | Hallazgo | Compliance/audit finding, not the verb "to find". |
| Overdue | Atrasado | Atrasado | Past its deadline; distinct from "Expired" (Vencido/Vencido), which means no longer valid. |
| Due date | Data prevista | Fecha prevista | Planned finish of a task (`due_date`). |
| Deadline | Prazo | Fecha límite | Hard limit of a task (`deadline`); shown next to the due date, so the two terms must stay distinct. |
| Unit | Unidade | Unidad | Organization unit. |
| Process | Processo | Proceso | BPM process. |
| Move | Mover | Mover | Relocate a task, card, or document. |
| Member | Integrante | Integrante | Team or committee member. |
| Fiscal year | Exercício | Ejercicio fiscal | Budget/planning period. |
| Escalation | Escalada | Escalamiento | Raising an item to a higher authority. |
| Procurement | Contratação | Contratación | The public purchasing process, distinct from an individual "Contract". |
| Lot | Lote | Lote | A group of similar or related items within a procurement, judged and awarded together. An awarded lot belongs to one contract; FAILED means no acceptable bid ("fracassado"), DESERTED means no bids ("deserto"). |
| Participating demand | Demanda participante | Demanda participante | A demand from another unit consolidated into a procurement led by another demand. |
| Provisional receipt | Recebimento provisório | Recepción provisional | The recorded delivery of an acquisition item, before its conformity is verified. |
| Definitive acceptance | Recebimento definitivo / aceite | Recepción definitiva / aceptación | Verification that a whole provisional receipt conforms to the contract. |
| Business service | Serviço de negócio | Servicio de negocios | IT service that supports a business process; see above. |
| Public service | Serviço público | Servicio público | Service in the Service Charter (Carta de Serviços). |
| Committed | Empenhado | Comprometido | Budget already committed/encumbered, not "promised". |
| Addendum | Aditivo | Adenda | Bilateral contract modification; can change term and value. |
| Administrative change | Apostilamento | Modificación administrativa | Unilateral record (e.g. price adjustment) that takes effect from a date, has no end date and never changes the term. Stored code `APOSTILLE`. |
| Deduction | Glosa | Deducción | Amount withheld from a period's payment after a performance review; never "glosa" in English source. |
| Task pool | Fila de tarefas | Bolsa de tareas | Unclaimed work available to an eligible role/capability population. |
| Revision | Revisão | Revisión | A plan/document revision (not the generic "Review" action or the `REVIEW` work state). |
| Merge | Fundir / Combinar | Combinar | Consolidate need-triage records into one; not "Blend". |
| Goal | Meta | Meta | A `PlanningGoal`; distinct from a "target date" or KPI/KR target value. |
| Disposition | Encaminhamento | Derivación | The routing decision recorded for a planning need (`PlanningNeedDisposition`). |
| Finding disposition | Destinação | Destino | The handling outcome recorded for a finding (`Finding dispositions` in the UI); not the planning need "Disposition" (Encaminhamento). |
| Risk treatment referral | Encaminhamento de tratamento de risco | Remisión del tratamiento de riesgos | A risk treatment sent to an external body for decision (`RiskTreatmentReferral`). |
| Accepted until | Aceito até | Aceptado hasta | Validity of a risk acceptance; the next review falls on or before it. |
| Finding deadline | Prazo do achado | Plazo del hallazgo | A finding's remediation deadline (`remediation_due_date`); each corrective action has its own "Deadline of this action". |
| Demand | Demanda | Demanda | A `PlanningDemand` of the continuing inventory; never "Need", which is reserved for the ICT need of a cycle. |
| Personnel plan | Plano de gestão de pessoas | Plan de gestión de personas | The personnel actions of a plan revision and their spreadsheet. |
| Retry | Repetir | Reintentar | `BackgroundJob`/`JobStatus.RETRY` state. |
| Failed | Falhou | Fallido | `JobStatus.DEAD`/terminal job or email-delivery failure; distinct in wording from a control's non-conforming result. |
| Domains (SCF) | Domínios | Dominios | `SCFDomain` grouping of controls, not generic form "Fields". |
| Sources (SCF) | Fontes | Fuentes | `SCFReferenceSource` external references, not "Fonts". |
| Assessment | Avaliação | Evaluación | A control, risk or campaign assessment (SCF tests, risk analysis). Supplier and contract performance use "Evaluation". |
| Evaluation | Avaliação | Evaluación | Only supplier and contract performance evaluations. |
| Organizational | Organizacional | Organizacional | Organization-wide items in the interface (organizational program, objectives, plan). "Institutional" stays only inside feature names: institutional calendar, institutional context. |
| SLA | IMR | ANS | A contract's service levels and their measurement; pt_BR keeps its official "IMR", the English interface never shows it. |
| MCR / DSR | MCR / DSR | MCR / DSR | SCF minimum compliance requirements and discretionary security requirements; never "RCM". |
| Audit request | Diligência | Requerimiento de auditoría | An external auditor's formal request for information or evidence; never "diligence". |
| Releases (module) | Versões e implantações | Lanzamientos | Menu item, eyebrow, list heading and breadcrumb of the release module; never "Lançamentos", which belongs to finance ("Lançamentos financeiros"). |
| Release (record) | Implantação | Lanzamiento | One governed release record (`msgctxt "release record"` where the bare word is ambiguous): "Nova implantação", "Itens da implantação", "Etapa da implantação". A version's lifecycle phase is "fase da versão"; release notes are "Notas da versão"; an SCF catalog release is a "Versão do catálogo SCF". |
| Action plan (supplier evaluation) | Plano de ação | Plan de acción | The supplier's improvement measures and their "Prazo do plano de ação"; never "Plano de melhoria". |
| Role | Papel | Rol | Access role. Spanish never uses "papel", "función" or "documento". |
| Manager | Gestor | Gestor | A person or role ("gestor de gobernanza", "gestor de proyecto"); Spanish never "gerente". Built-in role names keep their label ("Administrador de contratos"). |
| Owner | Responsável | Responsable | Never "propietario" or "dueño". |
| Governance | Governança | Gobernanza | Spanish "gobierno" only in "órgano de gobierno" (governing body). |
| Review | Revisão | Revisión | Spanish never "examen". "Post-change review" is "Revisión posterior al cambio". |
| Draft | Rascunho | Borrador | Spanish never "proyecto". |
| Baseline | Linha de base | Línea base | Never "base de referencia". |
| Plain GRC labels | — | — | Compliance and risk screens show a plain label and keep the technical term in its tooltip (`{% term %}`, `GLOSSARY` in `governance/templatetags/igovmanager.py`): Control list (Linha de base), Draft list / List in effect (revisão em preparação / ativa), Obligation · Mandatory / Adopted (MCR / DSR), Responsibilities (RASCI), Assessor / Independent review (1ª / 2ª linha), Related risks (triagem), What will be done (destinação), Correction check (verificação da correção), Reply to the auditor (resposta externa). Add new jargon to `GLOSSARY` instead of a bare label. |
| Plain planning labels | — | — | Planning and procurement screens keep technical acronyms and governance terms in `GLOSSARY` (`{% term %}`): PDTIC, PEI, PCA, DFD, ETP, TR, SRP, LOA, PDCA, TCO (total lifecycle cost across the configurable comparison horizon, including migration/retirement), GUT, Key result, Value stream, Operational handover, and Urgent authorization. |
| Mapping | Mapeamento | Mapeo | SCF, external-system and directory group mappings; Spanish never "cartografía". |
| Monitoring | Acompanhamento | Seguimiento | Plan, contract and execution monitoring; "monitoreo" only for technical service monitoring. |
| Portfolio | Portfólio | Portafolio | Spanish never "cartera". |
| Settings | Configurações | Configuración | Menu item, eyebrows and page titles. |
| Guiding document | Documento direcionador | Documento rector | |
| Audit trail | Trilha de auditoria | Pista de auditoría | Menu item and the help paths that name it. |
| History | Histórico | Historial | A record's history; Spanish never "historia". |
| Item | Item | Elemento | Backlog, release and configuration items; Spanish "artículo" only for acquisition catalog items ("Artículo de adquisición"). |
| Story points | Story points | Puntos de historia | Scrum names (Sprint, Product Backlog, Scrum Master) stay in English. |

To find rename candidates, search msgids by word or regex alongside their current pt_BR translation:

```bash
./.venv/bin/python - <<'EOF'
import re
from babel.messages.pofile import read_po

pattern = re.compile(r"finding", re.IGNORECASE)  # word or regex to search for
with open("locale/pt_BR/LC_MESSAGES/django.po", "rb") as source:
    catalog = read_po(source, abort_invalid=True)
for message in catalog:
    if message.id and isinstance(message.id, str) and pattern.search(message.id):
        print(f"{message.id!r} -> {message.string!r}")
EOF
```

See [Frontend and localization](../development/frontend.md) for the `rename_messages` workflow that acts on candidates found this way.
