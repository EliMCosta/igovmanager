# SCF reference catalogs

Original Secure Controls Framework® (SCF) content, © Secure Controls Framework Council, LLC,
used under [CC BY-ND 4.0](https://creativecommons.org/licenses/by-nd/4.0/).
Official source workbooks: <https://github.com/securecontrolsframework/securecontrolsframework>.
Source and terms: <https://securecontrolsframework.com/terms-and-conditions>.
The SCF Council does not endorse iGovManager.

Each edition retains a SHA-256 manifest referencing the unchanged source workbook. JSON/gzip
files are a deterministic extraction for storage and presentation; source wording, codes,
line breaks and ratings are preserved. Institutional assessments and decisions are
separate records. This third-party content is licensed separately from application code.
`.dockerignore` excludes `compliance/reference_data/*/source.xlsx` from runtime container images;
requests, migrations, and workers read verified JSON/gzip assets only.

## Onboarding a new SCF edition

Official Excel workbooks are published at
<https://github.com/securecontrolsframework/securecontrolsframework>.

### Option A — Directly through the UI (zero CLI / zero deploy)

Users with global `compliance.catalog.import` permission can upload the official `.xlsx`
workbook at **Compliance → SCF catalog → Import SCF workbook**:

1. Defensive ZIP/XML hardening blocks non-OOXML files, zip bombs, path traversal, and
   `<!DOCTYPE` / `<!ENTITY` declarations before `openpyxl` opens the workbook.
2. An asynchronous worker job (`compliance.catalog.validate_xlsx`) auto-detects sheets and
   headers, extracts all controls, assessment objectives, risks, threats, and matrices, and
   computes both diffs and automatic **content-equality equivalences** (`SCFControlEquivalence`
   and `SCFObjectiveEquivalence`) against the latest installed edition that precedes the workbook.
3. If a future SCF release renames a required worksheet or column, the batch pauses in
   `NEEDS_MAPPING` so the administrator can map only the renamed header in the UI and re-validate.
4. Once `VALIDATED`, the administrator reviews the summary, diff, and auto-mapped renamed controls
   and confirms publication (`compliance.catalog.install_xlsx`). If another publication changes
   the predecessor, the worker prepares a fresh preview for confirmation. Publication stores
   the edition, risk and threat matrices, and reviewed mappings atomically. The newest edition
   becomes the default active catalog in the UI.

### Option B — Bundled release preparation (development / CI)

To bundle an edition directly with an application release:

```sh
DJANGO_SETTINGS_MODULE=tests.settings.sqlite python -m compliance.reference_data.extract_scf_edition \
  path/to/secure-controls-framework-scf-2026-4.xlsx \
  --version 2026.4 \
  --previous 2026.3
```

No new per-edition Django data migration is required:

- **Fresh installations:** `manage.py migrate` triggers `compliance`'s `post_migrate` sync hook,
  installing **only the newest bundled edition** (and skipping historical `2026.3` seeders when
  a newer edition is bundled).
- **Upgrades of existing installations:** all prior `SCFCatalogRelease` and `SCFReferenceEdition`
  rows — along with their baselines, assessments, findings, normatives, and self-contained
  risk/threat matrices stored in PostgreSQL — remain completely untouched, while `post_migrate`
  adds the new edition alongside them.
- **Logical active edition in the UI:** the newest built-in edition (by numeric `(year, minor)`)
  automatically becomes the default active catalog for new baselines, new guiding documents, and
  the risk/threat reference list; prior editions remain labeled as historical and fully readable.
- **Verification CLI:** run `python manage.py sync_scf_catalogs --check` (or `--check --offline`
  during image validation) to verify manifests, hashes, and database sync state.

Never overwrite a published edition in the database. Historical `SCFReferenceEdition` rows store
their compressed `catalog.json` and `matrix.json` payloads in PostgreSQL so older editions remain
fully auditable when later images ship only the newest bundle. The first upgrade through migration
`0019` must still include the verified `catalog.json` and `matrix.json` for every existing reference
edition. The migration copies those assets into the database and stops if they are missing or differ
from the recorded hashes.

## Reproducing historical 2026.3 assets

Reproduce 2026.3 with:

```sh
python -m compliance.reference_data.extract_scf_catalog compliance/reference_data/2026.3/source.xlsx
DJANGO_SETTINGS_MODULE=tests.settings.sqlite python -m compliance.reference_data.extract_scf_controls compliance/reference_data/2026.3/source.xlsx
```

## Preservation & legacy imports

Each release is identified by UUID and origin. Existing imported releases retain
their UUIDs, importer, source hash, contents, and every institutional link. A legacy
import with the same version number coexists with the builtin edition; selectors
identify `Built-in` and `Preserved import`. Upgrades never switch a baseline's
release or rewrite an assessment, procedure, evidence, snapshot, or audit event.
The source reference catalog links to builtin controls when both origins exist.

Legacy CSV upload and confirmation routes remain retired; historical CSV import records
(`import_format=CSV_LEGACY`) stay read-only and their legacy queued jobs drain as retired.
Only hardened official `.xlsx` workbook imports (`import_format=XLSX`) can be validated and
published via the UI.

Reversing a data migration deliberately keeps all catalog rows. Recover the matching
pre-upgrade backup for a full application rollback instead of deleting catalogs or
repointing their links.
