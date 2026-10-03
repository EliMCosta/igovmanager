# Flexible planning and recurring execution — validation

Implementation: [workflow and operations guide](../workflows/flexible-execution.md).

## Coverage

- Real submission and approval of tactical plans aligned directly to strategic, tactical or operational objectives; revision cloning and legacy payload compatibility.
- Main-objective database constraints, incompatible goals, protected source revisions, link permissions and task/project/occurrence separation.
- First start, direct completion, reopening, recurring-task authority, source-owned contract obligations and compliance evidence; external observations preserve facts and audit missing authority.
- Calendar clamping at month ends and leap years, weekly dates, future versions, paused intervals, closed drafts, batch recovery, rollback, uniqueness and concurrent PostgreSQL emission.
- Shared effort deduplication, requester-scoped execution details and aggregates, inaccessible routine API resources and restricted objective references.
- Additive migration round trips, preserved snapshots/content hashes and identity triggers, and explicit refusal of lossy downgrades.
- Chromium journeys: action alignment, routine creation/preview/activation/pause/resume/closure, mixed execution, keyboard operation, 390 px viewport, 200% text, empty/error states, partial permissions and axe accessibility; existing planning, portfolio and PDCA journeys are also exercised.

## Results

- Complete SQLite suite with `--run-slow`: **4,861 passed**.
- Five Chromium journeys passed across flexible execution, the two planning modes, tactical portfolio/project creation and PDCA.
- PostgreSQL marked regressions: 52 passed in the broad run; the remaining two checks passed in the final focused run after fixing test preparation (a missing required justification and duplicate serialized fixture restoration). All 54 marked checks were verified.
- Final PostgreSQL domain/migration batch: **26 passed**, including both reruns, concurrent generation and protected migration reversal. SQLite migration rerun: **2 passed**.
- Ruff, formatting, Django checks, migration drift and OpenAPI validation passed.

## Reproducible checks

```sh
.venv/bin/python -m pytest --run-slow
.venv/bin/python -m pytest tests/acceptance/test_flexible_execution.py tests/acceptance/test_planning_workspace.py tests/acceptance/test_pdca.py --run-browser -n0
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/python manage.py check --settings=tests.settings.sqlite
.venv/bin/python manage.py makemigrations --check --dry-run --settings=tests.settings.sqlite
.venv/bin/python manage.py spectacular --settings=tests.settings.sqlite --file /tmp/govtic-openapi.yaml --validate --fail-on-warn
npm run build:css
```

PostgreSQL checks use `tests.settings.postgres` with explicit `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER`, `POSTGRES_PASSWORD` and `POSTGRES_TEST_DB=test_govtic_...` for a disposable database. Run both the new domain/migration modules and the existing `-m postgres --run-slow` regressions. Do not point these commands at an application database.

Browser evidence is written under `artifacts/tests/flexible-execution/` and `artifacts/tests/acceptance/`. These generated artifacts are not source-controlled.

## Operational boundary

No migration has been applied to the application database, no production routine has been created or activated, and no deployment is part of this change. The migration and concurrency checks use disposable SQLite/PostgreSQL databases. Browser validation uses Chromium; real external GLPI environments and other browser engines are outside this validation run. Existing dependency deprecation and unrelated pagination warnings are reported by the suite.

Before deployment, retain the normal database backup/release procedure, apply the additive migrations and run the existing scheduler and durable worker. Activation remains explicit. Consult the workflow guide for generation failures, recovery, calendar semantics and safe downgrade restrictions.
