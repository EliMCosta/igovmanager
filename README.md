# GovTIC

Plataforma aberta de governança de TIC para organizações públicas, construída em Django. O sistema reúne gestão de processos e serviços de TI, contratos, fornecedores, documentos direcionadores, planejamento PETI/PDTI, objetivos institucionais e de TIC, riscos, indicadores, continuidade, mudanças, topologia, publicação de informações e integração com o GLPI.

O projeto é distribuído sob a licença [AGPL-3.0](LICENSE).

> **Convenção desta máquina:** use sempre Podman. Não use `docker` nem `docker compose`. Os exemplos deste README usam `podman` e `podman compose`.

## Principais recursos

- catálogo hierárquico de processos de TI e catálogo de serviços;
- relações canônicas entre processos, serviços, componentes e contratos na topologia;
- RBAC global ou por unidade organizacional;
- documentos direcionadores versionados, incluindo planos institucionais (PEI) com missão, visão, valores, temas/eixos, OEIs e metas anuais de indicadores;
- planejamento PETI/PDTI com cascata OEI → OETIC → meta → ação → necessidade e visão OKR (tema → objetivo → resultados-chave);
- OETICs, decisões, riscos, indicadores e medições;
- avaliação de mudanças com snapshot de impacto e conflitos de janela;
- conformidade com catálogo SCF, linhas de base, avaliações, evidências e auditorias externas;
- projetos, equipes e tarefas integradas às responsabilidades dos módulos;
- planos e exercícios de continuidade baseados em RTO/RPO;
- gestão contratual, financeira e de fornecedores;
- publicação editorial com segregação entre editor e publicador;
- portal público e API REST autenticada;
- autenticação LDAP e conta administrativa local protegida por TOTP;
- auditoria imutável, fila persistente e integração com GLPI 10/11.

## Tecnologias

- Python 3.13 ou 3.14;
- Django 5.2 e Django REST Framework;
- PostgreSQL 15 em operação;
- SQLite em memória na suíte de testes;
- Gunicorn e Nginx;
- Tailwind CSS compilado, HTMX e Cytoscape empacotados localmente;
- Podman 5 e Podman Compose.

## Início rápido para desenvolvimento

### 1. Instale as dependências

O projeto usa `uv` para Python e npm para os ativos web:

```bash
uv sync --frozen
npm ci
npm run build
```

O frontend usa Tailwind CSS v4, templates Django, HTMX e JavaScript. O build compila
`frontend/app.css` em `static/css/govtic.css` e copia fontes e bibliotecas locais.
Durante o desenvolvimento, use `npm run watch:css`; para recompilar apenas o CSS,
use `npm run build:css`. Execute o build antes de coletar os arquivos estáticos.

Todos os comandos Python do projeto devem usar o ambiente virtual `.venv`.

### 2. Inicie o PostgreSQL com Podman

Crie o arquivo de configuração e defina pelo menos uma senha forte para o banco:

```bash
cp .env.example .env
```

Para desenvolvimento local, ajuste em `.env`:

```dotenv
POSTGRES_PASSWORD=uma-senha-local-forte
HTTP_PORT=8084
```

Inicie somente o banco:

```bash
podman compose up -d postgres
podman compose ps
```

### 3. Configure o processo local

As variáveis abaixo devem usar os mesmos dados definidos em `.env`:

```bash
export POSTGRES_HOST=127.0.0.1
export POSTGRES_DB=govtic
export POSTGRES_USER=govtic
export POSTGRES_PASSWORD='uma-senha-local-forte'
export DJANGO_SECRET_KEY='chave-local-de-desenvolvimento'
```

Não carregue `.env` diretamente com `source`: alguns valores LDAP possuem caracteres que devem permanecer literais.

### 4. Prepare e execute a aplicação

```bash
./.venv/bin/python manage.py migrate
./.venv/bin/python manage.py runserver 127.0.0.1:8000
```

Em outro terminal, exporte as mesmas variáveis e execute o worker:

```bash
./.venv/bin/python manage.py runworker
```

Acesse:

- portal público: <http://127.0.0.1:8000/>;
- área de gestão: <http://127.0.0.1:8000/gestao/>;
- saúde: <http://127.0.0.1:8000/conta/saude/>;
- API: <http://127.0.0.1:8000/api/v1/>;
- Swagger autenticado: <http://127.0.0.1:8000/api/v1/docs/>.

## Execução local simplificada com SQLite

Para uma demonstração sem PostgreSQL, use o modo SQLite persistente local:

```bash
DJANGO_TEST_SQLITE=1 ./.venv/bin/python manage.py migrate
DJANGO_TEST_SQLITE=1 ./.venv/bin/python manage.py runserver 127.0.0.1:8000
```

