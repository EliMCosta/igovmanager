# Referência de processos (BPMN) × fluxos implementados — 13/10/2026

**Conclusão: os diagramas descrevem bem o caminho principal da maioria dos processos, mas não refletem fielmente os fluxos implementados.** Dos 54 processos, apenas `audit-inspection` e `routine-lifecycle` coincidem com o código, com uma divergência menor cada. Foram encontradas cerca de 200 divergências verificadas no código: 11 altas, ~110 médias e o restante baixas. Há ainda 5 problemas que são do código, não do diagrama.

Código avaliado: `ff238b00`. Os testes de contrato (`tests/unit/test_process_reference_contract.py`, `tests/integration/test_process_reference.py`, `tests/integration/test_process_workflow_links.py`) passam. Eles garantem a consistência estrutural catálogo↔BPMN e acusam mudança nas funções listadas em `sources`. Não verificam se o fluxo desenhado é o que o código faz. Desde 01/10 foram 467 commits; 235 tocaram `process_reference` (quase sempre regravação de digests ou texto), e só 16 alteraram um `.bpmn`.

Método: revisão somente leitura, em 9 lotes por categoria. Para cada processo, o catálogo (nós, fluxos, atores, instruções, regras, destinos) foi comparado com modelos e estados, serviços, views, permissões (`core/access_control.py` e serviços) e jobs. Só entram divergências com evidência `arquivo:linha`. Severidade:
- **Alta:** fluxo desenhado que o código não suporta, ou caminho/estado principal ausente.
- **Média:** ator, saída de gateway, caminho secundário ou job errados ou ausentes.
- **Baixa:** texto ou detalhe.

## Padrões recorrentes

1. **Só o caminho feliz.** Estados terminais e laços implementados quase nunca aparecem: cancelar, pausar/retomar, reabrir, retirar, descartar, expirar, substituir (SUPERSEDED). Afeta projetos, programas, sprints, tarefas, mudanças, releases, melhorias de processo, riscos, exceções, monitoramento, licitação, renovação e outros.
2. **Atores pelo nome do papel, não pela permissão real.** Exemplos:
   - Etapas de planejamento exigem gestor ou coordenador do ciclo (`ensure_cycle_manager`, `consolidate=True`), não "equipe".
   - Contratos exigem `CONTRACTS_INSPECT`, que o papel Gestor de contratos não tem.
   - Melhorias de serviço exigem `GOVERNANCE_MANAGE`, não `SERVICES_MANAGE`.
   - O dono de decisão de governança não ganha direito algum por ser dono.
3. **Passos automáticos ausentes ou desenhados como tarefa manual:**
   - consolidação de mudança por release;
   - rollback automático;
   - expiração de exceções e autorizações;
   - abertura automática de melhorias;
   - cancelamento automático de execuções de fluxo;
   - baseline automática na ativação do projeto;
   - retorno automático de planos táticos quando a estratégia é aprovada.
4. **Reatribuição de revisor ou responsável** existe em quase todo fluxo com revisão independente (documentos, publicação, indicadores, contratos, fornecedores, relatórios, diligências, decisão de planejamento), mas nunca está desenhada.
5. **Gate de autorização do planejamento** (`execution_authority.GATED_MODELS`, `pdca.require_*`), que bloqueia o início de diligências, ações de achado, projetos, tratamento de risco e exercícios, não é mencionado nos processos afetados.
6. **Destinos genéricos.** Muitas tarefas apontam para a lista geral (`management:planning-list`, `compliance:program-list`, `management:grc-report-list`) em vez da página onde a ação acontece.
7. **Fontes erradas.** Em vários processos, a função listada em `sources` não faz o que a tarefa descreve (p.ex. `adopt_demand` em "derivar ações", `move_scrum_card` em "mover cartões entre estados", `require_procurement` como gate do plano). Como o teste de drift só observa essas funções, mudanças no código que de fato executa a etapa passam sem alerta.

## Problemas de código encontrados durante a revisão

| # | Onde | Problema | Status |
|---|---|---|---|
| C1 | `governance/services/bpm.py:420-422`, `governance/bpm_views.py:376` | Iniciar um ciclo de seguimento a partir de um ciclo ainda aberto exclui o anterior da regra de "um ciclo aberto" e não o encerra. O processo fica com dois ciclos abertos. O comentário diz "replaces a stale cycle", mas nada o substitui. | Confirmado |
| C2 | `governance/services/planning_assurance.py:1011` → `planning_value.require` (`planning_value.py:97-100`) | A triagem de demanda aceita o dono ou solicitante com `PLANNING_CONTRIBUTE`, que assim pode triar a própria demanda (adiar, encaminhar). A página de detalhe oferece a ação (`planning_value_views.py:587`). Contraria a intenção de `tests/integration/test_management_journeys.py:34` e a tarefa atribuída só aos gestores (`responsibilities.py:1308-1320`). | Confirmado |
| C3 | `governance/services/planning.py:6448-6451` (`register_legacy_plan`) | A guarda "already has a review in progress" não inclui `APPRAISAL`, então um plano em apreciação do comitê aceita o registro de um plano legado. | Confirmado |
| C4 | `governance/services/risks.py:130` (`approve_risk_policy`) | Só o criador é impedido de aprovar. Qualquer atualizador de governança global pode editar o rascunho de outro (`management_views/risks.py:276-296`) e depois aprová-lo. | Confirmado; decidir se a segregação deve considerar quem editou |
| C5 | `compliance/services/programs.py:1009-1023` (`create_next_baseline`) | Os testes copiados para a nova baseline perdem `approved_revision` e precisam de nova revisão do procedimento antes de campanha ou recorrência. Copiar o ponteiro não basta, porque `ControlTestRevision.test` pertence ao teste de origem. | Decisão de produto: revisão obrigatória ou cópia da revisão aprovada |

