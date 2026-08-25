# Arquitetura

## Visão geral

O sistema é um monólito modular Django. A mesma imagem executa dois processos independentes: o servidor web e o worker assíncrono. PostgreSQL é a fonte de verdade em produção; o Nginx termina ou recebe o tráfego TLS, entrega arquivos estáticos e aplica cache apenas ao portal público.

```mermaid
flowchart LR
    U[Usuários e clientes de API] --> N[Nginx]
    N --> W[Web Django / Gunicorn]
    W --> P[(PostgreSQL)]
    K[Worker Django] --> P
    K --> G[GLPI]
    G -->|Webhook HMAC| W
    W --> L[LDAP]
    K --> M[SMTP]
```

Não há broker externo. Trabalhos, tentativas, travas e resultados são persistidos no PostgreSQL.

Os fluxos de negócio implementados estão em [Fluxos da plataforma](fluxos.md).

## Módulos

| Módulo | Responsabilidade |
| --- | --- |
| `config` | Configuração Django, URLs, WSGI e ASGI. |
| `core` | Unidades organizacionais, RBAC, autenticação LDAP/local, auditoria, notificações e fila de trabalhos. |
| `governance` | Serviços, objetivos, decisões, riscos, indicadores, mudanças, continuidade, fornecedores, contratos, topologia, publicação, importação e exportação. |
| `integrations` | Clientes GLPI 10/11, webhooks, mapeamentos, sincronização e conciliação de conflitos. |
| `templates` e `static` | Interfaces pública e de gestão, com Bootstrap, HTMX e Cytoscape empacotados localmente. |

## Interfaces

- Portal público em `/`, `/servicos/`, `/fornecedores/`, `/contratos/`, `/indicadores/` e `/governanca/`.
- Interface autenticada em `/gestao/`.
- Login, logout e saúde em `/conta/`.
- API autenticada e paginada em `/api/v1/`.
- OpenAPI e Swagger autenticados em `/api/v1/schema/` e `/api/v1/docs/`.
- Webhook GLPI em `/api/v1/integracoes/glpi/<connection_id>/webhook`.

## Domínio e persistência

As entidades principais usam UUID. Eventos de auditoria, linhas importadas e webhooks usam identificadores sequenciais quando a ordenação de chegada é relevante.

| Área | Entidades e garantias principais |
| --- | --- |
| Acesso | `OrganizationUnit` e `RoleAssignment`, com papel global ou limitado a uma unidade. |
| Catálogo | `Service`, `Supplier` e `Contract`; sinais mantêm seus nós de topologia correspondentes. |
| Contratos | Instrumentos, responsáveis, obrigações, lançamentos financeiros e fiscalizações mensais; valor e vigência atuais são derivados dos instrumentos. |
| Governança | Objetivos, decisões, riscos e indicadores com escopo organizacional, responsáveis, prazos e evidências. |
| Mudanças | Avaliações referenciam o registro do GLPI e preservam um snapshot do impacto, risco, conflitos de janela e decisão. |
| Continuidade | Planos vinculados aos serviços registram estratégia, aprovação, revisão e exercícios frente ao RTO/RPO. |
| Fornecedores | Avaliações periódicas registram qualidade, prazos, suporte, conformidade e planos de melhoria. |
| Cadastros auxiliares | Unidades, responsáveis, papéis e listas configuráveis alimentam os campos de seleção. |
| Topologia | `TopologyEdge` armazena as arestas e `TopologyReachability` o fecho transitivo para impacto e matriz. Ciclos e combinações inválidas são rejeitados. |
| Publicação | `Publication` representa o fluxo editorial e `PublishedSnapshot` contém a versão pública imutável. Rascunhos nunca alimentam o portal. |
| Integração | `ExternalMapping` conserva a identidade GLPI/local, baselines e conflitos; `WebhookEvent` garante idempotência por entrega. |
| Assíncrono | `BackgroundJob` registra prioridade, estado, tentativas, trava, resultado e chave de idempotência. |
| Auditoria | `AuditEvent` forma uma cadeia SHA-256 e é protegido contra alteração e exclusão no PostgreSQL. |

## Escopo de acesso

Os papéis são `ADMIN`, `GOVERNANCE_MANAGER`, `SERVICE_ARCHITECT`, `CONTRACT_MANAGER`, `CONTRACT_INSPECTOR`, `EDITOR`, `PUBLISHER`, `AUDITOR` e `VIEWER`.

Uma atribuição sem unidade é global; uma atribuição com unidade vale somente para aquela unidade. Escopo de leitura e escopo de escrita são calculados separadamente: possuir leitura em uma unidade não amplia um papel de escrita mantido em outra. A conta superusuária local é uma conta de contingência e ignora o RBAC normal.

