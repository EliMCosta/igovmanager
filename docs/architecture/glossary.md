# Domain and technical glossary

[Architecture](README.md) · [User stories](user-stories.md) · [Workflows](../workflows/README.md)

| Term | Meaning in GovTIC |
| --- | --- |
| ICT / TIC | Information and communication technology; TIC is retained in institutional terminology and Portuguese translations. |
| PEI | Institutional strategic plan, represented through guiding documents and versioned institutional objectives. |
| PETI | Strategic ICT plan. Distinct from the tactical PDTI in separate-plan cycles. |
| PDTI | Tactical ICT plan. Its strategic revision dependency and validity are validated during the planning lifecycle. |
| Planning cycle | Stable planning identity, scope, formal team, and foundation/plan revision history. |
| Foundation | Versioned preparation, diagnosis, and needs inventory shared by a cycle's plans. |
| Consolidated plan | A strategic/tactical plan kind supported alongside separate PETI/PDTI cycles in the current model. |
| Revision / snapshot | A revision describes versioned source content; a snapshot freezes selected content for a decision, report, or publication. |
| Monitoring period | Execution reporting and decision records separate from changes to approved planning content. |
| PDCA | Plan, Do, Check, Act: planning annexes/commitments, execution authorization, management review, and improvements. |
| PPM | Project portfolio management, including project relationships, planning alignment, costs, and delivery views. |
| BPM / BPMN | Business process management and its modeling notation. Approved process model revisions and operational cycles are separate records. |
| GRC | Governance, risk, and compliance; related domains with separate authority and evidence requirements. |
| SCF | Secure Controls Framework; versioned control catalogs imported and selected into assurance baselines. |
| Baseline | A frozen reference set, such as a compliance control selection or an architecture capture; meaning depends on its domain. |
| IMR | Instrumento de Medição de Resultado: contract result/performance measurement. |
| RTO / RPO | Recovery time objective / recovery point objective. Targets require measured recovery evidence. |
| Capability / role | A capability authorizes an operation; a role groups capabilities. Assignments can be global or unit-scoped. |
| Active unit | A selected context within authorized units; selecting it does not grant permissions. |
| Task pool | Work assigned to an eligible role/capability population and claimed under scope rules. |
| Derived task | A task reconciled from another domain; its source controls protected fields and completion semantics. |
| Topology | Canonical nodes/edges and derived reachability used to describe dependencies and impact. |
| Publication | Editorial review of content leading to an immutable public snapshot, separate from editing the source. |
| Durable job | Database-backed asynchronous work with a lease, attempts, result, retry state, and optional deduplication key. |
| Release | A governed package of versions/stages; distinguish this business domain from deploying a new GovTIC application image. |
| ADR | Architecture decision record: context, accepted decision, consequences, and later supersession. |
| Acceptance environment | Disposable seeded PostgreSQL/LDAP/GLPI/mail/storage stack for integration and browser verification. |

Models and services define precise semantics. Official acronyms, stored enum codes, and user content are preserved even though maintained source documentation is English.

## UI terminology (EN / pt_BR / es)

English source strings were machine-translated and are full of false friends (for example a standalone "Finding" msgid rendered as "Encontrando", the gerund of "to find", instead of the audit noun "Achado"). This table is the reference for the terms most likely to recur across modules; `pt_BR` values follow what the catalog already uses correctly elsewhere for the same concept, `es` values are the natural public-sector Spanish term rather than a literal calque.

| EN | pt_BR | es | Notes |
| --- | --- | --- | --- |
| Finding | Achado | Hallazgo | Compliance/audit finding, not the verb "to find". |
| Overdue | Atrasado | Atrasado | Past its deadline; distinct from "Expired" (Vencido/Vencido), which means no longer valid. |
| Unit | Unidade | Unidad | Organization unit. |
| Process | Processo | Proceso | BPM process. |
| Move | Mover | Mover | Relocate a task, card, or document. |
| Member | Integrante | Integrante | Team or committee member. |
| Fiscal year | Exercício | Ejercicio fiscal | Budget/planning period. |
| Escalation | Escalada | Escalamiento | Raising an item to a higher authority. |
| Procurement | Contratação | Contratación | The public purchasing process, distinct from an individual "Contract". |
| Committed | Empenhado | Comprometido | Budget already committed/encumbered, not "promised". |
| Task pool | Fila de tarefas | Bolsa de tareas | Unclaimed work available to an eligible role/capability population. |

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