Outros comportamentos que talvez sejam bugs, a decidir:
- **Exercícios de continuidade em planos não aprovados:** podem ser planejados e concluídos com plano em rascunho, em revisão ou devolvido (`management_views/continuity.py:367`, `oversight.py:1708-1712`).
- **Lançamentos financeiros editáveis no lugar:** podem ser alterados diretamente, embora a referência diga "corrigir só por estorno" (`models/contracts.py:1015-1037`).
- **`legacy_unplanned` sem efeito:** a regra diz que é exceção explícita, mas o flag não é lido por nenhuma checagem (`pdca.require_project`, `signals.py:355-359`).
- **Licitação presa em SELECTION:** quando todos os lotes fracassam ou ficam desertos, a licitação permanece em SELECTION até cancelamento manual (`planning_value.py:1554-1559`).
- **Documento orientador sem descarte:** não há como descartar a revisão em rascunho ou devolvida, e ela bloqueia novas revisões (`guiding_documents.py:230-231`).

## Divergências por processo

Contagem: A = alta, M = média, B = baixa.

### Governar TIC e plataforma

**architecture-transition** (1A 1M 1B)
- **A:** A ordem desenhada (modelar cenários → verificar → baseline) é inexecutável. Um cenário exige snapshot de baseline e revisão de plano em DRAFT/RETURNED, e as transições exigem ação do plano (`architecture_models.py:267-302`). Ordem real: elementos → verificar → capturar baseline → cenário/transições no rascunho do plano → aprovação do plano → realizar.
- **M:** O ator "Arquiteto" na verdade precisa ser da equipe do ciclo (`architecture.py:283-293`). `realize()` exige plano APPROVED, um gate não desenhado (`architecture.py:638`).
- **B:** "Impact" é uma consulta somente leitura, que não registra evidência (`architecture.py:556-625`).

**catalog-topology** (3M 2B)
- **M:** Para itens versionados, a edição direta de campos e arestas é recusada (`release_signals.py:31-95`); essas mudanças chegam pela aceitação do release (`releases.py:1042-1072`). Esse caminho não está desenhado, e a regra "não é fluxo de aprovação" é imprecisa.
- **M:** "Validate" não tem saída de rejeição (`topology.py:63-115`).
- **M:** Remover relação, que exige motivo, não está desenhado; definir a unidade de um CI importado do GLPI também não.
- **B:** O ator certo para arestas é `TOPOLOGY_MANAGE`. O tipo "supplied by" não existe (os tipos reais são DEPENDS_ON, COMPOSED_OF, SUPPORTED_BY, HOSTED_ON, PROVIDED_BY). A aposentadoria é bloqueada quando há dependentes ativos.

**governance-decisions** (2M 3B)
- **M:** "Manter status de implementação" não existe: o formulário exclui `status`, e IN_PROGRESS é inalcançável (`forms.py:2116`, `models/strategy.py:274`).
- **M:** O dono não ganha permissão por ser dono; tudo exige `GOVERNANCE_MANAGE` (`strategy.py:458-529`). Mesmo assim, `decision_next_action` manda o dono implementar.
- **B:** Há dois desfechos, IMPLEMENTED (exige evidência) e CANCELLED (exige motivo), mas o diagrama tem uma só saída.
- **B:** "Registrar como demanda" não está desenhado.
- **B:** As regras ficam em `oversight.py`, que não está em `sources`.

**guiding-documents** (1M 3B)
- **M:** Aprovar move a revisão vigente para SUPERSEDED (`guiding_documents.py:609-611`), mas isso não está desenhado.
- **B:** A reatribuição de revisor está disponível a qualquer revisor, não só a administradores, e não está desenhada.
- **B:** "Sinalizar ciclos para realinhamento" só envia notificação.
- **B:** O rascunho não pode ser descartado (beco sem saída).

**publication** (1M 2B)
- **M:** `prepare_draft` reabre uma publicação PUBLISHED/WITHDRAWN como novo rascunho, e o snapshot anterior continua no ar (`publication.py:555-563`). Nenhum laço está desenhado.
- **B:** A reatribuição está disponível a todo publicador e não está desenhada.
- **B:** O destino de "preparar" deveria ser `management:publication-source-list`.

**audit-inspection** (1B)
- **B:** Fora isso, coincide. O texto diz "escopo autorizado", mas `AUDIT_VIEW` é global e não tem escopo por unidade.

