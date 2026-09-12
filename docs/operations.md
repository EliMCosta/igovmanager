# Operação

## Preparação de produção

Copie o exemplo, restrinja suas permissões e substitua todos os valores de exemplo:

```bash
cp .env.example .env
chmod 600 .env
```

No mínimo, configure senhas fortes e distintas, `DJANGO_SECRET_KEY`, hostname público, origem CSRF e certificados. Não versione `.env`, certificados, chaves, backups ou planilhas reais.

## Inicialização

Use uma única conta de serviço Podman no host e instale o checkout em `/opt/govtic` (ajuste os caminhos das unidades se necessário). O host operacional precisa de Podman, `podman-compose` e do ambiente virtual do projeto (`uv sync --frozen`). O usuário deve poder ler a configuração protegida em `/etc/govtic/production.env`.

Configure `GOVTIC_IMAGE` e `RESTIC_IMAGE` como referências `repositório@sha256:...` de imagens já construídas/baixadas e verificadas. `POSTGRES_USER`/`POSTGRES_PASSWORD` identificam o proprietário do banco; `POSTGRES_RUNTIME_USER`/`POSTGRES_RUNTIME_PASSWORD` são distintos e exclusivos de web/worker. Somente o serviço pontual `maintenance` recebe as credenciais do proprietário. Não execute web ou worker com esse papel.

Configure `COMPOSE_PROJECT_NAME` e `COMPOSE_FILE` no arquivo de ambiente. Exemplo com TLS local: `COMPOSE_FILE=compose.yml:compose.tls.yml`. Os comandos usam esse mesmo projeto, arquivo e conjunto de sobreposições; não carregam `.env` com `source`.

```bash
export GOVTIC_ENV_FILE=/etc/govtic/production.env
./.venv/bin/python -m deploy.operations init-repository
./deploy/bootstrap.sh
./.venv/bin/python -m deploy.operations preflight
```

A inicialização recusa banco já migrado. Ela aplica migrações com o proprietário, concede permissões mínimas ao papel de execução, reconcilia tarefas, publica estáticos e verifica a implantação. Reiniciar web **não executa migrações**; apenas recusa iniciar com migrações pendentes. Para uma instalação já existente, faça uma cópia de recuperação com a versão e o procedimento anteriores antes da transição, pare proxy/web/worker, execute as migrações e `deploy.provision_database` com o serviço `maintenance`, publique os estáticos e execute o preflight antes de iniciar web/worker com as credenciais novas.

Os endpoints `/conta/vivo/` (processo) e `/conta/pronto/` (banco) não consultam sessões/LDAP nem redirecionam para HTTPS. `/conta/saude/` é um alias de prontidão. Falhas do banco retornam `503` sem detalhes. Esses endpoints não devem ser cacheados. O Compose sem TLS requer um terminador HTTPS confiável e restrição de acesso à porta HTTP do proxy.

## Variáveis importantes

| Variável | Uso |
| --- | --- |
| `DJANGO_SECRET_KEY` | Assinatura criptográfica do Django; obrigatória fora de debug. |
| `DJANGO_ALLOWED_HOSTS` | Hosts separados por vírgula. |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | Origens HTTPS completas separadas por vírgula. |
| `DJANGO_SECURE_SSL_REDIRECT` | Deve ser `true` quando o aplicativo recebe indicação HTTPS correta. |
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | Banco principal. |
| `LDAP_*` | Conexão, busca, grupos, TLS e mapeamento de papéis. |
| `SMTP_*`, `DEFAULT_FROM_EMAIL` | Entrega de notificações. |
| `JOB_*` | Polling, expiração de trava e número máximo de tentativas. |
| `PUBLIC_CACHE_SECONDS` | TTL das respostas públicas. |
| `GUNICORN_WORKERS`, `GUNICORN_THREADS` | Concorrência do processo web. |
| `PRIVATE_MEDIA_ROOT` | Diretório privado de evidências e relatórios; nunca deve ser exposto pelo proxy. |

## LDAP e papéis

`LDAP_GROUP_ROLE_MAP` é um objeto JSON indexado pelo DN completo e normalizado do grupo. Uma string concede um papel global; um objeto com `role` e `unit` limita o papel à unidade já cadastrada:

```json
{
  "cn=govtic-leitores,ou=groups,dc=example,dc=gov": "VIEWER",
  "cn=govtic-arquitetos-tic,ou=groups,dc=example,dc=gov": {
    "role": "SERVICE_ARCHITECT",
    "unit": "TIC"
  }
}
```

