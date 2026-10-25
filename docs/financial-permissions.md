# Financial permissions and budget exceptions

Contract inspection and budget administration no longer authorize ledger writes. Assign the new permissions explicitly in each unit:

| Resource | Create/update applies to |
| --- | --- |
| `governance.financial-execution` | Commitments, recognized obligations, adjustments and reversals of commitments/obligations |
| `governance.payments` | Payments and payment reversals |

Each resource has `read`, `create` and `update` permissions. Include its `read` permission in the role. Contract screens also need `contracts.records.read`; finance screens need `governance.budget.read`. Existing roles receive no automatic financial grants. CSV import still requires import access and checks the financial permission for each row and unit. Django admin enforces the same write restrictions. Removing ledger entries remains prohibited.

New contract entries must have a plan budget item, an appropriation, or a nonblank `budget_exception_reason`. Explain the exception and identify the authorizing record. An exception does not bypass balance, year, contract, supplier or approved-monitoring validation. The reason is immutable after recording. A reversal inherits the original reason when one exists; reversing an unallocated historical row requires a reason. Direct expenses retain their appropriation requirement because it determines their organizational scope.

Apply `governance.0008_financial_budget_exception` with the usual migration command. Existing rows receive an empty reason and remain readable; their references and notes remain editable. Do not invent retrospective authorizations. The migration restores ledger/identity guards after schema changes, including reverse migration.

In the Terracap simulation, `SIM_EXECUCAO_FINANCEIRA` is assigned to Genival and `SIM_PAGAMENTO` to Octacilio, both explicitly in DIGTI. These are fictional assignments, not institutional designations. The application separates permissions; it does not automatically forbid an institution from explicitly assigning both resources to one person.