**identity-access** (3M 1B)
- **M:** MFA só para superusuário. A recuperação só é feita pela CLI `bootstrap_admin --reset-mfa`, não pelo administrador de acesso (`core/mfa.py:19-22`).
- **M:** A sincronização de grupos LDAP para papéis e a concessão por ocupação de posição são automáticas e não estão desenhadas (`core/auth.py:297-325`, `core/positions.py:13-43`).
- **M:** "Validate" não tem rejeição por segregação (`core/models.py:918-955`). A manutenção das regras de segregação também não aparece.
- **B:** `RoleAssignment` não tem duração. Não existe tela de "permissões efetivas". O destino "Role assignments" aponta para o catálogo de papéis.

### Planejar investimentos e valor

**planning-foundation** (1M 1B)
- **M:** O reaproveitamento da decisão do plano de trabalho quando o hash é igual ao do predecessor vai direto para DIAGNOSIS_DRAFT (`planning.py:2146-2168`). Não está desenhado.
- **B (transversal):** A reatribuição do registrador de decisão não aparece em nenhum dos quatro processos de gate (`planning.py:5219-5297`).

**needs-inventory** (3M 2B)
- **M:** O reaproveitamento da decisão do inventário leva direto a READY (`planning.py:2887-2909`). Não está desenhado.
- **M:** A triagem, o fechamento, a pontuação e a consolidação são do gestor do ciclo (`ensure_cycle_manager`), não da "Equipe de planejamento".
- **M:** O desfecho RETURNED na triagem e o laço de reenvio estão ausentes (`planning.py:2575-2584`). O reenvio é aceito mesmo com a coleta fechada, e a consolidação é recusada enquanto houver necessidade em SUBMITTED ou RETURNED.
- **B:** Os alertas de fechamento da coleta (job) e a prorrogação da coleta não estão desenhados.
- **B:** A escala de pontuação não é configurável; é fixa em 0–5.

**strategic-plan** (3M 1B)
- **M:** A retirada (APPRAISAL/REVIEW → DRAFT, só por quem submeteu, com motivo) não tem fluxo desenhado (`planning.py:4412-4458`).
- **M:** O estado DISCARDED não tem fluxo desenhado (`planning.py:4461-4515`).
- **M:** O congelamento omite `_retarget_dependent_tactical` (`planning.py:3882-4014`), que:
  - devolve planos táticos em apreciação;
  - redireciona rascunhos táticos para a nova estratégia;
  - tira de vigência planos táticos que a nova estratégia não contém;
  - aprova por reaproveitamento os rascunhos táticos inalterados.
- **B:** O congelamento também cria períodos de monitoramento e marca demandas como PLANNED. O registro de plano legado não tem fluxo desenhado (ver C3).

**tactical-plan** (3M 1B)
- **M:** Retirada e descarte faltam, como no plano estratégico.
- **M:** A devolução automática e a aprovação por reaproveitamento, disparadas pela aprovação da estratégia, não estão desenhadas.
- **M:** A precondição de submissão — toda necessidade aceita coberta por ação ou adiada com motivo (`planning.py:3386-3451`) — não está nas tarefas.
- **B:** `sources` de freeze omite `jobs.py#planning_generate_artifacts`.

**demand-solutions** (2A 6M 2B)
- **A:** Falta a triagem de entrada da demanda (`planning_assurance.py:1007-1090`). Ela tem cinco desfechos: OPERATION, IMPROVEMENT, EXISTING, PLANNING e DEFERRED.
  - OPERATION e IMPROVEMENT geram tarefa para o dono do serviço e seguem por handover, sem plano.
  - Só PLANNING segue para coleta e solução.
- **A:** Propor a demanda à coleta de necessidades (`adopt_demand`) não tem nó. A demanda vira necessidade em rascunho, que precisa passar por todo o needs-inventory; a solução só aceita necessidade ACCEPTED. `adopt_demand` aparece como fonte de "derivar ações", o que ele não faz (o que deriva ações é `save_action`/`derive_from_strategic`).
- **M:** A sequência estratégico → detalhar no tático → deliberar → projeto por ação (`planning_value.py:560-808`) não aparece. "Aprovado" leva direto ao fim.
- **M:** O adiamento está modelado errado. Ele é uma precondição dentro da revisão (`set_need_disposition`), que ainda depende de aprovação, e não um atalho para o fim.
- **M:** Os estados da demanda não estão desenhados: reabrir, VERIFY manual, WITHDRAWN, PLANNED automático. A revisão de resultado não é terminal: um resultado ≠ MET exige nova revisão (`planning_value.py:1103-1209`).
- **M:** Selecionar alternativa exige coordenador do ciclo (`planning_solutions.py:236`), não "gestor de planejamento".
- **M:** O ator da triagem contradiz a regra (ver C2).
- **M:** O pedido de autorização urgente e o job de expiração não estão desenhados.
- **B:** As fontes de "registrar" estão erradas (deveriam ser `save_record`, `notify_triage`, `refer_source`).
- **B:** A regra "registra a triagem como investimento" só vale se a triagem estiver PENDING.

**planning-assurance** (2M 1B)
- **M:** "Validar prontidão do plano" usa `require_procurement`, que é um gate de licitação (SELECTION/CONTRACTED), não do plano. A checagem do plano é `plan_issues`, feita na submissão e antes das alocações. A saída de falha não está desenhada.
- **M:** Concluir a avaliação exige coordenador do ciclo com "execute"; preparar exige membro da equipe (`planning_access.py:356-380`).
- **B:** Os destinos são genéricos. A exclusão de alocação não está desenhada.

