# Desenvolvimento e testes

## Pré-requisitos

- Python 3.13 ou 3.14.
- `uv` compatível com o arquivo `uv.lock`.
- Node.js 22 ou posterior e npm.
- PostgreSQL 15 para executar a aplicação; os testes usam SQLite em memória.

Todo comando Python deve usar o ambiente virtual do projeto em `.venv`.

## Preparação

Instale as dependências bloqueadas e gere os ativos locais:

```bash
uv sync --frozen
npm ci
npm run build
```

Para executar o Django fora dos contêineres, disponibilize um PostgreSQL e configure ao menos:

```bash
export POSTGRES_HOST=127.0.0.1
export POSTGRES_DB=govtic
export POSTGRES_USER=govtic
export POSTGRES_PASSWORD='senha-local'
export DJANGO_SECRET_KEY='chave-local-de-desenvolvimento'
./.venv/bin/python manage.py migrate
./.venv/bin/python manage.py runserver
```

Em outro terminal, com as mesmas variáveis:

```bash
./.venv/bin/python manage.py runworker
```

`DJANGO_DEBUG` assume `true` somente no desenvolvimento. Nunca exponha essa configuração em uma rede não confiável.

## Testes

O `pytest` carrega `config.test_settings`, usa SQLite em memória e não depende de planilhas ou serviços externos:

```bash
./.venv/bin/python -m pytest
```

Cobertura com linhas ausentes:

```bash
./.venv/bin/python -m pytest \
  --cov=core --cov=governance --cov=compliance --cov=work --cov=integrations \
  --cov-report=term-missing:skip-covered
```

As integrações GLPI são verificadas com clientes simulados. Testes de carga em `tests/load/` usam k6 e devem apontar apenas para ambientes autorizados.

Há também configuração para regressões em PostgreSQL em `config.postgres_test_settings`. Ela exige `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER`, `POSTGRES_PASSWORD` e `POSTGRES_TEST_DB`, com nome iniciado por `test_govtic_`. Use um banco de testes descartável e selecione essa configuração com `--ds=config.postgres_test_settings` no pytest. Isso permite validar garantias que SQLite não reproduz, como triggers e travas concorrentes.

## Verificações antes de enviar uma mudança

```bash
./.venv/bin/ruff check .
./.venv/bin/ruff format --check .
./.venv/bin/python manage.py makemigrations --check --dry-run
DJANGO_TEST_SQLITE=true ./.venv/bin/python manage.py check
DJANGO_TEST_SQLITE=true ./.venv/bin/python manage.py spectacular \
  --validate --file /tmp/govtic-openapi.yaml
UV_CACHE_DIR=/tmp/govtic-uv-cache uv lock --check --offline
npm run build
npm ls --all
sh -n deploy/start-web.sh deploy/backup.sh deploy/restore.sh
```

O check de implantação deve usar valores descartáveis e configuração equivalente à produção:

```bash
DJANGO_DEBUG=false \
DJANGO_SECRET_KEY='chave-descartavel-comprida-para-o-check' \
POSTGRES_PASSWORD='senha-descartavel' \
DJANGO_ALLOWED_HOSTS='govtic.example' \
DJANGO_CSRF_TRUSTED_ORIGINS='https://govtic.example' \
DJANGO_SECURE_SSL_REDIRECT=true \
./.venv/bin/python manage.py check --deploy
```

## Migrações

Depois de alterar modelos:

```bash
./.venv/bin/python manage.py makemigrations
./.venv/bin/python manage.py migrate
./.venv/bin/python -m pytest
```

Migrações PostgreSQL específicas devem proteger seu código com verificação de `schema_editor.connection.vendor`, para que a suíte SQLite continue executável. Não altere migrações já liberadas; acrescente uma nova migração.

## Ativos web

`npm run build` compila `frontend/app.css` com Tailwind CSS v4 em `static/css/govtic.css` e copia versões bloqueadas de HTMX, Cytoscape, Frappe Gantt, Floating UI e IBM Plex Sans para `static/vendor/`. Use `npm run watch:css` durante o desenvolvimento ou `npm run build:css` para recompilar somente o CSS. O build procura classes completas nos templates, módulos Python e JavaScript; não construa nomes de utilitários por concatenação. O Dockerfile inclui essas fontes no estágio Node antes da compilação e copia o CSS resultante para a imagem final. Não use CDN: a política de conteúdo permite scripts apenas da própria origem.

