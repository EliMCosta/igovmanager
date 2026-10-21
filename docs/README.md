# iGovManager technical documentation

iGovManager is a Django platform for ICT governance, planning, assurance, portfolios, and execution. These guides describe the current repository for developers, integrators, and operators. English is canonical; the application also provides translated interfaces.

## Start here

| Task | Reading order |
| --- | --- |
| Run and change the application | [Local setup](development/setup.md) → [Architecture](architecture/README.md) → [Contributing](development/contributing.md) → [Testing](development/testing.md) |
| Understand the domain | [Glossary](architecture/glossary.md) → [User stories](architecture/user-stories.md) → [Data model](architecture/data-model.md) → [Workflows](workflows/README.md) |
| Integrate a system | [API usage](reference/api.md) → [Integration contracts](reference/integrations.md) → [Configuration](reference/configuration.md) |
| Deploy and operate | [Operations](operations/README.md) → [Deployment](operations/deployment.md) → [Observability](operations/observability.md) → [Backup and recovery](operations/backup-recovery.md) |

## Sections

- [Architecture](architecture/README.md): components, data, security, terminology, and requirements traceability.
- [Workflows](workflows/README.md): business lifecycles and asynchronous processing.
- [Development](development/README.md): setup, acceptance fixtures, frontend, testing, and contribution conventions.
- [Reference](reference/README.md): configuration, API, integration protocols, and administrative commands.
- [Operations](operations/README.md): deployment, monitoring, recovery, releases, and troubleshooting.
- [Architecture decisions](adr/README.md): numbered decisions and their consequences.
- [Archive](archive/README.md): historical proposals, excluded from current implementation guidance.

## Keeping documentation accurate

Each subject has one authoritative page; other pages link to it instead of copying procedures. Shell examples run from the repository root unless stated otherwise. Replace placeholder domains, image digests, and fixture credentials as directed by the relevant guide.

| Change | Documentation to review |
| --- | --- |
| Models, invariants, permissions, or lifecycle | Architecture, security, data model/flow, affected workflow and `HU-xx` story |
| Routes, serializers, callbacks, or authentication | API/integration reference and generated OpenAPI |
| Settings, commands, or container topology | Configuration, commands, setup, and affected operations procedure |
| Templates, assets, or translations | Frontend conventions and relevant browser checks |
| Architectural decision | New numbered ADR; preserve earlier decisions and link supersession |

Use actual model names in diagrams and distinguish physical relationships from logical references. Preserve story identifiers. Link to source and focused tests without treating references as proof of complete coverage. Separate current behavior from proposals, historical migrations, and known limitations.

Before submitting documentation changes, check local links, heading anchors, source paths, Markdown fences, and Mermaid rendering. Exercise changed commands in an isolated environment and report the checks actually performed. Build assets in a disposable checkout when verification would overwrite unrelated changes. Never commit secrets, institutional data, dumps, or generated validation artifacts.