**portfolio-programs** (1A 1M 1B)
- **A:** O ciclo de vida de programa e portfólio não está desenhado (`ppm_services.py:194-212`, `work/models.py:162-168`). Ele inclui:
  - os estados PLANNED, ACTIVE, PAUSED, COMPLETED e CANCELLED;
  - a reabertura;
  - as justificativas exigidas;
  - a conclusão só quando todos os membros estão fechados;
  - a recusa de novos membros em grupo fechado.
- **M:** Gerir um grupo exige ser o gestor nomeado ou o criador, além da capability do tipo do grupo (`ppm_services.py:62-74`).
- **B:** Desassociar membros e remover relações não estão desenhados. O vínculo ao plano tático também não. O relatório pode ser publicado sobre projeto. A evidência de "inspecionar" não procede, porque a etapa não cria registro.

**budget-appropriations** (1B)
- **B:** A exportação não está desenhada. A movimentação é opcional, mas o diagrama a torna obrigatória antes de inspecionar.

**financial-ledger** (3M 2B)
- **M:** Lançamentos podem ser editados no lugar; só os que já têm estorno ficam travados (`models/contracts.py:1015-1037`). Isso contradiz "corrigir só por estorno".
- **M:** O reconhecimento sem item orçamentário do plano não é limitado ao empenho. Quando é limitado, a checagem ignora a data (`contracts.py:1286-1298`).
- **M:** A importação é tudo-ou-nada, com erros por linha (`finance_imports.py:217-231`); a rejeição não está desenhada. A importação exige `BUDGET_MANAGE` "import" e nunca aceita ADJUSTMENT, ao contrário do registro em tela.
- **B:** A ordem de pagamento de contrato agrupa só por contrato, não por dotação.
- **B:** Os destinos estão errados: lançamentos de contrato são feitos no contrato (`financial-create`). A exportação não está desenhada.

**financial-reporting** (2B)
- **B:** `projection()` não gera alertas; eles vêm de `finance.alerts()` na visão geral. O pipeline de licitações não é mencionado.
- **B:** A exclusão de previsão, que restaura o valor gerado, não está desenhada.

### Entregar trabalho e serviços

**project-delivery** (1A 2M 1B)
- **A:** O diagrama é linear. Faltam PAUSED com retomada, CANCELLED (com o cancelamento opcional das tarefas) e a reabertura de COMPLETED (`work/models.py:162-168`, `work/services.py:591-623`).
- **M:** Vincular ações do plano é tarefa do gestor do ciclo, a partir da ação (`work/planning.py:38-127`), não do gerente do projeto via `create_project`.
- **M:** A regra "`legacy_unplanned` é exceção explícita" é falsa: o flag não é lido por nenhuma checagem.
- **B:** O gatilho "proposta aceita" não existe; os projetos nascem do formulário, da ação do plano, do ciclo BPM ou do release. A baseline automática na ativação não está desenhada.

**task-execution** (3M 2B)
- **M:** A reabertura DONE/CANCELLED → TODO pelo gestor, com motivo, não está desenhada.
- **M:** Cancelar exige `TASKS_MANAGE` delete, não o executor. O cancelamento é possível direto de TODO.
- **M:** "Devolver ao pool" funciona também durante a execução e volta para a atribuição. Esse laço não está desenhado.
- **B:** O gateway "autoridade de fechamento" ignora as exceções flowrun e risktreatmentaction.
- **B:** O motivo de reatribuição é opcional. Os marcos de alerta são fixos (D-3, D, D+1).

**scrum-delivery** (4M 1B)
- **M:** Atores: criar item, mover cartões e iniciar ou fechar sprint são ações do gerente; ordenar, concluir e arquivar são do gerente ou do PO. O diagrama atribui tudo à "equipe".
- **M:** `move_scrum_card` só realoca e ordena itens, não muda estado; o estado da tarefa muda pelo board (`transition_task`).
- **M:** Iniciar sprint não está desenhado. Exige meta, data não vencida e uma única sprint ativa.
- **M:** Cancelar sprint (com justificativa, ou automaticamente ao fechar o projeto) não está desenhado.
- **B:** Os itens não concluídos voltam ao backlog, não são "carregados" para a próxima sprint. Não há laço para a próxima sprint.

**project-scheduling** (1M 1B)
- **M:** A baseline automática na primeira ativação não está desenhada.
- **B:** A baseline exige justificativa. A proposta só pode ser aplicada pelo mesmo usuário em até 1 h.

**project-changes** (3M 1B)
- **M:** A regra diz que não impõe revisor independente, mas o código impõe (`project_services.py:1393, 1429`). A própria tarefa já diz o contrário da regra.
- **M:** O aprovador de portfólio (PROJECTS_MANAGE approve) também decide, sem gerir o projeto.
- **M:** A rejeição automática dos pedidos PENDING ao concluir ou cancelar o projeto não está desenhada (`work/services.py:673-707`).
- **B:** Qualquer membro do projeto pode solicitar, não só o gerente.

**routine-lifecycle** (1B)
- **B:** Uma rotina pausada pode ser editada, e isso não está desenhado. O resto coincide.

**service-practices** (1M)
- **M:** Revogar uma política exige `CHANGES_REVIEW` (approve), não o gestor do serviço (`service_management.py:393-401`).

