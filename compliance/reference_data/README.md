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