O arquivo `.test.sqlite3` é ignorado pelo Git. Esse modo é adequado apenas para desenvolvimento e demonstração; produção, fila concorrente, travas e garantias específicas usam PostgreSQL.

## OpenLDAP local

Sobe o diretório de demonstração e o `runserver` em <http://127.0.0.1:8000/conta/entrar/>. Sem TLS; só para desenvolvimento.

```bash
./deploy/ldap-demo/start.sh
```

Senha das contas: `GovTicDemo!2026`. Bind do diretório: `cn=admin,dc=govtic,dc=local` / `govtic-ldap-admin`.

| Usuário | Papéis |
| --- | --- |
| `ana.admin` | `ADMIN` |
| `bruno.governanca` | `GOVERNANCE_MANAGER`, `VIEWER` |
| `carla.conformidade` | `COMPLIANCE_MANAGER`, `VIEWER` |
| `diego.arquiteto` | `SERVICE_ARCHITECT` (global e `TIC`) |
| `elena.contratos` | `CONTRACT_MANAGER`, `CONTRACT_INSPECTOR` |
| `fabio.fiscal` | `CONTRACT_INSPECTOR` (`ADM`), `VIEWER` |
| `gina.editorial` | `EDITOR`, `PUBLISHER` |
| `hugo.auditor` | `AUDITOR`, `SERVICE_ARCHITECT` |
| `iris.leitora` | `VIEWER` |
| `joao.multifuncao` | `SERVICE_ARCHITECT`, `CONTRACT_MANAGER`, `CONTRACT_INSPECTOR`, `EDITOR`, `PUBLISHER`, `AUDITOR` |
| `katia.tic` | `SERVICE_ARCHITECT` e `CONTRACT_MANAGER` (`TIC`), `EDITOR` |
| `lucia.inconsistente` | `AUDITOR` + `COMPLIANCE_MANAGER` — login recusado |

Papéis por unidade pedem `TIC` e `ADM` já cadastradas: entre como `ana.admin` e crie-as em Configurações → Unidades. Encerrar o diretório: `podman rm -f govtic-ldap`.

## Conta administrativa local

A conta de contingência exige senha com pelo menos 14 caracteres. Crie ou atualize a conta informando a senha somente ao comando:

```bash
export LOCAL_ADMIN_USERNAME=admin
export LOCAL_ADMIN_PASSWORD='uma-senha-com-14-ou-mais-caracteres'
./.venv/bin/python manage.py bootstrap_admin
```

Ao usar a pilha em contêineres, forneça a senha somente ao comando:

```bash
podman compose -f compose.yml -f compose.tls.yml up -d --build
podman compose -f compose.yml -f compose.tls.yml exec \
  -e LOCAL_ADMIN_PASSWORD='uma-senha-com-14-ou-mais-caracteres' \
  web python manage.py bootstrap_admin
```

O comando autoriza um único cadastro de MFA. No primeiro acesso com usuário e senha, a interface obriga o cadastro do autenticador TOTP por QR Code ou chave manual antes de liberar qualquer funcionalidade protegida. Não mantenha `LOCAL_ADMIN_PASSWORD` em `.env`.

Se o autenticador for perdido, redefina a senha e remova explicitamente a credencial MFA; o próximo acesso repetirá o cadastro:

```bash
export LOCAL_ADMIN_PASSWORD='uma-nova-senha-com-14-ou-mais-caracteres'
./.venv/bin/python manage.py bootstrap_admin --reset-mfa
```

## Ambiente local de aceite com dados realistas

O arquivo `compose.acceptance.yml` é independente da pilha de produção. Ele inicia PostgreSQL 15, OpenLDAP, MariaDB 10.11, GLPI 10.0.26, Mailpit 1.31.0, RustFS, inicializador, aplicação, worker, Nginx e, sob o perfil `test`, Playwright 1.62.1. Todos os serviços publicados escutam apenas em `127.0.0.1`.

O comando abaixo é autocontido. Por padrão, monta `fixtures/scf.csv`, confere versão, hash e totais estruturais, valida a configuração Django e a cobertura das migrações, aplica todas as migrações pendentes, provisiona LDAP/GLPI e carrega o cenário sintético antes de liberar a aplicação:

```bash
podman compose -f compose.acceptance.yml up -d --build
podman compose -f compose.acceptance.yml ps
podman compose -f compose.acceptance.yml logs init glpi-bootstrap
```

Para validar outra cópia da mesma distribuição oficial, substitua apenas a origem montada:

```bash
ACCEPTANCE_SCF_SOURCE="$(realpath secure-controls-framework-scf-2026-2.csv)" \
  podman compose -f compose.acceptance.yml up -d --build
```