**service-levels** (1M 3B)
- **M:** Preparar o registro de monitoramento contratual exige `SERVICES_MANAGE` sobre o acordo. O fiscal sozinho não vê a ação.
- **B:** Observações importadas do GLPI entram como INCOMPLETE e nunca viram medição (`integrations/operations.py:214-230`).
- **B:** A revisão independente da medição e o laço de devolução não estão desenhados.
- **B:** O ramo "evidência de release" é automático, não uma escolha.

**service-handover** (2M 1B)
- **M:** `delivery_issues` não é uma checagem entre preparar e aceitar. É um gate posterior, aplicado à avaliação de resultado. As checagens reais ficam dentro de `accept_handover` (`planning_assurance.py:186-215`).
- **M:** Preparar exige gestor do ciclo e plano APPROVED, não o "dono da entrega".
- **B:** O texto omite que a tarefa vinculada precisa estar DONE. O destino deveria ser `management:planning-handover`.

**configuration-verification** (1M 1B)
- **M:** A melhoria é do dono da observação, a verificação é de `GOVERNANCE_MANAGE` review (≠ dono), e "não efetiva" volta ao dono. Nada disso está desenhado como tal.
- **B:** Não há FK de melhoria para observação; o vínculo é feito por `source_key`.

**change-control** (5M 1B)
- **M:** CANCELLED (a partir de DRAFT, ASSESSED, RETURNED ou APPROVED) não está desenhado.
- **M:** Replanejar depois de aprovado (APPROVED → edição) não está desenhado.
- **M:** O gateway de mudança padrão está errado. Com política OBSERVE, a mudança fica ASSESSED com revisor. Uma mudança inelegível é recusada, não vai para revisão.
- **M:** A consolidação automática para IMPLEMENTED/FAILED pelos estágios do release não está desenhada.
- **M:** A revisão pós-mudança, para emergência ou falha, com verificação e job de atraso, não está desenhada.
- **B:** O reenvio de autorização vencida e a reatribuição da decisão não estão desenhados.

**release-delivery** (1A 3M 3B)
- **A:** O executor manual e os callbacks perdidos ou atrasados terminam em VERIFYING; o operador confirma com `resolve_execution` (`releases.py:1204-1248`, `release_transport.py:352-420`). Esse caminho não está desenhado.
- **M:** Cancelar um release (DRAFT/APPROVED sem estágio iniciado) não está desenhado.
- **M:** O rollback automático (job, quando a política tem `automatic_rollback`) aparece como tarefa manual.
- **M:** O rollback também é aceito a partir de DEPLOYED ou ACCEPTED, não só de uma falha confirmada.
- **B:** Estágios BLOCKED não têm caminho desenhado; o replanejamento é possível em qualquer estado aberto.
- **B:** DEACTIVATE não está desenhado.
- **B:** `finish_activation` conclui sem checar operações pendentes, ao contrário do que diz a regra.

### Suprimentos e fornecedores

**acquisition-catalogs** (1M)
- **M:** A resolução manual de compatibilidades PENDING (MANUAL ou NO_EQUIVALENT, com motivo e autoridade própria) não tem tarefa nem ator (`acquisitions.py:928-990`).

**acquisition-execution** (3M 1B)
- **M:** Receber exige `CONTRACTS_INSPECT` create (Revisor de contratos), não o gestor de aquisições. A própria regra do processo diz isso.
- **M:** "Registrar consumo operacional" é na verdade `operate()`, que registra eventos de operação e enfileira o job de compatibilidade; não é consumo.
- **M:** Termos, teto, recebimento e aceite valem só para itens de contrato. Lotes são recusados. Itens de ação ou necessidade só operam.
- **B:** Os destinos deveriam ser `management:acquisition-items` / `acquisition-item-detail`.

**contract-administration** (3M)
- **M:** Designações, instrumentos e obrigações exigem `CONTRACTS_INSPECT`. Lançamentos aceitam também `BUDGET_MANAGE`.
- **M:** O estado SUSPENDED existe e bloqueia consumo, mas não está desenhado.
- **M:** A importação CSV de contratos, que registra e encerra, não está desenhada.

**contract-review** (1M)
- **M:** A reatribuição de revisor e o descarte de rascunho ou devolvido não estão desenhados.

**supplier-evaluation** (1M)
- **M:** A reatribuição de revisor não está desenhada.

**procurement-flow** (1A 3M)
- **A:** Os estados da licitação não estão desenhados: PLANNED → PREPARATION → SELECTION → CONTRACTED/CANCELLED. Também faltam os gates para chegar a SELECTION (garantia do planejamento, ao menos um lote, URLs de estudo e TR) e o cancelamento em cascata.
- **M:** A licitação só vira CONTRACTED se algum lote for adjudicado. Se todos fracassarem, ela fica em SELECTION.
- **M:** A adjudicação não depende do fim da execução do fluxo, e as execuções continuam depois de CONTRACTED.
- **M:** O cancelamento automático da execução (todas as tarefas canceladas ou licitação cancelada) não está desenhado. `sources` omite `flow_projections`.

