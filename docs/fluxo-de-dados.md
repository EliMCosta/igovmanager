# Fluxo de dados

Este guia descreve onde os dados entram, são validados, persistidos e consumidos. Complementa os [fluxos de negócio](fluxos.md), a [modelagem](modelagem-de-dados.md) e a [arquitetura](architecture.md).

## Contexto e armazenamento

```mermaid
flowchart LR
    U[Usuário autenticado / cliente API] -->|Formulário, JSON ou upload| W[Web Django]
    C[Cidadão] -->|Consulta pública| N[Nginx]
    N --> W
    W <-->|Identidade e grupos| L[LDAP]
    W <-->|Dados e fila| DB[(PostgreSQL)]
    W <-->|Arquivos autorizados| F[(Mídia privada)]
    K[Worker Django] <-->|Jobs, dados e resultados| DB
    K <-->|Evidências e arquivos gerados| F
    K <-->|Sincronização| G[GLPI]
    G -->|Webhook assinado| W
    K -->|Notificações| S[SMTP]
    N -->|CSS, JavaScript e imagens| A[(Arquivos estáticos)]
```

Em produção, tráfego externo chega pelo proxy. Web e worker compartilham banco e mídia privada, mas executam em processos distintos. O agendador integra o worker. Arquivos estáticos são públicos; evidências, anexos e relatórios privados são entregues por rotas que verificam acesso. Banco e mídia privada formam um conjunto para backup e restauração.

## Requisição de gestão

1. Middleware estabelece sessão, proteções HTTP e identificador de requisição. Rotas protegidas verificam autenticação.
2. View ou API filtra objetos pelo escopo do usuário; formulários e serializers validam a entrada.
3. Serviços aplicam permissões, participação, segregação e transições do domínio. Modelos, sinais e constraints complementam a validação.
4. Operações que exigem atomicidade usam transações e, quando necessário, travam registros. São persistidos dados, eventos e trabalhos associados conforme o fluxo.
5. A resposta devolve página/fragmento HTML, JSON ou erro. Trabalho assíncrono tem estado próprio; aceitar o pedido não significa concluir o processamento.

O código distribui essas verificações entre camadas; não se deve pressupor que toda regra está em um serializer ou em `Model.clean()`. Fontes: [URLs](../config/urls.py), [permissões](../core/permissions.py), [serviços de trabalho](../work/services.py), [workflow de conformidade](../compliance/services/workflow.py).

## Matriz de entradas, transformações e saídas

| Entrada | Transformação e persistência | Consumo / saída |
| --- | --- | --- |
| Login LDAP | Bind, busca de identidade e grupos; sincronização de usuário e atribuições. | Sessão autenticada e permissões no escopo. |
| Processos, serviços e contratos | Validação do cadastro, nós canônicos e arestas; atualização do fecho transitivo. | Catálogos, grafo, matriz e consulta de impacto. |
| PEI e necessidades | Revisões documentais, alinhamentos, pontuação e deliberações. | Planos PETI/PDTI aprovados, snapshots e PDFs. |
| Atualizações de execução | Registros por período; fechamento em snapshot e decisão. | Painel oficial do último período aprovado. |
| Responsabilidades dos módulos | Reconciliação por chave de origem; atualização ou encerramento de `Task`. | Lista de tarefas e acompanhamento do trabalho. |
| Catálogo SCF e requisitos | Importação validada, release, composição e ativação de linha de base. | Controles efetivos e campanhas de avaliação. |
| Testes e evidências | Validação de arquivo, mídia privada, avaliação e revisão. | Resultado aprovado, achados e relatórios. |
| Conteúdo editorial | Submissão e aprovação por outro usuário; snapshot imutável. | Portal público e validadores de cache. |
| CSV de contratos | Lote, validação em staging, confirmação e aplicação atômica. | Contratos atualizados e resultado por linha. |
| Solicitação de exportação/relatório | Job gera arquivo e registra estado e metadados. | Download autorizado, sujeito às regras de validade do recurso. |
| API/webhook GLPI | Autenticação/assinatura, normalização, mapeamento e comparação de linhas de base. | Objetos locais atualizados ou conflito aguardando conciliação. |

