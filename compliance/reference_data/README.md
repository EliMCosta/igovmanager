# SCF reference catalogs

Original Secure Controls Framework® (SCF) content, © Secure Controls Framework Council, LLC,
used under [CC BY-ND 4.0](https://creativecommons.org/licenses/by-nd/4.0/).
Source and terms: <https://securecontrolsframework.com/terms-and-conditions>.
The SCF Council does not endorse iGovManager.

Each edition retains the unchanged source workbook and SHA-256 manifest. JSON files
are a deterministic extraction for storage and presentation; source wording, codes,
line breaks and ratings are preserved. Institutional assessments and decisions are
separate records. This third-party content is licensed separately from application code.

Reproduce 2026.3 with:

```sh
python -m compliance.reference_data.extract_scf_catalog compliance/reference_data/2026.3/source.xlsx
```

Never overwrite a published edition. Ship additional editions with new data migrations,
retaining old assets and referenced identities. Requests and migrations read JSON, not Excel.

## Complete control editions shipped with the application

The complete 2026.3 control catalog is installed by `compliance.0008` during
`migrate`. No user, network access, CSV fixture, or running worker is required.
`controls.json.gz` contains every normalized control field, all profile/external
mappings and ERL/risk/threat relationships, plus all 431 original source columns
and their cell values. Its SHA-256 is pinned in the migration and the manifest.
The release retains the workbook hash as its source identity.

The same workbook contains 6,446 assessment objectives. The catalog extraction
command above also reproduces `objectives.json.gz` from the Assessment Objectives
tab. Migration `compliance.0010` installs this hash-checked asset against the
built-in release and preserves each objective's wording, metadata and worksheet row.
Preserved imports with the same version number retain their own content.

Build the additional release asset with Django configured (development only):

```sh
DJANGO_SETTINGS_MODULE=tests.settings.sqlite python -m compliance.reference_data.extract_scf_controls compliance/reference_data/2026.3/source.xlsx
```

New SCF editions require new immutable assets and a new data migration. Freeze the
loader in that migration; do not import the current parser or current model classes
from historical migrations. Publish the complete asset in the application image
before running migrations. Catalog content is never downloaded or parsed from
Excel during installation, upgrade, requests, or worker execution.

Each release is identified by UUID and origin. Existing imported releases retain
their UUIDs, importer, source hash, contents, and every institutional link. A legacy
import with the same version number coexists with the builtin edition; selectors
identify `Built-in` and `Preserved import`. Upgrades never switch a baseline's
release or rewrite an assessment, procedure, evidence, snapshot, or audit event.
The source reference catalog links to builtin controls when both origins exist.

SCF upload and confirmation endpoints no longer exist. Historical import lists,
details and read-only API records remain accessible under their existing read
permissions. Pending legacy jobs drain as retired, without changing import records
or catalogs. Reconciliation cancels obsolete confirmation tasks while retaining
their identities, links and activity history. Legacy importer fixtures live only
under `tests/support`, for preservation regressions and disposable scenarios.

Reversing the data migration deliberately keeps all catalog rows. A schema
downgrade to unique version numbers can be blocked when both origins exist;
recover the matching pre-upgrade backup for a full application rollback instead
of deleting catalogs or repointing their links.