O inicializador só termina depois das migrações, do LDAP, do provisionamento da API GLPI e da carga sintética. Uma base marcada com a mesma versão é verificada e reutilizada. Base parcial, marcador obsoleto, mapa LDAP inválido, token GLPI recusado, flag malformada ou SCF diferente da distribuição esperada interrompem a inicialização com instruções de correção.

Para subir apenas os componentes e as identidades, sem catálogo nem cenário sintético:

```bash
LOAD_SYNTHETIC_DATA=false podman compose -f compose.acceptance.yml up -d --build
```

Endereços padrão:

- GovTIC: <http://127.0.0.1:8084/>;
- GLPI: <http://127.0.0.1:8081/>;
- Mailpit: <http://127.0.0.1:8025/>;
- RustFS S3: <http://127.0.0.1:9000/>;
- Console RustFS: <http://127.0.0.1:9001/rustfs/console/>;
- LDAP: `ldap://127.0.0.1:10389`.

As portas podem ser alteradas com `ACCEPTANCE_HTTP_PORT`, `ACCEPTANCE_GLPI_PORT`, `ACCEPTANCE_MAILPIT_PORT` e `ACCEPTANCE_LDAP_PORT`. `ACCEPTANCE_SCF_SOURCE` substitui o CSV empacotado quando necessário. O runner aceita `ACCEPTANCE_BASE_URL` quando precisar testar outro endereço. `LDAP_GROUP_ROLE_MAP_FILE` aponta, dentro do contêiner, para o JSON de papéis; por padrão usa o arquivo versionado `deploy/ldap-demo/role-map.json` sem duplicá-lo no Compose.

RustFS usa `ACCEPTANCE_RUSTFS_PORT` e `ACCEPTANCE_RUSTFS_CONSOLE_PORT` para as portas locais. Dentro da rede Compose, o endpoint S3 é `http://rustfs:9000`, com região `us-east-1` e endereçamento por caminho. Crie os buckets de teste pelo console; os objetos persistem no volume `acceptance_rustfs_data`. Esse serviço HTTP é exclusivo do aceite local; o fluxo de backup de produção continua exigindo RustFS externo com HTTPS. Para acrescentá-lo a uma pilha já ativa:

```bash
podman compose -f compose.acceptance.yml up -d --no-deps rustfs
podman compose -f compose.acceptance.yml ps rustfs
```

### Credenciais exclusivamente locais

> **Atenção:** todas as senhas, segredos e tokens abaixo são valores públicos de teste, inadequados para qualquer implantação ou dado real.

| Uso | Credencial local |
| --- | --- |
| Administrador global por papel, sem MFA | `admin.local` / `GovTicDemo!2026` |
| Superusuário de contingência | `contingencia` / `GovTicDemo!2026`; exige cadastro TOTP real no primeiro acesso |
| Personas LDAP da tabela “OpenLDAP local” | usuário indicado / `GovTicDemo!2026` |
| Identidade LDAP deliberadamente inválida | `lucia.inconsistente` / `GovTicDemo!2026`; o login deve ser recusado |
| Interface GLPI | `glpi` / `glpi` |
| App-Token GLPI | `govtic-e2e-app-token` |
| User-Token GLPI | `govtic-e2e-user-token` |
| RustFS (console e S3) | `govtic-acceptance` / `govtic-rustfs-acceptance-only` |

Os tokens podem ser substituídos por `GLPI10_E2E_APP_TOKEN` e `GLPI10_E2E_USER_TOKEN`; os mesmos valores precisam chegar ao provisionador e aos testes.

As credenciais RustFS podem ser substituídas por `ACCEPTANCE_RUSTFS_ACCESS_KEY` e `ACCEPTANCE_RUSTFS_SECRET_KEY`.

### Aceitação no navegador e GLPI oficial

O projeto Chromium é o padrão, executa com um worker e ordem determinística. Traces, capturas, vídeos e relatório HTML de falhas ficam em `test-results/` e `playwright-report/`:

```bash
podman compose -f compose.acceptance.yml --profile test run --rm --no-deps playwright
```

Firefox e WebKit permanecem instalados, mas são opt-in:

```bash
podman compose -f compose.acceptance.yml --profile test run --rm --no-deps \
  playwright npm run test:acceptance:all
```

Execute também a suíte de integração existente contra a imagem oficial do GLPI 10:

```bash
GLPI10_E2E_URL=http://127.0.0.1:8081 \
GLPI10_E2E_APP_TOKEN=govtic-e2e-app-token \
GLPI10_E2E_USER_TOKEN=govtic-e2e-user-token \
./.venv/bin/pytest tests/test_glpi_official_images.py
```

