# Operação

## Preparação de produção

Copie o exemplo, restrinja suas permissões e substitua todos os valores de exemplo:

```bash
cp .env.example .env
chmod 600 .env
```

No mínimo, configure senhas fortes e distintas, `DJANGO_SECRET_KEY`, hostname público, origem CSRF e certificados. Não versione `.env`, certificados, chaves, backups ou planilhas reais.

## Inicialização

Com TLS terminado pelo próprio Nginx:

```bash
podman-compose -f compose.yml -f compose.tls.yml up -d --build
```

O `web` espera o PostgreSQL, executa migrações e `collectstatic`, e inicia Gunicorn. O `worker` inicia depois que a saúde do `web` passa. O endpoint de saúde é `/conta/saude/` e inclui uma consulta ao banco.

O `compose.yml` sem a sobreposição TLS só deve ser usado atrás de um terminador HTTPS confiável que preserve `Host` e envie `X-Forwarded-Proto: https`. Como os cookies são seguros em produção, acesso HTTP direto não é um modo válido para a interface autenticada.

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

Os logs são estruturados em uma linha e incluem `request_id`; o mesmo UUID volta no cabeçalho `X-Request-ID`. Preserve esse cabeçalho no proxy ou cliente para correlacionar falhas.

```bash
podman-compose -f compose.yml logs -f web worker proxy postgres
```

Verifique rotineiramente:

- saúde do `web` e do PostgreSQL;
- trabalhos `RETRY` e `DEAD` em `/gestao/fila/`;
- `last_sync_at`, `last_error` e conflitos das conexões GLPI;
- falhas de envio em notificações;
- ocupação dos volumes `postgres_data`, `private_media`, `static_data` e `nginx_cache`;
- validade dos certificados e sucesso dos backups.

O endpoint de saúde confirma disponibilidade do processo e do banco, mas não testa LDAP, SMTP nem GLPI.

## Backup

O script interrompe temporariamente `web` e `worker` para impedir escritas e cria um conjunto único `tar.gz` com o dump PostgreSQL, o volume privado de evidências/relatórios, manifesto e checksums SHA-256 internos. O pacote também recebe um checksum externo. Grave os dois arquivos em armazenamento externo, criptografado e com controle de acesso, pois contêm dados pessoais, credenciais e evidências.

```bash
BACKUP_DIR=/caminho/restrito deploy/backup.sh
```

Monitore o código de saída, a existência do pacote e de seu `.sha256`, e faça testes periódicos de restauração.

## Restauração

A restauração é destrutiva para o banco e para o volume privado do destino. Confirme o ambiente e o pacote antes de executar. O script exige e valida o checksum externo, valida o manifesto e os checksums internos, interrompe `web` e `worker`, restaura banco e mídia como um conjunto e reinicia os serviços mesmo após uma falha.

```bash
CONFIRM_RESTORE=govtic deploy/restore.sh /caminho/govtic-AAAAMMDDTHHMMSSZ.tar.gz
```

Depois, valide saúde, migrações, login, portal público, fila e uma amostra dos registros restaurados.

## Atualização

Antes de atualizar:

1. Execute a suíte e os checks descritos em [Desenvolvimento e testes](development.md).
2. Gere e valide um backup.
3. Construa a nova imagem com tag imutável e defina `GOVTIC_IMAGE`.
4. Atualize os serviços; o `web` aplica as migrações antes de aceitar tráfego.
5. Acompanhe logs, saúde, fila e sincronizações GLPI.

Não execute duas versões com migrações incompatíveis ao mesmo tempo.