## Publicação: do dado interno ao portal

```mermaid
sequenceDiagram
    actor E as Editor
    participant W as Web / publicação
    participant DB as PostgreSQL
    actor P as Publicador distinto
    participant V as Portal público
    E->>W: Preparar e submeter conteúdo
    W->>DB: Persistir Publication em revisão
    P->>W: Aprovar revisão
    W->>W: Validar escopo e segregação
    W->>DB: Criar PublishedSnapshot com checksum
    V->>DB: Consultar snapshot não retirado
    DB-->>V: Conteúdo aprovado
```

Alterar o cadastro original não altera o snapshot. Nova divulgação requer nova aprovação; retirada preserva o histórico e remove a exposição. Planejamento fornece projeção pública com omissões de itens internos/restritos e exige artefato público pronto. Respostas autenticadas recebem `private, no-store`; o cache público e ETag se aplicam conforme a rota e sessão.

Fontes: [publicação](../governance/services/publication.py), [views públicas](../governance/public_views.py), [ADR de snapshots](adr/0004-publicacao-por-snapshots-imutaveis.md).

## Fila e falhas

```mermaid
flowchart LR
    R[Requisição ou agendador] --> Q[(BackgroundJob)]
    Q --> C[Worker reivindica job]
    C --> H[Handler do domínio]
    H -->|Sucesso| O[Resultado persistido / SUCCEEDED]
    H -->|Falha com tentativas restantes| B[RETRY com backoff]
    B --> Q
    H -->|Tentativas esgotadas| D[DEAD]
```

A reivindicação usa trava transacional e `SKIP LOCKED` no PostgreSQL. Travas expiradas são recuperadas; falhas recebem novas tentativas com espera crescente. Idempotência de enfileiramento não equivale a execução exatamente uma vez: efeitos externos e persistência precisam considerar repetição. Falhas definitivas ficam visíveis para tratamento operacional.

O agendador enfileira alertas de contratos, documentos, planejamento e tarefas, rotinas de conformidade, reconciliação de tarefas e sincronizações GLPI. Os intervalos e as chaves por dia/janela evitam reenfileiramento periódico duplicado. Fontes: [fila](../core/jobs.py), [agendador](../core/scheduler.py), [worker](../core/management/commands/runworker.py).

## Integração GLPI e tarefas derivadas

No webhook, a aplicação verifica conexão, timestamp e HMAC antes de persistir a entrega e agendar o processamento. A repetição do identificador de entrega não produz novo processamento. O worker normaliza o objeto, consulta `ExternalMapping` e aplica as regras de cada tipo. Fornecedores e contratos podem exigir conciliação quando ambos os lados mudam; itens de configuração e vínculos seguem regras próprias. O GLPI mantém os tickets transacionais.

As tarefas de `work` são outra projeção: responsabilidades e pendências operacionais são reconciliadas por chave de origem. Sinais `post_save` sincronizam responsabilidades ao salvar as origens acompanhadas; a rotina periódica também recompõe a visão. Ações de atribuição podem atualizar campos permitidos no módulo por adaptador. A conclusão de uma tarefa gerenciada segue o estado da origem; anexos ou comentários na tarefa não substituem evidência ou decisão formal exigida pelo domínio.

Fontes: [webhook](../integrations/views.py), [sincronização](../integrations/sync.py), [reconciliação](../work/reconciliation.py), [sinais](../work/signals.py), [adaptadores](../work/source_adapters.py).

## Proteção e rastreabilidade

Dados pessoais, segredos de integração e evidências permanecem na área autenticada e nos armazenamentos privados. A publicação é uma transformação explícita de conteúdo autorizado. Eventos de auditoria encadeiam hashes; logs incluem `request_id`, mas não substituem o histórico do domínio. Estado do job, resposta HTTP, envio de e-mail e confirmação externa são resultados distintos e devem ser consultados separadamente.

As [histórias de usuário](historias-de-usuario.md) apontam testes existentes para cada área; [Desenvolvimento e testes](development.md) explica sua execução. As garantias de concorrência e imutabilidade específicas do PostgreSQL exigem validação nesse banco.