**contract-renewal** (1A 3M)
- **A:** Falta a decisão de renovação: RENEW, NEW_PROCUREMENT ou WILL_NOT_RENEW, dentro da janela e com avaliação de fornecedor aprovada. Também faltam o pedido de demanda ao planejamento e a conclusão por aditivo de prazo, que reinicia o ciclo.
- **M:** Só o cancelamento limpa a data de início; a conclusão não faz nada.
- **M:** Os alertas são jobs diários independentes (temporizadores), não um passo final.
- **M:** O cancelamento automático (contrato encerrado, tarefas canceladas) não está desenhado.

### Risco, conformidade e resiliência

**risk-assessment** (1A 4M 1B)
- **A:** Os estados TREATING, MONITORING e CLOSED não têm caminho desenhado. Também falta o encerramento (ações concluídas e justificativa) (`models/risk.py:43-48`, `institutional_risks.py:617-623`).
- **M:** A revisão de 2ª linha da aceitação acima do apetite, com aprovar ou devolver, o laço e o início do monitoramento, não tem nó (`risks.py:342-720`).
- **M:** A avaliação é registrada por quem cadastra ou edita o risco, não só pelo dono. Na prática, identificar e avaliar são o mesmo formulário.
- **M:** Os gates para TREATING (ação autorizada) e para a decisão externa não estão desenhados. Quem vincula ações é o planejamento, não o gestor de risco.
- **M:** A segregação na aprovação da política é mais fraca do que o texto (ver C4).
- **B:** Os alertas de revisão vêm de um job diário, não de um passo depois do snapshot.

**risk-treatment** (2M 1B)
- **M:** "Encaminhar" mistura duas coisas: institucionalizar (governança global, ou automático por achado MCR) e enviar o tratamento (qualquer gestor de risco). O gateway real é "decisão externa exigida".
- **M:** A resposta tem os desfechos APPROVED, RETURNED, REJECTED e SUPERSEDED; só APPROVED com hash igual libera. Os laços de reenvio não estão desenhados.
- **B:** Os lembretes só começam após `expected_on` e rodam no job de relatórios GRC.

**compliance-baseline** (3M 1B)
- **M:** A ativação exige também:
  - cobertura do planejamento;
  - fontes normativas aprovadas;
  - exceções decididas;
  - maturidade alvo;
  - cadência;
  - vínculos de escopo.
- **M:** O descarte de baseline, o arquivamento de programa e a substituição da baseline ativa não estão desenhados.
- **M:** Os testes herdados perdem o procedimento aprovado (ver C5).
- **B:** "Validate" é só um checklist de leitura, sem caminho de "não pronto".

**control-assessment** (4M 1B)
- **M:** O executor pode retirar uma avaliação SUBMITTED, e isso não está desenhado.
- **M:** Remover avaliação (REMOVED), encerrar campanha com itens abertos, o cancelamento automático da campanha e a reatribuição do executor não estão desenhados.
- **M:** "Congelar" omite o que a aprovação faz automaticamente: cria achado, disposição pendente, ação e tarefa.
- **M:** A recorrência depende de `schedule_baseline_controls`, que é manual e não está desenhado. O job também pula, sem aviso no diagrama, controles sem cobertura ou sem procedimento aprovado.
- **B:** Regras de submissão não descritas:
  - justificativa para PARTIAL e NONCONFORMING;
  - evidência não vencida;
  - risco vinculado quando algum teste falha.

**control-exception** (2M 2B)
- **M:** A expiração automática (APPROVED → EXPIRED) e os lembretes em 7, 3, 1 e 0 dias não estão desenhados.
- **M:** "Monitorar" contradiz o código: uma exceção DSR aprovada remove as avaliações abertas e exclui o controle de campanhas e da recorrência. Controles compensatórios são texto livre, sem avaliação.
- **B:** "Avaliar" e "decidir" são uma ação só. REJECTED não tem gateway.
- **B:** Revogar exige aprovação global de conformidade, não o gestor do programa.

**control-test-procedures** (2B)
- **B:** Criar teste manualmente não está desenhado.
- **B:** O snapshot do procedimento é tirado quando a avaliação é criada, não na aprovação.

**audit-diligence** (2M 3B)
- **M:** O gate do planejamento bloqueia RECEIVED → IN_PROGRESS sem ação autorizada (`execution_authority.py:67-74`). Não é mencionado.
- **M:** Registrar o engajamento e a diligência exige `COMPLIANCE_EXTERNAL_AUDIT_MANAGE` (2ª linha), não o "interlocutor de auditoria".
- **B:** Encerrar a diligência e encerrar o engajamento exigem permissões diferentes. As condições de encerramento do engajamento estão omitidas. O recebimento do relatório externo não aparece em nenhum processo.
- **B:** Prorrogação pendente bloqueia o envio, e o texto não diz isso.
- **B:** A reatribuição do responsável não está desenhada.

**finding-response** (3M 3B)
- **M:** O gate do planejamento sobre as ações do achado não é mencionado.
- **M:** A verificação por nova avaliação de controle (estado VERIFIED) não tem nó.
- **M:** Criar ação corretiva é do dono do achado ou da 2ª linha, não do coordenador.
- **B:** A ordem real é atribuir dono → riscos → remediar → verificar. Os achados nascem automaticamente ou pela 2ª linha.
- **B:** Qualquer coordenador pode submeter a resposta, sem checagem de dono.
- **B:** A prorrogação de prazo de remediação não está desenhada.

