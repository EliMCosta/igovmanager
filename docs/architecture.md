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

Os objetivos e critérios estão em [Histórias de usuário](historias-de-usuario.md), os relacionamentos em [Modelagem de dados](modelagem-de-dados.md), e as trajetórias de entrada e saída em [Fluxo de dados](fluxo-de-dados.md). As transições de negócio estão em [Fluxos da plataforma](fluxos.md).

## Módulos

| Módulo | Responsabilidade |
| --- | --- |
| `config` | Configuração Django, URLs, WSGI e ASGI. |
| `core` | Unidades organizacionais, RBAC, autenticação LDAP/local, auditoria, notificações e fila de trabalhos. |
| `governance` | Serviços, documentos direcionadores, planejamento PETI/PDTI, OEIs, OETICs, decisões, riscos, indicadores, mudanças, continuidade, fornecedores, contratos, topologia, publicação, importação e exportação. |
| `compliance` | Catálogo SCF, programas, linhas de base, controles, campanhas, avaliações, evidências, achados, auditorias externas, diligências e relatórios. |
| `work` | Projetos, equipes, tarefas manuais e derivadas, filas de tarefas por papel/permissão, colaboração e vínculos operacionais com ações de planejamento. |
| `integrations` | Clientes GLPI 10/11, webhooks, mapeamentos, sincronização e conciliação de conflitos. |
| `templates` e `static` | Interfaces pública e de gestão, com Tailwind CSS compilado, HTMX e Cytoscape empacotados localmente. |

## Interfaces

- Portal público em `/`, `/servicos/`, `/processos/`, `/fornecedores/`, `/contratos/`, `/documentos-direcionadores/`, `/indicadores/`, `/governanca/<slug>/` e `/planejamento/`.
- Interface autenticada em `/gestao/`.
- Conformidade em `/gestao/conformidade/`; projetos e tarefas em `/gestao/projetos/` e `/gestao/tarefas/`.
- Login, logout e saúde em `/conta/`.
- API autenticada e paginada em `/api/v1/`.
- OpenAPI e Swagger autenticados em `/api/v1/schema/` e `/api/v1/docs/`.
- Webhook GLPI em `/api/v1/integracoes/glpi/<connection_id>/webhook`.

## Domínio e persistência

As entidades principais usam UUID. Eventos de auditoria, linhas importadas e webhooks usam identificadores sequenciais quando a ordenação de chegada é relevante.

| Área | Entidades e garantias principais |
| --- | --- |
| Acesso | `OrganizationUnit`, `AccessRole`, `Capability` e `RoleAssignment`, com permissões agrupadas em papéis e atribuição global ou limitada a uma unidade. |
| Catálogo | `Service`, `Supplier` e `Contract`; sinais mantêm seus nós de topologia correspondentes. |
| Contratos | Instrumentos, responsáveis, obrigações, lançamentos financeiros e fiscalizações mensais; valor e vigência atuais são derivados dos instrumentos. |
| Documentos direcionadores | `GuidingDocument` e suas revisões preservam fonte, hash, vigência e aprovação. Planos institucionais (PEI) versionam missão, visão, valores, temas/eixos, OEIs e metas anuais de indicadores (resultados-chave), sem SCF; os demais tipos exigem controles do mesmo catálogo SCF. |
| Governança | OETICs, decisões, riscos e indicadores com escopo organizacional, responsáveis, prazos e evidências. Indicadores estratégicos podem ter como escopo um OEI, reutilizando todo o fluxo de medições. |
| Planejamento de TIC | `PlanningCycle` mantém a identidade estável; revisões da base comum e de PETI/PDTI conservam a cascata documento institucional → OEI → OETIC → meta → ação → necessidade, linhagem, hashes semânticos, snapshots aprovados, decisões, artefatos e períodos de acompanhamento. Ciclos consolidados possuem um plano; ciclos separados possuem exatamente PETI e PDTI, com precedência e vigência validadas. A visão OKR (tema → objetivo → resultados-chave com meta e prazo) é apresentada no PEI e nas revisões de plano, e projetos do `work` podem declarar o OEI preponderante que atendem. |
| Mudanças | Avaliações referenciam o registro do GLPI e preservam um snapshot do impacto, risco, conflitos de janela e decisão. |
| Continuidade | Planos vinculados a serviços ou processos registram estratégia, aprovação, revisão e exercícios frente ao RTO/RPO. |
| Fornecedores | Avaliações periódicas registram qualidade, prazos, suporte, conformidade e planos de melhoria. |
| Cadastros auxiliares | Unidades, responsáveis, papéis e listas configuráveis alimentam os campos de seleção. |
| Conformidade | Catálogo SCF versionado, programas e linhas de base; avaliações com revisão independente, evidências privadas, achados, diligências e relatórios. |
| Trabalho | `Project`, `ProjectMember` e `Task`; tarefas pessoais ou de projeto, filas de tarefas elegíveis e tarefas derivadas reconciliadas com os módulos de origem. |
| Topologia | `TopologyEdge` armazena as arestas e `TopologyReachability` o fecho transitivo para impacto e matriz. Ciclos e combinações inválidas são rejeitados. |
| Publicação | `Publication` representa o fluxo editorial e `PublishedSnapshot` contém a versão pública imutável. Rascunhos nunca alimentam o portal. |
| Integração | `ExternalMapping` conserva a identidade GLPI/local, linhas de base e conflitos; `WebhookEvent` garante idempotência por entrega. |
| Assíncrono | `BackgroundJob` registra prioridade, estado, tentativas, trava, resultado e chave de idempotência. |
| Auditoria | `AuditEvent` forma uma cadeia SHA-256 e é protegido contra alteração e exclusão no PostgreSQL. |

