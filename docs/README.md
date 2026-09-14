# GovTIC documentation

GovTIC is a Django ICT governance application covering portfolios, contracts, institutional documents, planning, risks, compliance, projects, and tasks, with a public portal, authenticated API, and GLPI synchronization.

## Guides

- [User stories](user-stories.md): actors, goals, acceptance criteria, and code/test references.
- [Architecture](architecture.md): components, domains, interfaces, security, and current limits.
- [Data model](data-model.md): entities, relationships, ER diagrams, and integrity rules.
- [Data flow](data-flow.md): inputs, transformations, persistence, outputs, and asynchronous processing.
- [Platform workflows](workflows.md): Mermaid diagrams of business lifecycles, including planning and work.
- [Development and testing](development.md): environment setup, local execution, and quality checks.
- [Operations](operations.md): deployment, configuration, authentication, monitoring, backup, and recovery.
- [Architecture decisions](adr/README.md): accepted ADRs.

Start with stories, architecture, data model, and data flow; consult workflows for detailed transitions. Development and operations cover execution and maintenance.

These guides describe the repository implementation. Referenced models, migrations, services, permissions, and tests provide supporting evidence. Detailed API documentation is generated from code at authenticated `/api/v1/schema/` and `/api/v1/docs/`.

## Maintenance conventions

- Include automated coverage for behavior changes.
- When changing a workflow, review its story, criteria, data relationships, and diagrams. Preserve stable story identifiers (`HU-xx`).
- Diagrams are summaries: preserve model names and distinguish physical relations, logical references, and derived data. Do not describe future plans as implemented features.
- Record new architectural decisions in new ADRs; do not conceal historical decisions by rewriting their substance.
- Keep documented commands and variables aligned with `.env.example`, `compose.yml`, `pyproject.toml`, and `package.json`.
- English is canonical; Portuguese and Spanish belong in translation catalogs and explicit localization examples. All fixed application routes remain English.
- Do not version secrets, real data, institutional spreadsheets, or generated artifacts.