O fluxo editorial aplica segregação de funções: quem envia um rascunho para revisão não pode aprovar a mesma revisão. Fornecedores, páginas institucionais, importações, integrações e auditoria exigem papéis globais nas operações que não possuem unidade própria.

## Processamento assíncrono

O worker executa `manage.py runworker` e segue este ciclo:

1. A cada minuto, agenda alertas contratuais e sincronizações GLPI, usando trava consultiva no PostgreSQL para evitar agendamento duplicado.
2. Recupera trabalhos cuja trava expirou.
3. Reivindica um trabalho pronto com `SELECT ... FOR UPDATE`; no PostgreSQL usa `SKIP LOCKED`.
4. Executa o handler registrado e persiste o resultado.
5. Em falha, aplica backoff exponencial de 30 segundos até 1 hora; ao esgotar as tentativas, marca o trabalho como `DEAD`.

Chaves únicas tornam idempotentes o agendamento periódico, notificações, importações, exportações e entregas de webhook. Um administrador global pode devolver trabalhos mortos à fila pela interface de gestão.

## Topologia

A topologia é um grafo dirigido acíclico. A tabela de arestas é a representação canônica; o fecho transitivo acelera consultas de impacto.

- A inclusão de uma aresta expande o fecho incrementalmente no PostgreSQL.
- Alterações e exclusões reconstroem o fecho com CTE recursiva.
- SQLite usa busca em largura portátil, exclusivamente para testes.
- A visualização limita grafos a 500 nós e profundidade de 1 a 6; a matriz limita cada eixo a 50 itens e informa truncamento.

## Publicação e cache

Somente snapshots aprovados e não retirados são públicos. Cada snapshot possui checksum, revisão, aprovador e data de publicação. No PostgreSQL, trigger e regra de modelo impedem alteração do conteúdo; somente `withdrawn_at` pode mudar.

Respostas anônimas recebem cache público e validadores HTTP. Respostas com sessão autenticada usam `private, no-store`. O Nginx também evita cache quando há cookie de sessão ou `Set-Cookie` na resposta.

## Integração GLPI

- GLPI 10 usa App-Token, User-Token e sessão da API legada.
- GLPI 11 usa o endpoint OAuth configurado e API fixada em `v2.3` nesta versão.
- A direção pode ser somente leitura ou bidirecional.
- Alterações simultâneas local e externa geram conflito explícito; a conciliação escolhe a versão local ou externa.
- Webhooks exigem HMAC-SHA-256. Quando enviado, o timestamp deve estar dentro de cinco minutos; a entrega é deduplicada antes de entrar na fila.
- O GLPI permanece como fonte transacional de tickets. O portal não replica chamados para apuração; indicadores e IMRs recebem medições consolidadas e evidências em nível de governança.
- Avaliações de mudança são cadastradas no portal com a referência/URL do GLPI. A avaliação captura o blast radius vigente e o mantém como evidência da decisão.

## Fluxos de supervisão

- Quem registra uma medição não pode aprová-la; medições aprovadas são imutáveis.
- A fiscalização mensal consolida medições contratuais aprovadas, glosas e recomendação de aceite em uma memória de cálculo imutável.
- Quem solicita ou avalia uma mudança não pode decidir a mesma mudança.
- Alterações em um plano de continuidade aprovado devolvem o plano para revisão.
- Quem realiza uma avaliação de fornecedor não pode aprová-la.
- Valores usados em listas podem ser desativados, preservando os registros históricos que os referenciam.

## Segurança e limites conhecidos

- Produção exige `DJANGO_DEBUG=false`, chave secreta, senha PostgreSQL, hosts permitidos e HTTPS corretamente encaminhado.
- Cookies de sessão e CSRF são `Secure` fora de debug. O aplicativo adiciona CSP, `Permissions-Policy`, proteção contra framing, HSTS e demais cabeçalhos Django.
- A conta local superusuária exige senha e TOTP individual cadastrado pela interface no primeiro acesso; o cadastro depende de autorização explícita criada pelo comando administrativo e nenhuma rota protegida é liberada antes da confirmação. LDAP deve validar TLS em produção.
- O segredo TOTP e as credenciais e tokens GLPI são ocultados da API e da auditoria, mas atualmente ficam armazenados em campos comuns do banco. O acesso ao PostgreSQL e aos backups deve ser tratado como acesso a segredos. Cofre externo ou criptografia em nível de aplicação exigem uma decisão arquitetural futura.
- A suíte automatizada usa SQLite. Travas consultivas, `SKIP LOCKED`, triggers de imutabilidade, extensões e CTEs do PostgreSQL precisam de validação adicional em um ambiente de integração antes de uma liberação de produção.
- A fila no banco atende à escala atual, mas não oferece isolamento e recursos de um broker dedicado.
