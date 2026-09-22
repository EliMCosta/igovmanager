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
