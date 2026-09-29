# Planning solution refactor: verification

Verification date: 2026-09-29. All database validation below used disposable databases. Existing staged process-execution work was preserved; the planning implementation and integration fixes remain unstaged and uncommitted.

## Completed checks

| Check | Result |
| --- | --- |
| Full portable suite: `.venv/bin/python -m pytest --run-slow` | **4,978 passed, 65 warnings, no failures; 593.90 seconds** |
| PostgreSQL solution decisions, assessments, upgrade preservation and concurrent membership | 38 passed |
| PostgreSQL-required regressions (`-m postgres --run-slow`) | 57 passed |
| Regressions for administration, legacy measurement authorization, process monitoring and downgrade guards | 48 passed |
| Browser journeys: separated/consolidated plans, portfolio, solutions before actions, result review, PDCA and routines | 7 passed |
| Solution and XLSX regressions, including shared-cost counting and contextual goal creation | 19 passed |
| Localization and process-reference contracts, including contextual goal creation | 93 passed |
| Django system checks | No issues |
| Model/migration drift | No changes detected |
| BPMN/catalog implementation contracts after the final source review | 51 passed |
| OpenAPI schema validation | Passed |
| Asset build | Passed |
| Ruff lint, formatting and `git diff --check` | Passed |

The browser journeys use isolated live servers, manager/approver/read-only profiles, keyboard interaction, accessibility checks and desktop/tablet/mobile viewports. They create and choose solutions before actions, approve and publish plans, generate PDFs and assess execution. Artifacts are under `artifacts/tests/acceptance/`; completed command logs are in `artifacts/tests/planning-solutions-verification/`. The consolidated journey was repeated after the final PDF/XLSX presentation adjustment (1 passed); its PDF contains the solution code and additional action goals.

Progressive upgrade tests cover agreement and conflict between the former decision sources, unambiguous action links, unchanged approved snapshots/hashes, retained original alternatives and explicit pending decisions. No approved choice, goal or authorized execution scope is fabricated. Both SQLite installation/upgrade tests and PostgreSQL upgrades are exercised.

Counts in different rows overlap and must not be added together. The final portable run completed after the integration fixes. Warnings report existing Django/LDAP deprecations and pagination ordering; they are not test failures.

## Application database

The application database has not been migrated or reset. Loading the default application configuration from `.env` fails validation because `DJANGO_SECRET_KEY` is not a valid configured key. No signing/encryption key or application configuration was replaced. The pre-existing process-monitoring browser server uses its own disposable `/tmp/procmon/browser.sqlite3` database and was left running unchanged.

After configuring the application environment, apply the progressive migrations through the ordinary deployment command: `uv run --env-file .env --frozen python manage.py migrate`. Review imported draft solutions and resolve their pending assessments, goals and action scopes before new execution.