Também é possível associar uma lista de papéis ao mesmo grupo. Configure `LDAP_PROVIDER_ID` com um identificador estável do diretório e `LDAP_SUBJECT_ATTRIBUTE` com um atributo imutável e único (`entryUUID` no OpenLDAP ou `objectGUID` no Active Directory). Papéis desconhecidos, DNs duplicados e códigos de unidade inexistentes interrompem a sincronização. Use `ldaps://` ou StartTLS e mantenha `LDAP_TLS_VALIDATE=true`; a aplicação aplica StartTLS tanto ao bind de serviço quanto ao bind da senha do usuário.

## Conta administrativa de contingência

Crie a conta local após definir `LOCAL_ADMIN_USERNAME` e uma senha de pelo menos 14 caracteres:

```bash
./.venv/bin/python manage.py bootstrap_admin
```

Em contêiner, forneça `LOCAL_ADMIN_PASSWORD` apenas para a execução do comando; não a mantenha no ambiente permanente. O comando autoriza um único cadastro de MFA. No primeiro acesso, a conta permanece restrita à tela de configuração até que o QR Code ou a chave manual sejam cadastrados e o primeiro código TOTP seja confirmado.

Executar novamente o comando preserva a credencial MFA existente. Em caso de perda do autenticador, redefina a senha e force um novo cadastro explicitamente:

```bash
./.venv/bin/python manage.py bootstrap_admin --reset-mfa
```

O cadastro e o reset do MFA geram eventos de auditoria sem registrar segredo, URI ou códigos. O reset de senha invalida as sessões existentes.

Na atualização de uma instalação anterior, remova `LOCAL_ADMIN_TOTP_SECRET`. Contas existentes sem uma credencial individual falham de forma fechada: redefina a senha e autorize um novo cadastro explicitamente com `bootstrap_admin --reset-mfa`. Até a execução do comando, conhecer somente a senha antiga não permite substituir o segundo fator.

## Observabilidade

Web, worker e operações exportam traces, métricas e logs via OTLP HTTP/protobuf com TLS verificado. Configure `OTEL_SDK_DISABLED=false`, `OTEL_EXPORTER_OTLP_ENDPOINT`, os cabeçalhos de autenticação em `OTEL_EXPORTER_OTLP_HEADERS` e `OTEL_RESOURCE_ATTRIBUTES=deployment.environment.name=production`. Endpoints específicos por sinal também são aceitos. Para uma CA institucional, monte o PEM em web/worker/maintenance por uma sobreposição Compose e informe o caminho interno em `OTEL_EXPORTER_OTLP_CERTIFICATE`. O monitor executado no host também precisa de um caminho legível para essa CA.

O padrão é amostragem parent-based de 10% e exportação de métricas a cada 60 segundos. Os exportadores são criados após o fork do Gunicorn e usam filas limitadas e timeout de três segundos. Indisponibilidade do coletor não bloqueia requisições; mensagens podem ser descartadas quando a fila enche. Retenção operacional recomendada no backend: 30 dias; auditoria de negócio permanece no PostgreSQL sem exclusão automática.

Os logs JSON contêm chamada de origem, nível, tipo de exceção e IDs de requisição/trace/span/job/release. Textos livres de mensagens, argumentos, stack traces e mensagens de exceção são omitidos para impedir vazamento de documentos e credenciais. Traces também removem URLs completas, SQL, corpos, cabeçalhos e eventos livres. Para investigar, correlacione IDs e o ponto do código com a interface restrita de fila e auditoria. Não aumente a coleta de conteúdo sensível em produção.

`deploy/observability/dashboard.json` é importável no Grafana com uma fonte Prometheus que receba OTLP. `deploy/observability/alerts.yml` contém regras para nomes OTLP normalizados no formato Prometheus. Em outro backend, configure painéis/regras equivalentes com os mesmos sinais e limiares. Restrinja as consultas ao ambiente de produção e confirme os nomes efetivamente normalizados pelo backend. Esses arquivos não provisionam um backend local.

Defina o responsável operacional e destinatários no backend, configure um probe HTTPS **externo ao host GovTIC**, e teste a entrega dos alertas antes do lançamento. O monitor local complementa esse probe; não consegue detectar sozinho a perda do próprio host. Alertas cobrem disponibilidade/telemetria ausente, erros >1%, p95 >1s, worker sem progresso por 900s (ajuste junto com `JOB_LOCK_TIMEOUT_SECONDS`), fila atrasada/dead, backup >24h, auditoria, repositório, exercício, espaço livre <15% e certificado com menos de 14 dias.