**finding-dispositions** (1M 1B)
- **M:** A pendência é criada só a partir de avaliação aprovada com deficiência. Achados externos não ganham pendência, mas podem ser decididos pela página.
- **B:** A ação exige controles vinculados. O destino deveria ser `compliance:finding-disposition`.

**compliance-reports** (4M)
- **M:** O agendamento cria um relatório DRAFT com tarefa para o dono e não enfileira geração.
- **M:** A nova tentativa é automática, com backoff. A nova tentativa manual vale só para jobs DEAD, exige `JOBS_RETRY` e é feita em `management:job-retry`.
- **M:** Depois de VALIDATED: nova versão, correspondência com a autoridade (SENT/RECEIVED) e reatribuição de revisor não estão desenhados.
- **M:** Os destinos estão errados: as exportações estão em `compliance:report-*`, e o RTA está na avaliação aprovada.

**continuity-plans** (2B)
- **B:** O plano aprovado volta a REVIEW_REQUIRED por edição, por exercício parcial ou falho, ou por revisão vencida. Não há laço desenhado.
- **B:** A reatribuição exige `CONTINUITY_REVIEW` reassign e não está desenhada.

**continuity-exercises** (4M 1B)
- **M:** Executar, metas, desvio e conclusão são uma só chamada e um só formulário, não etapas separadas.
- **M:** Concluir exige `CONTINUITY_MANAGE`; o líder do exercício sem essa capability não consegue.
- **M:** O desvio abre a melhoria automaticamente. Achados e ações continuam opcionais para PARTIAL e FAILED.
- **M:** Exercícios são aceitos sobre planos não aprovados.
- **B:** O gate de cobertura atua ao salvar o resultado. CANCELLED não está desenhado.

### Monitorar e melhorar o desempenho

**measurement-approval** (1M 1B)
- **M:** A reatribuição do revisor não está desenhada.
- **B:** Excluir uma medição em rascunho ou devolvida não está desenhado.

**planning-monitoring** (4M 1B)
- **M:** CANCELLED (por aprovação de nova revisão do plano) não está desenhado.
- **M:** As melhorias são registradas pelo monitor com o período OPEN/RETURNED, antes de submeter, e não pelo registrador na revisão.
- **M:** A verificação da melhoria após a aprovação (`verify_improvement`) não tem nó.
- **M:** Consolidar exige `PLANNING_MONITOR` publish. A troca de registrador não está desenhada.
- **B:** O snapshot é congelado na submissão, não na aprovação.

**execution-authorization** (2M 1B)
- **M:** Quem solicita é o gestor do ciclo, não o dono da ação.
- **M:** EXPIRED (por job, ou por descarte da revisão) não está desenhado.
- **B:** Os alertas de regularização são automáticos e vão para cinco destinatários. O destino deveria ser `management:planning-pdca`.

**process-improvement** (1A 4M 1B)
- **A:** DEFERRED e CANCELLED (adiar, retomar, cancelar) não têm caminho desenhado (`bpm.py:1399-1406`).
- **M:** O laço de redesenho (IMPLEMENT → DESIGN) não está desenhado.
- **M:** A dispensa de encaminhamento recusado (`waive_referral`) contorna "adoção exige entrega pronta" e não está documentada.
- **M:** Só a adoção é exclusiva do dono do processo; o resto exige `PROCESSES_MANAGE`.
- **M:** O seguimento com o ciclo ainda aberto gera dois ciclos abertos (ver C1). O seguimento durante IMPLEMENT também não está desenhado.
- **B:** Com baseline, o ciclo pula ANALYZE.

**service-improvement** (1A 3M)
- **A:** O caminho "Criar tarefa? Não → verificar" é impossível: a verificação exige que o dono tenha registrado a ação (`service_management.py:651-654`).
- **M:** "Não efetiva" volta ao dono, e esse laço não está desenhado.
- **M:** Criar e avaliar exigem `GOVERNANCE_MANAGE`; `SERVICES_MANAGE` só lê.
- **M:** A abertura automática de melhorias, a partir de 6 origens, e o job de atraso não estão desenhados.

**execution-monitoring-maintenance** (1M 2B)
- **M:** A coleta ao vivo (observador de auditoria) e a recuperação horária (timer) são fluxos distintos, desenhados como uma sequência só.
- **B:** Não há cursor de recuperação, só uma janela de 7 dias.
- **B:** A correção é reaplicada na hora, não pelo Worker.

## Próximos passos sugeridos

1. Decidir C1–C5 e os itens "a decidir". Corrigir o código antes de ajustar os diagramas onde o comportamento atual for o errado.
2. Atualizar a referência por processo, começando pelos 11 itens altos e pelos padrões 1–4. Cada processo alterado exige editar o texto em `catalog.json` (as quatro cópias) e em `diagrams/<key>.bpmn`, e depois regravar só esse processo com `tests.support.process_reference --record`.
3. Corrigir as `sources` que apontam para a função errada. Assim o teste de drift passa a vigiar o código que de fato executa cada etapa.

## Resolução (13/10/2026)

**Correções de código** (`951fedf5`..`e30cd6d9`, `d6f0ce6b`, `ca865cf9`):