Os volumes nomeados permanecem após os testes para inspeção. Isso inclui bancos, objetos GLPI, mensagens do Mailpit, buckets/objetos RustFS, mídia privada, estáticos, cache Nginx e a chave TOTP cadastrada pelo runner. O reset determinístico abaixo remove todo esse estado do ambiente de aceite:

```bash
podman compose -f compose.acceptance.yml down -v
```

O projeto de aceite se chama `govtic-acceptance`, com rede `govtic-acceptance_default`, separado da pilha de produção. `-p` e `COMPOSE_PROJECT_NAME` substituem esse nome; use o mesmo projeto ao subir e derrubar a pilha. Ambientes antigos criados como `govtic` precisam ser encerrados com `podman compose -p govtic -f compose.acceptance.yml down -v` antes da primeira subida com o novo nome.

Para comandos auxiliares, use `podman compose -f compose.acceptance.yml exec web ...` ou `podman compose -f compose.acceptance.yml run --rm --no-deps web ...`. Não deixe contêineres criados manualmente com `podman run --network ...` conectados à rede: eles não pertencem ao projeto e impedem sua remoção mesmo após `down`. Encerre esses auxiliares antes do reset; `--remove-orphans` não inclui contêineres sem os rótulos do projeto Compose.

## Pilha completa com Podman

A implantação de produção usa web/worker sem privilégios de proprietário, migrações explícitas, OpenTelemetry via OTLP/HTTPS e backups Restic em RustFS externo. Configure `.env.example` em um arquivo protegido, imagens por digest, senhas distintas, TLS e endpoints reais conforme [Operação](docs/operations.md).

```bash
export GOVTIC_ENV_FILE=/etc/govtic/production.env
./.venv/bin/python -m deploy.operations init-repository
./deploy/bootstrap.sh
./.venv/bin/python -m deploy.operations preflight
```

`bootstrap` é exclusivo da primeira instalação. Atualizações usam `deploy/upgrade.sh IMAGEM@sha256:DIGEST`; web não aplica migrações ao reiniciar. Restaurações falhadas mantêm a plataforma em manutenção. Os procedimentos completos de backup, exercício isolado, rollback, agendamento e liberação estão em [Operação](docs/operations.md).

## Testes e qualidade

Execute a suíte completa:

```bash
./.venv/bin/python -m pytest
```

Verificações usadas antes de integrar uma mudança:

```bash
./.venv/bin/ruff check .
./.venv/bin/ruff format --check .
DJANGO_SETTINGS_MODULE=config.test_settings \
  ./.venv/bin/python manage.py makemigrations --check --dry-run
DJANGO_SETTINGS_MODULE=config.test_settings \
  ./.venv/bin/python manage.py check
DJANGO_SETTINGS_MODULE=config.test_settings \
  ./.venv/bin/python manage.py spectacular \
  --validate --file /tmp/govtic-openapi.yaml
npm run build
```

## Estrutura do repositório

| Caminho | Responsabilidade |
| --- | --- |
| `config/` | Configuração, URLs, WSGI e ASGI. |
| `core/` | Autenticação, unidades, RBAC, auditoria, notificações e fila. |
| `governance/` | Processos, serviços, governança, contratos, topologia e publicação. |
| `compliance/` | Catálogo SCF, programas, avaliações, evidências, achados e auditorias externas. |
| `work/` | Projetos, equipes, tarefas, filas de tarefas e integração com planejamento e demais módulos. |
| `integrations/` | GLPI, webhooks, sincronização e conciliação. |
| `templates/` e `static/` | Interfaces pública e autenticada. |
| `deploy/` e `nginx/` | Inicialização, backup, restauração, proxy e diretório LDAP de demonstração. |
| `tests/` | Testes automatizados. |
| `docs/` | Arquitetura, desenvolvimento, operação e ADRs. |

## Documentação

- [Visão geral da documentação](docs/README.md)
- [Histórias de usuário e critérios de aceitação](docs/historias-de-usuario.md)
- [Arquitetura](docs/architecture.md)
- [Modelagem de dados](docs/modelagem-de-dados.md)
- [Fluxo de dados](docs/fluxo-de-dados.md)
- [Fluxos de negócio](docs/fluxos.md)
- [Desenvolvimento e testes](docs/development.md)
- [Operação, backup e restauração](docs/operations.md)
- [Decisões arquiteturais](docs/adr/README.md)

## Segurança

- Não versione `.env`, senhas, tokens, certificados, backups ou dados institucionais.
- Use HTTPS, valide o TLS do LDAP e mantenha `DJANGO_DEBUG=false` em produção.
- Trate o banco e seus backups como material sensível.
- Preserve a segregação entre editor e publicador e conceda papéis no menor escopo necessário.
