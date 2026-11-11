# Financial permissions and budget exceptions

Contract inspection and budget administration do not authorize ledger writes. Assign the standard financial roles explicitly in each unit:

| Standard role | Purpose |
| --- | --- |
| `BUDGET_MANAGER` — Budget manager | Appropriations and spending projections; no ledger writes |
| `FINANCIAL_EXECUTOR` — Financial executor | Commitments, obligations and their reversals; no payments |
| `PAYMENT_OFFICER` — Payment officer | Payments and payment reversals; no commitments or obligations |

The two financial roles each include the relevant resource's `read`, `create` and `update`, plus `contracts.records.read`, `contracts.inspection.read` and `governance.budget.read`. They do not grant budget administration or contract editing.

Migration `core.0005_standard_financial_roles` adds the roles without assigning them to existing users. It adds two editable incompatibilities: payment officer versus financial executor, and payment officer versus contract inspector. The existing matrix applies to the same person across all units. It preserves customized role metadata and existing rules. Rollback retains the catalog and assignments. Resolve any custom role using either new reserved code before applying the migration.

| Resource | Create/update applies to |
| --- | --- |
| `governance.financial-execution` | Commitments, recognized obligations, adjustments and reversals of commitments/obligations |
| `governance.payments` | Payments and payment reversals |

Each resource has `read`, `create` and `update` permissions. Include its `read` permission in the role. Contract screens also need `contracts.records.read`; finance screens need `governance.budget.read`. Existing roles receive no automatic financial grants. CSV import is open to holders of ledger write permissions and checks the financial permission for each row and unit; budget administration alone does not import. Django admin enforces the same write restrictions. Removing ledger entries remains prohibited.

New contract entries must have a plan budget item, an appropriation, or a nonblank `budget_exception_reason`. Explain the exception and identify the authorizing record. An exception does not bypass balance, year, contract, supplier or approved-monitoring validation. The reason is immutable after recording. A reversal inherits the original reason when one exists; reversing an unallocated historical row requires a reason. Direct expenses retain their appropriation requirement because it determines their organizational scope.

Apply `governance.0008_financial_budget_exception` with the usual migration command. Existing rows receive an empty reason and remain readable; their references and notes remain editable. Do not invent retrospective authorizations. The migration restores ledger/identity guards after schema changes, including reverse migration.

In the Terracap simulation, `FINANCIAL_EXECUTOR` replaces `SIM_EXECUCAO_FINANCEIRA` for Genival and `PAYMENT_OFFICER` replaces `SIM_PAGAMENTO` for Octacilio, both explicitly in DIGTI. These are fictional assignments, not institutional designations. The previous simulation roles remain inactive for traceability.

The matrix compares role identities, not arbitrary permission combinations. Custom roles and edits to standard grants need the institution's access review; combining both financial resources in a custom role is not automatically prohibited. No additional workflow approval is introduced by these defaults.

## Process reference review

`identity-access` (GOVTIC-7.2.1) was reviewed for the standard financial roles. Its existing scoped-assignment task, access/segregation validation and rejection path already represent the two new default incompatibilities. Directory and position synchronization continue to use the same validation. No BPMN transition, actor or approval stage changes; the reviewed source fingerprint is updated. The Terracap-specific `PAYMENT_OFFICER` versus `TI_FISCALIZACAO` rule is local configuration of this same matrix.