## Escopo de acesso

Os papéis padrão são `ADMIN`, `GOVERNANCE_MANAGER`, `COMPLIANCE_MANAGER`, `SERVICE_ARCHITECT`, `CONTRACT_MANAGER`, `CONTRACT_INSPECTOR`, `EDITOR`, `PUBLISHER`, `AUDITOR` e `VIEWER`. `AccessRole` também permite papéis personalizados, compostos a partir do catálogo protegido de permissões. Papéis padrão são protegidos, e combinações incompatíveis de auditoria e gestão de conformidade são recusadas.

Uma atribuição sem unidade é global; uma atribuição com unidade vale somente para aquela unidade. Escopo de leitura e escopo de escrita são calculados separadamente: possuir leitura em uma unidade não amplia um papel de escrita mantido em outra. A conta superusuária local é uma conta de contingência e ignora o RBAC normal.

O fluxo editorial aplica segregação de funções: quem envia um rascunho para revisão não pode aprovar a mesma revisão. Fornecedores, páginas institucionais, importações, integrações e auditoria exigem papéis globais nas operações que não possuem unidade própria.

Documentos direcionadores usam `governance.guiding_documents.manage` e `governance.guiding_documents.review`. O planejamento acrescenta as permissões `governance.planning.manage`, `contribute`, `approve` e `monitor`. Ciclos institucionais exigem escopo global para elaboração e decisão; nos parciais, a permissão deve cobrir todas as unidades selecionadas. Contribuidores precisam estar autorizados na equipe do ciclo e atuam somente em sua unidade. Conteúdo `RESTRICTED` é limitado à equipe formal, aos registradores das deliberações e a administradores.

## Processamento assíncrono

O worker executa `manage.py runworker` e segue este ciclo:

1. A cada minuto, verifica o agendamento de alertas contratuais, documentos, planejamento e tarefas, rotinas de conformidade, reconciliação de tarefas e sincronizações GLPI. Chaves por dia ou janela e trava consultiva no PostgreSQL evitam agendamento duplicado.
2. Recupera trabalhos cuja trava expirou.
3. Reivindica um trabalho pronto com `SELECT ... FOR UPDATE`; no PostgreSQL usa `SKIP LOCKED`.
4. Executa o handler registrado e persiste o resultado.
5. Em falha, aplica backoff exponencial de 30 segundos até 1 hora; ao esgotar as tentativas, marca o trabalho como `DEAD`.

Chaves únicas tornam idempotentes o agendamento periódico, notificações, importações, exportações, geração dos PDFs de planejamento e entregas de webhook. Um administrador global pode devolver trabalhos mortos à fila pela interface de gestão.

## Planejamento PETI/PDTI

A base comum versionada reúne preparação, diagnóstico, campanha e inventário de necessidades. A preparação seleciona revisões vigentes e aprovadas de planos institucionais; somente seus OEIs podem alinhar necessidades e OETICs. Cada plano possui revisões documentais próprias. Uma aprovação congela três projeções do mesmo snapshot: completa (`restricted`), interna sem itens restritos (`internal`) e pública contendo somente itens explicitamente `PUBLIC`, com marcadores para omissões. O SHA-256 do snapshot exato detecta adulteração; hashes semânticos, que não dependem dos identificadores da revisão, determinam quais aprovações podem ser reaproveitadas na revisão anual.

As três portas formais são plano de trabalho, inventário consolidado e minuta final. Toda necessidade aceita possui justificativa e ao menos um OEI; todo OETIC deriva de um ou mais OEIs e conserva indicador e resultado mensurável; toda ação cobre necessidade aceita com OEI em comum com seu OETIC. Cada decisão aponta para uma instância, um registrador diferente do submetente, parecer, data, referência e ata em PDF seguro ou URL. Decisões e revisões aprovadas são imutáveis. No modo separado, a minuta do PDTI somente avança se estiver vinculada a uma revisão aprovada do PETI, dentro de sua vigência. Uma alteração no PETI invalida o PDTI dependente; uma revisão semanticamente idêntica pode carregar a decisão anterior com a linhagem auditada. Uma nova revisão do plano institucional não invalida planos aprovados, mas gera pendência e bloqueia novas submissões apoiadas na fonte anterior.

Após aprovação, o worker gera PDF interno completo e PDF público com marcadores de omissão. Contrapartes assinadas externamente são novos artefatos imutáveis e podem ser retiradas apenas com justificativa. A publicação usa o recurso editorial `PLAN`, exige PDF público pronto e mantém editor e publicador segregados. O portal lê apenas `PublishedSnapshot`, aplica ETag/cache e prefere o PDF público assinado vigente.

O acompanhamento não altera o documento aprovado. Responsáveis mantêm dados provisórios de ações, indicadores, orçamento e riscos; a coordenação fecha um período em snapshot e o registrador designado aprova ou devolve. Painéis oficiais consideram exclusivamente o último período aprovado. Alertas diários deduplicados cobrem campanhas, ações e marcos vencidos, fechamento dos períodos e revisão anual.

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
- Webhooks exigem HMAC-SHA-256 e timestamp dentro de cinco minutos; a entrega é deduplicada antes de entrar na fila.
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
- A suíte padrão usa SQLite; `config.postgres_test_settings` permite regressões em PostgreSQL com banco descartável. Travas consultivas, `SKIP LOCKED`, triggers de imutabilidade, extensões e CTEs do PostgreSQL precisam de validação adicional em um ambiente de integração antes de uma liberação de produção.
- A fila no banco atende à escala atual, mas não oferece isolamento e recursos de um broker dedicado.
