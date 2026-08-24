# GovTIC

Plataforma aberta de governança de TIC para organizações públicas, construída em Django. O sistema reúne gestão de processos e serviços de TI, contratos, fornecedores, objetivos, riscos, indicadores, continuidade, mudanças, topologia, publicação de informações e integração com o GLPI.

O projeto é distribuído sob a licença [AGPL-3.0](LICENSE).

> **Convenção desta máquina:** use sempre Podman. Não use `docker` nem `docker compose`. Os exemplos deste README usam `podman` e `podman compose`.

## Principais recursos

- catálogo hierárquico de processos de TI e catálogo de serviços;
- relações canônicas entre processos, serviços, componentes e contratos na topologia;
- RBAC global ou por unidade organizacional;
- objetivos, decisões, riscos, indicadores e medições;
- avaliação de mudanças com snapshot de impacto e conflitos de janela;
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
- Bootstrap, HTMX e Cytoscape empacotados localmente;
- Podman 5 e Podman Compose.

## Início rápido para desenvolvimento

### 1. Instale as dependências

O projeto usa `uv` para Python e npm para os ativos web:

```bash
uv sync --frozen
npm ci
npm run build
```

Todos os comandos Python do projeto devem usar o ambiente virtual `.venv`.

### 2. Inicie o PostgreSQL com Podman

Crie o arquivo de configuração e defina pelo menos uma senha forte para o banco:

```bash
cp .env.example .env
```

Para desenvolvimento local, ajuste em `.env`:

```dotenv
POSTGRES_PASSWORD=uma-senha-local-forte
HTTP_PORT=8080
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

## Pilha completa com Podman

Para uma implantação com TLS terminado pelo Nginx do projeto, configure `.env`, os caminhos do certificado e da chave e execute:

```bash
podman compose -f compose.yml -f compose.tls.yml up -d --build
podman compose -f compose.yml -f compose.tls.yml ps
podman compose -f compose.yml -f compose.tls.yml logs -f web worker proxy postgres
```

O serviço `web` aplica migrações e coleta os arquivos estáticos antes de iniciar o Gunicorn. O `worker` inicia após a aplicação ficar saudável.

O `compose.yml` sem TLS pressupõe um terminador HTTPS confiável à frente do Nginx. Como os cookies autenticados são seguros fora do modo debug, HTTP direto não é adequado para a área de gestão em uma configuração de produção.

Para encerrar os serviços sem remover os volumes:

```bash
podman compose -f compose.yml -f compose.tls.yml down
```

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
| `integrations/` | GLPI, webhooks, sincronização e conciliação. |
| `templates/` e `static/` | Interfaces pública e autenticada. |
| `deploy/` e `nginx/` | Inicialização, backup, restauração, proxy e diretório LDAP de demonstração. |
| `tests/` | Testes automatizados. |
| `docs/` | Arquitetura, desenvolvimento, operação e ADRs. |

## Documentação

- [Visão geral da documentação](docs/README.md)
- [Arquitetura](docs/architecture.md)
- [Desenvolvimento e testes](docs/development.md)
- [Operação, backup e restauração](docs/operations.md)
- [Decisões arquiteturais](docs/adr/README.md)

## Segurança

- Não versione `.env`, senhas, tokens, certificados, backups ou dados institucionais.
- Use HTTPS, valide o TLS do LDAP e mantenha `DJANGO_DEBUG=false` em produção.
- Trate o banco e seus backups como material sensível.
- Preserve a segregação entre editor e publicador e conceda papéis no menor escopo necessário.
