# Budget and finance

[Workflows](README.md) · [Governance](governance.md) · [Planning and work](planning-and-work.md) · [Glossary](../architecture/glossary.md)

Management → Budget and finance follows IT spending from authorized credit to payment. Personnel costs are outside its scope; the planning personnel plan covers staff. The menu needs the budget and finance capability (`governance.budget.*`), held by the Budget and finance manager role and by governance managers; readers can view it. Records are scoped by unit: an appropriation by its unit, a contract entry by the contract's unit, an expense without a contract by its appropriation's unit.

## Appropriations and movements

An appropriation is the credit authorized for one fiscal year (the calendar year): a unit, a code the organization chooses, a name, an optional source of resources and expense nature, and the initial amount. The authorized amount is the initial amount plus movements. A movement is a supplement, a reduction, or a transfer to another appropriation of the same fiscal year; it is recorded once and corrected by an opposite movement. Reductions and transfers, like edits to the initial amount, cannot leave the authorized amount below what is committed. Movements and commitments on the same appropriation wait for each other.

Plan budget items of tactical and consolidated plans may name the appropriation that funds them; strategic items cannot, because tactical items detail them. A plan revision cannot be approved while the items it and the other plans in force link to an appropriation plan more than it authorizes. Revisions copy the link; the appropriation of each item is part of the plan content: it is frozen in the approved document, compared with the previous revision, and a revision that changes it is deliberated again.

## Ledger

Commitments, recognized obligations, and payments charge an appropriation as well as a plan budget item:

- An entry on a plan budget item that names an appropriation charges that appropriation; choosing another one is refused. Otherwise the entry may name an appropriation of its fiscal year.
- A commitment cannot exceed the appropriation's available credit (authorized minus net commitments), in addition to the plan budget item and procurement limits described in [Governance](governance.md).
- A contract that the plan revision in force no longer lists on an action takes no new commitment on that action's budget items, but still records recognized obligations, payments and reversals on the items where it keeps net commitments from before, within what it committed.
- Expenses without a contract (direct purchases, fees, subscriptions) name their supplier, a description, and the appropriation. They follow the same order as contracts: recognized obligations within commitments and payments within recognized obligations, for the same supplier and appropriation. Adjustments exist only on contracts.
- A recognized obligation records its accrual month: the month in which the service or goods were delivered. It defaults to the month of the approved execution monitoring it comes from, or to the date of occurrence. When it names that monitoring, the recognized obligations of the monitoring cannot exceed its accepted amount. Reversals keep the accrual month, appropriation, and supplier of their original entry.

Contract entries are recorded on the contract by contract inspectors or by the budget and finance office; the Financial entries tab lists both kinds, filters them by fiscal year, type, origin, and text, and exports them; a reversal lists, sorts and exports as a negative amount. The ledger and contract exports write money columns as plain numbers, negative ones included, under headers that name the installation's currency. Expenses without a contract are recorded and edited there. A blocked supplier cannot receive a new commitment without a contract. A reversal can be deleted, reduced or moved to another entry only if what its original gets back passes the checks of a new entry: the ledger order, the appropriation's available credit, the plan budget item and procurement limits, the amount accepted by its monitoring, and no new commitment on a closed contract or a blocked supplier. Editing an entry keeps the appropriation it charged, even when a later revision of its plan budget item names another one. An appropriation keeps its fiscal year once entries, plan budget items, forecasts or movements use it, and its unit once entries charge it.

### Import

The import accepts a UTF-8 CSV separated by semicolons or commas with the columns `entry_type`, `reference`, `occurred_on`, `amount` and, as needed, `fiscal_year`, `contract` (NUMBER/YEAR), `supplier_tax_id`, `description`, `appropriation`, `budget_action`, `budget_category`, `accrual_month`, `reversal_of`, `process_reference`, and `notes`. Every row is saved through the same rules as the form, in file order, so a payment may follow its obligation in the same file. "Check file" runs every row and keeps nothing; "Import" keeps the file only when every row is accepted. A supplier tax ID or `reversal_of` reference that matches more than one record is refused; record that row on screen. On a reversal row the appropriation and budget columns are ignored: the reversal charges what its original charged. Contract rows need the contracts module. A file holds at most `LEDGER_IMPORT_MAX_ROWS` rows (2,500 by default) and must finish within `LEDGER_IMPORT_MAX_SECONDS` (45 s by default; docs/reference/configuration.md), because it holds the system's write locks while it runs in the request; past either limit nothing is kept, so split a larger file.

## Accrual and cash

The two projections answer different questions, month by month, for a fiscal year:

| | Accrual budget | Cash flow |
| --- | --- | --- |
| Places an expense in | the month the service or goods are delivered | the month the payment leaves |
| Actual | net recognized obligations by accrual month | net payments by date |
| Forecast | the contract's monthly rate, an adjusted month, expected expenses without a contract, and procurements in progress | recognized obligations awaiting payment, due the payment term after their date (overdue ones in the current month), and forecast accruals shifted by the payment term |

A contract's monthly rate spreads the value of its latest valued instrument over the contract term, from the first instrument start to the current end, and applies to the months of the term until it closes; months differ by at most the currency's smallest unit so the term adds up to the value. The rate is not capped at the remaining value. An adjusted month replaces the rate for that month, also outside the dated term, and an actual recognized obligation replaces both. Past months still forecast are marked as awaiting recognition. Procurements spread their allocations for the year evenly from their expected contract start (or January), less the year's schedule of the contracts already awarded a lot, until they are contracted and every awarded contract has a valued, dated instrument; a contract without one schedules nothing, so its share stays in the pipeline. The payment term is an installation setting (30 days by default); forecast accruals are paid that many 30-day months later, rounded up (30 days: the next month). Forecasts of earlier fiscal years are not carried into the cash flow. Both projections and the appropriations export to XLSX; the contract page shows the contract's monthly schedule for the current year.

## Carried-over commitments

For a fiscal year, the carried-over commitments are those of earlier fiscal years still unpaid on 1 January. Each row shows the opening balance, how much of it was already recognized, what was recognized, paid, and cancelled (commitment reversals) during the year, and the closing balance. Recognized obligations and payments settle the commitments of the same payee (the contract, or the supplier and appropriation of an expense without a contract), whatever appropriation they name. Entries that execute an earlier commitment keep its fiscal year; the date records when they happened. Left blank, the fiscal year of a recognized obligation or payment is that of the appropriation or budget item it charges, else that of the payee's oldest earlier-year commitment still unpaid, else the year of the date.

## Plan execution and alerts

Plan monitoring reads execution from the ledger: commitments and recognized obligations charged to each budget item, by contracts and by expenses without a contract, cumulative to the period end. Monitoring periods no longer take manual budget reports; reports recorded before remain in the history and in the totals. Each budget item of a plan shows what the ledger committed, recognized and paid on it and its earlier revisions, with a link to its entries; the Financial entries list filters by that item, and the appropriation page shows the same totals for the items it funds. The supplier page shows the net amounts committed, recognized and paid to the supplier in the ledger the reader may see, and the quick search finds appropriations by code or name.

The overview and the management dashboard priorities alert on appropriations planned above their authorized amount, contracts not closed whose forecast for the year exceeds what they committed (reinforce the commitment), and recognized obligations overdue for payment.