- **C1–C4:** corrigidos.
  - C2 tinha a causa mais ampla: quem contribui também recebe `governance.planning.update`. Por isso a triagem, a tarefa na fila de trabalho e o aviso de "aguardando triagem" passaram a exigir `execute`.
- **C5:** a regra foi mantida. Ao criar a nova baseline, um aviso informa quantos testes herdados precisam ter o procedimento revisado de novo.
- **Decisões de produto aplicadas:**
  - exercícios só sobre plano aprovado (APPROVED ou REVIEW_REQUIRED);
  - lançamento financeiro corrigido só por estorno vinculado, nunca excluído, com a ação "Estornar" em cada linha do razão;
  - aviso na demanda quando a licitação encerra todos os lotes sem adjudicação;
  - descarte de revisão em rascunho ou devolvida de documento orientador.
- **Links de destino:** os novos destinos da referência passaram a virar link para quem pode lê-los. Um teste garante que todo destino tem uma regra de leitura.

**Referência** (`8ebd47ad`..`16c51c61`, catálogo 2.1.0):

- Os 54 processos foram revistos em 9 lotes. Todas as divergências do relatório foram tratadas.
- O catálogo passou de 267 para 358 atividades, de 307 para 463 tarefas e de 321 para 412 diagramas.
- Nenhuma identidade v1 mudou.
- Os diagramas continuam gerados por `frontend/build-process-diagrams.mjs` a partir do catálogo.
- Os digests de todas as fontes foram regravados após a revisão.

**Achados do relatório que, verificados no código, estavam incorretos ou foram ajustados:**

- **continuity-plans:** a revisão vencida não muda o plano para REVIEW_REQUIRED. O plano continua APPROVED e o dono só vê o item "revisão vencida".
- **control-assessment:** a recorrência não pula controles sem aviso. Ela notifica o dono, tanto pela falta de cobertura quanto pela falta de procedimento.
- **contract-administration:** o papel Gestor de contratos tem `CONTRACTS_INSPECT`. Além disso, a importação CSV não encerra contrato existente; só um contrato novo pode chegar encerrado.
- **architecture-transition:** verificar, capturar a baseline e realizar a transição exigem a permissão de revisão de arquitetura (ator "Architecture reviewer").
- **scrum-delivery:** o encerramento do projeto cancela só as sprints planejadas. Uma sprint ativa impede o encerramento.
- **Destinos que exigem o id de um registro não foram usados**, porque a referência só aceita argumentos fixos. A página de passagem para operação, a de PDCA e a de disposição de achado ficaram com a lista correspondente.

**Questões de código que ficaram em aberto**, decididas e resolvidas no mesmo dia (`0e4ec510`..`602d04e8`, catálogo 2.2.0):

1. **Reconhecimento sem item orçamentário:** mantido. A exceção é deliberada: o contrato acompanha o orçamento fora do plano, e o razão pode estar incompleto. Os limites continuam pelo saldo atual, porque lançamentos registrados com atraso são comuns. Os avisos de consistência do contrato sinalizam esses casos.
2. **Baseline de ativação omitida:** quem ativa recebe um aviso. A página do projeto pede aos gerentes que registrem a baseline até que ela exista (`21a1a105`).
3. **Retirada de publicação:** a retirada tira do portal só a versão no ar. Um rascunho em preparação ou em revisão mantém o seu ciclo e ainda pode ser aprovado. A revogação de documento orientador usa a mesma regra (`0e4ec510`).
4. **Próximo passo da decisão:** o texto passou a dizer que o dono implementa e que um gestor de governança registra a evidência. A permissão do dono não foi ampliada (`a7df4647`).
5. **Revogação de documento orientador:** a API foi alinhada à permissão de gestão com "publish". Verificado no código, com permissões granulares as duas checagens já resultavam no mesmo código `governance.guiding_documents.publish`. A diferença existia só na declaração (`7ad56c49`).
6. **Líder do exercício:** só pode ser escolhido quem tem "execute" na unidade do plano, na página e na API. Registrar o resultado passou a exigir "execute" também no serviço e na API, como já era na página (`ffff3c35`).
7. **Ativação do release:** a ativação conclui o release pelo mesmo helper da aceitação da etapa. Ele espera as operações pendentes e registra o evento de conclusão (`fc7d34de`).
8. **Estado da licitação:** a licitação só avança. SELECTION pode voltar a PREPARATION enquanto nenhum lote tiver desfecho, por exemplo na republicação do edital. CONTRACTED é só automático, e o formulário oferece apenas os estados permitidos (`3052b1d3`).
   - Não foi exigida justificativa para o retorno: a transição já fica na trilha de auditoria.
9. **Avaliação de fornecedor:** a página ganhou "Descartar rascunho" (só o avaliador) e "Trocar avaliador" (com motivo, aviso ao novo avaliador). As duas ações usam os mesmos serviços que a API (`d0564b97`).
10. **Triagem "Iniciativa existente" e "Adiada"** (`602d04e8`):
    - **Iniciativa existente:** a demanda acompanha o projeto. Com o projeto concluído, o responsável pela demanda é avisado e pode marcá-la para verificação. Com o projeto cancelado, ela volta à triagem.
    - **Adiada:** a demanda volta à triagem, com aviso aos gestores de planejamento, quando abre uma coleta de necessidades que cobre a sua unidade.
