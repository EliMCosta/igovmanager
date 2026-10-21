# iGovManager

iGovManager is an open ICT governance platform for organizations, built with Django and PostgreSQL. It connects institutional strategy, IT strategic and tactical planning, risks and assurance, portfolios, contracts, projects, and tasks, with an approved public portal and authenticated API.

## Get started

- [Local development](docs/development/setup.md): complete PostgreSQL setup, administrator enrollment, and worker startup.
- [Acceptance environment](docs/development/acceptance.md): disposable LDAP, GLPI, mail, storage, and browser fixtures.
- [Tester stack](docs/development/testbed.md): lightweight single-VM Podman stack with HTTPS for 1–5 manual testers.
- [Production operations](docs/operations/README.md): deployment, observability, backup, recovery, and upgrades.
- [Technical documentation](docs/README.md): architecture, workflows, development, and integration references.

## Stack and capabilities

Python 3.13/3.14, Django 5.2, Django REST Framework, PostgreSQL 15, Gunicorn, Nginx, Tailwind CSS, locally bundled JavaScript, and Podman or Docker Compose. Web and worker run separately; the durable queue uses PostgreSQL without an external broker.

Capabilities include versioned institutional documents and plans; enterprise architecture and dependency topology; SCF assurance, risks, and evidence; contracts and service oversight; projects and tasks; independent editorial publication; immutable audit; and GLPI 10/11 integration. See [architecture](docs/architecture/README.md), [user stories](docs/architecture/user-stories.md), and [workflow diagrams](docs/workflows/README.md) for implemented behavior and boundaries.

English is canonical for maintained documentation, source messages, and fixed routes; Portuguese and Spanish remain interface translations. Legacy deployments should consult [URL/API migration guidance](docs/operations/releases.md#english-url-and-api-cutover).

## Contributing and license

Read [contribution conventions](docs/development/contributing.md) and [testing](docs/development/testing.md). Keep secrets, institutional data, backups, and generated validation artifacts out of version control.

iGovManager is licensed under [AGPL-3.0-only](LICENSE).