## Agendamento

As unidades fornecidas são de **usuário**, executadas pela mesma conta que possui os contêineres. Ajuste `WorkingDirectory`, `ExecStart` e `GOVTIC_ENV_FILE` se o checkout não estiver em `/opt/govtic`. Garanta a permanência do gerenciador de usuário com linger conforme a política do host.

```bash
mkdir -p ~/.config/systemd/user
cp deploy/systemd/* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now govtic-backup.timer govtic-repository.timer \
  govtic-audit.timer govtic-drill.timer govtic-monitor.timer
systemctl --user list-timers 'govtic-*'
```

Backup: diariamente às 02h; integridade do repositório: domingos às 04h; auditoria: diariamente às 05h; restauração isolada: dia 1 às 06h; monitor: a cada minuto. Horários usam o fuso do host. Timers de calendário são persistentes. Todos os comandos de manutenção compartilham o lock da conta em `~/.local/state/govtic/maintenance.lock`; não opere o mesmo host por contas independentes. Sobreposições de tarefas falham explicitamente e devem ser reagendadas. Monitore os códigos de saída e `journalctl --user -u 'govtic-operation@*'`.

## Backup

Use um bucket dedicado no RustFS **externo ao host**, com HTTPS e credenciais limitadas a esse repositório. `RESTIC_REPOSITORY=s3:https://rustfs.example.gov.br/bucket`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` e `RESTIC_PASSWORD_FILE` configuram o cliente. O arquivo da senha Restic deve ter modo 0600; preserve uma cópia recuperável em custódia independente. A senha não entra na cópia de configuração. `RESTIC_CACERT` permite uma CA personalizada sem desativar verificação TLS. O cliente Restic usa contêiner temporário, imagem por digest e rede do host para alcançar o endpoint de backup.

```bash
export GOVTIC_ENV_FILE=/etc/govtic/production.env
./deploy/backup.sh
./.venv/bin/python -m deploy.operations check-repository
```

O comando registra o conjunto `govtic-backup-v3`: dump PostgreSQL, mídia privada, configuração/segredos necessários à recuperação e manifesto JSON com checksums, imagem, versão/tamanho do banco, migrações e checkpoint da auditoria. `BACKUP_CONFIG_PATHS` deve listar diretórios/arquivos externos de recuperação, separados por `:`. Liste arquivos regulares; links simbólicos são recusados. Inclua certificados, CAs, configuração do agendador e arquivos de segredo utilizados por sobreposições.

O proxy, worker e web param durante a captura consistente. Serviços anteriormente ativos voltam após a captura; o comando só informa sucesso quando o snapshot chega ao RustFS. Upload malsucedido preserva os arquivos locais em `BACKUP_DIR`, com permissões restritas, para investigação. Remova esses resíduos somente após garantir uma cópia remota válida. Mantenha o filesystem local protegido e monitore seu espaço.

Retenção: 14 diários, oito semanais e 12 mensais. Snapshots de atualização recebem a tag `govtic-rollback` e são preservados independentemente dessa política; retire a tag somente após aceitar a versão e dispensar explicitamente aquele ponto de retorno. A checagem semanal lê os dados do repositório e executa prune. Checksums identificam corrupção; a autenticação/criptografia Restic protege o conjunto remoto. Credenciais do bucket não devem ser reutilizadas pela aplicação. RustFS, IAM, redundância de armazenamento e custódia da chave continuam sob responsabilidade da infraestrutura.

## Restauração

A restauração substitui o banco e a mídia do projeto confirmado. Obtenha um ID explícito de snapshot; nunca selecione implicitamente uma cópia para restauração destrutiva. Recupere previamente a imagem indicada no manifesto, a configuração e as credenciais. Os arquivos de configuração são preservados no snapshot para recuperação manual e não são aplicados automaticamente ao host.

```bash
export GOVTIC_ENV_FILE=/etc/govtic/production.env
# GOVTIC_IMAGE no arquivo deve corresponder exatamente à imagem do manifesto.
CONFIRM_RESTORE=govtic ./deploy/restore.sh ID_DO_SNAPSHOT
```

O fluxo baixa e valida o conjunto, testa formato do dump, caminhos e espaço, interrompe serviços e prepara a mídia em staging. Em seguida recria o banco, restaura os arquivos, reaplica permissões, verifica migrações e checkpoint da auditoria, publica estáticos e limpa cache. **Qualquer falha após o início da substituição mantém os serviços parados.** Examine o estado em `BACKUP_DIR/PROJETO-operations.json` e restaure novamente uma cópia validada; não inicie manualmente uma combinação incompleta.

Backups antigos `govtic-backup-v2` não contêm configuração/imagem/checkpoints suficientes para este fluxo. Preserve o procedimento e a imagem originais para sua recuperação e gere um snapshot v3 antes de adotar as atualizações automatizadas. Nunca descarte a única cópia antiga.

## Exercício isolado e atualização

Crie `/etc/govtic/drill.env` com projeto diferente terminado em `-drill`, portas publicadas somente em `127.0.0.1`, volumes nomeados exclusivos e `COMPOSE_FILE=compose.yml:compose.tls.yml:compose.drill.yml`. A rede interna bloqueia contatos dos jobs restaurados com LDAP/SMTP/GLPI de produção. Configure `GOVTIC_DRILL_ENV_FILE` no ambiente principal. A infraestrutura de teste precisa estar dimensionada e ter as imagens/certificados necessários.

```bash
./.venv/bin/python -m deploy.operations drill
./.venv/bin/python -m deploy.operations verify-audit
./deploy/upgrade.sh REGISTRO/govtic@sha256:DIGEST_CANDIDATO
CONFIRM_RESTORE=govtic ./deploy/rollback.sh
```

O exercício exige uma cópia com menos de 24 horas, usa as credenciais do destino para o banco, verifica restauração, permissões, saúde e auditoria, mede o tempo contra quatro horas e para os serviços de teste ao concluir. Os volumes ficam disponíveis para inspeção. Valide também login/TOTP, autorização, download privado, páginas públicas, API e trabalhos representativos na instância isolada. Uma pequena base sintética não comprova o RTO de uma base de produção maior.

A atualização valida a imagem candidata, cria backup remoto com os escritores parados, registra imagem anterior/candidata/snapshot, migra uma vez, recria os contêineres e verifica seus IDs de imagem antes de reabrir o proxy. Em falha permanece em manutenção. O rollback usa imagem **e** snapshot anteriores, com confirmação explícita; não executa migrações reversas. A imagem selecionada é persistida no arquivo de ambiente. Não sobrescreva `GOVTIC_IMAGE` por uma variável de shell antiga. A imagem anterior recebe a tag local `localhost/govtic-rollback-PROJETO:previous`; preserve também seu digest no registro recuperável. Não remova as imagens anteriores ainda necessárias às cópias retidas, nem execute `podman image prune --all` enquanto forem necessárias.

Para atualização de versão major do PostgreSQL, provisione outro projeto e volume vazio com a versão suportada e use `restore ID --allow-major-upgrade`; o comando recusa downgrade. Revalide extensões, permissões, dados e desempenho antes de mudar o tráfego. Não aponte a imagem nova para o volume físico antigo.

## Credenciais e liberação de produção

Rotacione a senha de execução em janela de manutenção: altere o arquivo protegido, execute `python -m deploy.provision_database` pelo serviço `maintenance`, recrie web/worker e rode preflight. A senha do proprietário existente deve ser alterada no PostgreSQL, além da configuração; mudar apenas `POSTGRES_PASSWORD` não altera um cluster inicializado. Atualize a custódia de recuperação e faça um novo backup após rotação. Rotacione tokens OTLP/RustFS com as ferramentas de seus provedores, teste conexão e só depois revogue o token anterior. A rotação de `DJANGO_SECRET_KEY` invalida sessões existentes; planeje novo login/TOTP. Não imprima credenciais em comandos registrados ou logs.

Antes do lançamento, execute o gate de release em `deploy/release_check.sh`, os testes PostgreSQL e um exercício com volume de dados representativo. Confirme HTTPS/host/CSRF, acesso por menor privilégio, snapshots recuperáveis, timers ativos, métricas/traces/logs no backend, probe externo e recebimento de alertas pelo responsável. Registre evidências operacionais de RPO/RTO e dos testes de upgrade/rollback. A implantação não está aprovada apenas porque os testes locais passaram; endpoints, certificados, destino de alertas e dados reais dependem do operador.