### Sistema de design

Os tokens vivem em `frontend/tokens.css`: escalas de cor `--gov-{neutral,primary,success,warning,danger,info,violet}-{50…900}` com aliases semânticos (`--gov-ink`, `--gov-muted`, `--gov-bg`, `--gov-surface`, `--gov-border`, `--gov-hover`, `--gov-selected`…) remapeados no tema escuro (`[data-theme=dark]`); espaçamento `--gov-space-1…12`; tipografia `--gov-text-xs…3xl`/`--gov-font-*`/`--gov-leading-*`; elevação `--gov-elevation-1…4`; camadas `--gov-z-*`; movimento `--gov-dur-*`/`--gov-ease-*`. Use sempre os tokens em vez de valores brutos. A densidade compacta é controlada por `[data-density=compact]` (altura de controles e preenchimento de tabelas); tema claro/escuro/sistema e densidade são escolha do usuário no painel de Preferências (`static/js/theme.js`, API `window.govticTheme`).

Componentes em `frontend/components.css`: `.page-header` (cabeçalho de página com eyebrow/descrição/ações), `.ui-table` com `.ui-table-sticky`, `.ui-sort-link`+`th[aria-sort]`, `tr.is-selected`, `.ui-cell-numeric`/`.ui-cell-actions`, `.ui-bulk-bar`, diálogos nativos `dialog.ui-dialog` (+`.ui-dialog-drawer`) acionados por `static/js/dialog.js` (`[data-dialog-open]`/`[data-dialog-close]`), toasts (`window.govticToast` ou cabeçalho HTMX `HX-Trigger: {"govticToast": …}`), `.ui-skeleton`, `.ui-chip`, `.ui-avatar`, `.metric-delta`, estados vazios padronizados (`templates/management/_empty_state.html`). Ícones são símbolos do sprite `static/img/icons.svg` (estilo traço, viewBox 24). Listas seguem o padrão dos exemplares (`task_list.html`, `project_list.html`): page-header, chips de filtros ativos, tabela sticky, células numéricas e estado vazio compartilhado. Detalhes usam `.detail-layout` (conteúdo + rail de resumo ≥1200px). O plano de redesign completo e o mapa de lacunas estão em `docs/ui-ux-redesign-plan.md`.

## API

Com uma sessão autenticada, a documentação interativa fica em `/api/v1/docs/`. Para detectar divergência entre serializers, rotas e OpenAPI, mantenha o comando `spectacular --validate` no ciclo de revisão.

## Gate de release e regressões operacionais

`deploy/release_check.sh` executa a suíte completa, regressões PostgreSQL, Ruff, deriva de migrações, validação OpenAPI, ativos, auditoria das dependências Python/npm, scan das imagens de aplicação/PostgreSQL/nginx/Restic com Trivy e preflight operacional. Informe `GOVTIC_IMAGE`, `TRIVY_IMAGE` por digest e `GOVTIC_ENV_FILE` apontando para uma homologação isolada já inicializada/migrada com a imagem candidata. Configure também `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER`, `POSTGRES_PASSWORD` e `POSTGRES_TEST_DB=test_govtic_release` para um servidor descartável, separado da homologação. Baixe previamente todas as imagens selecionadas pelo Compose e a imagem Restic. O scanner roda em Podman sobre um arquivo de imagem exportado pelo Podman, sem montar o socket do host. O script não publica imagens nem cria commits. Findings de segurança interrompem a liberação e precisam de correção ou decisão explícita fora do script; não há bypass silencioso.

As regressões de produção ficam em `tests/test_production_readiness.py` e `tests/test_production_postgres.py`. Execute o segundo somente contra PostgreSQL descartável com `config.postgres_test_settings`: o teste provisiona um papel temporário e verifica INSERT permitido, UPDATE/DELETE/TRUNCATE/DDL negados e concorrência da cadeia de auditoria. Os modelos históricos de migração continuam sem instrumentação de escrita; os modelos ativos auditados usam transações nas gravações normais e em lote.

A instrumentação OpenTelemetry fica desabilitada por padrão no desenvolvimento (`OTEL_SDK_DISABLED=true`). Produção exige habilitação e configuração HTTPS válida. Teste exportadores em um coletor isolado, incluindo indisponibilidade, privacidade dos payloads e inicialização de múltiplos workers Gunicorn.
