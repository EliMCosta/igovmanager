# Avaliação visual e de notação BPMN — 14/10/2026

> Avaliação histórica anterior às correções. O estado atual e as validações por arquivo estão no [registro de correções](bpmn-corrections-2026-10-14.md). As referências de linhas XML abaixo pertencem ao snapshot auditado.

**Status: concluído.** 415/415 diagramas analisados individualmente. Catálogo 2.2.0: 54 processos e 361 atividades. Base Git: `09dd8ab8e32887070a6ff4f389e5a3d55ac03b5d`. Modelos e banco preservados.

## Parecer

**A coleção usa a base de BPMN 2.0 corretamente, mas a organização visual é desigual e a modelagem ainda não representa com precisão todos os gatilhos, esperas e operações de ciclo de vida.** É adequada como base descritiva de atividades e responsabilidades; não deve receber um atestado geral de completude semântica ou de intercâmbio autocontido.

- **Validade estrutural:** 415/415 XML válidos nos XSD oficiais e 415/415 importados/renderizados sem avisos. Há início, fim e caminho possível até um fim em todos os arquivos. Não foram encontrados endpoints inválidos, nós inalcançáveis, colisões entre nós, rótulos sobre nós ou conectores atravessando tarefas não incidentes.
- **Organização visual:** atividades pequenas são geralmente claras. Os processos maiores apresentam excesso de área vazia, percurso em escada entre raias, retornos longos e linhas coincidentes. Há cruzamentos em **79** arquivos, trechos de fluxos coincidentes em **79**, e passagens por caixas de rótulos em **35**; esses conjuntos se sobrepõem. **57** diagramas ficam com texto estimado abaixo de 8 px ao ajustar o pool à visão de 1280 × 800, sendo **50 processos e 7 atividades**. Isso exige zoom ou decomposição; não é medição de WCAG da interface.
- **Notação:** 468 eventos de início e 472 de fim são do tipo **none**; há 177 gateways, todos exclusivos, 359 userTasks, 107 serviceTasks, 361 callActivities e 1.712 fluxos de sequência. Não há temporizadores, eventos de mensagem/sinal/erro, eventos intermediários/de borda, messageFlows, dataObjects, dataStores, subprocessos locais ou anotações. Essa ausência só é defeito quando o comportamento pede o elemento: paralelismo e artefatos de dados não devem ser acrescentados para preencher uma lista de símbolos.
- **Completude:** em **14 diagramas**, um início denominado exatamente “Daily schedule” ou “Hourly schedule” não possui `timerEventDefinition`. Em ativação externa, a chegada de callback e o timeout são reduzidos a nomes de alternativas. No ciclo de melhoria, o início independente de suspensão não interrompe a instância principal e o fim da operação de retomar não reconecta o token ao estágio salvo. São lacunas de significado BPMN, mesmo com XML válido.
- **Decomposição e portabilidade:** as **361 chamadas**, distribuídas pelos **54 processos**, encontram seus destinos no conjunto local, mas cada XML de processo contém referências externas sem `import` nem as definições chamadas. O arquivo isolado abre e mostra a chamada, porém não carrega os detalhes como pacote autocontido.

A pergunta “estão todos os elementos necessários representados?” tem, portanto, resposta **parcialmente**: atividades, responsáveis, decisões principais e muitos caminhos de exceção estão representados; os eventos tipados e a semântica de espera/interrupção ainda são insuficientes nos casos identificados. A coleção inteira é descritiva (`isExecutable=false`); prontidão para um motor de execução não é requisito desta revisão.

## Achados e prioridades

As prioridades abaixo indicam ordem de refinamento da documentação, não vulnerabilidades ou incidentes de produção.

| ID | Prioridade | Achado confirmado ou limite identificado | Evidência e ação |
|---|---|---|---|
| B01 | Alta | Roteamento congestionado e conectores interferindo em texto | Ampliações confirmam linhas sobre as letras de “Recorded mixed outcomes”, “Schedule recurring assessments”, “Returned, retargeted or out of force”, “Normal or emergency change”, “Yes, valid acceptance terms” e “Future schedule change”. Ver [ampliações](../../artifacts/bpmn-audit-2026-10-14/details/). Separar cenários, aproximar transferências e posicionar rótulos longe de outros segmentos. |
| B02 | Alta | Periodicidade declarada sem evento temporizador | 14 arquivos listados abaixo; XMLs têm startEvent none. Tipar o disparador com timer e definir timeCycle, ou deixar explícito que a chamada vem de um agendador fora do escopo. Não colocar timer em todo início chamado “scheduled”: isso também pode significar apenas que alguém registrou um agendamento. |
| B03 | Alta | Suspensão/cancelamento/retomada não têm semântica de interrupção do ciclo principal | [process-improvement.bpmn](../../governance/process_reference/diagrams/process-improvement.bpmn), L126–164: Event_hold_start inicia outro caminho; Activity_resume termina em Event_resumed. Modelar controle sobre a mesma instância/escopo, com evento/subprocesso apropriado, ou rotular a prancha como operações administrativas sobre registros e explicar o vínculo. |
| B04 | Média | Comunicação assíncrona e prazo de callback ficam implícitos | [release-delivery-activate.bpmn](../../governance/process_reference/diagrams/release-delivery-activate.bpmn), Gateway_answer e Flow_6/7/8. Há “Callback received”, “Awaiting confirmation” e “Refused at dispatch”, sem catch message/timer. Representar a recepção e o vencimento quando esses eventos fizerem parte do escopo, mantendo resultado de negócio em XOR. |
| B05 | Média | Espera por próxima ocorrência fica apenas no nome do fluxo | [routine-lifecycle.bpmn](../../governance/process_reference/diagrams/routine-lifecycle.bpmn), Flow_8 e Flow_15, L106–113. Um fluxo chamado “Next eligible date” não espera o relógio. Separar rotina, agendador e ocorrência ou introduzir espera temporal/correlação explícita. |
| B06 | Média | Referências de callActivity não resolvem sozinhas no arquivo exportado | 54 XMLs de processo, com 361 destinos locais existentes. Definir política de exportação/importação ou fornecer pacote de definições. Uma chamada a processo reutilizável é válida; não trocar automaticamente por subprocesso apenas por estética. |
| B07 | Média | Pergunta de gateway ocorre antes do fato que pergunta | [continuity-exercises.bpmn](../../governance/process_reference/diagrams/continuity-exercises.bpmn), Gateway_held L37 e Flow_3 L92: “Exercise held?” vem antes de “Carry out the exercise”. Se a decisão é de prosseguir/cancelar, renomear; se constata execução, reposicionar. |
| B08 | Média | Dois fluxos com mesmos endpoints e sem condições distintas | [demand-solutions.bpmn](../../governance/process_reference/diagrams/demand-solutions.bpmn), Flow_5/6 L188–189: “Existing service” e “Service improvement” saem de Gateway_triaged para Activity_handoff. O rótulo diferencia a intenção humana; o modelo formal tem as mesmas referências e não tem condições. Consolidar com OR ou formalizar predicados distintos. |
| B09 | Média | Nenhum predicado ou caminho residual formal nos gateways | 177 gateways XOR em 98 diagramas; zero conditionExpression e zero default. As alternativas são legíveis como documentação, mas não estabelecem regra de seleção para execução/intercâmbio semântico. Formalizar quando houver esse objetivo; default não é obrigatório em todos os gateways. |
| B10 | Baixa | Raias criadas só para eventos e fins genéricos | 28 diagramas têm uma raia apenas de início/fim. “Activity ready/completed” é recorrente e pouco informa sobre o estado de negócio. Alinhar início/fim ao responsável adequado e nomear resultados relevantes, sem inventar aprovação onde existe só registro. |

**Causa comum no gerador:** [frontend/process-diagram-builder.js](../../frontend/process-diagram-builder.js), L43–58, fixa uma coluna nova para cada nó, altura mínima de 280 por raia e altura uniforme pelo maior número de trilhas; L76–88 usa desvios superiores para quase toda troca de raia. Isso explica parte do vazio e dos cruzamentos. L63–69 serializa tarefas, start/end e gateways, mas não definições de evento nem condições/default. Corrigir apenas coordenadas não resolverá os problemas semânticos. Nenhuma mudança no gerador foi feita nesta avaliação.

## Como interpretar os apontamentos do linter

O bpmnlint recomendado produziu 167 alertas fake-join em 97 diagramas, 36 single-blank-start-event em 36, 14 no-gateway-join-fork em 11, 3 superfluous-label em 3 e 3 mensagens no-duplicate-sequence-flows em 1. As três últimas mensagens de duplicação dizem respeito ao mesmo par de fluxos de demand-solutions, não a três defeitos independentes. **316/415 arquivos não têm apontamentos do linter.**

Não foi encontrado paralelismo explícito. Uma tarefa com várias entradas de caminhos mutuamente exclusivos pode ter merge não sincronizado válido; não se deve colocar AND-join para eliminar fake-join. Um gateway pode unir e dividir com direção unspecified/mixed; no-gateway-join-fork expressa preferência de clareza. Múltiplos inícios também são permitidos: é necessário explicar os disparadores e lembrar que não interrompem, por si, outra instância. O losango exclusivo sem “X” é notação permitida e consistente nesta coleção. Assim, alertas de lint não foram contados automaticamente como infrações normativas.

## Verificação e limites

A suíte `tests/unit/test_process_reference_contract.py` passou com `.venv/bin/pytest tests/unit/test_process_reference_contract.py -q --no-cov -n 4` (saída 0). Surgiu somente o aviso de depreciação Django de `FORMS_URLFIELD_ASSUME_HTTPS`. Esse contrato dá evidência de consistência catálogo↔diagramas e das fontes acompanhadas; não prova legibilidade, todas as permissões ou todos os fluxos de negócio.

O relatório foi atualizado ao analisar cada arquivo, e depois enriquecido pela leitura das pranchas e das ampliações. As 415 seções abaixo permitem rastrear o resultado até o arquivo, elemento e linha XML. As coordenadas completas, regras de lint e hashes estão nos JSON de evidência. Não foi feita uma nova auditoria exaustiva de todos os serviços, nem teste de execução BPMN ou de importação em outro fornecedor. Foram preservados os XML, o catálogo, as fontes de aplicação e o banco operacional. Nenhuma migração, staging ou commit foi executado.

## Inventário de elementos e adequação

| Família | Estado no conjunto | Avaliação |
|---|---|---|
| Start/end events | 468 inícios e 472 fins, todos none | Existem e estão conectados; faltam gatilhos tipados nos casos indicados. |
| Timer | Ausente | Necessário para formalizar os 14 inícios diários/horários; demais prazos precisam de análise de escopo. |
| Message/signal/catch/receive | Ausentes | Refinar callback e hand-offs externos quando incluídos no processo; não transformar toda notificação interna em mensagem BPMN. |
| Boundary events/event subprocess | Ausentes | Relevantes para interrupção e timeout de um escopo em andamento; um novo início independente não cumpre esse papel. |
| UserTask/serviceTask | 359/107 | Distinção humano/automação existe nos detalhes; foi preservada na avaliação. |
| Manual/script/business rule/send/receive tasks | Ausentes | Sem necessidade universal demonstrada; userTask pode ser adequado para uma decisão humana feita no sistema. |
| Exclusive gateways | 177 em 98 arquivos | As alternativas existem, porém sem predicados formais/default. Losango sem X é permitido. |
| Parallel/inclusive/event-based gateways | Ausentes | Não acrescentar AND/OR sem comprovar concorrência. Event-based pode ser apropriado para disputar callback e prazo. |
| CallActivity | 361 | Decomposição reutilizável presente; faltam definições/imports no arquivo isolado. |
| Subprocessos locais | Ausentes | Alternativa para organizar cenários; não requisito universal nem substituto obrigatório de callActivity. |
| Pools/lanes | 1 pool por XML; raias por ator | Adequados para um participante com papéis internos. Autoridade/executor externo exigiria colaboração se estivesse no escopo. |
| SequenceFlow/messageFlow | 1.712/0 | Sequências internas presentes. Não há comunicação entre pools modelada. |
| Dados, associações, anotações | Ausentes | Documentos/evidências constam em nomes/documentação; mostrar objetos de dados se necessário para esclarecer entradas, versões e resultados. Não são obrigatórios em toda atividade. |

## Inícios diários/horários sem timer

A contagem abaixo usa correspondência exata de nome, para evitar considerar “Project schedule needs adjustment” ou “Recovery exercise scheduled” automaticamente como disparo de relógio.

| Arquivo | Elemento | Nome | Linha XML |
|---|---|---|---:|
| [change-control](#diagram-change-control) | `Event_overdue_start` | Daily schedule | 143 |
| [change-control-overdue](#diagram-change-control-overdue) | `Event_start` | Daily schedule | 15 |
| [compliance-reports](#diagram-compliance-reports) | `Event_schedule_start` | Daily schedule | 116 |
| [compliance-reports-schedule](#diagram-compliance-reports-schedule) | `Event_start` | Daily schedule | 15 |
| [contract-renewal](#diagram-contract-renewal) | `Event_alerts_begin` | Daily schedule | 129 |
| [control-exception](#diagram-control-exception) | `Event_expire_start` | Daily schedule | 89 |
| [demand-solutions-route](#diagram-demand-solutions-route) | `Event_daily` | Daily schedule | 36 |
| [execution-authorization](#diagram-execution-authorization) | `Event_alerts_start` | Daily schedule | 70 |
| [execution-monitoring-maintenance](#diagram-execution-monitoring-maintenance) | `Event_hourly_start` | Hourly schedule | 44 |
| [needs-inventory-prepare](#diagram-needs-inventory-prepare) | `Event_daily` | Daily schedule | 28 |
| [risk-assessment](#diagram-risk-assessment) | `Event_reviews_start` | Daily schedule | 139 |
| [risk-treatment](#diagram-risk-treatment) | `Event_alert_start` | Daily schedule | 89 |
| [service-improvement](#diagram-service-improvement) | `Event_overdue_start` | Daily schedule | 103 |
| [task-execution](#diagram-task-execution) | `Event_alerts_start` | Daily schedule | 93 |

## Visão comparativa dos 54 processos

“Revisar” indica alerta de roteamento/caixa de rótulo, não invalidade BPMN. “Compactar” indica necessidade de melhorar a visão geral pelo tamanho. A avaliação detalhada e os elementos envolvidos estão na seção do arquivo.

| Processo | Raias | Cruzamentos | Passagens em caixas de rótulos | Trechos coincidentes | Fonte estimada em 1280 × 800 | Organização |
|---|---:|---:|---:|---:|---:|---|
| [guiding-documents](#diagram-guiding-documents) | 6 | 6 | 0 | 4 | 4.8 px | Revisar e compactar |
| [governance-decisions](#diagram-governance-decisions) | 3 | 3 | 0 | 2 | 7.1 px | Revisar e compactar |
| [catalog-topology](#diagram-catalog-topology) | 4 | 5 | 1 | 5 | 4.8 px | Revisar e compactar |
| [architecture-transition](#diagram-architecture-transition) | 5 | 1 | 0 | 2 | 6.5 px | Revisar e compactar |
| [planning-foundation](#diagram-planning-foundation) | 3 | 2 | 1 | 3 | 7.9 px | Revisar e compactar |
| [needs-inventory](#diagram-needs-inventory) | 4 | 3 | 2 | 4 | 7.9 px | Revisar e compactar |
| [strategic-plan](#diagram-strategic-plan) | 4 | 16 | 2 | 12 | 4.0 px | Revisar e compactar |
| [tactical-plan](#diagram-tactical-plan) | 4 | 33 | 10 | 24 | 3.3 px | Revisar e compactar |
| [demand-solutions](#diagram-demand-solutions) | 5 | 29 | 3 | 17 | 2.8 px | Revisar e compactar |
| [planning-assurance](#diagram-planning-assurance) | 4 | 2 | 0 | 2 | 7.1 px | Revisar e compactar |
| [portfolio-programs](#diagram-portfolio-programs) | 1 | 0 | 0 | 1 | 7.1 px | Revisar e compactar |
| [project-delivery](#diagram-project-delivery) | 1 | 8 | 4 | 7 | 4.8 px | Revisar e compactar |
| [task-execution](#diagram-task-execution) | 4 | 10 | 1 | 5 | 4.8 px | Revisar e compactar |
| [scrum-delivery](#diagram-scrum-delivery) | 3 | 7 | 0 | 1 | 4.8 px | Revisar e compactar |
| [project-scheduling](#diagram-project-scheduling) | 2 | 0 | 0 | 1 | 6.5 px | Revisar e compactar |
| [service-practices](#diagram-service-practices) | 3 | 3 | 0 | 4 | 5.5 px | Revisar e compactar |
| [service-levels](#diagram-service-levels) | 6 | 2 | 0 | 2 | 5.4 px | Revisar e compactar |
| [service-handover](#diagram-service-handover) | 3 | 0 | 0 | 2 | 8.9 px | Revisar |
| [configuration-verification](#diagram-configuration-verification) | 4 | 1 | 0 | 1 | 7.1 px | Revisar e compactar |
| [change-control](#diagram-change-control) | 5 | 30 | 8 | 26 | 2.9 px | Revisar e compactar |
| [release-delivery](#diagram-release-delivery) | 6 | 47 | 7 | 37 | 2.5 px | Revisar e compactar |
| [acquisition-catalogs](#diagram-acquisition-catalogs) | 2 | 3 | 0 | 0 | 6.5 px | Revisar e compactar |
| [acquisition-execution](#diagram-acquisition-execution) | 3 | 1 | 0 | 3 | 7.1 px | Revisar e compactar |
| [contract-administration](#diagram-contract-administration) | 2 | 1 | 1 | 1 | 6.0 px | Revisar e compactar |
| [contract-review](#diagram-contract-review) | 4 | 6 | 0 | 4 | 6.0 px | Revisar e compactar |
| [supplier-evaluation](#diagram-supplier-evaluation) | 5 | 16 | 1 | 6 | 4.5 px | Revisar e compactar |
| [risk-assessment](#diagram-risk-assessment) | 6 | 6 | 7 | 11 | 3.3 px | Revisar e compactar |
| [risk-treatment](#diagram-risk-treatment) | 5 | 2 | 1 | 3 | 4.8 px | Revisar e compactar |
| [compliance-baseline](#diagram-compliance-baseline) | 2 | 2 | 0 | 1 | 5.1 px | Revisar e compactar |
| [control-assessment](#diagram-control-assessment) | 5 | 3 | 0 | 2 | 5.5 px | Revisar e compactar |
| [audit-diligence](#diagram-audit-diligence) | 4 | 1 | 0 | 4 | 6.5 px | Revisar e compactar |
| [finding-response](#diagram-finding-response) | 6 | 5 | 0 | 3 | 5.4 px | Revisar e compactar |
| [control-exception](#diagram-control-exception) | 3 | 2 | 0 | 1 | 4.5 px | Revisar e compactar |
| [compliance-reports](#diagram-compliance-reports) | 8 | 12 | 1 | 13 | 3.3 px | Revisar e compactar |
| [continuity-plans](#diagram-continuity-plans) | 5 | 2 | 1 | 3 | 4.8 px | Revisar e compactar |
| [continuity-exercises](#diagram-continuity-exercises) | 3 | 2 | 0 | 2 | 5.5 px | Revisar e compactar |
| [measurement-approval](#diagram-measurement-approval) | 4 | 6 | 0 | 4 | 6.0 px | Revisar e compactar |
| [planning-monitoring](#diagram-planning-monitoring) | 6 | 4 | 0 | 5 | 4.0 px | Revisar e compactar |
| [execution-authorization](#diagram-execution-authorization) | 4 | 0 | 0 | 0 | 4.8 px | Compactar |
| [process-improvement](#diagram-process-improvement) | 4 | 4 | 1 | 13 | 3.0 px | Revisar e compactar |
| [service-improvement](#diagram-service-improvement) | 6 | 1 | 0 | 3 | 4.2 px | Revisar e compactar |
| [publication](#diagram-publication) | 4 | 3 | 0 | 5 | 5.5 px | Revisar e compactar |
| [audit-inspection](#diagram-audit-inspection) | 2 | 2 | 0 | 2 | 8.9 px | Revisar |
| [identity-access](#diagram-identity-access) | 3 | 3 | 0 | 2 | 6.5 px | Revisar e compactar |
| [project-changes](#diagram-project-changes) | 3 | 3 | 0 | 1 | 7.1 px | Revisar e compactar |
| [routine-lifecycle](#diagram-routine-lifecycle) | 3 | 11 | 2 | 13 | 5.5 px | Revisar e compactar |
| [procurement-flow](#diagram-procurement-flow) | 4 | 2 | 1 | 12 | 3.6 px | Revisar e compactar |
| [contract-renewal](#diagram-contract-renewal) | 5 | 18 | 1 | 10 | 3.4 px | Revisar e compactar |
| [budget-appropriations](#diagram-budget-appropriations) | 3 | 1 | 1 | 3 | 7.9 px | Revisar e compactar |
| [financial-ledger](#diagram-financial-ledger) | 3 | 36 | 9 | 36 | 6.4 px | Revisar e compactar |
| [financial-reporting](#diagram-financial-reporting) | 4 | 0 | 0 | 0 | 8.4 px | Sem alerta geométrico relevante |
| [control-test-procedures](#diagram-control-test-procedures) | 4 | 1 | 0 | 0 | 7.1 px | Revisar e compactar |
| [finding-dispositions](#diagram-finding-dispositions) | 2 | 1 | 0 | 1 | 10.1 px | Revisar |
| [execution-monitoring-maintenance](#diagram-execution-monitoring-maintenance) | 4 | 0 | 0 | 0 | 5.1 px | Compactar |

## Cobertura e conservação

Cobertura: 415/415 BPMN versionados, 54/54 processos e 361/361 atividades; 415 SVG, 415 PNG, 40 pranchas e 6 ampliações. Os 14 inícios de tempo foram registrados com IDs/linhas. Os hashes finais dos 415 XML e do catálogo coincidem com o inventário analisado. Não há outros arquivos `.xml`, `.bpmn2` ou `.BPMN` no inventário versionado encontrado. Esta revisão não abrange revisões institucionais salvas no banco, cópias adotadas do catálogo ou instâncias de fluxos configuráveis geradas em tempo de execução.

O Git estava limpo no início. Durante a análise surgiram alterações concorrentes em outros arquivos da aplicação e uma migração não rastreada. Não foram manipuladas nem incluídas nesta revisão. A única adição rastreável desta tarefa é este relatório; as evidências ficam em `artifacts/`, ignorado pelo repositório. O índice continuou vazio. Não houve alteração dos BPMN nem aplicação de migração ao banco operacional.


## Escopo e método

Arquivos de `governance/process_reference/diagrams/`. Validação com os cinco XSD oficiais: **415/415 válidos**. Importação e renderização dos XML existentes com bpmn-js 18.28.0/Chromium; bpmnlint 11.14.0 com todas as regras recomendadas; análise de conectividade e geometria. Leitura visual das 40 pranchas (9 de processos e 31 de atividades), cobrindo os 415 desenhos; ampliações de seis regiões congestionadas em `details/`. A visão das pranchas avalia organização; as verificações de texto pequeno são apoiadas pelas métricas e pelo XML. A geração de diagramas do produto não foi executada. O relatório é regravado após cada arquivo. Evidências em [`artifacts/bpmn-audit-2026-10-14`](../../artifacts/bpmn-audit-2026-10-14/): SVG, PNG, resultados brutos e scripts reproduzíveis. [Métricas por diagrama](../../artifacts/bpmn-audit-2026-10-14/metrics.json).

Referência normativa: [OMG BPMN 2.0.2](https://www.omg.org/spec/BPMN/2.0.2), [PDF](https://www.omg.org/spec/BPMN/2.0.2/PDF) e [XSD](https://www.omg.org/spec/BPMN/20100501/BPMN20.xsd). Avaliam-se separadamente validade XML, notação/semântica, qualidade visual e completude. A norma não exige todos os tipos de elemento em cada diagrama. Pools delimitam participantes, raias distribuem responsabilidades, fluxos de sequência ligam nós do processo e fluxos de mensagem ligam participantes distintos. Eventos tipados, gateways e artefatos são necessários quando o comportamento modelado os pede. Rótulos de saídas não substituem expressões formais. `isExecutable=false` é compatível com documentação; não se exige prontidão de execução.

A geometria considera interseções estritas de caixas e segmentos ortogonais, com tolerância de 1 px. Interseção com caixa de rótulo é um alerta de legibilidade a confirmar visualmente, não prova de colisão com letras. Cruzamentos não criam gateways e podem ser legais, mas tornam o caminho difícil de seguir. Trechos compartilhados próximos a um nó podem ser aceitáveis. A estimativa de fonte usa texto de 12 px e ajuste do pool a 1280 × 800, não um teste de acessibilidade da aplicação. A completude de regras dentro de tarefas exige comparação com o runtime; esta revisão não substitui uma auditoria integral do código. O relatório de implementação de 13/10 é antecedente histórico e não foi tomado como resultado atual.

## Resultados consolidados

| Verificação | Diagramas afetados (dos 415 já analisados) |
|---|---:|
| Falha de importação/renderização | 0 |
| Avisos de importação (total de avisos) | 0 |
| Nós sobrepostos | 0 |
| Rótulos sobre nós | 0 |
| Rótulos sobre rótulos | 0 |
| Fluxos atravessam nós não incidentes | 0 |
| Fluxos atravessam caixas de rótulos | 35 |
| Fluxos com cruzamentos | 79 |
| Fluxos com trechos coincidentes >17 px | 79 |
| Texto excede espaço de tarefa | 0 |
| Texto estimado abaixo de 8 px na visão geral | 57 |
| Chamadas a processos não definidos no próprio XML | 54 |
| Gateways com decisão/ramificação | 98 |
| Nenhum gateway | 317 |

## Análises individuais

Ordem: processo seguido de suas atividades, na sequência do catálogo. Cada seção registra inventário, visual, notação e limites de completude; pares completos e coordenadas ficam no JSON. Os nomes em inglês reproduzem os próprios arquivos.

<a id="diagram-guiding-documents"></a>

### 001. guiding-documents — Version and approve guiding documents

**Nível:** processo · **Código:** GOVTIC-1.1.1 · **Arquivo:** [`guiding-documents.bpmn`](../../governance/process_reference/diagrams/guiding-documents.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/guiding-documents.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/guiding-documents.png)

**Elementos:** 2 startEvent, 7 callActivity, 2 exclusiveGateway, 3 endEvent; 14 fluxos; 6 raias. Pool 3180 × 1680 px. Texto de 12 px ≈ 4.8 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 6 pares. `Flow_4` (XML L109) × `Flow_8` (XML L113); `Flow_6` (XML L111) × `Flow_8` (XML L113); `Flow_8` (XML L113) × `Flow_11` (XML L116); `Flow_9` (XML L114) × `Flow_10` (XML L115); `Flow_9` (XML L114) × `Flow_11` (XML L116); `Flow_10` (XML L115) × `Flow_11` (XML L116).
- **Trechos coincidentes de fluxos:** 4 pares. `Flow_6` (XML L111) × `Flow_11` (XML L116); `Flow_8` (XML L113) × `Flow_9` (XML L114); `Flow_8` (XML L113) × `Flow_10` (XML L115); `Flow_9` (XML L114) × `Flow_10` (XML L115).
- **Leitura visual:** As seis raias espalham sete operações; aproximar preparação/revisão e retirar a manutenção da mesma prancha principal.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_decision` (XML L57): Return with reason, Approve, Reassign reviewer; `Gateway_prepared` (XML L86): Submit for review, Discard the revision. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 7 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `guiding-documents-prepare`, `guiding-documents-submit`, `guiding-documents-review`, `guiding-documents-freeze`, `guiding-documents-maintain`, `guiding-documents-discard`, `guiding-documents-reassign`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 2; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** A revisão, a devolução, o descarte e a reatribuição aparecem. A manutenção corre em início separado; explicitar o gatilho temporal e a relação com a revisão vigente.

**Leitura do caminho inicial:** New or revised guiding source → Prepare source and content → Submit or discard the revision? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-guiding-documents-prepare"></a>

### 002. guiding-documents-prepare — Prepare source and content

**Nível:** atividade · **Código:** GOVTIC-1.1.1.1 · **Arquivo:** [`guiding-documents-prepare.bpmn`](../../governance/process_reference/diagrams/guiding-documents-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/guiding-documents-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/guiding-documents-prepare.png)

**Elementos:** 1 startEvent, 2 userTask, 1 endEvent; 3 fluxos; 1 raias. Pool 1080 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Prepare source and content” no processo guiding-documents. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Register official source → Maintain objectives or control mappings → Activity completed.

<a id="diagram-guiding-documents-submit"></a>

### 003. guiding-documents-submit — Submit revision

**Nível:** atividade · **Código:** GOVTIC-1.1.1.2 · **Arquivo:** [`guiding-documents-submit.bpmn`](../../governance/process_reference/diagrams/guiding-documents-submit.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/guiding-documents-submit.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/guiding-documents-submit.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Submit revision” no processo guiding-documents. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Submit revision → Activity completed.

<a id="diagram-guiding-documents-review"></a>

### 004. guiding-documents-review — Review source and validity

**Nível:** atividade · **Código:** GOVTIC-1.1.1.3 · **Arquivo:** [`guiding-documents-review.bpmn`](../../governance/process_reference/diagrams/guiding-documents-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/guiding-documents-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/guiding-documents-review.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Review source and validity” no processo guiding-documents. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval`, `return` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Review source and validity → Activity completed.

<a id="diagram-guiding-documents-freeze"></a>

### 005. guiding-documents-freeze — Freeze approved revision

**Nível:** atividade · **Código:** GOVTIC-1.1.1.4 · **Arquivo:** [`guiding-documents-freeze.bpmn`](../../governance/process_reference/diagrams/guiding-documents-freeze.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/guiding-documents-freeze.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/guiding-documents-freeze.png)

**Elementos:** 1 startEvent, 2 serviceTask, 1 endEvent; 3 fluxos; 1 raias. Pool 1080 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Freeze approved revision” no processo guiding-documents. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Freeze approved revision → Supersede the previous approved revision → Activity completed.

<a id="diagram-guiding-documents-maintain"></a>

### 006. guiding-documents-maintain — Maintain validity and revocation

**Nível:** atividade · **Código:** GOVTIC-1.1.1.5 · **Arquivo:** [`guiding-documents-maintain.bpmn`](../../governance/process_reference/diagrams/guiding-documents-maintain.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/guiding-documents-maintain.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/guiding-documents-maintain.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 userTask, 1 endEvent, 1 exclusiveGateway; 5 fluxos; 2 raias. Pool 1290 × 560 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_2` (XML L45) × `Flow_3` (XML L46).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_operation` (XML L38): Scheduled validity check, Revocation requested. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Maintain validity and revocation” no processo guiding-documents. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Maintenance requested → Maintenance trigger? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-guiding-documents-discard"></a>

### 007. guiding-documents-discard — Discard draft or returned revision

**Nível:** atividade · **Código:** GOVTIC-1.1.1.6 · **Arquivo:** [`guiding-documents-discard.bpmn`](../../governance/process_reference/diagrams/guiding-documents-discard.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/guiding-documents-discard.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/guiding-documents-discard.png)

**Elementos:** 1 startEvent, 1 endEvent, 1 userTask; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Discard draft or returned revision” no processo guiding-documents. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `discard`, `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Discard draft or returned revision → Activity completed.

<a id="diagram-guiding-documents-reassign"></a>

### 008. guiding-documents-reassign — Reassign reviewer

**Nível:** atividade · **Código:** GOVTIC-1.1.1.7 · **Arquivo:** [`guiding-documents-reassign.bpmn`](../../governance/process_reference/diagrams/guiding-documents-reassign.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/guiding-documents-reassign.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/guiding-documents-reassign.png)

**Elementos:** 1 startEvent, 1 endEvent, 1 userTask; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Reassign reviewer” no processo guiding-documents. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Reassign the designated reviewer → Activity completed.

<a id="diagram-governance-decisions"></a>

### 009. governance-decisions — Record and follow governance decisions

**Nível:** processo · **Código:** GOVTIC-1.1.2 · **Arquivo:** [`governance-decisions.bpmn`](../../governance/process_reference/diagrams/governance-decisions.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/governance-decisions.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/governance-decisions.png)

**Elementos:** 1 startEvent, 4 callActivity, 2 endEvent, 2 exclusiveGateway; 9 fluxos; 3 raias. Pool 2130 × 948 px. Texto de 12 px ≈ 7.1 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 3 pares. `Flow_3` (XML L72) × `Flow_5` (XML L74); `Flow_4` (XML L73) × `Flow_5` (XML L74); `Flow_4` (XML L73) × `Flow_6` (XML L75).
- **Trechos coincidentes de fluxos:** 2 pares. `Flow_2` (XML L71) × `Flow_5` (XML L74); `Flow_4` (XML L73) × `Flow_6` (XML L75).
- **Leitura visual:** O laço de acompanhamento ocupa o topo e cruza transferências de responsabilidade; aproximar acompanhamento e desfecho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_follow_outcome` (XML L49): Planning demand needed, Ready to close; `Gateway_closed` (XML L60): Implemented, Cancelled. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Decomposição:** 4 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `governance-decisions-record`, `governance-decisions-follow`, `governance-decisions-close`, `governance-decisions-refer`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Implementação, cancelamento e encaminhamento a demanda têm saídas distintas. O retorno de acompanhamento está representado; não é necessário acrescentar gateway paralelo a esses caminhos alternativos.

**Leitura do caminho inicial:** Governance decision to record → Record decision and responsibility → Follow implementation → Follow-up outcome? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-governance-decisions-record"></a>

### 010. governance-decisions-record — Record decision and responsibility

**Nível:** atividade · **Código:** GOVTIC-1.1.2.1 · **Arquivo:** [`governance-decisions-record.bpmn`](../../governance/process_reference/diagrams/governance-decisions-record.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/governance-decisions-record.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/governance-decisions-record.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record decision and responsibility” no processo governance-decisions. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Record decision and responsibility → Activity completed.

<a id="diagram-governance-decisions-follow"></a>

### 011. governance-decisions-follow — Follow implementation

**Nível:** atividade · **Código:** GOVTIC-1.1.2.2 · **Arquivo:** [`governance-decisions-follow.bpmn`](../../governance/process_reference/diagrams/governance-decisions-follow.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/governance-decisions-follow.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/governance-decisions-follow.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Follow implementation” no processo governance-decisions. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Follow implementation → Activity completed.

<a id="diagram-governance-decisions-close"></a>

### 012. governance-decisions-close — Record implementation or cancellation

**Nível:** atividade · **Código:** GOVTIC-1.1.2.3 · **Arquivo:** [`governance-decisions-close.bpmn`](../../governance/process_reference/diagrams/governance-decisions-close.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/governance-decisions-close.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/governance-decisions-close.png)

**Elementos:** 1 startEvent, 2 userTask, 1 endEvent, 1 exclusiveGateway; 5 fluxos; 1 raias. Pool 1290 × 280 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_3` (XML L44) × `Flow_2` (XML L43).
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_3` (XML L44) × `Flow_4` (XML L45).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_outcome` (XML L36): Implemented with evidence, Cancelled with reason. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Record implementation or cancellation” no processo governance-decisions. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Implemented or cancelled? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-governance-decisions-refer"></a>

### 013. governance-decisions-refer — Register the decision as a planning demand

**Nível:** atividade · **Código:** GOVTIC-1.1.2.4 · **Arquivo:** [`governance-decisions-refer.bpmn`](../../governance/process_reference/diagrams/governance-decisions-refer.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/governance-decisions-refer.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/governance-decisions-refer.png)

**Elementos:** 1 startEvent, 1 endEvent, 1 userTask; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Register the decision as a planning demand” no processo governance-decisions. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Register the decision as a planning demand → Activity completed.

<a id="diagram-catalog-topology"></a>

### 014. catalog-topology — Maintain portfolio catalogs and dependencies

**Nível:** processo · **Código:** GOVTIC-1.2.1 · **Arquivo:** [`catalog-topology.bpmn`](../../governance/process_reference/diagrams/catalog-topology.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/catalog-topology.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/catalog-topology.png)

**Elementos:** 3 startEvent, 8 callActivity, 1 endEvent, 2 exclusiveGateway; 16 fluxos; 4 raias. Pool 3180 × 1520 px. Texto de 12 px ≈ 4.8 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_14` (XML L119) × `Flow_8` (XML L113).
- **Cruzamentos de fluxos sem junção:** 5 pares. `Flow_2` (XML L107) × `Flow_4` (XML L109); `Flow_5` (XML L110) × `Flow_7` (XML L112); `Flow_9` (XML L114) × `Flow_10` (XML L115); `Flow_9` (XML L114) × `Flow_13` (XML L118); `Flow_11` (XML L116) × `Flow_14` (XML L119).
- **Trechos coincidentes de fluxos:** 5 pares. `Flow_2` (XML L107) × `Flow_4` (XML L109); `Flow_5` (XML L110) × `Flow_7` (XML L112); `Flow_9` (XML L114) × `Flow_10` (XML L115); `Flow_10` (XML L115) × `Flow_13` (XML L118); `Flow_13` (XML L118) × `Flow_14` (XML L119).
- **Leitura visual:** Três entradas e dois gateways convergem por conectores longos. A sincronização automática merece um caminho separado de edição manual.
- **Raias sem trabalho operacional:** `Worker`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_change` (XML L87): Add or edit a relationship, Remove a relationship, No relationship change; `Gateway_valid` (XML L95): Accepted, Rejected, not saved. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Gateway misto:** unir e dividir no mesmo gateway é permitido com direção unspecified/mixed. Separar merge e decisão pode melhorar a clareza; este lint não prova infração BPMN.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 8 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `catalog-topology-catalog`, `catalog-topology-node`, `catalog-topology-edge`, `catalog-topology-validate`, `catalog-topology-inspect`, `catalog-topology-project`, `catalog-topology-scope`, `catalog-topology-remove`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 3; no-gateway-join-fork: 1; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Importação de CI, aceitação de release, validação e remoção de relação estão presentes. Se a aceitação vier de outro processo ou sistema, tipar o evento de entrada e explicar a correlação.

**Leitura do caminho inicial:** Portfolio record or relationship changes → Maintain portfolio record → Synchronize canonical node → Relationship change? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-catalog-topology-catalog"></a>

### 015. catalog-topology-catalog — Maintain portfolio record

**Nível:** atividade · **Código:** GOVTIC-1.2.1.1 · **Arquivo:** [`catalog-topology-catalog.bpmn`](../../governance/process_reference/diagrams/catalog-topology-catalog.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/catalog-topology-catalog.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/catalog-topology-catalog.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Maintain portfolio record” no processo catalog-topology. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Maintain portfolio record → Activity completed.

<a id="diagram-catalog-topology-node"></a>

### 016. catalog-topology-node — Synchronize canonical node

**Nível:** atividade · **Código:** GOVTIC-1.2.1.2 · **Arquivo:** [`catalog-topology-node.bpmn`](../../governance/process_reference/diagrams/catalog-topology-node.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/catalog-topology-node.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/catalog-topology-node.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Synchronize canonical node” no processo catalog-topology. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Synchronize canonical node → Activity completed.

<a id="diagram-catalog-topology-edge"></a>

### 017. catalog-topology-edge — Propose typed relationship

**Nível:** atividade · **Código:** GOVTIC-1.2.1.3 · **Arquivo:** [`catalog-topology-edge.bpmn`](../../governance/process_reference/diagrams/catalog-topology-edge.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/catalog-topology-edge.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/catalog-topology-edge.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Catalog manager`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Propose typed relationship” no processo catalog-topology. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Propose typed relationship → Activity completed.

<a id="diagram-catalog-topology-validate"></a>

### 018. catalog-topology-validate — Validate dependency graph

**Nível:** atividade · **Código:** GOVTIC-1.2.1.4 · **Arquivo:** [`catalog-topology-validate.bpmn`](../../governance/process_reference/diagrams/catalog-topology-validate.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/catalog-topology-validate.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/catalog-topology-validate.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Validate dependency graph” no processo catalog-topology. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `reject`, `rejected` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Validate dependency graph → Activity completed.

<a id="diagram-catalog-topology-inspect"></a>

### 019. catalog-topology-inspect — Inspect dependency and impact views

**Nível:** atividade · **Código:** GOVTIC-1.2.1.5 · **Arquivo:** [`catalog-topology-inspect.bpmn`](../../governance/process_reference/diagrams/catalog-topology-inspect.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/catalog-topology-inspect.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/catalog-topology-inspect.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Catalog manager`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Inspect dependency and impact views” no processo catalog-topology. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Inspect dependency and impact views → Activity completed.

<a id="diagram-catalog-topology-project"></a>

### 020. catalog-topology-project — Apply accepted versions to the catalog

**Nível:** atividade · **Código:** GOVTIC-1.2.1.6 · **Arquivo:** [`catalog-topology-project.bpmn`](../../governance/process_reference/diagrams/catalog-topology-project.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/catalog-topology-project.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/catalog-topology-project.png)

**Elementos:** 1 startEvent, 1 endEvent, 1 serviceTask; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Apply accepted versions to the catalog” no processo catalog-topology. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Apply accepted versions to the catalog → Activity completed.

<a id="diagram-catalog-topology-scope"></a>

### 021. catalog-topology-scope — Set the unit of an imported configuration item

**Nível:** atividade · **Código:** GOVTIC-1.2.1.7 · **Arquivo:** [`catalog-topology-scope.bpmn`](../../governance/process_reference/diagrams/catalog-topology-scope.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/catalog-topology-scope.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/catalog-topology-scope.png)

**Elementos:** 1 startEvent, 1 endEvent, 1 userTask; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Set the unit of an imported configuration item” no processo catalog-topology. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Set the unit of an imported configuration item → Activity completed.

<a id="diagram-catalog-topology-remove"></a>

### 022. catalog-topology-remove — Remove relationship

**Nível:** atividade · **Código:** GOVTIC-1.2.1.8 · **Arquivo:** [`catalog-topology-remove.bpmn`](../../governance/process_reference/diagrams/catalog-topology-remove.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/catalog-topology-remove.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/catalog-topology-remove.png)

**Elementos:** 1 startEvent, 1 endEvent, 1 userTask; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Remove relationship” no processo catalog-topology. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Remove a relationship with a reason → Activity completed.

<a id="diagram-architecture-transition"></a>

### 023. architecture-transition — Assess and realize architecture transitions

**Nível:** processo · **Código:** GOVTIC-1.2.2 · **Arquivo:** [`architecture-transition.bpmn`](../../governance/process_reference/diagrams/architecture-transition.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/architecture-transition.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/architecture-transition.png)

**Elementos:** 1 startEvent, 7 callActivity, 1 endEvent, 1 exclusiveGateway; 10 fluxos; 5 raias. Pool 2340 × 1400 px. Texto de 12 px ≈ 6.5 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_6` (XML L85) × `Flow_8` (XML L87).
- **Trechos coincidentes de fluxos:** 2 pares. `Flow_5` (XML L84) × `Flow_8` (XML L87); `Flow_7` (XML L86) × `Flow_8` (XML L87).
- **Leitura visual:** Cinco raias em escada e um gateway isolado ampliam o desenho; aproximar cenário, decisão e realização.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_plan_decision` (XML L74): Plan revision approved, Plan revision returned. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Decomposição:** 7 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `architecture-transition-model`, `architecture-transition-verify_baseline`, `architecture-transition-baseline`, `architecture-transition-impact`, `architecture-transition-deliver`, `architecture-transition-verify`, `architecture-transition-scenario`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** A ordem atual inclui verificação dos registros, captura de baseline e proposta de cenário, além da decisão do plano. A decisão externa está reduzida a gateway de dados; esclarecer quando e por quem o resultado fica disponível.

**Leitura do caminho inicial:** Architecture proposal or observed change → Maintain architecture elements and relations → Verify baseline records → Capture architecture baseline → Inspect impact → Propose target scenario and transitions → Plan revision decision? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-architecture-transition-model"></a>

### 024. architecture-transition-model — Maintain architecture elements and relations

**Nível:** atividade · **Código:** GOVTIC-1.2.2.1 · **Arquivo:** [`architecture-transition-model.bpmn`](../../governance/process_reference/diagrams/architecture-transition-model.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/architecture-transition-model.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/architecture-transition-model.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Maintain architecture elements and relations” no processo architecture-transition. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `return` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Maintain architecture elements and relations → Activity completed.

<a id="diagram-architecture-transition-baseline"></a>

### 025. architecture-transition-baseline — Capture architecture baseline

**Nível:** atividade · **Código:** GOVTIC-1.2.2.2 · **Arquivo:** [`architecture-transition-baseline.bpmn`](../../governance/process_reference/diagrams/architecture-transition-baseline.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/architecture-transition-baseline.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/architecture-transition-baseline.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Architect`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Capture architecture baseline” no processo architecture-transition. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Capture architecture baseline → Activity completed.

<a id="diagram-architecture-transition-impact"></a>

### 026. architecture-transition-impact — Inspect impact

**Nível:** atividade · **Código:** GOVTIC-1.2.2.3 · **Arquivo:** [`architecture-transition-impact.bpmn`](../../governance/process_reference/diagrams/architecture-transition-impact.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/architecture-transition-impact.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/architecture-transition-impact.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Inspect impact” no processo architecture-transition. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Inspect impact → Activity completed.

<a id="diagram-architecture-transition-deliver"></a>

### 027. architecture-transition-deliver — Link delivery and realize transition

**Nível:** atividade · **Código:** GOVTIC-1.2.2.4 · **Arquivo:** [`architecture-transition-deliver.bpmn`](../../governance/process_reference/diagrams/architecture-transition-deliver.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/architecture-transition-deliver.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/architecture-transition-deliver.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Architect`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Link delivery and realize transition” no processo architecture-transition. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Link delivery and realize transition → Activity completed.

<a id="diagram-architecture-transition-verify"></a>

### 028. architecture-transition-verify — Verify current architecture

**Nível:** atividade · **Código:** GOVTIC-1.2.2.5 · **Arquivo:** [`architecture-transition-verify.bpmn`](../../governance/process_reference/diagrams/architecture-transition-verify.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/architecture-transition-verify.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/architecture-transition-verify.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Verify current architecture” no processo architecture-transition. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Verify current architecture → Activity completed.

<a id="diagram-architecture-transition-verify_baseline"></a>

### 029. architecture-transition-verify_baseline — Verify baseline records

**Nível:** atividade · **Código:** GOVTIC-1.2.2.6 · **Arquivo:** [`architecture-transition-verify_baseline.bpmn`](../../governance/process_reference/diagrams/architecture-transition-verify_baseline.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/architecture-transition-verify_baseline.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/architecture-transition-verify_baseline.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Architect`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Verify baseline records” no processo architecture-transition. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Verify baseline records → Activity completed.

<a id="diagram-architecture-transition-scenario"></a>

### 030. architecture-transition-scenario — Propose target scenario and transitions

**Nível:** atividade · **Código:** GOVTIC-1.2.2.7 · **Arquivo:** [`architecture-transition-scenario.bpmn`](../../governance/process_reference/diagrams/architecture-transition-scenario.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/architecture-transition-scenario.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/architecture-transition-scenario.png)

**Elementos:** 1 startEvent, 1 endEvent, 1 userTask; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Propose target scenario and transitions” no processo architecture-transition. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Propose target scenario and transitions → Activity completed.

<a id="diagram-planning-foundation"></a>

### 031. planning-foundation — Approve the planning work plan

**Nível:** processo · **Código:** GOVTIC-2.1.1 · **Arquivo:** [`planning-foundation.bpmn`](../../governance/process_reference/diagrams/planning-foundation.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/planning-foundation.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/planning-foundation.png)

**Elementos:** 1 startEvent, 4 callActivity, 2 exclusiveGateway, 1 endEvent; 9 fluxos; 3 raias. Pool 1920 × 864 px. Texto de 12 px ≈ 7.9 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_4` (XML L69) × `Flow_8` (XML L73).
- **Cruzamentos de fluxos sem junção:** 2 pares. `Flow_3` (XML L68) × `Flow_7` (XML L72); `Flow_4` (XML L69) × `Flow_7` (XML L72).
- **Trechos coincidentes de fluxos:** 3 pares. `Flow_4` (XML L69) × `Flow_5` (XML L70); `Flow_4` (XML L69) × `Flow_8` (XML L73); `Flow_7` (XML L72) × `Flow_8` (XML L73).
- **Leitura visual:** Desenho relativamente curto; o retorno superior é fácil de distinguir, mas as trocas de raia fazem desvios desnecessários até o topo.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_reuse` (XML L39): Yes; same approved content, No; `Gateway_decision` (XML L50): Return with reason, Approve. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Decomposição:** 4 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `planning-foundation-prepare`, `planning-foundation-submit`, `planning-foundation-review`, `planning-foundation-freeze`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 2. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Reuso de conteúdo aprovado e devolução estão explícitos. A substituição do registrador é detalhada em planning-foundation-review. O caminho de reuso é uma alternativa, sem necessidade de sincronização paralela.

**Leitura do caminho inicial:** Planning cycle begins → Prepare cycle foundation → Submit work plan → Equivalent approved work plan? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-planning-foundation-prepare"></a>

### 032. planning-foundation-prepare — Prepare cycle foundation

**Nível:** atividade · **Código:** GOVTIC-2.1.1.1 · **Arquivo:** [`planning-foundation-prepare.bpmn`](../../governance/process_reference/diagrams/planning-foundation-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/planning-foundation-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/planning-foundation-prepare.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Prepare cycle foundation” no processo planning-foundation. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Prepare cycle foundation → Activity completed.

<a id="diagram-planning-foundation-submit"></a>

### 033. planning-foundation-submit — Submit work plan

**Nível:** atividade · **Código:** GOVTIC-2.1.1.2 · **Arquivo:** [`planning-foundation-submit.bpmn`](../../governance/process_reference/diagrams/planning-foundation-submit.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/planning-foundation-submit.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/planning-foundation-submit.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Submit work plan” no processo planning-foundation. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Submit work plan → Activity completed.

<a id="diagram-planning-foundation-review"></a>

### 034. planning-foundation-review — Record governing-body decision

**Nível:** atividade · **Código:** GOVTIC-2.1.1.3 · **Arquivo:** [`planning-foundation-review.bpmn`](../../governance/process_reference/diagrams/planning-foundation-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/planning-foundation-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/planning-foundation-review.png)

**Elementos:** 1 startEvent, 1 exclusiveGateway, 2 userTask, 1 endEvent; 5 fluxos; 2 raias. Pool 1290 × 560 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_2` (XML L45) × `Flow_4` (XML L47).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_replace` (XML L23): No, Yes. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Record governing-body decision” no processo planning-foundation. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Replace the recorder? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-planning-foundation-freeze"></a>

### 035. planning-foundation-freeze — Preserve foundation decision

**Nível:** atividade · **Código:** GOVTIC-2.1.1.4 · **Arquivo:** [`planning-foundation-freeze.bpmn`](../../governance/process_reference/diagrams/planning-foundation-freeze.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/planning-foundation-freeze.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/planning-foundation-freeze.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Preserve foundation decision” no processo planning-foundation. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Preserve foundation decision → Activity completed.

<a id="diagram-needs-inventory"></a>

### 036. needs-inventory — Collect and prioritize planning needs

**Nível:** processo · **Código:** GOVTIC-2.1.2 · **Arquivo:** [`needs-inventory.bpmn`](../../governance/process_reference/diagrams/needs-inventory.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/needs-inventory.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/needs-inventory.png)

**Elementos:** 1 startEvent, 4 callActivity, 2 exclusiveGateway, 1 endEvent; 9 fluxos; 4 raias. Pool 1920 × 1152 px. Texto de 12 px ≈ 7.9 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 2 pares. `Flow_3` (XML L70) × `Flow_7` (XML L74); `Flow_4` (XML L71) × `Flow_8` (XML L75).
- **Cruzamentos de fluxos sem junção:** 3 pares. `Flow_2` (XML L69) × `Flow_7` (XML L74); `Flow_3` (XML L70) × `Flow_7` (XML L74); `Flow_4` (XML L71) × `Flow_7` (XML L74).
- **Trechos coincidentes de fluxos:** 4 pares. `Flow_1` (XML L68) × `Flow_7` (XML L74); `Flow_4` (XML L71) × `Flow_5` (XML L72); `Flow_4` (XML L71) × `Flow_8` (XML L75); `Flow_7` (XML L74) × `Flow_8` (XML L75).
- **Leitura visual:** A sequência ocupa quatro raias com grandes áreas vazias; alinhar as atividades próximas às fronteiras entre responsáveis.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_reuse` (XML L41): Yes; same approved content, No; `Gateway_decision` (XML L52): Return with reason, Approve. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Decomposição:** 4 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `needs-inventory-prepare`, `needs-inventory-submit`, `needs-inventory-review`, `needs-inventory-freeze`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 2. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Reuso, revisão e devolução estão explícitos. O fechamento diário da coleta está no diagrama needs-inventory-prepare, que precisa tipar seu início diário.

**Leitura do caminho inicial:** Work plan approved → Collect and triage needs → Score and consolidate inventory → Equivalent approved inventory? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-needs-inventory-prepare"></a>

### 037. needs-inventory-prepare — Collect and triage needs

**Nível:** atividade · **Código:** GOVTIC-2.1.2.1 · **Arquivo:** [`needs-inventory-prepare.bpmn`](../../governance/process_reference/diagrams/needs-inventory-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/needs-inventory-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/needs-inventory-prepare.png)

**Elementos:** 2 startEvent, 3 userTask, 1 exclusiveGateway, 1 serviceTask, 1 endEvent; 8 fluxos; 3 raias. Pool 1920 × 882 px. Texto de 12 px ≈ 7.9 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_7` (XML L70) × `Flow_8` (XML L71).
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_5` (XML L68) × `Flow_7` (XML L70).
- **Trechos coincidentes de fluxos:** 4 pares. `Flow_2` (XML L65) × `Flow_4` (XML L67); `Flow_2` (XML L65) × `Flow_7` (XML L70); `Flow_4` (XML L67) × `Flow_7` (XML L70); `Flow_7` (XML L70) × `Flow_8` (XML L71).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_triaged` (XML L49): Returned, Accepted, merged or rejected. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Gatilho temporal incompleto:** `Event_daily` (XML L28) “Daily schedule”. Está como startEvent none, sem timerEventDefinition. O texto declara periodicidade, mas a notação não a representa; usar início timer com timeCycle, ou declarar que o agendador é externo ao escopo.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **bpmnlint recomendado:** fake-join: 1; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 4 operação(ões) de “Collect and triage needs” no processo needs-inventory. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Open and extend the collection → Collect unit needs → Triage submitted needs → Triage outcome? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-needs-inventory-submit"></a>

### 038. needs-inventory-submit — Score and consolidate inventory

**Nível:** atividade · **Código:** GOVTIC-2.1.2.2 · **Arquivo:** [`needs-inventory-submit.bpmn`](../../governance/process_reference/diagrams/needs-inventory-submit.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/needs-inventory-submit.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/needs-inventory-submit.png)

**Elementos:** 1 startEvent, 2 userTask, 1 endEvent; 3 fluxos; 1 raias. Pool 1080 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Score and consolidate inventory” no processo needs-inventory. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval`, `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Close and score the campaign → Consolidate and submit inventory → Activity completed.

<a id="diagram-needs-inventory-review"></a>

### 039. needs-inventory-review — Review inventory decision

**Nível:** atividade · **Código:** GOVTIC-2.1.2.3 · **Arquivo:** [`needs-inventory-review.bpmn`](../../governance/process_reference/diagrams/needs-inventory-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/needs-inventory-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/needs-inventory-review.png)

**Elementos:** 1 startEvent, 1 exclusiveGateway, 2 userTask, 1 endEvent; 5 fluxos; 2 raias. Pool 1290 × 560 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_2` (XML L45) × `Flow_4` (XML L47).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_replace` (XML L23): No, Yes. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Review inventory decision” no processo needs-inventory. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Replace the recorder? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-needs-inventory-freeze"></a>

### 040. needs-inventory-freeze — Freeze inventory decision

**Nível:** atividade · **Código:** GOVTIC-2.1.2.4 · **Arquivo:** [`needs-inventory-freeze.bpmn`](../../governance/process_reference/diagrams/needs-inventory-freeze.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/needs-inventory-freeze.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/needs-inventory-freeze.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Freeze inventory decision” no processo needs-inventory. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Freeze inventory decision → Activity completed.

<a id="diagram-strategic-plan"></a>

### 041. strategic-plan — Approve the IT strategic plan

**Nível:** processo · **Código:** GOVTIC-2.2.1 · **Arquivo:** [`strategic-plan.bpmn`](../../governance/process_reference/diagrams/strategic-plan.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/strategic-plan.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/strategic-plan.png)

**Elementos:** 2 startEvent, 8 callActivity, 4 exclusiveGateway, 3 endEvent; 20 fluxos; 4 raias. Pool 3810 × 1552 px. Texto de 12 px ≈ 4.0 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 2 pares. `Flow_7` (XML L132) × `Flow_15` (XML L140); `Flow_17` (XML L142) × `Flow_3` (XML L128).
- **Cruzamentos de fluxos sem junção:** 16 pares. `Flow_4` (XML L129) × `Flow_10` (XML L135); `Flow_4` (XML L129) × `Flow_14` (XML L139); `Flow_4` (XML L129) × `Flow_17` (XML L142); `Flow_6` (XML L131) × `Flow_10` (XML L135); `Flow_6` (XML L131) × `Flow_14` (XML L139); `Flow_6` (XML L131) × `Flow_17` (XML L142); e mais 10 pares no JSON.
- **Trechos coincidentes de fluxos:** 12 pares. `Flow_7` (XML L132) × `Flow_8` (XML L133); `Flow_7` (XML L132) × `Flow_15` (XML L140); `Flow_10` (XML L135) × `Flow_11` (XML L136); `Flow_10` (XML L135) × `Flow_12` (XML L137); `Flow_10` (XML L135) × `Flow_14` (XML L139); `Flow_10` (XML L135) × `Flow_17` (XML L142); e mais 6 pares no JSON.
- **Leitura visual:** Retornos longos e sobrepostos entre submissão, apreciação e decisão prejudicam a leitura. Separar registro legado e ciclo de aprovação.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_next` (XML L51): Submit, Discard; `Gateway_reuse` (XML L62): Yes; both decisions match, No; `Gateway_appraised` (XML L73): Return, Approve, Withdrawn by the submitter; `Gateway_decision` (XML L85): Return with reason, Approve, Withdrawn by the submitter. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 8 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `strategic-plan-prepare`, `strategic-plan-submit`, `strategic-plan-appraise`, `strategic-plan-review`, `strategic-plan-withdraw`, `strategic-plan-freeze`, `strategic-plan-discard`, `strategic-plan-legacy`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 3; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Preparação, apreciação, decisão, retirada, descarte e legado estão representados. Os vários retornos precisam preservar visualmente a etapa de destino; a existência dessas alternativas não prova equivalência a todas as permissões do runtime.

**Leitura do caminho inicial:** Historical plan to record → Register a historical plan → Historical plan in force.

<a id="diagram-strategic-plan-prepare"></a>

### 042. strategic-plan-prepare — Define strategy and alignment

**Nível:** atividade · **Código:** GOVTIC-2.2.1.1 · **Arquivo:** [`strategic-plan-prepare.bpmn`](../../governance/process_reference/diagrams/strategic-plan-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/strategic-plan-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/strategic-plan-prepare.png)

**Elementos:** 1 startEvent, 2 userTask, 1 endEvent; 3 fluxos; 1 raias. Pool 1080 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Define strategy and alignment” no processo strategic-plan. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Define objective contributions → Define strategic results and resources → Activity completed.

<a id="diagram-strategic-plan-submit"></a>

### 043. strategic-plan-submit — Submit plan revision

**Nível:** atividade · **Código:** GOVTIC-2.2.1.2 · **Arquivo:** [`strategic-plan-submit.bpmn`](../../governance/process_reference/diagrams/strategic-plan-submit.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/strategic-plan-submit.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/strategic-plan-submit.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Submit plan revision” no processo strategic-plan. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Submit plan revision → Activity completed.

<a id="diagram-strategic-plan-review"></a>

### 044. strategic-plan-review — Record final plan decision

**Nível:** atividade · **Código:** GOVTIC-2.2.1.3 · **Arquivo:** [`strategic-plan-review.bpmn`](../../governance/process_reference/diagrams/strategic-plan-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/strategic-plan-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/strategic-plan-review.png)

**Elementos:** 1 startEvent, 1 exclusiveGateway, 2 userTask, 1 endEvent; 5 fluxos; 2 raias. Pool 1290 × 560 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_2` (XML L45) × `Flow_4` (XML L47).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_replace` (XML L23): No, Yes. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Record final plan decision” no processo strategic-plan. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Replace the recorder? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-strategic-plan-freeze"></a>

### 045. strategic-plan-freeze — Freeze revision and queue artifacts

**Nível:** atividade · **Código:** GOVTIC-2.2.1.4 · **Arquivo:** [`strategic-plan-freeze.bpmn`](../../governance/process_reference/diagrams/strategic-plan-freeze.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/strategic-plan-freeze.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/strategic-plan-freeze.png)

**Elementos:** 1 startEvent, 2 serviceTask, 1 endEvent; 3 fluxos; 1 raias. Pool 1080 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Freeze revision and queue artifacts” no processo strategic-plan. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval`, `cancel`, `return` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Freeze revision and queue artifacts → Realign dependent tactical plans → Activity completed.

<a id="diagram-strategic-plan-appraise"></a>

### 046. strategic-plan-appraise — Record committee appraisal

**Nível:** atividade · **Código:** GOVTIC-2.2.1.5 · **Arquivo:** [`strategic-plan-appraise.bpmn`](../../governance/process_reference/diagrams/strategic-plan-appraise.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/strategic-plan-appraise.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/strategic-plan-appraise.png)

**Elementos:** 1 startEvent, 1 exclusiveGateway, 2 userTask, 1 endEvent; 5 fluxos; 2 raias. Pool 1290 × 560 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_2` (XML L45) × `Flow_4` (XML L47).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_replace` (XML L23): No, Yes. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Record committee appraisal” no processo strategic-plan. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Replace the recorder? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-strategic-plan-withdraw"></a>

### 047. strategic-plan-withdraw — Withdraw from deliberation

**Nível:** atividade · **Código:** GOVTIC-2.2.1.6 · **Arquivo:** [`strategic-plan-withdraw.bpmn`](../../governance/process_reference/diagrams/strategic-plan-withdraw.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/strategic-plan-withdraw.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/strategic-plan-withdraw.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Withdraw from deliberation” no processo strategic-plan. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `withdraw` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Withdraw from deliberation → Activity completed.

<a id="diagram-strategic-plan-discard"></a>

### 048. strategic-plan-discard — Discard the revision

**Nível:** atividade · **Código:** GOVTIC-2.2.1.7 · **Arquivo:** [`strategic-plan-discard.bpmn`](../../governance/process_reference/diagrams/strategic-plan-discard.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/strategic-plan-discard.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/strategic-plan-discard.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Discard the revision” no processo strategic-plan. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancelled`, `discard`, `expire`, `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Discard the revision → Activity completed.

<a id="diagram-strategic-plan-legacy"></a>

### 049. strategic-plan-legacy — Register a historical plan

**Nível:** atividade · **Código:** GOVTIC-2.2.1.8 · **Arquivo:** [`strategic-plan-legacy.bpmn`](../../governance/process_reference/diagrams/strategic-plan-legacy.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/strategic-plan-legacy.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/strategic-plan-legacy.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Register a historical plan” no processo strategic-plan. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Register a historical plan → Activity completed.

<a id="diagram-tactical-plan"></a>

### 050. tactical-plan — Approve the IT tactical plan

**Nível:** processo · **Código:** GOVTIC-2.2.2 · **Arquivo:** [`tactical-plan.bpmn`](../../governance/process_reference/diagrams/tactical-plan.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/tactical-plan.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/tactical-plan.png)

**Elementos:** 3 startEvent, 9 callActivity, 5 exclusiveGateway, 4 endEvent; 25 fluxos; 4 raias. Pool 4650 × 1752 px. Texto de 12 px ≈ 3.3 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 10 pares. `Flow_1` (XML L152) × `Flow_23` (XML L174); `Flow_10` (XML L161) × `Flow_23` (XML L174); `Flow_10` (XML L161) × `Flow_24` (XML L175); `Flow_12` (XML L163) × `Flow_16` (XML L167); `Flow_12` (XML L163) × `Flow_24` (XML L175); `Flow_14` (XML L165) × `Flow_7` (XML L158); e mais 4 pares no JSON.
- **Cruzamentos de fluxos sem junção:** 33 pares. `Flow_4` (XML L155) × `Flow_10` (XML L161); `Flow_4` (XML L155) × `Flow_14` (XML L165); `Flow_4` (XML L155) × `Flow_17` (XML L168); `Flow_6` (XML L157) × `Flow_10` (XML L161); `Flow_6` (XML L157) × `Flow_14` (XML L165); `Flow_6` (XML L157) × `Flow_17` (XML L168); e mais 27 pares no JSON.
- **Trechos coincidentes de fluxos:** 24 pares. `Flow_1` (XML L152) × `Flow_10` (XML L161); `Flow_1` (XML L152) × `Flow_14` (XML L165); `Flow_1` (XML L152) × `Flow_17` (XML L168); `Flow_1` (XML L152) × `Flow_23` (XML L174); `Flow_7` (XML L158) × `Flow_8` (XML L159); `Flow_7` (XML L158) × `Flow_15` (XML L166); e mais 18 pares no JSON.
- **Leitura visual:** É um dos desenhos mais congestionados: três entradas, retornos no topo e realinhamento atravessando o ciclo principal. Recomenda-se decomposição por cenário.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_next` (XML L60): Submit, Discard; `Gateway_reuse` (XML L71): Yes; both decisions match, No; `Gateway_appraised` (XML L82): Return, Approve, Withdrawn by the submitter; `Gateway_decision` (XML L94): Return with reason, Approve, Withdrawn by the submitter; `Gateway_realigned` (XML L141): Returned, retargeted or out of force, Unchanged draft; approvals reused, Still held; stays in force. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 9 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `tactical-plan-prepare`, `tactical-plan-submit`, `tactical-plan-appraise`, `tactical-plan-review`, `tactical-plan-withdraw`, `tactical-plan-freeze`, `tactical-plan-discard`, `tactical-plan-legacy`, `tactical-plan-realign`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 3; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Inclui legado e realinhamento por nova estratégia, além de aprovação e descarte. O início por aprovação estratégica precisa explicitar se é sinal interno, mensagem ou chamada de serviço.

**Leitura do caminho inicial:** Historical plan to record → Register a historical plan → Historical plan in force.

<a id="diagram-tactical-plan-prepare"></a>

### 051. tactical-plan-prepare — Define tactical delivery

**Nível:** atividade · **Código:** GOVTIC-2.2.2.1 · **Arquivo:** [`tactical-plan-prepare.bpmn`](../../governance/process_reference/diagrams/tactical-plan-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/tactical-plan-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/tactical-plan-prepare.png)

**Elementos:** 1 startEvent, 3 userTask, 1 endEvent; 4 fluxos; 1 raias. Pool 1290 × 280 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 3 operação(ões) de “Define tactical delivery” no processo tactical-plan. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Define tactical and operational objectives → Decide the destination of each accepted need → Prepare resource and assurance arrangements → Activity completed.

<a id="diagram-tactical-plan-submit"></a>

### 052. tactical-plan-submit — Submit plan revision

**Nível:** atividade · **Código:** GOVTIC-2.2.2.2 · **Arquivo:** [`tactical-plan-submit.bpmn`](../../governance/process_reference/diagrams/tactical-plan-submit.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/tactical-plan-submit.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/tactical-plan-submit.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Submit plan revision” no processo tactical-plan. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Submit plan revision → Activity completed.

<a id="diagram-tactical-plan-review"></a>

### 053. tactical-plan-review — Record final plan decision

**Nível:** atividade · **Código:** GOVTIC-2.2.2.3 · **Arquivo:** [`tactical-plan-review.bpmn`](../../governance/process_reference/diagrams/tactical-plan-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/tactical-plan-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/tactical-plan-review.png)

**Elementos:** 1 startEvent, 1 exclusiveGateway, 2 userTask, 1 endEvent; 5 fluxos; 2 raias. Pool 1290 × 560 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_2` (XML L45) × `Flow_4` (XML L47).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_replace` (XML L23): No, Yes. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Record final plan decision” no processo tactical-plan. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Replace the recorder? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-tactical-plan-freeze"></a>

### 054. tactical-plan-freeze — Freeze revision and queue artifacts

**Nível:** atividade · **Código:** GOVTIC-2.2.2.4 · **Arquivo:** [`tactical-plan-freeze.bpmn`](../../governance/process_reference/diagrams/tactical-plan-freeze.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/tactical-plan-freeze.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/tactical-plan-freeze.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Freeze revision and queue artifacts” no processo tactical-plan. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancel` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Freeze revision and queue artifacts → Activity completed.

<a id="diagram-tactical-plan-appraise"></a>

### 055. tactical-plan-appraise — Record committee appraisal

**Nível:** atividade · **Código:** GOVTIC-2.2.2.5 · **Arquivo:** [`tactical-plan-appraise.bpmn`](../../governance/process_reference/diagrams/tactical-plan-appraise.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/tactical-plan-appraise.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/tactical-plan-appraise.png)

**Elementos:** 1 startEvent, 1 exclusiveGateway, 2 userTask, 1 endEvent; 5 fluxos; 2 raias. Pool 1290 × 560 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_2` (XML L45) × `Flow_4` (XML L47).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_replace` (XML L23): No, Yes. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Record committee appraisal” no processo tactical-plan. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Replace the recorder? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-tactical-plan-withdraw"></a>

### 056. tactical-plan-withdraw — Withdraw from deliberation

**Nível:** atividade · **Código:** GOVTIC-2.2.2.6 · **Arquivo:** [`tactical-plan-withdraw.bpmn`](../../governance/process_reference/diagrams/tactical-plan-withdraw.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/tactical-plan-withdraw.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/tactical-plan-withdraw.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Withdraw from deliberation” no processo tactical-plan. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `withdraw` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Withdraw from deliberation → Activity completed.

<a id="diagram-tactical-plan-discard"></a>

### 057. tactical-plan-discard — Discard the revision

**Nível:** atividade · **Código:** GOVTIC-2.2.2.7 · **Arquivo:** [`tactical-plan-discard.bpmn`](../../governance/process_reference/diagrams/tactical-plan-discard.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/tactical-plan-discard.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/tactical-plan-discard.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Discard the revision” no processo tactical-plan. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancelled`, `discard`, `expire`, `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Discard the revision → Activity completed.

<a id="diagram-tactical-plan-legacy"></a>

### 058. tactical-plan-legacy — Register a historical plan

**Nível:** atividade · **Código:** GOVTIC-2.2.2.8 · **Arquivo:** [`tactical-plan-legacy.bpmn`](../../governance/process_reference/diagrams/tactical-plan-legacy.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/tactical-plan-legacy.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/tactical-plan-legacy.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Register a historical plan” no processo tactical-plan. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Register a historical plan → Activity completed.

<a id="diagram-tactical-plan-realign"></a>

### 059. tactical-plan-realign — Realign to the approved strategy

**Nível:** atividade · **Código:** GOVTIC-2.2.2.9 · **Arquivo:** [`tactical-plan-realign.bpmn`](../../governance/process_reference/diagrams/tactical-plan-realign.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/tactical-plan-realign.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/tactical-plan-realign.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Realign to the approved strategy” no processo tactical-plan. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval`, `return` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Realign to the approved strategy → Activity completed.

<a id="diagram-demand-solutions"></a>

### 060. demand-solutions — Qualify needs and select solutions

**Nível:** processo · **Código:** GOVTIC-2.3.1 · **Arquivo:** [`demand-solutions.bpmn`](../../governance/process_reference/diagrams/demand-solutions.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/demand-solutions.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/demand-solutions.png)

**Elementos:** 2 startEvent, 15 callActivity, 6 exclusiveGateway, 2 endEvent; 32 fluxos; 5 raias. Pool 5490 × 2440 px. Texto de 12 px ≈ 2.8 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 3 pares. `Flow_16` (XML L199) × `Flow_4` (XML L187); `Flow_21` (XML L204) × `Flow_20` (XML L203); `Flow_22` (XML L205) × `Flow_20` (XML L203).
- **Cruzamentos de fluxos sem junção:** 29 pares. `Flow_5` (XML L188) × `Flow_7` (XML L190); `Flow_5` (XML L188) × `Flow_10` (XML L193); `Flow_5` (XML L188) × `Flow_11` (XML L194); `Flow_5` (XML L188) × `Flow_12` (XML L195); `Flow_5` (XML L188) × `Flow_23` (XML L206); `Flow_6` (XML L189) × `Flow_7` (XML L190); e mais 23 pares no JSON.
- **Trechos coincidentes de fluxos:** 17 pares. `Flow_2` (XML L185) × `Flow_10` (XML L193); `Flow_2` (XML L185) × `Flow_12` (XML L195); `Flow_2` (XML L185) × `Flow_32` (XML L215); `Flow_5` (XML L188) × `Flow_6` (XML L189); `Flow_5` (XML L188) × `Flow_7` (XML L190); `Flow_5` (XML L188) × `Flow_11` (XML L194); e mais 11 pares no JSON.
- **Leitura visual:** Desenho muito amplo; conectores de retornos e atendimento alternativo cruzam o caminho de investimento. Separar descoberta/planejamento, entrega e verificação.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_triaged` (XML L66): Plan investment, Existing service, Service improvement, Existing initiative, Deferred; `Gateway_qualified` (XML L86): Accepted or merged, Rejected or left unsent; `Gateway_covered` (XML L108): No; only the strategy covers it, Yes; `Gateway_reviewed` (XML L143): Yes, No; follow-up scheduled; `Gateway_initiative_outcome` (XML L158): Completed, Cancelled; `Gateway_status_choice` (XML L174): Withdraw, Reopen. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 15 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `demand-solutions-register`, `demand-solutions-triage`, `demand-solutions-propose`, `demand-solutions-qualify`, `demand-solutions-compare`, `demand-solutions-select`, `demand-solutions-route`, `demand-solutions-detail`, `demand-solutions-execute`, `demand-solutions-handoff`, `demand-solutions-verify`, `demand-solutions-review`, `demand-solutions-follow`, `demand-solutions-requeue`, `demand-solutions-status`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 6; no-duplicate-sequence-flows: 3; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Triagem, qualificação, atendimento por serviço/projeto, verificação, retirada e reabertura estão explícitos. Flow_5 e Flow_6 têm os mesmos endpoints e nenhuma condição formal; consolidar a alternativa ou diferenciá-la formalmente. O retorno de verificação fala em agendamento sem representar a espera.

**Leitura do caminho inicial:** Withdrawal or reopening requested → Withdraw or reopen the demand → Withdraw or reopen? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-demand-solutions-register"></a>

### 061. demand-solutions-register — Register or refer a demand

**Nível:** atividade · **Código:** GOVTIC-2.3.1.1 · **Arquivo:** [`demand-solutions-register.bpmn`](../../governance/process_reference/diagrams/demand-solutions-register.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/demand-solutions-register.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/demand-solutions-register.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Register or refer a demand” no processo demand-solutions. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Register or refer a demand → Activity completed.

<a id="diagram-demand-solutions-compare"></a>

### 062. demand-solutions-compare — Analyze shared solution alternatives

**Nível:** atividade · **Código:** GOVTIC-2.3.1.2 · **Arquivo:** [`demand-solutions-compare.bpmn`](../../governance/process_reference/diagrams/demand-solutions-compare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/demand-solutions-compare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/demand-solutions-compare.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Analyze shared solution alternatives” no processo demand-solutions. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Analyze shared solution alternatives → Activity completed.

<a id="diagram-demand-solutions-select"></a>

### 063. demand-solutions-select — Choose solution and measurable goals

**Nível:** atividade · **Código:** GOVTIC-2.3.1.3 · **Arquivo:** [`demand-solutions-select.bpmn`](../../governance/process_reference/diagrams/demand-solutions-select.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/demand-solutions-select.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/demand-solutions-select.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Planning manager`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Choose solution and measurable goals” no processo demand-solutions. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Choose solution and measurable goals → Activity completed.

<a id="diagram-demand-solutions-route"></a>

### 064. demand-solutions-route — Plan actions and authorize delivery

**Nível:** atividade · **Código:** GOVTIC-2.3.1.4 · **Arquivo:** [`demand-solutions-route.bpmn`](../../governance/process_reference/diagrams/demand-solutions-route.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/demand-solutions-route.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/demand-solutions-route.png)

**Elementos:** 2 startEvent, 5 userTask, 2 exclusiveGateway, 2 serviceTask, 1 endEvent; 13 fluxos; 5 raias. Pool 2760 × 1400 px. Texto de 12 px ≈ 5.5 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 2 pares. `Flow_4` (XML L97) × `Flow_10` (XML L103); `Flow_6` (XML L99) × `Flow_10` (XML L103).
- **Trechos coincidentes de fluxos:** 3 pares. `Flow_4` (XML L97) × `Flow_7` (XML L100); `Flow_9` (XML L102) × `Flow_10` (XML L103); `Flow_11` (XML L104) × `Flow_13` (XML L106).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_urgent` (XML L51): No, Yes; `Gateway_decision` (XML L73): Approved, Returned. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Gatilho temporal incompleto:** `Event_daily` (XML L36) “Daily schedule”. Está como startEvent none, sem timerEventDefinition. O texto declara periodicidade, mas a notação não a representa; usar início timer com timeCycle, ou declarar que o agendador é externo ao escopo.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **bpmnlint recomendado:** fake-join: 3; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 7 operação(ões) de “Plan actions and authorize delivery” no processo demand-solutions. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Derive actions and resource commitments → Include or defer uncovered needs → Urgent start before approval? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-demand-solutions-review"></a>

### 065. demand-solutions-review — Review delivered value

**Nível:** atividade · **Código:** GOVTIC-2.3.1.5 · **Arquivo:** [`demand-solutions-review.bpmn`](../../governance/process_reference/diagrams/demand-solutions-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/demand-solutions-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/demand-solutions-review.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Review delivered value” no processo demand-solutions. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Review delivered value → Activity completed.

<a id="diagram-demand-solutions-triage"></a>

### 066. demand-solutions-triage — Triage the demand

**Nível:** atividade · **Código:** GOVTIC-2.3.1.6 · **Arquivo:** [`demand-solutions-triage.bpmn`](../../governance/process_reference/diagrams/demand-solutions-triage.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/demand-solutions-triage.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/demand-solutions-triage.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Triage the demand” no processo demand-solutions. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Triage the demand → Activity completed.

<a id="diagram-demand-solutions-propose"></a>

### 067. demand-solutions-propose — Propose the demand to a needs collection

**Nível:** atividade · **Código:** GOVTIC-2.3.1.7 · **Arquivo:** [`demand-solutions-propose.bpmn`](../../governance/process_reference/diagrams/demand-solutions-propose.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/demand-solutions-propose.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/demand-solutions-propose.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Propose the demand to a needs collection” no processo demand-solutions. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Propose the demand to a needs collection → Activity completed.

<a id="diagram-demand-solutions-qualify"></a>

### 068. demand-solutions-qualify — Qualify the proposed need

**Nível:** atividade · **Código:** GOVTIC-2.3.1.8 · **Arquivo:** [`demand-solutions-qualify.bpmn`](../../governance/process_reference/diagrams/demand-solutions-qualify.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/demand-solutions-qualify.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/demand-solutions-qualify.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Qualify the proposed need” no processo demand-solutions. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `reject`, `rejected`, `return` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Qualify the proposed need → Activity completed.

<a id="diagram-demand-solutions-detail"></a>

### 069. demand-solutions-detail — Detail the solution in the tactical plan

**Nível:** atividade · **Código:** GOVTIC-2.3.1.9 · **Arquivo:** [`demand-solutions-detail.bpmn`](../../governance/process_reference/diagrams/demand-solutions-detail.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/demand-solutions-detail.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/demand-solutions-detail.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Detail the solution in the tactical plan” no processo demand-solutions. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Detail the solution in the tactical plan → Activity completed.

<a id="diagram-demand-solutions-execute"></a>

### 070. demand-solutions-execute — Create or link a project for each action

**Nível:** atividade · **Código:** GOVTIC-2.3.1.10 · **Arquivo:** [`demand-solutions-execute.bpmn`](../../governance/process_reference/diagrams/demand-solutions-execute.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/demand-solutions-execute.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/demand-solutions-execute.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Create or link a project for each action” no processo demand-solutions. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Create or link a project for each action → Activity completed.

<a id="diagram-demand-solutions-handoff"></a>

### 071. demand-solutions-handoff — Deliver through the service owner

**Nível:** atividade · **Código:** GOVTIC-2.3.1.11 · **Arquivo:** [`demand-solutions-handoff.bpmn`](../../governance/process_reference/diagrams/demand-solutions-handoff.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/demand-solutions-handoff.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/demand-solutions-handoff.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Deliver through the service owner” no processo demand-solutions. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Deliver through the service owner → Activity completed.

<a id="diagram-demand-solutions-verify"></a>

### 072. demand-solutions-verify — Mark the demand ready for verification

**Nível:** atividade · **Código:** GOVTIC-2.3.1.12 · **Arquivo:** [`demand-solutions-verify.bpmn`](../../governance/process_reference/diagrams/demand-solutions-verify.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/demand-solutions-verify.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/demand-solutions-verify.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Mark the demand ready for verification” no processo demand-solutions. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Mark the demand ready for verification → Activity completed.

<a id="diagram-demand-solutions-status"></a>

### 073. demand-solutions-status — Withdraw or reopen the demand

**Nível:** atividade · **Código:** GOVTIC-2.3.1.13 · **Arquivo:** [`demand-solutions-status.bpmn`](../../governance/process_reference/diagrams/demand-solutions-status.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/demand-solutions-status.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/demand-solutions-status.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Withdraw or reopen the demand” no processo demand-solutions. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `reopen`, `withdraw` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Withdraw or reopen the demand → Activity completed.

<a id="diagram-demand-solutions-follow"></a>

### 074. demand-solutions-follow — Follow the existing initiative

**Nível:** atividade · **Código:** GOVTIC-2.3.1.14 · **Arquivo:** [`demand-solutions-follow.bpmn`](../../governance/process_reference/diagrams/demand-solutions-follow.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/demand-solutions-follow.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/demand-solutions-follow.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Follow the existing initiative” no processo demand-solutions. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancelled` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Follow the existing initiative → Activity completed.

<a id="diagram-demand-solutions-requeue"></a>

### 075. demand-solutions-requeue — Return the deferred demand to triage

**Nível:** atividade · **Código:** GOVTIC-2.3.1.15 · **Arquivo:** [`demand-solutions-requeue.bpmn`](../../governance/process_reference/diagrams/demand-solutions-requeue.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/demand-solutions-requeue.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/demand-solutions-requeue.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Return the deferred demand to triage” no processo demand-solutions. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `waits` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Return the deferred demand to triage → Activity completed.

<a id="diagram-planning-assurance"></a>

### 076. planning-assurance — Assure proposals and resource commitments

**Nível:** processo · **Código:** GOVTIC-2.3.2 · **Arquivo:** [`planning-assurance.bpmn`](../../governance/process_reference/diagrams/planning-assurance.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/planning-assurance.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/planning-assurance.png)

**Elementos:** 1 startEvent, 5 callActivity, 2 exclusiveGateway, 1 endEvent; 10 fluxos; 4 raias. Pool 2130 × 1120 px. Texto de 12 px ≈ 7.1 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 2 pares. `Flow_2` (XML L75) × `Flow_5` (XML L78); `Flow_7` (XML L80) × `Flow_9` (XML L82).
- **Trechos coincidentes de fluxos:** 2 pares. `Flow_5` (XML L78) × `Flow_6` (XML L79); `Flow_6` (XML L79) × `Flow_9` (XML L82).
- **Leitura visual:** As validações automáticas ficam em outra raia com subidas e descidas longas; compactar a região de prontidão e autorização.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_ready` (XML L47): Issues pending, Plan approved; `Gateway_authorized` (XML L64): Authorization issues, Authorized. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Decomposição:** 5 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `planning-assurance-assess`, `planning-assurance-complete`, `planning-assurance-validate`, `planning-assurance-allocate`, `planning-assurance-authorize`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 2. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Prontidão e autorização de contratação têm gateways próprios. O retorno a uma etapa anterior exprime retrabalho; não representa por si uma espera assíncrona por outro participante.

**Leitura do caminho inicial:** Solution proposal requires assurance → Prepare assurance assessment → Complete assessment → Validate plan readiness → Plan issues resolved? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-planning-assurance-assess"></a>

### 077. planning-assurance-assess — Prepare assurance assessment

**Nível:** atividade · **Código:** GOVTIC-2.3.2.1 · **Arquivo:** [`planning-assurance-assess.bpmn`](../../governance/process_reference/diagrams/planning-assurance-assess.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/planning-assurance-assess.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/planning-assurance-assess.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Prepare assurance assessment” no processo planning-assurance. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Prepare assurance assessment → Activity completed.

<a id="diagram-planning-assurance-complete"></a>

### 078. planning-assurance-complete — Complete assessment

**Nível:** atividade · **Código:** GOVTIC-2.3.2.2 · **Arquivo:** [`planning-assurance-complete.bpmn`](../../governance/process_reference/diagrams/planning-assurance-complete.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/planning-assurance-complete.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/planning-assurance-complete.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Complete assessment” no processo planning-assurance. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Complete assessment → Activity completed.

<a id="diagram-planning-assurance-allocate"></a>

### 079. planning-assurance-allocate — Record resource allocation

**Nível:** atividade · **Código:** GOVTIC-2.3.2.3 · **Arquivo:** [`planning-assurance-allocate.bpmn`](../../governance/process_reference/diagrams/planning-assurance-allocate.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/planning-assurance-allocate.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/planning-assurance-allocate.png)

**Elementos:** 1 startEvent, 1 exclusiveGateway, 2 userTask, 1 endEvent; 5 fluxos; 1 raias. Pool 1290 × 280 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_3` (XML L44) × `Flow_4` (XML L45).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_change` (XML L21): Record or edit, Remove a wrong allocation. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Record resource allocation” no processo planning-assurance. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Allocation change? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-planning-assurance-validate"></a>

### 080. planning-assurance-validate — Validate plan readiness

**Nível:** atividade · **Código:** GOVTIC-2.3.2.4 · **Arquivo:** [`planning-assurance-validate.bpmn`](../../governance/process_reference/diagrams/planning-assurance-validate.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/planning-assurance-validate.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/planning-assurance-validate.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Validate plan readiness” no processo planning-assurance. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Validate plan readiness → Activity completed.

<a id="diagram-planning-assurance-authorize"></a>

### 081. planning-assurance-authorize — Authorize the procurement

**Nível:** atividade · **Código:** GOVTIC-2.3.2.5 · **Arquivo:** [`planning-assurance-authorize.bpmn`](../../governance/process_reference/diagrams/planning-assurance-authorize.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/planning-assurance-authorize.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/planning-assurance-authorize.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Authorize the procurement” no processo planning-assurance. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Check procurement authorization → Activity completed.

<a id="diagram-portfolio-programs"></a>

### 082. portfolio-programs — Coordinate portfolios and programs

**Nível:** processo · **Código:** GOVTIC-2.3.3 · **Arquivo:** [`portfolio-programs.bpmn`](../../governance/process_reference/diagrams/portfolio-programs.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/portfolio-programs.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/portfolio-programs.png)

**Elementos:** 1 startEvent, 5 callActivity, 1 exclusiveGateway, 2 endEvent; 9 fluxos; 1 raias. Pool 2130 × 280 px. Texto de 12 px ≈ 7.1 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_7` (XML L72) × `Flow_9` (XML L74).
- **Leitura visual:** Uma única raia facilita seguir a ordem; o laço superior de continuidade é longo, mas mantém os nós livres.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_state` (XML L51): Still open, Completed, Cancelled. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Decomposição:** 5 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `portfolio-programs-scope`, `portfolio-programs-associate`, `portfolio-programs-inspect`, `portfolio-programs-report`, `portfolio-programs-status`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Conclusão, cancelamento e continuidade estão distintos. O diagrama portfolio-programs-status detalha ativação, pausa, retomada e reabertura. O fim do processo não deve ser interpretado como proibição de novas operações sobre o mesmo registro.

**Leitura do caminho inicial:** Investment grouping or reporting need → Define portfolio or program → Associate delivery records → Inspect aggregate delivery → Publish management report → Change the group status → Group status? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-portfolio-programs-scope"></a>

### 083. portfolio-programs-scope — Define portfolio or program

**Nível:** atividade · **Código:** GOVTIC-2.3.3.1 · **Arquivo:** [`portfolio-programs-scope.bpmn`](../../governance/process_reference/diagrams/portfolio-programs-scope.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/portfolio-programs-scope.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/portfolio-programs-scope.png)

**Elementos:** 1 startEvent, 2 userTask, 1 exclusiveGateway, 1 endEvent; 5 fluxos; 1 raias. Pool 1290 × 280 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_plan` (XML L26): Yes, No. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Define portfolio or program” no processo portfolio-programs. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Define portfolio or program → Portfolio of an IT tactical plan? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-portfolio-programs-associate"></a>

### 084. portfolio-programs-associate — Associate delivery records

**Nível:** atividade · **Código:** GOVTIC-2.3.3.2 · **Arquivo:** [`portfolio-programs-associate.bpmn`](../../governance/process_reference/diagrams/portfolio-programs-associate.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/portfolio-programs-associate.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/portfolio-programs-associate.png)

**Elementos:** 1 startEvent, 1 exclusiveGateway, 2 userTask, 1 endEvent; 5 fluxos; 1 raias. Pool 1290 × 280 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_3` (XML L44) × `Flow_4` (XML L45).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_change` (XML L21): Add members or relations, Remove members or relations. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Associate delivery records” no processo portfolio-programs. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Membership change? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-portfolio-programs-inspect"></a>

### 085. portfolio-programs-inspect — Inspect aggregate delivery

**Nível:** atividade · **Código:** GOVTIC-2.3.3.3 · **Arquivo:** [`portfolio-programs-inspect.bpmn`](../../governance/process_reference/diagrams/portfolio-programs-inspect.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/portfolio-programs-inspect.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/portfolio-programs-inspect.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Inspect aggregate delivery” no processo portfolio-programs. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Inspect aggregate delivery → Activity completed.

<a id="diagram-portfolio-programs-report"></a>

### 086. portfolio-programs-report — Publish management report

**Nível:** atividade · **Código:** GOVTIC-2.3.3.4 · **Arquivo:** [`portfolio-programs-report.bpmn`](../../governance/process_reference/diagrams/portfolio-programs-report.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/portfolio-programs-report.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/portfolio-programs-report.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Publish management report” no processo portfolio-programs. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Publish management report → Activity completed.

<a id="diagram-portfolio-programs-status"></a>

### 087. portfolio-programs-status — Change the group status

**Nível:** atividade · **Código:** GOVTIC-2.3.3.5 · **Arquivo:** [`portfolio-programs-status.bpmn`](../../governance/process_reference/diagrams/portfolio-programs-status.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/portfolio-programs-status.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/portfolio-programs-status.png)

**Elementos:** 1 startEvent, 1 exclusiveGateway, 4 userTask, 1 endEvent; 9 fluxos; 1 raias. Pool 1710 × 330 px. Texto de 12 px ≈ 8.9 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_3` (XML L60) × `Flow_4` (XML L61).
- **Cruzamentos de fluxos sem junção:** 9 pares. `Flow_3` (XML L60) × `Flow_4` (XML L61); `Flow_3` (XML L60) × `Flow_5` (XML L62); `Flow_3` (XML L60) × `Flow_6` (XML L63); `Flow_4` (XML L61) × `Flow_5` (XML L62); `Flow_4` (XML L61) × `Flow_6` (XML L63); `Flow_4` (XML L61) × `Flow_7` (XML L64); e mais 3 pares no JSON.
- **Trechos coincidentes de fluxos:** 6 pares. `Flow_3` (XML L60) × `Flow_4` (XML L61); `Flow_3` (XML L60) × `Flow_5` (XML L62); `Flow_4` (XML L61) × `Flow_5` (XML L62); `Flow_6` (XML L63) × `Flow_7` (XML L64); `Flow_6` (XML L63) × `Flow_8` (XML L65); `Flow_7` (XML L64) × `Flow_8` (XML L65).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_transition` (XML L23): Activate, pause or resume, Complete, Cancel, Reopen. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 4 operação(ões) de “Change the group status” no processo portfolio-programs. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Transition? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-project-delivery"></a>

### 088. project-delivery — Authorize and manage project delivery

**Nível:** processo · **Código:** GOVTIC-3.1.1 · **Arquivo:** [`project-delivery.bpmn`](../../governance/process_reference/diagrams/project-delivery.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/project-delivery.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/project-delivery.png)

**Elementos:** 1 startEvent, 7 callActivity, 4 exclusiveGateway, 2 endEvent; 18 fluxos; 1 raias. Pool 3180 × 410 px. Texto de 12 px ≈ 4.8 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 4 pares. `Flow_4` (XML L107) × `Flow_13` (XML L116); `Flow_10` (XML L113) × `Flow_13` (XML L116); `Flow_17` (XML L120) × `Flow_8` (XML L111); `Flow_17` (XML L120) × `Flow_15` (XML L118).
- **Cruzamentos de fluxos sem junção:** 8 pares. `Flow_7` (XML L110) × `Flow_12` (XML L115); `Flow_7` (XML L110) × `Flow_17` (XML L120); `Flow_9` (XML L112) × `Flow_10` (XML L113); `Flow_9` (XML L112) × `Flow_12` (XML L115); `Flow_9` (XML L112) × `Flow_17` (XML L120); `Flow_10` (XML L113) × `Flow_12` (XML L115); e mais 2 pares no JSON.
- **Trechos coincidentes de fluxos:** 7 pares. `Flow_4` (XML L107) × `Flow_10` (XML L113); `Flow_7` (XML L110) × `Flow_9` (XML L112); `Flow_7` (XML L110) × `Flow_10` (XML L113); `Flow_7` (XML L110) × `Flow_12` (XML L115); `Flow_7` (XML L110) × `Flow_17` (XML L120); `Flow_9` (XML L112) × `Flow_10` (XML L113); e mais 1 pares no JSON.
- **Leitura visual:** A raia única evita transferências, mas acumula diversos retornos horizontais sobre a linha principal; separar o fluxo normal das transições de exceção.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_ready` (XML L35): Activate, Cancel before activation; `Gateway_open` (XML L54): Closure blockers remain, Complete, Pause, Cancel; `Gateway_paused` (XML L67): Resume, Cancel while paused; `Gateway_completed` (XML L78): Stays completed, Reopen. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Decomposição:** 7 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `project-delivery-create`, `project-delivery-activate`, `project-delivery-execute`, `project-delivery-pause`, `project-delivery-close`, `project-delivery-reopen`, `project-delivery-cancel`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 2. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Ativação, pausa, retomada, cancelamento e reabertura aparecem. Reabrir é decidido antes do endEvent: documentar que o desenho é um ciclo de operações sobre o registro, ou modelar um novo gatilho após encerramento.

**Leitura do caminho inicial:** Project work needed → Define project and membership → Activate or cancel? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-project-delivery-create"></a>

### 089. project-delivery-create — Define project and membership

**Nível:** atividade · **Código:** GOVTIC-3.1.1.1 · **Arquivo:** [`project-delivery-create.bpmn`](../../governance/process_reference/diagrams/project-delivery-create.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/project-delivery-create.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/project-delivery-create.png)

**Elementos:** 1 startEvent, 2 userTask, 1 endEvent; 3 fluxos; 2 raias. Pool 1080 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Define project and membership” no processo project-delivery. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Define project and membership → Link approved planning actions → Activity completed.

<a id="diagram-project-delivery-activate"></a>

### 090. project-delivery-activate — Activate eligible project

**Nível:** atividade · **Código:** GOVTIC-3.1.1.2 · **Arquivo:** [`project-delivery-activate.bpmn`](../../governance/process_reference/diagrams/project-delivery-activate.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/project-delivery-activate.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/project-delivery-activate.png)

**Elementos:** 1 startEvent, 1 userTask, 1 serviceTask, 1 endEvent; 3 fluxos; 2 raias. Pool 1080 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Activate eligible project” no processo project-delivery. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `automatic` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Activate eligible project → Record the activation baseline → Activity completed.

<a id="diagram-project-delivery-execute"></a>

### 091. project-delivery-execute — Coordinate delivery tasks

**Nível:** atividade · **Código:** GOVTIC-3.1.1.3 · **Arquivo:** [`project-delivery-execute.bpmn`](../../governance/process_reference/diagrams/project-delivery-execute.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/project-delivery-execute.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/project-delivery-execute.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Coordinate delivery tasks” no processo project-delivery. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Coordinate delivery tasks → Activity completed.

<a id="diagram-project-delivery-close"></a>

### 092. project-delivery-close — Close project

**Nível:** atividade · **Código:** GOVTIC-3.1.1.4 · **Arquivo:** [`project-delivery-close.bpmn`](../../governance/process_reference/diagrams/project-delivery-close.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/project-delivery-close.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/project-delivery-close.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Close project” no processo project-delivery. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `automatically`, `cancelled`, `rejected` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Close project → Activity completed.

<a id="diagram-project-delivery-pause"></a>

### 093. project-delivery-pause — Pause the project

**Nível:** atividade · **Código:** GOVTIC-3.1.1.5 · **Arquivo:** [`project-delivery-pause.bpmn`](../../governance/process_reference/diagrams/project-delivery-pause.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/project-delivery-pause.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/project-delivery-pause.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Pause the project” no processo project-delivery. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `pause` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Pause the project → Activity completed.

<a id="diagram-project-delivery-cancel"></a>

### 094. project-delivery-cancel — Cancel the project

**Nível:** atividade · **Código:** GOVTIC-3.1.1.6 · **Arquivo:** [`project-delivery-cancel.bpmn`](../../governance/process_reference/diagrams/project-delivery-cancel.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/project-delivery-cancel.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/project-delivery-cancel.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Cancel the project” no processo project-delivery. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `automatically`, `cancel`, `cancelled`, `rejected` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Cancel the project → Activity completed.

<a id="diagram-project-delivery-reopen"></a>

### 095. project-delivery-reopen — Reopen a completed project

**Nível:** atividade · **Código:** GOVTIC-3.1.1.7 · **Arquivo:** [`project-delivery-reopen.bpmn`](../../governance/process_reference/diagrams/project-delivery-reopen.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/project-delivery-reopen.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/project-delivery-reopen.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Reopen a completed project” no processo project-delivery. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `reopen` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Reopen a completed project → Activity completed.

<a id="diagram-task-execution"></a>

### 096. task-execution — Assign and execute tasks

**Nível:** processo · **Código:** GOVTIC-3.1.2 · **Arquivo:** [`task-execution.bpmn`](../../governance/process_reference/diagrams/task-execution.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/task-execution.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/task-execution.png)

**Elementos:** 2 startEvent, 7 callActivity, 3 exclusiveGateway, 2 endEvent; 16 fluxos; 4 raias. Pool 3180 × 1352 px. Texto de 12 px ≈ 4.8 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_5` (XML L110) × `Flow_9` (XML L114).
- **Cruzamentos de fluxos sem junção:** 10 pares. `Flow_4` (XML L109) × `Flow_5` (XML L110); `Flow_4` (XML L109) × `Flow_10` (XML L115); `Flow_5` (XML L110) × `Flow_10` (XML L115); `Flow_6` (XML L111) × `Flow_10` (XML L115); `Flow_8` (XML L113) × `Flow_10` (XML L115); `Flow_10` (XML L115) × `Flow_14` (XML L119); e mais 4 pares no JSON.
- **Trechos coincidentes de fluxos:** 5 pares. `Flow_2` (XML L107) × `Flow_10` (XML L115); `Flow_4` (XML L109) × `Flow_5` (XML L110); `Flow_6` (XML L111) × `Flow_8` (XML L113); `Flow_8` (XML L113) × `Flow_10` (XML L115); `Flow_12` (XML L117) × `Flow_13` (XML L118).
- **Leitura visual:** Os retornos para execução e reabertura competem no topo; o bloco de manutenção deveria ter prancha própria.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_begin` (XML L47): Start work, Cancel before start; `Gateway_resolution` (XML L65): Waiting or blocked, Done or cancelled, Returned to pool; `Gateway_closed` (XML L78): Stays closed, Reopen. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Gatilho temporal incompleto:** `Event_alerts_start` (XML L93) “Daily schedule”. Está como startEvent none, sem timerEventDefinition. O texto declara periodicidade, mas a notação não a representa; usar início timer com timeCycle, ou declarar que o agendador é externo ao escopo.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Gateway misto:** unir e dividir no mesmo gateway é permitido com direção unspecified/mixed. Separar merge e decisão pode melhorar a clareza; este lint não prova infração BPMN.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 7 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `task-execution-prepare`, `task-execution-assign`, `task-execution-check`, `task-execution-execute`, `task-execution-complete`, `task-execution-reopen`, `task-execution-alerts`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 3; no-gateway-join-fork: 1; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Criação, atribuição, validação, execução, resolução, reabertura e alertas estão presentes. Tipar o início diário. As diferentes formas de conclusão são detalhadas em task-execution-complete.

**Leitura do caminho inicial:** Task created or reconciled from source → Create or reconcile task → Assign or claim work → Start or cancel? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-task-execution-prepare"></a>

### 097. task-execution-prepare — Create or reconcile task

**Nível:** atividade · **Código:** GOVTIC-3.1.2.1 · **Arquivo:** [`task-execution-prepare.bpmn`](../../governance/process_reference/diagrams/task-execution-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/task-execution-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/task-execution-prepare.png)

**Elementos:** 1 startEvent, 1 userTask, 1 serviceTask, 1 exclusiveGateway, 1 endEvent; 5 fluxos; 2 raias. Pool 1290 × 560 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_3` (XML L46) × `Flow_4` (XML L47).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_origin` (XML L33): Manual work, Source responsibility. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Create or reconcile task” no processo task-execution. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Work origin? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-task-execution-assign"></a>

### 098. task-execution-assign — Assign or claim work

**Nível:** atividade · **Código:** GOVTIC-3.1.2.2 · **Arquivo:** [`task-execution-assign.bpmn`](../../governance/process_reference/diagrams/task-execution-assign.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/task-execution-assign.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/task-execution-assign.png)

**Elementos:** 1 startEvent, 3 userTask, 1 exclusiveGateway, 1 endEvent; 7 fluxos; 3 raias. Pool 1500 × 840 px. Texto de 12 px ≈ 10.1 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_3` (XML L56) × `Flow_4` (XML L57).
- **Cruzamentos de fluxos sem junção:** 4 pares. `Flow_3` (XML L56) × `Flow_4` (XML L57); `Flow_3` (XML L56) × `Flow_5` (XML L58); `Flow_4` (XML L57) × `Flow_5` (XML L58); `Flow_4` (XML L57) × `Flow_6` (XML L59).
- **Trechos coincidentes de fluxos:** 2 pares. `Flow_3` (XML L56) × `Flow_4` (XML L57); `Flow_5` (XML L58) × `Flow_6` (XML L59).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_route` (XML L41): Assign another person, Claim for myself, Return to pool. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 3 operação(ões) de “Assign or claim work” no processo task-execution. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Assignment operation? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-task-execution-check"></a>

### 099. task-execution-check — Validate start and dependencies

**Nível:** atividade · **Código:** GOVTIC-3.1.2.3 · **Arquivo:** [`task-execution-check.bpmn`](../../governance/process_reference/diagrams/task-execution-check.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/task-execution-check.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/task-execution-check.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Validate start and dependencies” no processo task-execution. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Validate start and dependencies → Activity completed.

<a id="diagram-task-execution-execute"></a>

### 100. task-execution-execute — Execute and record evidence

**Nível:** atividade · **Código:** GOVTIC-3.1.2.4 · **Arquivo:** [`task-execution-execute.bpmn`](../../governance/process_reference/diagrams/task-execution-execute.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/task-execution-execute.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/task-execution-execute.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Execute and record evidence” no processo task-execution. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Execute and record evidence → Activity completed.

<a id="diagram-task-execution-complete"></a>

### 101. task-execution-complete — Apply permitted completion

**Nível:** atividade · **Código:** GOVTIC-3.1.2.5 · **Arquivo:** [`task-execution-complete.bpmn`](../../governance/process_reference/diagrams/task-execution-complete.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/task-execution-complete.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/task-execution-complete.png)

**Elementos:** 1 startEvent, 2 userTask, 1 serviceTask, 1 exclusiveGateway, 1 endEvent; 7 fluxos; 3 raias. Pool 1500 × 840 px. Texto de 12 px ≈ 10.1 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_3` (XML L56) × `Flow_4` (XML L57).
- **Cruzamentos de fluxos sem junção:** 4 pares. `Flow_3` (XML L56) × `Flow_4` (XML L57); `Flow_3` (XML L56) × `Flow_5` (XML L58); `Flow_4` (XML L57) × `Flow_5` (XML L58); `Flow_4` (XML L57) × `Flow_6` (XML L59).
- **Trechos coincidentes de fluxos:** 2 pares. `Flow_3` (XML L56) × `Flow_4` (XML L57); `Flow_5` (XML L58) × `Flow_6` (XML L59).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_origin` (XML L41): Done here, Cancelled here, Closed by the source. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 3 operação(ões) de “Apply permitted completion” no processo task-execution. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Closure authority? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-task-execution-alerts"></a>

### 102. task-execution-alerts — Monitor task deadlines

**Nível:** atividade · **Código:** GOVTIC-3.1.2.6 · **Arquivo:** [`task-execution-alerts.bpmn`](../../governance/process_reference/diagrams/task-execution-alerts.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/task-execution-alerts.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/task-execution-alerts.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Monitor task deadlines” no processo task-execution. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `deadline` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Maintenance requested → Issue task deadline alerts → Maintenance completed.

<a id="diagram-task-execution-reopen"></a>

### 103. task-execution-reopen — Reopen a closed task

**Nível:** atividade · **Código:** GOVTIC-3.1.2.7 · **Arquivo:** [`task-execution-reopen.bpmn`](../../governance/process_reference/diagrams/task-execution-reopen.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/task-execution-reopen.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/task-execution-reopen.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Reopen a closed task” no processo task-execution. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancelled`, `reopen` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Reopen a closed task → Activity completed.

<a id="diagram-scrum-delivery"></a>

### 104. scrum-delivery — Plan and review Scrum delivery

**Nível:** processo · **Código:** GOVTIC-3.1.3 · **Arquivo:** [`scrum-delivery.bpmn`](../../governance/process_reference/diagrams/scrum-delivery.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/scrum-delivery.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/scrum-delivery.png)

**Elementos:** 2 startEvent, 7 callActivity, 3 exclusiveGateway, 2 endEvent; 15 fluxos; 3 raias. Pool 3180 × 990 px. Texto de 12 px ≈ 4.8 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 7 pares. `Flow_5` (XML L106) × `Flow_10` (XML L111); `Flow_5` (XML L106) × `Flow_12` (XML L113); `Flow_6` (XML L107) × `Flow_12` (XML L113); `Flow_7` (XML L108) × `Flow_12` (XML L113); `Flow_9` (XML L110) × `Flow_10` (XML L111); `Flow_9` (XML L110) × `Flow_12` (XML L113); e mais 1 pares no JSON.
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_5` (XML L106) × `Flow_9` (XML L110).
- **Leitura visual:** O cancelamento automático usa uma raia superior com muito espaço vazio; aproximar decisões de início e término de sprint.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_go` (XML L45): Start, Cancel; `Gateway_outcome` (XML L61): Close, Cancel; `Gateway_next` (XML L78): Next sprint, Delivery ends. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Gateway misto:** unir e dividir no mesmo gateway é permitido com direção unspecified/mixed. Separar merge e decisão pode melhorar a clareza; este lint não prova infração BPMN.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 7 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `scrum-delivery-backlog`, `scrum-delivery-plan`, `scrum-delivery-launch`, `scrum-delivery-execute`, `scrum-delivery-review`, `scrum-delivery-cancel`, `scrum-delivery-autocancel`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 2; no-gateway-join-fork: 1; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Iniciar/cancelar sprint, encerrar/replanejar e cancelamento pelo projeto estão desenhados. O início por encerramento do projeto cria caminho independente; não interrompe formalmente um token já ativo no sprint.

**Leitura do caminho inicial:** Scrum project has delivery demand → Refine and order backlog → Plan sprint scope → Start or cancel the sprint? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-scrum-delivery-backlog"></a>

### 105. scrum-delivery-backlog — Refine and order backlog

**Nível:** atividade · **Código:** GOVTIC-3.1.3.1 · **Arquivo:** [`scrum-delivery-backlog.bpmn`](../../governance/process_reference/diagrams/scrum-delivery-backlog.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/scrum-delivery-backlog.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/scrum-delivery-backlog.png)

**Elementos:** 1 startEvent, 2 userTask, 1 endEvent; 3 fluxos; 3 raias. Pool 1080 × 840 px. Texto de 12 px ≈ 11.2 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Project team`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Refine and order backlog” no processo scrum-delivery. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancelled`, `reopen` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Create and refine backlog items → Order and settle backlog items → Activity completed.

<a id="diagram-scrum-delivery-plan"></a>

### 106. scrum-delivery-plan — Plan sprint scope

**Nível:** atividade · **Código:** GOVTIC-3.1.3.2 · **Arquivo:** [`scrum-delivery-plan.bpmn`](../../governance/process_reference/diagrams/scrum-delivery-plan.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/scrum-delivery-plan.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/scrum-delivery-plan.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Plan sprint scope” no processo scrum-delivery. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Plan sprint scope → Activity completed.

<a id="diagram-scrum-delivery-execute"></a>

### 107. scrum-delivery-execute — Move work and update execution

**Nível:** atividade · **Código:** GOVTIC-3.1.3.3 · **Arquivo:** [`scrum-delivery-execute.bpmn`](../../governance/process_reference/diagrams/scrum-delivery-execute.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/scrum-delivery-execute.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/scrum-delivery-execute.png)

**Elementos:** 1 startEvent, 2 userTask, 1 endEvent; 3 fluxos; 3 raias. Pool 1080 × 840 px. Texto de 12 px ≈ 11.2 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Project team`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Move work and update execution” no processo scrum-delivery. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Move cards between backlog and sprints → Update task execution → Activity completed.

<a id="diagram-scrum-delivery-review"></a>

### 108. scrum-delivery-review — Close sprint and return unfinished work

**Nível:** atividade · **Código:** GOVTIC-3.1.3.4 · **Arquivo:** [`scrum-delivery-review.bpmn`](../../governance/process_reference/diagrams/scrum-delivery-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/scrum-delivery-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/scrum-delivery-review.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Project team`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Close sprint and return unfinished work” no processo scrum-delivery. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Close sprint and return unfinished work → Activity completed.

<a id="diagram-scrum-delivery-launch"></a>

### 109. scrum-delivery-launch — Start the sprint

**Nível:** atividade · **Código:** GOVTIC-3.1.3.5 · **Arquivo:** [`scrum-delivery-launch.bpmn`](../../governance/process_reference/diagrams/scrum-delivery-launch.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/scrum-delivery-launch.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/scrum-delivery-launch.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Start the sprint” no processo scrum-delivery. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Start the sprint → Activity completed.

<a id="diagram-scrum-delivery-cancel"></a>

### 110. scrum-delivery-cancel — Cancel the sprint

**Nível:** atividade · **Código:** GOVTIC-3.1.3.6 · **Arquivo:** [`scrum-delivery-cancel.bpmn`](../../governance/process_reference/diagrams/scrum-delivery-cancel.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/scrum-delivery-cancel.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/scrum-delivery-cancel.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Cancel the sprint” no processo scrum-delivery. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancel`, `return` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Cancel the sprint → Activity completed.

<a id="diagram-scrum-delivery-autocancel"></a>

### 111. scrum-delivery-autocancel — Cancel planned sprints with the project

**Nível:** atividade · **Código:** GOVTIC-3.1.3.7 · **Arquivo:** [`scrum-delivery-autocancel.bpmn`](../../governance/process_reference/diagrams/scrum-delivery-autocancel.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/scrum-delivery-autocancel.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/scrum-delivery-autocancel.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Cancel planned sprints with the project” no processo scrum-delivery. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancel`, `cancelled`, `return` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Cancel planned sprints with the project → Activity completed.

<a id="diagram-project-scheduling"></a>

### 112. project-scheduling — Simulate and baseline project schedules

**Nível:** processo · **Código:** GOVTIC-3.1.4 · **Arquivo:** [`project-scheduling.bpmn`](../../governance/process_reference/diagrams/project-scheduling.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/project-scheduling.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/project-scheduling.png)

**Elementos:** 2 startEvent, 5 callActivity, 2 exclusiveGateway, 1 endEvent; 11 fluxos; 2 raias. Pool 2340 × 560 px. Texto de 12 px ≈ 6.5 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_9` (XML L84) × `Flow_11` (XML L86).
- **Leitura visual:** Duas linhas de entrada compartilham o fim por um conector muito longo. Separar baseline automática da revisão manual tornaria a leitura direta.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_valid` (XML L39): No, Yes; `Gateway_capture` (XML L50): Yes, No. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 5 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `project-scheduling-define`, `project-scheduling-simulate`, `project-scheduling-apply`, `project-scheduling-baseline`, `project-scheduling-activation`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 2; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Simulação, aplicação, baseline opcional e baseline automática na ativação estão presentes. O início da ativação é distinto; a relação com o projeto poderia ser explicada por anotação ou evento tipado.

**Leitura do caminho inicial:** Project schedule needs adjustment → Define tasks and dependencies → Simulate schedule changes → Conflicts resolved? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-project-scheduling-define"></a>

### 113. project-scheduling-define — Define tasks and dependencies

**Nível:** atividade · **Código:** GOVTIC-3.1.4.1 · **Arquivo:** [`project-scheduling-define.bpmn`](../../governance/process_reference/diagrams/project-scheduling-define.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/project-scheduling-define.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/project-scheduling-define.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Define tasks and dependencies” no processo project-scheduling. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Define tasks and dependencies → Activity completed.

<a id="diagram-project-scheduling-simulate"></a>

### 114. project-scheduling-simulate — Simulate schedule changes

**Nível:** atividade · **Código:** GOVTIC-3.1.4.2 · **Arquivo:** [`project-scheduling-simulate.bpmn`](../../governance/process_reference/diagrams/project-scheduling-simulate.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/project-scheduling-simulate.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/project-scheduling-simulate.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Simulate schedule changes” no processo project-scheduling. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Simulate schedule changes → Activity completed.

<a id="diagram-project-scheduling-apply"></a>

### 115. project-scheduling-apply — Apply current schedule proposal

**Nível:** atividade · **Código:** GOVTIC-3.1.4.3 · **Arquivo:** [`project-scheduling-apply.bpmn`](../../governance/process_reference/diagrams/project-scheduling-apply.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/project-scheduling-apply.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/project-scheduling-apply.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Apply current schedule proposal” no processo project-scheduling. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Apply current schedule proposal → Activity completed.

<a id="diagram-project-scheduling-baseline"></a>

### 116. project-scheduling-baseline — Capture schedule baseline

**Nível:** atividade · **Código:** GOVTIC-3.1.4.4 · **Arquivo:** [`project-scheduling-baseline.bpmn`](../../governance/process_reference/diagrams/project-scheduling-baseline.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/project-scheduling-baseline.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/project-scheduling-baseline.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Capture schedule baseline” no processo project-scheduling. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Capture schedule baseline → Activity completed.

<a id="diagram-project-scheduling-activation"></a>

### 117. project-scheduling-activation — Record the activation baseline

**Nível:** atividade · **Código:** GOVTIC-3.1.4.5 · **Arquivo:** [`project-scheduling-activation.bpmn`](../../governance/process_reference/diagrams/project-scheduling-activation.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/project-scheduling-activation.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/project-scheduling-activation.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record the activation baseline” no processo project-scheduling. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `automatic` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Record the activation baseline → Activity completed.

<a id="diagram-service-practices"></a>

### 118. service-practices — Govern service practices and policies

**Nível:** processo · **Código:** GOVTIC-3.2.1 · **Arquivo:** [`service-practices.bpmn`](../../governance/process_reference/diagrams/service-practices.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-practices.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-practices.png)

**Elementos:** 2 startEvent, 6 callActivity, 2 exclusiveGateway, 2 endEvent; 12 fluxos; 3 raias. Pool 2760 × 1056 px. Texto de 12 px ≈ 5.5 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 3 pares. `Flow_3` (XML L90) × `Flow_6` (XML L93); `Flow_5` (XML L92) × `Flow_6` (XML L93); `Flow_10` (XML L97) × `Flow_11` (XML L98).
- **Trechos coincidentes de fluxos:** 4 pares. `Flow_3` (XML L90) × `Flow_6` (XML L93); `Flow_5` (XML L92) × `Flow_6` (XML L93); `Flow_10` (XML L97) × `Flow_11` (XML L98); `Flow_11` (XML L98) × `Flow_12` (XML L99).
- **Leitura visual:** Poucos passos por raia e grande vazio vertical; o trabalho periódico fica isolado acima do caminho principal.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_policy` (XML L37): Yes, Practice only; `Gateway_obsolete` (XML L77): Obsolete policy, Practice or policy kept. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 6 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `service-practices-prepare`, `service-practices-approve`, `service-practices-operate`, `service-practices-review`, `service-practices-schedule`, `service-practices-revoke`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 2; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Aprovação, aplicação, revisão/revogação e manutenção estão visíveis. O gatilho de manutenção ainda é genérico.

**Leitura do caminho inicial:** Practice or policy needs definition → Define practice or policy → Change policy? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-service-practices-prepare"></a>

### 119. service-practices-prepare — Define practice or policy

**Nível:** atividade · **Código:** GOVTIC-3.2.1.1 · **Arquivo:** [`service-practices-prepare.bpmn`](../../governance/process_reference/diagrams/service-practices-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-practices-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-practices-prepare.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Define practice or policy” no processo service-practices. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Define practice or policy → Activity completed.

<a id="diagram-service-practices-approve"></a>

### 120. service-practices-approve — Approve eligible record

**Nível:** atividade · **Código:** GOVTIC-3.2.1.2 · **Arquivo:** [`service-practices-approve.bpmn`](../../governance/process_reference/diagrams/service-practices-approve.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-practices-approve.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-practices-approve.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Approve eligible record” no processo service-practices. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Approve eligible record → Activity completed.

<a id="diagram-service-practices-operate"></a>

### 121. service-practices-operate — Apply governed practice

**Nível:** atividade · **Código:** GOVTIC-3.2.1.3 · **Arquivo:** [`service-practices-operate.bpmn`](../../governance/process_reference/diagrams/service-practices-operate.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-practices-operate.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-practices-operate.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Apply governed practice” no processo service-practices. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Apply governed practice → Activity completed.

<a id="diagram-service-practices-review"></a>

### 122. service-practices-review — Review practice or policy

**Nível:** atividade · **Código:** GOVTIC-3.2.1.4 · **Arquivo:** [`service-practices-review.bpmn`](../../governance/process_reference/diagrams/service-practices-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-practices-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-practices-review.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Review practice or policy” no processo service-practices. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Review practice or policy → Activity completed.

<a id="diagram-service-practices-schedule"></a>

### 123. service-practices-schedule — Schedule practice reviews

**Nível:** atividade · **Código:** GOVTIC-3.2.1.5 · **Arquivo:** [`service-practices-schedule.bpmn`](../../governance/process_reference/diagrams/service-practices-schedule.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-practices-schedule.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-practices-schedule.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Schedule practice reviews” no processo service-practices. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Maintenance requested → Issue service review responsibilities → Maintenance completed.

<a id="diagram-service-practices-revoke"></a>

### 124. service-practices-revoke — Revoke obsolete policy

**Nível:** atividade · **Código:** GOVTIC-3.2.1.6 · **Arquivo:** [`service-practices-revoke.bpmn`](../../governance/process_reference/diagrams/service-practices-revoke.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-practices-revoke.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-practices-revoke.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Revoke obsolete policy” no processo service-practices. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Revoke obsolete policy → Activity completed.

<a id="diagram-service-levels"></a>

### 125. service-levels — Evaluate service-level evidence

**Nível:** processo · **Código:** GOVTIC-3.2.2 · **Arquivo:** [`service-levels.bpmn`](../../governance/process_reference/diagrams/service-levels.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-levels.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-levels.png)

**Elementos:** 2 startEvent, 7 callActivity, 1 exclusiveGateway, 2 endEvent; 11 fluxos; 6 raias. Pool 2760 × 1764 px. Texto de 12 px ≈ 5.4 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 2 pares. `Flow_5` (XML L96) × `Flow_8` (XML L99); `Flow_7` (XML L98) × `Flow_8` (XML L99).
- **Trechos coincidentes de fluxos:** 2 pares. `Flow_5` (XML L96) × `Flow_8` (XML L99); `Flow_7` (XML L98) × `Flow_8` (XML L99).
- **Leitura visual:** Há seis raias e duas entradas, apesar de um caminho principal curto; agrupar coleta/evidência e manter o hand-off humano mais próximo.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_contract` (XML L63): Yes, No. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 7 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `service-levels-agreement`, `service-levels-approve`, `service-levels-observe`, `service-levels-collect`, `service-levels-inspect`, `service-levels-measurements`, `service-levels-refer`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 1; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Acordo aprovado, observação, evidência automática e medições aprovadas estão representados. O evento de confirmação de release não identifica formalmente o emissor.

**Leitura do caminho inicial:** Service observation or reporting period → Maintain service agreement → Confirm approved agreement → Record service observation → Review coverage and outcomes → Prepare monitoring record? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-service-levels-agreement"></a>

### 126. service-levels-agreement — Maintain service agreement

**Nível:** atividade · **Código:** GOVTIC-3.2.2.1 · **Arquivo:** [`service-levels-agreement.bpmn`](../../governance/process_reference/diagrams/service-levels-agreement.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-levels-agreement.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-levels-agreement.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Maintain service agreement” no processo service-levels. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval`, `independent` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Maintain service agreement → Activity completed.

<a id="diagram-service-levels-observe"></a>

### 127. service-levels-observe — Record service observation

**Nível:** atividade · **Código:** GOVTIC-3.2.2.2 · **Arquivo:** [`service-levels-observe.bpmn`](../../governance/process_reference/diagrams/service-levels-observe.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-levels-observe.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-levels-observe.png)

**Elementos:** 1 startEvent, 2 exclusiveGateway, 1 userTask, 3 serviceTask, 1 endEvent; 9 fluxos; 3 raias. Pool 1920 × 840 px. Texto de 12 px ≈ 7.9 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_3` (XML L68) × `Flow_4` (XML L69).
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_4` (XML L69) × `Flow_5` (XML L70).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_origin` (XML L28): Manual observation, Configured integration; `Gateway_quality` (XML L49): Complete, Incomplete, including GLPI imports. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Gateway misto:** unir e dividir no mesmo gateway é permitido com direção unspecified/mixed. Separar merge e decisão pode melhorar a clareza; este lint não prova infração BPMN.
- **bpmnlint recomendado:** fake-join: 1; no-gateway-join-fork: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 4 operação(ões) de “Record service observation” no processo service-levels. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Observation available → Observation source? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-service-levels-collect"></a>

### 128. service-levels-collect — Collect execution evidence

**Nível:** atividade · **Código:** GOVTIC-3.2.2.3 · **Arquivo:** [`service-levels-collect.bpmn`](../../governance/process_reference/diagrams/service-levels-collect.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-levels-collect.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-levels-collect.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Collect execution evidence” no processo service-levels. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Collect execution evidence → Activity completed.

<a id="diagram-service-levels-inspect"></a>

### 129. service-levels-inspect — Review coverage and outcomes

**Nível:** atividade · **Código:** GOVTIC-3.2.2.4 · **Arquivo:** [`service-levels-inspect.bpmn`](../../governance/process_reference/diagrams/service-levels-inspect.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-levels-inspect.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-levels-inspect.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Review coverage and outcomes” no processo service-levels. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Review coverage and outcomes → Activity completed.

<a id="diagram-service-levels-refer"></a>

### 130. service-levels-refer — Prepare monitoring record

**Nível:** atividade · **Código:** GOVTIC-3.2.2.5 · **Arquivo:** [`service-levels-refer.bpmn`](../../governance/process_reference/diagrams/service-levels-refer.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-levels-refer.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-levels-refer.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Prepare monitoring record” no processo service-levels. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Prepare monitoring record → Activity completed.

<a id="diagram-service-levels-approve"></a>

### 131. service-levels-approve — Confirm approved agreement

**Nível:** atividade · **Código:** GOVTIC-3.2.2.6 · **Arquivo:** [`service-levels-approve.bpmn`](../../governance/process_reference/diagrams/service-levels-approve.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-levels-approve.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-levels-approve.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Confirm approved agreement” no processo service-levels. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Confirm approved agreement → Activity completed.

<a id="diagram-service-levels-measurements"></a>

### 132. service-levels-measurements — Obtain approved measurements

**Nível:** atividade · **Código:** GOVTIC-3.2.2.7 · **Arquivo:** [`service-levels-measurements.bpmn`](../../governance/process_reference/diagrams/service-levels-measurements.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-levels-measurements.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-levels-measurements.png)

**Elementos:** 1 startEvent, 2 userTask, 1 exclusiveGateway, 1 endEvent; 5 fluxos; 2 raias. Pool 1290 × 560 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_2` (XML L45) × `Flow_4` (XML L47).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_decision` (XML L34): Return with reason, Approve. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Obtain approved measurements” no processo service-levels. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Obtain approved measurements → Approve or return the measurement → Approve or return? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-service-handover"></a>

### 133. service-handover — Accept operational handover

**Nível:** processo · **Código:** GOVTIC-3.2.3 · **Arquivo:** [`service-handover.bpmn`](../../governance/process_reference/diagrams/service-handover.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-handover.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-handover.png)

**Elementos:** 1 startEvent, 4 callActivity, 1 endEvent, 1 exclusiveGateway; 7 fluxos; 3 raias. Pool 1710 × 840 px. Texto de 12 px ≈ 8.9 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Trechos coincidentes de fluxos:** 2 pares. `Flow_2` (XML L59) × `Flow_5` (XML L62); `Flow_4` (XML L61) × `Flow_5` (XML L62).
- **Leitura visual:** O retorno por condição não satisfeita é compreensível; o conector para a automação final pode ser muito mais curto.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_ready` (XML L47): Yes, Not yet: complete the linked work. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Decomposição:** 4 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `service-handover-prepare`, `service-handover-check`, `service-handover-accept`, `service-handover-gate`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Condições de aceite, retrabalho, aceite e liberação para verificação do resultado aparecem. Não se identificou necessidade de gateway paralelo apenas pela existência de várias raias.

**Leitura do caminho inicial:** Planned action reaches handover → Prepare operational handover → Check acceptance conditions → Acceptance conditions met? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-service-handover-prepare"></a>

### 134. service-handover-prepare — Prepare operational handover

**Nível:** atividade · **Código:** GOVTIC-3.2.3.1 · **Arquivo:** [`service-handover-prepare.bpmn`](../../governance/process_reference/diagrams/service-handover-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-handover-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-handover-prepare.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Prepare operational handover” no processo service-handover. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Prepare operational handover → Activity completed.

<a id="diagram-service-handover-check"></a>

### 135. service-handover-check — Check acceptance conditions

**Nível:** atividade · **Código:** GOVTIC-3.2.3.2 · **Arquivo:** [`service-handover-check.bpmn`](../../governance/process_reference/diagrams/service-handover-check.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-handover-check.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-handover-check.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Check acceptance conditions” no processo service-handover. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Check acceptance conditions → Activity completed.

<a id="diagram-service-handover-accept"></a>

### 136. service-handover-accept — Accept operational responsibility

**Nível:** atividade · **Código:** GOVTIC-3.2.3.3 · **Arquivo:** [`service-handover-accept.bpmn`](../../governance/process_reference/diagrams/service-handover-accept.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-handover-accept.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-handover-accept.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Accept operational responsibility” no processo service-handover. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Accept operational responsibility → Activity completed.

<a id="diagram-service-handover-gate"></a>

### 137. service-handover-gate — Unblock need outcome verification

**Nível:** atividade · **Código:** GOVTIC-3.2.3.4 · **Arquivo:** [`service-handover-gate.bpmn`](../../governance/process_reference/diagrams/service-handover-gate.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-handover-gate.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-handover-gate.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Unblock need outcome verification” no processo service-handover. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Unblock need outcome verification → Activity completed.

<a id="diagram-configuration-verification"></a>

### 138. configuration-verification — Detect and reconcile configuration drift

**Nível:** processo · **Código:** GOVTIC-3.2.4 · **Arquivo:** [`configuration-verification.bpmn`](../../governance/process_reference/diagrams/configuration-verification.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/configuration-verification.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/configuration-verification.png)

**Elementos:** 1 startEvent, 5 callActivity, 2 exclusiveGateway, 1 endEvent; 10 fluxos; 4 raias. Pool 2130 × 1120 px. Texto de 12 px ≈ 7.1 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_7` (XML L80) × `Flow_10` (XML L83).
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_6` (XML L79) × `Flow_10` (XML L83).
- **Leitura visual:** A progressão em escada deixa o gateway final distante do primeiro; aproximar a região de melhoria/verificação.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_drift` (XML L41): No, Yes; `Gateway_effective` (XML L68): Effective, Further improvement required. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Decomposição:** 5 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `configuration-verification-observe`, `configuration-verification-compare`, `configuration-verification-refer`, `configuration-verification-follow`, `configuration-verification-verify`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 2. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Detecção de desvio, abertura de melhoria, tratamento, revisão independente e retorno por ineficácia estão explícitos. O diagrama não precisa de evento de erro só porque um desvio de negócio é identificado.

**Leitura do caminho inicial:** Configuration observation received → Record observed version → Compare installed and observed versions → Configuration drift found? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-configuration-verification-observe"></a>

### 139. configuration-verification-observe — Record observed version

**Nível:** atividade · **Código:** GOVTIC-3.2.4.1 · **Arquivo:** [`configuration-verification-observe.bpmn`](../../governance/process_reference/diagrams/configuration-verification-observe.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/configuration-verification-observe.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/configuration-verification-observe.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record observed version” no processo configuration-verification. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Record observed version → Activity completed.

<a id="diagram-configuration-verification-compare"></a>

### 140. configuration-verification-compare — Compare installed and observed versions

**Nível:** atividade · **Código:** GOVTIC-3.2.4.2 · **Arquivo:** [`configuration-verification-compare.bpmn`](../../governance/process_reference/diagrams/configuration-verification-compare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/configuration-verification-compare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/configuration-verification-compare.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Compare installed and observed versions” no processo configuration-verification. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Compare installed and observed versions → Activity completed.

<a id="diagram-configuration-verification-refer"></a>

### 141. configuration-verification-refer — Create reconciliation improvement

**Nível:** atividade · **Código:** GOVTIC-3.2.4.3 · **Arquivo:** [`configuration-verification-refer.bpmn`](../../governance/process_reference/diagrams/configuration-verification-refer.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/configuration-verification-refer.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/configuration-verification-refer.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Create reconciliation improvement” no processo configuration-verification. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Create reconciliation improvement → Activity completed.

<a id="diagram-configuration-verification-follow"></a>

### 142. configuration-verification-follow — Reconcile through improvement work

**Nível:** atividade · **Código:** GOVTIC-3.2.4.4 · **Arquivo:** [`configuration-verification-follow.bpmn`](../../governance/process_reference/diagrams/configuration-verification-follow.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/configuration-verification-follow.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/configuration-verification-follow.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Reconcile through improvement work” no processo configuration-verification. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `independent` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Treat the reconciliation improvement → Activity completed.

<a id="diagram-configuration-verification-verify"></a>

### 143. configuration-verification-verify — Verify reconciliation effectiveness

**Nível:** atividade · **Código:** GOVTIC-3.2.4.5 · **Arquivo:** [`configuration-verification-verify.bpmn`](../../governance/process_reference/diagrams/configuration-verification-verify.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/configuration-verification-verify.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/configuration-verification-verify.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Verify reconciliation effectiveness” no processo configuration-verification. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Verify reconciliation effectiveness → Activity completed.

<a id="diagram-change-control"></a>

### 144. change-control — Assess and authorize changes

**Nível:** processo · **Código:** GOVTIC-3.3.1 · **Arquivo:** [`change-control.bpmn`](../../governance/process_reference/diagrams/change-control.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/change-control.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/change-control.png)

**Elementos:** 2 startEvent, 10 callActivity, 5 exclusiveGateway, 3 endEvent; 28 fluxos; 5 raias. Pool 4440 × 3340 px. Texto de 12 px ≈ 2.9 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 8 pares. `Flow_4` (XML L159) × `Flow_3` (XML L158); `Flow_5` (XML L160) × `Flow_3` (XML L158); `Flow_6` (XML L161) × `Flow_9` (XML L164); `Flow_6` (XML L161) × `Flow_18` (XML L173); `Flow_8` (XML L163) × `Flow_9` (XML L164); `Flow_10` (XML L165) × `Flow_9` (XML L164); e mais 2 pares no JSON.
- **Cruzamentos de fluxos sem junção:** 30 pares. `Flow_4` (XML L159) × `Flow_5` (XML L160); `Flow_4` (XML L159) × `Flow_6` (XML L161); `Flow_4` (XML L159) × `Flow_10` (XML L165); `Flow_4` (XML L159) × `Flow_12` (XML L167); `Flow_4` (XML L159) × `Flow_18` (XML L173); `Flow_4` (XML L159) × `Flow_19` (XML L174); e mais 24 pares no JSON.
- **Trechos coincidentes de fluxos:** 26 pares. `Flow_4` (XML L159) × `Flow_5` (XML L160); `Flow_5` (XML L160) × `Flow_20` (XML L175); `Flow_6` (XML L161) × `Flow_9` (XML L164); `Flow_8` (XML L163) × `Flow_9` (XML L164); `Flow_8` (XML L163) × `Flow_10` (XML L165); `Flow_8` (XML L163) × `Flow_14` (XML L169); e mais 20 pares no JSON.
- **Leitura visual:** Está entre os mais difíceis de seguir: cinco raias e múltiplos circuitos no topo, com grande redução de fonte no ajuste geral.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_standard` (XML L57): Normal or emergency change, Standard change with policy, Withdraw or cancel; `Gateway_decision` (XML L76): Return, Reject, Approve; `Gateway_policy_result` (XML L103): Automatic: authorized, Observe only: awaits decision, Not eligible: refused; `Gateway_outcome` (XML L110): Release stages resolved, Record the result, Replan after approval, Authorization outdated: resubmit, Cancel; `Gateway_review_due` (XML L130): Emergency, failed or reverted, No. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Gatilho temporal incompleto:** `Event_overdue_start` (XML L143) “Daily schedule”. Está como startEvent none, sem timerEventDefinition. O texto declara periodicidade, mas a notação não a representa; usar início timer com timeCycle, ou declarar que o agendador é externo ao escopo.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Gateway misto:** unir e dividir no mesmo gateway é permitido com direção unspecified/mixed. Separar merge e decisão pode melhorar a clareza; este lint não prova infração BPMN.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 10 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `change-control-prepare`, `change-control-assess`, `change-control-policy`, `change-control-review`, `change-control-execute`, `change-control-close`, `change-control-consolidate`, `change-control-cancel`, `change-control-postreview`, `change-control-overdue`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 5; no-gateway-join-fork: 2; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Rotas padrão/independente, rejeição, cancelamento, consolidação por release e revisão posterior estão representados. A espera por resultado de release e a rotina diária não têm evento tipado.

**Leitura do caminho inicial:** Change requested → Register change scope → Authorization route? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-change-control-prepare"></a>

### 145. change-control-prepare — Register change scope

**Nível:** atividade · **Código:** GOVTIC-3.3.1.1 · **Arquivo:** [`change-control-prepare.bpmn`](../../governance/process_reference/diagrams/change-control-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/change-control-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/change-control-prepare.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Register change scope” no processo change-control. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval`, `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Register change scope → Activity completed.

<a id="diagram-change-control-assess"></a>

### 146. change-control-assess — Assess impact and authorization route

**Nível:** atividade · **Código:** GOVTIC-3.3.1.2 · **Arquivo:** [`change-control-assess.bpmn`](../../governance/process_reference/diagrams/change-control-assess.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/change-control-assess.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/change-control-assess.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Assess impact and authorization route” no processo change-control. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Assess impact and authorization route → Activity completed.

<a id="diagram-change-control-policy"></a>

### 147. change-control-policy — Validate and capture policy authorization

**Nível:** atividade · **Código:** GOVTIC-3.3.1.3 · **Arquivo:** [`change-control-policy.bpmn`](../../governance/process_reference/diagrams/change-control-policy.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/change-control-policy.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/change-control-policy.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Validate and capture policy authorization” no processo change-control. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `automatic`, `independent` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Validate and capture policy authorization → Activity completed.

<a id="diagram-change-control-review"></a>

### 148. change-control-review — Review change independently

**Nível:** atividade · **Código:** GOVTIC-3.3.1.4 · **Arquivo:** [`change-control-review.bpmn`](../../governance/process_reference/diagrams/change-control-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/change-control-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/change-control-review.png)

**Elementos:** 1 startEvent, 1 endEvent, 1 exclusiveGateway, 2 userTask; 5 fluxos; 2 raias. Pool 1290 × 560 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Trechos coincidentes de fluxos:** 2 pares. `Flow_2` (XML L45) × `Flow_3` (XML L46); `Flow_2` (XML L45) × `Flow_4` (XML L47).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_assigned` (XML L27): Assigned reviewer decides, Reassign the decision. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Review change independently” no processo change-control. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Reviewer available? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-change-control-execute"></a>

### 149. change-control-execute — Execute authorized change

**Nível:** atividade · **Código:** GOVTIC-3.3.1.5 · **Arquivo:** [`change-control-execute.bpmn`](../../governance/process_reference/diagrams/change-control-execute.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/change-control-execute.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/change-control-execute.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Execute authorized change” no processo change-control. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancel` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Execute authorized change → Activity completed.

<a id="diagram-change-control-close"></a>

### 150. change-control-close — Record implemented or failed outcome

**Nível:** atividade · **Código:** GOVTIC-3.3.1.6 · **Arquivo:** [`change-control-close.bpmn`](../../governance/process_reference/diagrams/change-control-close.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/change-control-close.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/change-control-close.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record implemented or failed outcome” no processo change-control. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Record implemented or failed outcome → Activity completed.

<a id="diagram-change-control-consolidate"></a>

### 151. change-control-consolidate — Consolidate outcome from release stages

**Nível:** atividade · **Código:** GOVTIC-3.3.1.7 · **Arquivo:** [`change-control-consolidate.bpmn`](../../governance/process_reference/diagrams/change-control-consolidate.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/change-control-consolidate.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/change-control-consolidate.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Consolidate outcome from release stages” no processo change-control. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Consolidate outcome from release stages → Activity completed.

<a id="diagram-change-control-cancel"></a>

### 152. change-control-cancel — Cancel or withdraw change

**Nível:** atividade · **Código:** GOVTIC-3.3.1.8 · **Arquivo:** [`change-control-cancel.bpmn`](../../governance/process_reference/diagrams/change-control-cancel.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/change-control-cancel.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/change-control-cancel.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Cancel or withdraw change” no processo change-control. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancel`, `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Cancel or withdraw change → Activity completed.

<a id="diagram-change-control-postreview"></a>

### 153. change-control-postreview — Verify post-change review

**Nível:** atividade · **Código:** GOVTIC-3.3.1.9 · **Arquivo:** [`change-control-postreview.bpmn`](../../governance/process_reference/diagrams/change-control-postreview.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/change-control-postreview.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/change-control-postreview.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 userTask, 1 endEvent; 3 fluxos; 2 raias. Pool 1080 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Verify post-change review” no processo change-control. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancelled` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Open the post-change review → Verify the post-change review → Activity completed.

<a id="diagram-change-control-overdue"></a>

### 154. change-control-overdue — Remind overdue post-change reviews

**Nível:** atividade · **Código:** GOVTIC-3.3.1.10 · **Arquivo:** [`change-control-overdue.bpmn`](../../governance/process_reference/diagrams/change-control-overdue.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/change-control-overdue.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/change-control-overdue.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Gatilho temporal incompleto:** `Event_start` (XML L15) “Daily schedule”. Está como startEvent none, sem timerEventDefinition. O texto declara periodicidade, mas a notação não a representa; usar início timer com timeCycle, ou declarar que o agendador é externo ao escopo.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Remind overdue post-change reviews” no processo change-control. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Daily schedule → Remind overdue post-change reviews → Reminders sent.

<a id="diagram-release-delivery"></a>

### 155. release-delivery — Approve and accept release delivery

**Nível:** processo · **Código:** GOVTIC-3.3.2 · **Arquivo:** [`release-delivery.bpmn`](../../governance/process_reference/diagrams/release-delivery.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/release-delivery.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/release-delivery.png)

**Elementos:** 2 startEvent, 10 callActivity, 9 exclusiveGateway, 3 endEvent; 35 fluxos; 6 raias. Pool 5280 × 3756 px. Texto de 12 px ≈ 2.5 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 7 pares. `Flow_13` (XML L200) × `Flow_28` (XML L215); `Flow_15` (XML L202) × `Flow_28` (XML L215); `Flow_16` (XML L203) × `Flow_28` (XML L215); `Flow_24` (XML L211) × `Flow_31` (XML L218); `Flow_25` (XML L212) × `Flow_12` (XML L199); `Flow_25` (XML L212) × `Flow_30` (XML L217); e mais 1 pares no JSON.
- **Cruzamentos de fluxos sem junção:** 47 pares. `Flow_4` (XML L191) × `Flow_5` (XML L192); `Flow_4` (XML L191) × `Flow_29` (XML L216); `Flow_5` (XML L192) × `Flow_29` (XML L216); `Flow_6` (XML L193) × `Flow_29` (XML L216); `Flow_7` (XML L194) × `Flow_8` (XML L195); `Flow_7` (XML L194) × `Flow_29` (XML L216); e mais 41 pares no JSON.
- **Trechos coincidentes de fluxos:** 37 pares. `Flow_4` (XML L191) × `Flow_5` (XML L192); `Flow_5` (XML L192) × `Flow_8` (XML L195); `Flow_7` (XML L194) × `Flow_8` (XML L195); `Flow_7` (XML L194) × `Flow_23` (XML L210); `Flow_7` (XML L194) × `Flow_30` (XML L217); `Flow_11` (XML L198) × `Flow_12` (XML L199); e mais 31 pares no JSON.
- **Leitura visual:** Maior concentração de cruzamentos e trechos coincidentes; decompor em preparação, execução de estágio, recuperação e ativação externa.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_result` (XML L73): Deployment confirmed, Confirmed failure, Stage blocked; `Gateway_activation` (XML L92): Yes, No; `Gateway_activated` (XML L105): Not confirmed; resolve and retry, Confirmed; `Gateway_remaining` (XML L111): Next stage, Reverse a stage, Deactivate for users, No; `Gateway_recovery` (XML L120): Replan, Retry blocked stage, Reverse a stage, All required outcomes terminal; `Gateway_completed` (XML L130): All required stages accepted, Recorded mixed outcomes; `Gateway_proceed` (XML L160): Submit for owner approval, Cancel before any stage starts; `Gateway_go` (XML L166): Run stage in its window, Cancel before any stage starts; `Gateway_failure` (XML L172): Yes, No. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Gateway misto:** unir e dividir no mesmo gateway é permitido com direção unspecified/mixed. Separar merge e decisão pode melhorar a clareza; este lint não prova infração BPMN.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 10 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `release-delivery-versions`, `release-delivery-plan`, `release-delivery-approve`, `release-delivery-execute`, `release-delivery-rollback`, `release-delivery-accept`, `release-delivery-activate`, `release-delivery-close`, `release-delivery-schedule`, `release-delivery-cancel`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 7; no-gateway-join-fork: 2; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Planejamento, prontidão, execução, rollback, aceite, ativação, repetição de etapas e cancelamento estão presentes. O callback de ativação não tem recebimento de mensagem explícito no detalhamento. Definir o escopo do participante externo antes de modelar a colaboração.

**Leitura do caminho inicial:** Release proposal assembled → Prepare approved item versions → Plan release and stages → Release proceeds? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-release-delivery-versions"></a>

### 156. release-delivery-versions — Prepare approved item versions

**Nível:** atividade · **Código:** GOVTIC-3.3.2.1 · **Arquivo:** [`release-delivery-versions.bpmn`](../../governance/process_reference/diagrams/release-delivery-versions.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/release-delivery-versions.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/release-delivery-versions.png)

**Elementos:** 1 startEvent, 3 userTask, 1 exclusiveGateway, 1 endEvent; 6 fluxos; 2 raias. Pool 1500 × 560 px. Texto de 12 px ≈ 10.1 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_3` (XML L52) × `Flow_6` (XML L55).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_ready` (XML L40): Approved, Correction required. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 3 operação(ões) de “Prepare approved item versions” no processo release-delivery. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Prepare an item or document version → Define version dependencies → Approve the version independently → Version ready? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-release-delivery-plan"></a>

### 157. release-delivery-plan — Plan release and stages

**Nível:** atividade · **Código:** GOVTIC-3.3.2.2 · **Arquivo:** [`release-delivery-plan.bpmn`](../../governance/process_reference/diagrams/release-delivery-plan.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/release-delivery-plan.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/release-delivery-plan.png)

**Elementos:** 1 startEvent, 3 userTask, 1 endEvent, 2 exclusiveGateway; 8 fluxos; 2 raias. Pool 1710 × 604 px. Texto de 12 px ≈ 8.9 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_6` (XML L63) × `Flow_7` (XML L64).
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_2` (XML L59) × `Flow_3` (XML L60).
- **Trechos coincidentes de fluxos:** 2 pares. `Flow_2` (XML L59) × `Flow_3` (XML L60); `Flow_3` (XML L60) × `Flow_4` (XML L61).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_delivery` (XML L41): Linked project delivery, No project delivery; `Gateway_mode` (XML L47): New release, Replan approved or running release. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 2. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 3 operação(ões) de “Plan release and stages” no processo release-delivery. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Replanning an open release? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-release-delivery-approve"></a>

### 158. release-delivery-approve — Approve release readiness

**Nível:** atividade · **Código:** GOVTIC-3.3.2.3 · **Arquivo:** [`release-delivery-approve.bpmn`](../../governance/process_reference/diagrams/release-delivery-approve.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/release-delivery-approve.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/release-delivery-approve.png)

**Elementos:** 1 startEvent, 2 userTask, 1 endEvent, 1 exclusiveGateway; 5 fluxos; 2 raias. Pool 1290 × 560 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_3` (XML L46) × `Flow_5` (XML L48).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_owner` (XML L33): Yes, Reassign the owner. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Approve release readiness” no processo release-delivery. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Owner can approve? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-release-delivery-execute"></a>

### 159. release-delivery-execute — Start stage execution

**Nível:** atividade · **Código:** GOVTIC-3.3.2.4 · **Arquivo:** [`release-delivery-execute.bpmn`](../../governance/process_reference/diagrams/release-delivery-execute.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/release-delivery-execute.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/release-delivery-execute.png)

**Elementos:** 1 startEvent, 2 userTask, 2 serviceTask, 2 exclusiveGateway, 1 endEvent; 10 fluxos; 3 raias. Pool 1920 × 906 px. Texto de 12 px ≈ 7.9 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 3 pares. `Flow_4` (XML L71) × `Flow_7` (XML L74); `Flow_6` (XML L73) × `Flow_8` (XML L75); `Flow_9` (XML L76) × `Flow_8` (XML L75).
- **Cruzamentos de fluxos sem junção:** 2 pares. `Flow_6` (XML L73) × `Flow_8` (XML L75); `Flow_8` (XML L75) × `Flow_9` (XML L76).
- **Trechos coincidentes de fluxos:** 6 pares. `Flow_3` (XML L70) × `Flow_4` (XML L71); `Flow_4` (XML L71) × `Flow_7` (XML L74); `Flow_6` (XML L73) × `Flow_7` (XML L74); `Flow_6` (XML L73) × `Flow_8` (XML L75); `Flow_6` (XML L73) × `Flow_9` (XML L76); `Flow_7` (XML L74) × `Flow_8` (XML L75).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_executor` (XML L44): Automated executor, Manual executor; `Gateway_answer` (XML L50): Callback received, No result by the deadline or delivery error, Refused at dispatch: stage blocked. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 3. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 4 operação(ões) de “Start stage execution” no processo release-delivery. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Request stage execution → Executor type? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-release-delivery-rollback"></a>

### 160. release-delivery-rollback — Handle failure or rollback

**Nível:** atividade · **Código:** GOVTIC-3.3.2.5 · **Arquivo:** [`release-delivery-rollback.bpmn`](../../governance/process_reference/diagrams/release-delivery-rollback.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/release-delivery-rollback.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/release-delivery-rollback.png)

**Elementos:** 1 startEvent, 2 exclusiveGateway, 1 serviceTask, 2 userTask, 1 endEvent; 8 fluxos; 3 raias. Pool 1710 × 1014 px. Texto de 12 px ≈ 8.9 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_2` (XML L61) × `Flow_3` (XML L62).
- **Trechos coincidentes de fluxos:** 3 pares. `Flow_2` (XML L61) × `Flow_3` (XML L62); `Flow_4` (XML L63) × `Flow_5` (XML L64); `Flow_6` (XML L65) × `Flow_7` (XML L66).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_route` (XML L27): Automatic rollback policy, Operator request; `Gateway_answer` (XML L43): Result received or refused, Awaiting confirmation. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Gateway misto:** unir e dividir no mesmo gateway é permitido com direção unspecified/mixed. Separar merge e decisão pode melhorar a clareza; este lint não prova infração BPMN.
- **bpmnlint recomendado:** fake-join: 1; no-gateway-join-fork: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 3 operação(ões) de “Handle failure or rollback” no processo release-delivery. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Rollback started by? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-release-delivery-accept"></a>

### 161. release-delivery-accept — Accept delivery evidence

**Nível:** atividade · **Código:** GOVTIC-3.3.2.6 · **Arquivo:** [`release-delivery-accept.bpmn`](../../governance/process_reference/diagrams/release-delivery-accept.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/release-delivery-accept.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/release-delivery-accept.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Accept delivery evidence” no processo release-delivery. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Accept delivery evidence → Activity completed.

<a id="diagram-release-delivery-close"></a>

### 162. release-delivery-close — Close release

**Nível:** atividade · **Código:** GOVTIC-3.3.2.7 · **Arquivo:** [`release-delivery-close.bpmn`](../../governance/process_reference/diagrams/release-delivery-close.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/release-delivery-close.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/release-delivery-close.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Close release” no processo release-delivery. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Close release → Activity completed.

<a id="diagram-release-delivery-activate"></a>

### 163. release-delivery-activate — Request and confirm activation

**Nível:** atividade · **Código:** GOVTIC-3.3.2.8 · **Arquivo:** [`release-delivery-activate.bpmn`](../../governance/process_reference/diagrams/release-delivery-activate.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/release-delivery-activate.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/release-delivery-activate.png)

**Elementos:** 1 startEvent, 2 exclusiveGateway, 3 userTask, 1 serviceTask, 1 endEvent; 10 fluxos; 2 raias. Pool 1920 × 588 px. Texto de 12 px ≈ 7.9 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 2 pares. `Flow_6` (XML L71) × `Flow_8` (XML L73); `Flow_9` (XML L74) × `Flow_8` (XML L73).
- **Cruzamentos de fluxos sem junção:** 3 pares. `Flow_3` (XML L68) × `Flow_4` (XML L69); `Flow_6` (XML L71) × `Flow_8` (XML L73); `Flow_8` (XML L73) × `Flow_9` (XML L74).
- **Trechos coincidentes de fluxos:** 5 pares. `Flow_4` (XML L69) × `Flow_5` (XML L70); `Flow_6` (XML L71) × `Flow_7` (XML L72); `Flow_6` (XML L71) × `Flow_8` (XML L73); `Flow_6` (XML L71) × `Flow_9` (XML L74); `Flow_7` (XML L72) × `Flow_8` (XML L73).
- **Leitura visual:** Há trecho longo de espera/retorno sobre o pedido; nomear a espera e aproximar callback/resultado.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_kind` (XML L26): Activate, Deactivate for users; `Gateway_answer` (XML L42): Callback received, Awaiting confirmation, Refused at dispatch. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Gateway misto:** unir e dividir no mesmo gateway é permitido com direção unspecified/mixed. Separar merge e decisão pode melhorar a clareza; este lint não prova infração BPMN.
- **bpmnlint recomendado:** fake-join: 2; no-gateway-join-fork: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Os caminhos de pedido manual e callback são distintos, mas callback aparece como alternativa de gateway de dados sem evento de recebimento. Para descrever a integração assíncrona, usar mensagem/catch event ou receiveTask e representar o emissor quando estiver fora do participante.

**Leitura do caminho inicial:** Activation required → Activate or deactivate? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-release-delivery-schedule"></a>

### 164. release-delivery-schedule — Schedule eligible stage operations

**Nível:** atividade · **Código:** GOVTIC-3.3.2.9 · **Arquivo:** [`release-delivery-schedule.bpmn`](../../governance/process_reference/diagrams/release-delivery-schedule.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/release-delivery-schedule.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/release-delivery-schedule.png)

**Elementos:** 1 startEvent, 2 serviceTask, 1 endEvent; 3 fluxos; 1 raias. Pool 1080 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Schedule eligible stage operations” no processo release-delivery. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `automatically`, `deadline` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Maintenance requested → Queue scheduled release work → Flag operations past their deadline → Maintenance completed.

<a id="diagram-release-delivery-cancel"></a>

### 165. release-delivery-cancel — Cancel unstarted release

**Nível:** atividade · **Código:** GOVTIC-3.3.2.10 · **Arquivo:** [`release-delivery-cancel.bpmn`](../../governance/process_reference/diagrams/release-delivery-cancel.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/release-delivery-cancel.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/release-delivery-cancel.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Cancel unstarted release” no processo release-delivery. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancel` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Cancel unstarted release → Activity completed.

<a id="diagram-acquisition-catalogs"></a>

### 166. acquisition-catalogs — Import and publish acquisition catalogs

**Nível:** processo · **Código:** GOVTIC-4.1.1 · **Arquivo:** [`acquisition-catalogs.bpmn`](../../governance/process_reference/diagrams/acquisition-catalogs.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/acquisition-catalogs.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/acquisition-catalogs.png)

**Elementos:** 1 startEvent, 6 callActivity, 2 exclusiveGateway, 1 endEvent; 11 fluxos; 2 raias. Pool 2340 × 644 px. Texto de 12 px ≈ 6.5 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 3 pares. `Flow_2` (XML L77) × `Flow_5` (XML L80); `Flow_3` (XML L78) × `Flow_5` (XML L80); `Flow_5` (XML L80) × `Flow_6` (XML L81).
- **Leitura visual:** Duas raias e gateways bem separados favorecem a leitura; há desvios superiores que poderiam passar mais perto dos nós.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_valid` (XML L39): No, Yes; `Gateway_pending` (XML L60): Yes, No. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Decomposição:** 6 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `acquisition-catalogs-upload`, `acquisition-catalogs-validate`, `acquisition-catalogs-correct`, `acquisition-catalogs-publish`, `acquisition-catalogs-reconcile`, `acquisition-catalogs-resolve`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 2. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Prévia, correção, publicação, reconciliação e resolução de pendências aparecem. A importação é serviceTask no detalhamento, com revisão humana no nível superior.

**Leitura do caminho inicial:** Acquisition catalog file received → Upload catalog source → Import and preview version → Preview accepted? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-acquisition-catalogs-upload"></a>

### 167. acquisition-catalogs-upload — Upload catalog source

**Nível:** atividade · **Código:** GOVTIC-4.1.1.1 · **Arquivo:** [`acquisition-catalogs-upload.bpmn`](../../governance/process_reference/diagrams/acquisition-catalogs-upload.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/acquisition-catalogs-upload.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/acquisition-catalogs-upload.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Upload catalog source” no processo acquisition-catalogs. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Upload catalog source → Activity completed.

<a id="diagram-acquisition-catalogs-validate"></a>

### 168. acquisition-catalogs-validate — Import and preview version

**Nível:** atividade · **Código:** GOVTIC-4.1.1.2 · **Arquivo:** [`acquisition-catalogs-validate.bpmn`](../../governance/process_reference/diagrams/acquisition-catalogs-validate.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/acquisition-catalogs-validate.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/acquisition-catalogs-validate.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Import and preview version” no processo acquisition-catalogs. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `automatically` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Import and preview version → Activity completed.

<a id="diagram-acquisition-catalogs-correct"></a>

### 169. acquisition-catalogs-correct — Correct source or mapping

**Nível:** atividade · **Código:** GOVTIC-4.1.1.3 · **Arquivo:** [`acquisition-catalogs-correct.bpmn`](../../governance/process_reference/diagrams/acquisition-catalogs-correct.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/acquisition-catalogs-correct.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/acquisition-catalogs-correct.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Correct source or mapping” no processo acquisition-catalogs. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Correct source or mapping → Activity completed.

<a id="diagram-acquisition-catalogs-publish"></a>

### 170. acquisition-catalogs-publish — Publish reference version

**Nível:** atividade · **Código:** GOVTIC-4.1.1.4 · **Arquivo:** [`acquisition-catalogs-publish.bpmn`](../../governance/process_reference/diagrams/acquisition-catalogs-publish.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/acquisition-catalogs-publish.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/acquisition-catalogs-publish.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Publish reference version” no processo acquisition-catalogs. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Publish reference version → Activity completed.

<a id="diagram-acquisition-catalogs-reconcile"></a>

### 171. acquisition-catalogs-reconcile — Reconcile linked acquisitions

**Nível:** atividade · **Código:** GOVTIC-4.1.1.5 · **Arquivo:** [`acquisition-catalogs-reconcile.bpmn`](../../governance/process_reference/diagrams/acquisition-catalogs-reconcile.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/acquisition-catalogs-reconcile.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/acquisition-catalogs-reconcile.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Reconcile linked acquisitions” no processo acquisition-catalogs. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `automatic` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Reconcile linked acquisitions → Activity completed.

<a id="diagram-acquisition-catalogs-resolve"></a>

### 172. acquisition-catalogs-resolve — Resolve pending compatibilities

**Nível:** atividade · **Código:** GOVTIC-4.1.1.6 · **Arquivo:** [`acquisition-catalogs-resolve.bpmn`](../../governance/process_reference/diagrams/acquisition-catalogs-resolve.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/acquisition-catalogs-resolve.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/acquisition-catalogs-resolve.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Resolve pending compatibilities” no processo acquisition-catalogs. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Resolve pending compatibilities → Activity completed.

<a id="diagram-acquisition-execution"></a>

### 173. acquisition-execution — Record acquisition supply and consumption

**Nível:** processo · **Código:** GOVTIC-4.1.2 · **Arquivo:** [`acquisition-execution.bpmn`](../../governance/process_reference/diagrams/acquisition-execution.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/acquisition-execution.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/acquisition-execution.png)

**Elementos:** 1 startEvent, 2 exclusiveGateway, 5 callActivity, 1 endEvent; 10 fluxos; 3 raias. Pool 2130 × 990 px. Texto de 12 px ≈ 7.1 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_2` (XML L73) × `Flow_3` (XML L74).
- **Trechos coincidentes de fluxos:** 3 pares. `Flow_2` (XML L73) × `Flow_3` (XML L74); `Flow_3` (XML L74) × `Flow_4` (XML L75); `Flow_8` (XML L79) × `Flow_9` (XML L80).
- **Leitura visual:** O zigue-zague entre gestor, contrato e sistema aumenta a altura; aproximar validação e operação.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_kind` (XML L29): Contract item, Action or need item; `Gateway_correction` (XML L51): Yes, No. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Decomposição:** 5 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `acquisition-execution-terms`, `acquisition-execution-authorize`, `acquisition-execution-record`, `acquisition-execution-reverse`, `acquisition-execution-inspect`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 2. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Tipo de item, validação, registro, reversão e consulta estão explícitos. acquisition-execution-record distingue recebimento pelo fiscal e aceite pelo gestor; não tratar a chamada agregada como prova de ausência dessa segregação.

**Leitura do caminho inicial:** Authorized acquisition execution event → Item kind? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-acquisition-execution-terms"></a>

### 174. acquisition-execution-terms — Record terms and contract ceiling

**Nível:** atividade · **Código:** GOVTIC-4.1.2.1 · **Arquivo:** [`acquisition-execution-terms.bpmn`](../../governance/process_reference/diagrams/acquisition-execution-terms.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/acquisition-execution-terms.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/acquisition-execution-terms.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record terms and contract ceiling” no processo acquisition-execution. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Record terms and contract ceiling → Activity completed.

<a id="diagram-acquisition-execution-authorize"></a>

### 175. acquisition-execution-authorize — Validate execution context

**Nível:** atividade · **Código:** GOVTIC-4.1.2.2 · **Arquivo:** [`acquisition-execution-authorize.bpmn`](../../governance/process_reference/diagrams/acquisition-execution-authorize.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/acquisition-execution-authorize.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/acquisition-execution-authorize.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Validate execution context” no processo acquisition-execution. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Validate execution context → Activity completed.

<a id="diagram-acquisition-execution-record"></a>

### 176. acquisition-execution-record — Record receipt, acceptance or operation

**Nível:** atividade · **Código:** GOVTIC-4.1.2.3 · **Arquivo:** [`acquisition-execution-record.bpmn`](../../governance/process_reference/diagrams/acquisition-execution-record.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/acquisition-execution-record.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/acquisition-execution-record.png)

**Elementos:** 1 startEvent, 3 userTask, 1 exclusiveGateway, 1 endEvent; 7 fluxos; 3 raias. Pool 1500 × 948 px. Texto de 12 px ≈ 9.9 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_3` (XML L56) × `Flow_4` (XML L57).
- **Cruzamentos de fluxos sem junção:** 6 pares. `Flow_2` (XML L55) × `Flow_3` (XML L56); `Flow_2` (XML L55) × `Flow_4` (XML L57); `Flow_3` (XML L56) × `Flow_4` (XML L57); `Flow_3` (XML L56) × `Flow_5` (XML L58); `Flow_4` (XML L57) × `Flow_5` (XML L58); `Flow_4` (XML L57) × `Flow_6` (XML L59).
- **Trechos coincidentes de fluxos:** 4 pares. `Flow_2` (XML L55) × `Flow_3` (XML L56); `Flow_2` (XML L55) × `Flow_4` (XML L57); `Flow_3` (XML L56) × `Flow_4` (XML L57); `Flow_5` (XML L58) × `Flow_6` (XML L59).
- **Leitura visual:** Três raias e alternativas claras, com conector superior longo; reduzir os desvios e manter recebimento/aceite próximos.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_kind` (XML L41): Receipt, Acceptance, Operation. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** O gateway distingue recebimento, aceite definitivo e operação de item permanente. Fiscal e gestor estão em raias diferentes, representando a segregação que não deve ser inferida apenas pela chamada agregada do pai.

**Leitura do caminho inicial:** Activity ready → Acquisition event? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-acquisition-execution-reverse"></a>

### 177. acquisition-execution-reverse — Record linked reversal

**Nível:** atividade · **Código:** GOVTIC-4.1.2.4 · **Arquivo:** [`acquisition-execution-reverse.bpmn`](../../governance/process_reference/diagrams/acquisition-execution-reverse.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/acquisition-execution-reverse.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/acquisition-execution-reverse.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record linked reversal” no processo acquisition-execution. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Record linked reversal → Activity completed.

<a id="diagram-acquisition-execution-inspect"></a>

### 178. acquisition-execution-inspect — Inspect dated position

**Nível:** atividade · **Código:** GOVTIC-4.1.2.5 · **Arquivo:** [`acquisition-execution-inspect.bpmn`](../../governance/process_reference/diagrams/acquisition-execution-inspect.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/acquisition-execution-inspect.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/acquisition-execution-inspect.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Inspect dated position” no processo acquisition-execution. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Inspect dated position → Activity completed.

<a id="diagram-contract-administration"></a>

### 179. contract-administration — Maintain contracts and obligations

**Nível:** processo · **Código:** GOVTIC-4.2.1 · **Arquivo:** [`contract-administration.bpmn`](../../governance/process_reference/diagrams/contract-administration.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-administration.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-administration.png)

**Elementos:** 2 startEvent, 1 exclusiveGateway, 6 callActivity, 2 endEvent; 10 fluxos; 2 raias. Pool 2550 × 560 px. Texto de 12 px ≈ 6.0 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_3` (XML L80) × `Flow_2` (XML L79).
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_3` (XML L80) × `Flow_4` (XML L81).
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_4` (XML L81) × `Flow_5` (XML L82).
- **Leitura visual:** A manutenção ocupa linha independente, enquanto o fluxo de cadastro desce para outra raia; ambos podem ser apresentados separadamente.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_method` (XML L29): Register on the contract page, Import from a CSV file. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 6 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `contract-administration-register`, `contract-administration-import`, `contract-administration-assign`, `contract-administration-track`, `contract-administration-review`, `contract-administration-closure`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 1; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Registro manual/CSV, fiscalização, obrigações e operações de fechamento/reabertura estão representados. O início Maintenance due conduz a operação humana; esclarecer se representa solicitação ou vencimento temporal.

**Leitura do caminho inicial:** Contract or instrument registered → Registration method? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-contract-administration-register"></a>

### 180. contract-administration-register — Register contract and supplier

**Nível:** atividade · **Código:** GOVTIC-4.2.1.1 · **Arquivo:** [`contract-administration-register.bpmn`](../../governance/process_reference/diagrams/contract-administration-register.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-administration-register.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-administration-register.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Register contract and supplier” no processo contract-administration. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Register contract and supplier → Activity completed.

<a id="diagram-contract-administration-assign"></a>

### 181. contract-administration-assign — Maintain assignments and instruments

**Nível:** atividade · **Código:** GOVTIC-4.2.1.2 · **Arquivo:** [`contract-administration-assign.bpmn`](../../governance/process_reference/diagrams/contract-administration-assign.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-administration-assign.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-administration-assign.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Maintain assignments and instruments” no processo contract-administration. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Maintain assignments and instruments → Activity completed.

<a id="diagram-contract-administration-track"></a>

### 182. contract-administration-track — Record finances and obligations

**Nível:** atividade · **Código:** GOVTIC-4.2.1.3 · **Arquivo:** [`contract-administration-track.bpmn`](../../governance/process_reference/diagrams/contract-administration-track.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-administration-track.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-administration-track.png)

**Elementos:** 1 startEvent, 2 userTask, 1 exclusiveGateway, 1 endEvent; 5 fluxos; 2 raias. Pool 1290 × 560 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_3` (XML L46) × `Flow_4` (XML L47).
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_3` (XML L46) × `Flow_5` (XML L48).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_kind` (XML L33): Obligation, Financial entry. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Record finances and obligations” no processo contract-administration. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Record type? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-contract-administration-review"></a>

### 183. contract-administration-review — Review fulfillment and risk

**Nível:** atividade · **Código:** GOVTIC-4.2.1.4 · **Arquivo:** [`contract-administration-review.bpmn`](../../governance/process_reference/diagrams/contract-administration-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-administration-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-administration-review.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Review fulfillment and risk” no processo contract-administration. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Review fulfillment and risk → Activity completed.

<a id="diagram-contract-administration-closure"></a>

### 184. contract-administration-closure — Suspend, close or reopen the contract

**Nível:** atividade · **Código:** GOVTIC-4.2.1.5 · **Arquivo:** [`contract-administration-closure.bpmn`](../../governance/process_reference/diagrams/contract-administration-closure.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-administration-closure.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-administration-closure.png)

**Elementos:** 1 startEvent, 3 userTask, 1 endEvent, 1 exclusiveGateway; 7 fluxos; 1 raias. Pool 1500 × 280 px. Texto de 12 px ≈ 10.1 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_3` (XML L52) × `Flow_4` (XML L53).
- **Cruzamentos de fluxos sem junção:** 4 pares. `Flow_3` (XML L52) × `Flow_4` (XML L53); `Flow_3` (XML L52) × `Flow_6` (XML L55); `Flow_4` (XML L53) × `Flow_6` (XML L55); `Flow_4` (XML L53) × `Flow_7` (XML L56).
- **Trechos coincidentes de fluxos:** 2 pares. `Flow_3` (XML L52) × `Flow_4` (XML L53); `Flow_6` (XML L55) × `Flow_7` (XML L56).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_operation` (XML L43): Close open contract, Reopen closed contract, Suspend or resume active contract. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 3 operação(ões) de “Suspend, close or reopen the contract” no processo contract-administration. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Maintenance requested → Contract operation? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-contract-administration-import"></a>

### 185. contract-administration-import — Import contracts from a CSV file

**Nível:** atividade · **Código:** GOVTIC-4.2.1.6 · **Arquivo:** [`contract-administration-import.bpmn`](../../governance/process_reference/diagrams/contract-administration-import.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-administration-import.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-administration-import.png)

**Elementos:** 1 startEvent, 2 userTask, 2 serviceTask, 1 exclusiveGateway, 1 endEvent; 7 fluxos; 2 raias. Pool 1710 × 560 px. Texto de 12 px ≈ 8.9 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Cruzamentos de fluxos sem junção:** 2 pares. `Flow_2` (XML L57) × `Flow_4` (XML L59); `Flow_3` (XML L58) × `Flow_4` (XML L59).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_invalid` (XML L36): Correct the file and send it again, No. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 4 operação(ões) de “Import contracts from a CSV file” no processo contract-administration. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Upload the contract CSV file → Validate the import lines → Invalid lines? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-contract-review"></a>

### 186. contract-review — Approve contract execution monitoring

**Nível:** processo · **Código:** GOVTIC-4.2.2 · **Arquivo:** [`contract-review.bpmn`](../../governance/process_reference/diagrams/contract-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-review.png)

**Elementos:** 1 startEvent, 6 callActivity, 2 exclusiveGateway, 2 endEvent; 12 fluxos; 4 raias. Pool 2550 × 1120 px. Texto de 12 px ≈ 6.0 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 6 pares. `Flow_4` (XML L89) × `Flow_8` (XML L93); `Flow_6` (XML L91) × `Flow_8` (XML L93); `Flow_8` (XML L93) × `Flow_11` (XML L96); `Flow_9` (XML L94) × `Flow_10` (XML L95); `Flow_9` (XML L94) × `Flow_11` (XML L96); `Flow_10` (XML L95) × `Flow_11` (XML L96).
- **Trechos coincidentes de fluxos:** 4 pares. `Flow_6` (XML L91) × `Flow_11` (XML L96); `Flow_8` (XML L93) × `Flow_9` (XML L94); `Flow_8` (XML L93) × `Flow_10` (XML L95); `Flow_9` (XML L94) × `Flow_10` (XML L95).
- **Leitura visual:** Quatro raias para um ciclo pequeno deixam a reatribuição distante; reunir a região de decisão e seus retornos.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_draft` (XML L39): Submit for review, Discard the draft; `Gateway_decision` (XML L65): Return with reason, Approve, Reassign reviewer. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Decomposição:** 6 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `contract-review-prepare`, `contract-review-discard`, `contract-review-submit`, `contract-review-review`, `contract-review-reassign`, `contract-review-freeze`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 2. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Submissão/descarte, devolução, aprovação e reatribuição aparecem. A tarefa de revisão é atômica; a decisão de aprovação está no processo pai.

**Leitura do caminho inicial:** Execution monitoring due → Prepare monitoring record → Draft outcome? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-contract-review-prepare"></a>

### 187. contract-review-prepare — Prepare monitoring record

**Nível:** atividade · **Código:** GOVTIC-4.2.2.1 · **Arquivo:** [`contract-review-prepare.bpmn`](../../governance/process_reference/diagrams/contract-review-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-review-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-review-prepare.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Prepare monitoring record” no processo contract-review. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Prepare monitoring record → Activity completed.

<a id="diagram-contract-review-submit"></a>

### 188. contract-review-submit — Validate amounts and submit

**Nível:** atividade · **Código:** GOVTIC-4.2.2.2 · **Arquivo:** [`contract-review-submit.bpmn`](../../governance/process_reference/diagrams/contract-review-submit.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-review-submit.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-review-submit.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Validate amounts and submit” no processo contract-review. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `independent` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Validate amounts and submit → Activity completed.

<a id="diagram-contract-review-review"></a>

### 189. contract-review-review — Review performance and deductions

**Nível:** atividade · **Código:** GOVTIC-4.2.2.3 · **Arquivo:** [`contract-review-review.bpmn`](../../governance/process_reference/diagrams/contract-review-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-review-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-review-review.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Review performance and deductions” no processo contract-review. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `return` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Review performance and deductions → Activity completed.

<a id="diagram-contract-review-freeze"></a>

### 190. contract-review-freeze — Preserve approved monitoring record

**Nível:** atividade · **Código:** GOVTIC-4.2.2.4 · **Arquivo:** [`contract-review-freeze.bpmn`](../../governance/process_reference/diagrams/contract-review-freeze.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-review-freeze.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-review-freeze.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Preserve approved monitoring record” no processo contract-review. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Preserve approved monitoring record → Activity completed.

<a id="diagram-contract-review-discard"></a>

### 191. contract-review-discard — Discard a draft or returned monitoring record

**Nível:** atividade · **Código:** GOVTIC-4.2.2.5 · **Arquivo:** [`contract-review-discard.bpmn`](../../governance/process_reference/diagrams/contract-review-discard.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-review-discard.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-review-discard.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Discard a draft or returned monitoring record” no processo contract-review. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Discard a draft or returned monitoring record → Activity completed.

<a id="diagram-contract-review-reassign"></a>

### 192. contract-review-reassign — Reassign the monitoring reviewer

**Nível:** atividade · **Código:** GOVTIC-4.2.2.6 · **Arquivo:** [`contract-review-reassign.bpmn`](../../governance/process_reference/diagrams/contract-review-reassign.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-review-reassign.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-review-reassign.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Reassign the monitoring reviewer” no processo contract-review. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Reassign the monitoring reviewer → Activity completed.

<a id="diagram-supplier-evaluation"></a>

### 193. supplier-evaluation — Assess supplier performance

**Nível:** processo · **Código:** GOVTIC-4.2.3 · **Arquivo:** [`supplier-evaluation.bpmn`](../../governance/process_reference/diagrams/supplier-evaluation.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/supplier-evaluation.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/supplier-evaluation.png)

**Elementos:** 2 startEvent, 8 callActivity, 2 exclusiveGateway, 3 endEvent; 16 fluxos; 5 raias. Pool 3390 × 1580 px. Texto de 12 px ≈ 4.5 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_16` (XML L127) × `Flow_3` (XML L114).
- **Cruzamentos de fluxos sem junção:** 16 pares. `Flow_4` (XML L115) × `Flow_5` (XML L116); `Flow_4` (XML L115) × `Flow_9` (XML L120); `Flow_4` (XML L115) × `Flow_11` (XML L122); `Flow_4` (XML L115) × `Flow_12` (XML L123); `Flow_4` (XML L115) × `Flow_16` (XML L127); `Flow_5` (XML L116) × `Flow_9` (XML L120); e mais 10 pares no JSON.
- **Trechos coincidentes de fluxos:** 6 pares. `Flow_4` (XML L115) × `Flow_5` (XML L116); `Flow_7` (XML L118) × `Flow_12` (XML L123); `Flow_9` (XML L120) × `Flow_10` (XML L121); `Flow_9` (XML L120) × `Flow_11` (XML L122); `Flow_9` (XML L120) × `Flow_16` (XML L127); `Flow_10` (XML L121) × `Flow_11` (XML L122).
- **Leitura visual:** Vários cenários de manutenção alongam o ciclo de avaliação. Separar conclusão de ação e reatribuições.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_draft` (XML L46): Submit for review, Discard the draft, Hand to another evaluator; `Gateway_decision` (XML L78): Return with reason, Approve, Reassign reviewer. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 8 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `supplier-evaluation-prepare`, `supplier-evaluation-discard`, `supplier-evaluation-handover`, `supplier-evaluation-submit`, `supplier-evaluation-review`, `supplier-evaluation-reassign`, `supplier-evaluation-freeze`, `supplier-evaluation-complete`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 2; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Revisão, descarte, transferência de avaliador e conclusão de ação corretiva estão visíveis. O evento Supplier assessment scheduled pode significar agendamento registrado, sem necessariamente ser um timer; esclarecer o significado antes de trocar o tipo.

**Leitura do caminho inicial:** Supplier assessment scheduled → Record assessment scores → Draft outcome? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-supplier-evaluation-prepare"></a>

### 194. supplier-evaluation-prepare — Record assessment scores

**Nível:** atividade · **Código:** GOVTIC-4.2.3.1 · **Arquivo:** [`supplier-evaluation-prepare.bpmn`](../../governance/process_reference/diagrams/supplier-evaluation-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/supplier-evaluation-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/supplier-evaluation-prepare.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record assessment scores” no processo supplier-evaluation. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Record assessment scores → Activity completed.

<a id="diagram-supplier-evaluation-submit"></a>

### 195. supplier-evaluation-submit — Submit supplier evaluation

**Nível:** atividade · **Código:** GOVTIC-4.2.3.2 · **Arquivo:** [`supplier-evaluation-submit.bpmn`](../../governance/process_reference/diagrams/supplier-evaluation-submit.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/supplier-evaluation-submit.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/supplier-evaluation-submit.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Submit supplier evaluation” no processo supplier-evaluation. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `independent` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Submit supplier evaluation → Activity completed.

<a id="diagram-supplier-evaluation-review"></a>

### 196. supplier-evaluation-review — Review scores and evidence

**Nível:** atividade · **Código:** GOVTIC-4.2.3.3 · **Arquivo:** [`supplier-evaluation-review.bpmn`](../../governance/process_reference/diagrams/supplier-evaluation-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/supplier-evaluation-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/supplier-evaluation-review.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Review scores and evidence” no processo supplier-evaluation. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `return` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Review scores and evidence → Activity completed.

<a id="diagram-supplier-evaluation-freeze"></a>

### 197. supplier-evaluation-freeze — Preserve result and follow actions

**Nível:** atividade · **Código:** GOVTIC-4.2.3.4 · **Arquivo:** [`supplier-evaluation-freeze.bpmn`](../../governance/process_reference/diagrams/supplier-evaluation-freeze.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/supplier-evaluation-freeze.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/supplier-evaluation-freeze.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Preserve result and follow actions” no processo supplier-evaluation. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Preserve result and follow actions → Activity completed.

<a id="diagram-supplier-evaluation-complete"></a>

### 198. supplier-evaluation-complete — Complete supplier improvement action

**Nível:** atividade · **Código:** GOVTIC-4.2.3.5 · **Arquivo:** [`supplier-evaluation-complete.bpmn`](../../governance/process_reference/diagrams/supplier-evaluation-complete.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/supplier-evaluation-complete.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/supplier-evaluation-complete.png)

**Elementos:** 1 userTask, 1 startEvent, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Complete supplier improvement action” no processo supplier-evaluation. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Supplier action completion requested → Record supplier action completion → Recorded action completion.

<a id="diagram-supplier-evaluation-discard"></a>

### 199. supplier-evaluation-discard — Discard a draft or returned evaluation

**Nível:** atividade · **Código:** GOVTIC-4.2.3.6 · **Arquivo:** [`supplier-evaluation-discard.bpmn`](../../governance/process_reference/diagrams/supplier-evaluation-discard.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/supplier-evaluation-discard.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/supplier-evaluation-discard.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Discard a draft or returned evaluation” no processo supplier-evaluation. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Discard a draft or returned evaluation → Activity completed.

<a id="diagram-supplier-evaluation-reassign"></a>

### 200. supplier-evaluation-reassign — Reassign the evaluation reviewer

**Nível:** atividade · **Código:** GOVTIC-4.2.3.7 · **Arquivo:** [`supplier-evaluation-reassign.bpmn`](../../governance/process_reference/diagrams/supplier-evaluation-reassign.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/supplier-evaluation-reassign.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/supplier-evaluation-reassign.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Reassign the evaluation reviewer” no processo supplier-evaluation. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Reassign the evaluation reviewer → Activity completed.

<a id="diagram-supplier-evaluation-handover"></a>

### 201. supplier-evaluation-handover — Hand the evaluation to another evaluator

**Nível:** atividade · **Código:** GOVTIC-4.2.3.8 · **Arquivo:** [`supplier-evaluation-handover.bpmn`](../../governance/process_reference/diagrams/supplier-evaluation-handover.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/supplier-evaluation-handover.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/supplier-evaluation-handover.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Hand the evaluation to another evaluator” no processo supplier-evaluation. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Hand the evaluation to another evaluator → Activity completed.

<a id="diagram-risk-assessment"></a>

### 202. risk-assessment — Assess and respond to institutional risks

**Nível:** processo · **Código:** GOVTIC-5.1.1 · **Arquivo:** [`risk-assessment.bpmn`](../../governance/process_reference/diagrams/risk-assessment.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/risk-assessment.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/risk-assessment.png)

**Elementos:** 4 startEvent, 10 callActivity, 4 exclusiveGateway, 3 endEvent; 23 fluxos; 6 raias. Pool 4650 × 2112 px. Texto de 12 px ≈ 3.3 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 7 pares. `Flow_3` (XML L154) × `Flow_5` (XML L156); `Flow_3` (XML L154) × `Flow_17` (XML L168); `Flow_11` (XML L162) × `Flow_10` (XML L161); `Flow_11` (XML L162) × `Flow_14` (XML L165); `Flow_12` (XML L163) × `Flow_10` (XML L161); `Flow_15` (XML L166) × `Flow_12` (XML L163); e mais 1 pares no JSON.
- **Cruzamentos de fluxos sem junção:** 6 pares. `Flow_3` (XML L154) × `Flow_4` (XML L155); `Flow_5` (XML L156) × `Flow_6` (XML L157); `Flow_6` (XML L157) × `Flow_7` (XML L158); `Flow_11` (XML L162) × `Flow_12` (XML L163); `Flow_11` (XML L162) × `Flow_15` (XML L166); `Flow_12` (XML L163) × `Flow_15` (XML L166).
- **Trechos coincidentes de fluxos:** 11 pares. `Flow_3` (XML L154) × `Flow_15` (XML L166); `Flow_3` (XML L154) × `Flow_17` (XML L168); `Flow_5` (XML L156) × `Flow_6` (XML L157); `Flow_7` (XML L158) × `Flow_8` (XML L159); `Flow_10` (XML L161) × `Flow_11` (XML L162); `Flow_10` (XML L161) × `Flow_12` (XML L163); e mais 5 pares no JSON.
- **Leitura visual:** Entradas de política e alertas afastam o ciclo de avaliação; a aprovação de segunda linha fica em raia distante com retornos longos.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_accept` (XML L63): Yes, valid acceptance terms, Treat, transfer, avoid or escalate; `Gateway_route` (XML L86): Acceptance above appetite, Acceptance needing no approval, Treatment under way; `Gateway_approval_decision` (XML L98): Approved, Returned to the owner; `Gateway_review` (XML L110): Reassess, Close the risk. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Gatilho temporal incompleto:** `Event_reviews_start` (XML L139) “Daily schedule”. Está como startEvent none, sem timerEventDefinition. O texto declara periodicidade, mas a notação não a representa; usar início timer com timeCycle, ou declarar que o agendador é externo ao escopo.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Gateway misto:** unir e dividir no mesmo gateway é permitido com direção unspecified/mixed. Separar merge e decisão pode melhorar a clareza; este lint não prova infração BPMN.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 10 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `risk-assessment-identify`, `risk-assessment-assess`, `risk-assessment-acceptance`, `risk-assessment-treat`, `risk-assessment-history`, `risk-assessment-approval`, `risk-assessment-monitor`, `risk-assessment-close`, `risk-assessment-policy`, `risk-assessment-reviews`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 3; no-gateway-join-fork: 2; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** A aprovação de segunda linha, devolução, decisão externa, monitoramento e encerramento aparecem no processo atual. risk-assessment-acceptance isolado pode encerrar a operação de registrar aceitação, sem afirmar que o risco já foi aprovado. Tipar o início diário e explicitar as esperas por revisão/decisão.

**Leitura do caminho inicial:** Risk identified → Register risk and ownership → Accept within policy? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-risk-assessment-identify"></a>

### 203. risk-assessment-identify — Register risk and ownership

**Nível:** atividade · **Código:** GOVTIC-5.1.1.1 · **Arquivo:** [`risk-assessment-identify.bpmn`](../../governance/process_reference/diagrams/risk-assessment-identify.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/risk-assessment-identify.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/risk-assessment-identify.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Register risk and ownership” no processo risk-assessment. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Register risk and ownership → Activity completed.

<a id="diagram-risk-assessment-assess"></a>

### 204. risk-assessment-assess — Assess under current policy

**Nível:** atividade · **Código:** GOVTIC-5.1.1.2 · **Arquivo:** [`risk-assessment-assess.bpmn`](../../governance/process_reference/diagrams/risk-assessment-assess.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/risk-assessment-assess.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/risk-assessment-assess.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Risk owner`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Assess under current policy” no processo risk-assessment. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval`, `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Assess under current policy → Activity completed.

<a id="diagram-risk-assessment-acceptance"></a>

### 205. risk-assessment-acceptance — Record time-bounded acceptance

**Nível:** atividade · **Código:** GOVTIC-5.1.1.3 · **Arquivo:** [`risk-assessment-acceptance.bpmn`](../../governance/process_reference/diagrams/risk-assessment-acceptance.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/risk-assessment-acceptance.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/risk-assessment-acceptance.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Leitura visual:** Operação atômica com percurso direto; início/fim genéricos podem ser renomeados para Aceitação registrada.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** O fim conclui o registro de aceitação pelo dono, não a aprovação do risco. A aprovação independente está em risk-assessment-approval e no gateway do processo pai; não foi classificada como ausente neste nível.
O texto de documentação menciona `approval`, `waits` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Record time-bounded acceptance → Activity completed.

<a id="diagram-risk-assessment-treat"></a>

### 206. risk-assessment-treat — Record treatment or escalation

**Nível:** atividade · **Código:** GOVTIC-5.1.1.4 · **Arquivo:** [`risk-assessment-treat.bpmn`](../../governance/process_reference/diagrams/risk-assessment-treat.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/risk-assessment-treat.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/risk-assessment-treat.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record treatment or escalation” no processo risk-assessment. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Record treatment or escalation → Activity completed.

<a id="diagram-risk-assessment-history"></a>

### 207. risk-assessment-history — Preserve assessment snapshot

**Nível:** atividade · **Código:** GOVTIC-5.1.1.5 · **Arquivo:** [`risk-assessment-history.bpmn`](../../governance/process_reference/diagrams/risk-assessment-history.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/risk-assessment-history.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/risk-assessment-history.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Preserve assessment snapshot” no processo risk-assessment. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Preserve assessment snapshot → Activity completed.

<a id="diagram-risk-assessment-policy"></a>

### 208. risk-assessment-policy — Prepare and approve risk policy

**Nível:** atividade · **Código:** GOVTIC-5.1.1.6 · **Arquivo:** [`risk-assessment-policy.bpmn`](../../governance/process_reference/diagrams/risk-assessment-policy.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/risk-assessment-policy.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/risk-assessment-policy.png)

**Elementos:** 2 userTask, 1 startEvent, 1 endEvent; 3 fluxos; 2 raias. Pool 1080 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Prepare and approve risk policy” no processo risk-assessment. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Risk policy revision requested → Prepare a risk-policy draft → Approve a risk-policy version → Approved risk policy.

<a id="diagram-risk-assessment-approval"></a>

### 209. risk-assessment-approval — Approve or return an acceptance above appetite

**Nível:** atividade · **Código:** GOVTIC-5.1.1.7 · **Arquivo:** [`risk-assessment-approval.bpmn`](../../governance/process_reference/diagrams/risk-assessment-approval.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/risk-assessment-approval.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/risk-assessment-approval.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Approve or return an acceptance above appetite” no processo risk-assessment. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval`, `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Approve or return an acceptance above appetite → Activity completed.

<a id="diagram-risk-assessment-monitor"></a>

### 210. risk-assessment-monitor — Move an accepted risk to monitoring

**Nível:** atividade · **Código:** GOVTIC-5.1.1.8 · **Arquivo:** [`risk-assessment-monitor.bpmn`](../../governance/process_reference/diagrams/risk-assessment-monitor.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/risk-assessment-monitor.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/risk-assessment-monitor.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Move an accepted risk to monitoring” no processo risk-assessment. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Move an accepted risk to monitoring → Activity completed.

<a id="diagram-risk-assessment-close"></a>

### 211. risk-assessment-close — Close the risk with justification

**Nível:** atividade · **Código:** GOVTIC-5.1.1.9 · **Arquivo:** [`risk-assessment-close.bpmn`](../../governance/process_reference/diagrams/risk-assessment-close.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/risk-assessment-close.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/risk-assessment-close.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Close the risk with justification” no processo risk-assessment. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancelled` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Close the risk with justification → Activity completed.

<a id="diagram-risk-assessment-reviews"></a>

### 212. risk-assessment-reviews — Flag due risk reviews

**Nível:** atividade · **Código:** GOVTIC-5.1.1.10 · **Arquivo:** [`risk-assessment-reviews.bpmn`](../../governance/process_reference/diagrams/risk-assessment-reviews.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/risk-assessment-reviews.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/risk-assessment-reviews.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Flag due risk reviews” no processo risk-assessment. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Flag due risk reviews → Activity completed.

<a id="diagram-risk-treatment"></a>

### 213. risk-treatment — Coordinate risk treatment and escalation

**Nível:** processo · **Código:** GOVTIC-5.1.2 · **Arquivo:** [`risk-treatment.bpmn`](../../governance/process_reference/diagrams/risk-treatment.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/risk-treatment.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/risk-treatment.png)

**Elementos:** 3 startEvent, 6 callActivity, 2 exclusiveGateway, 3 endEvent; 13 fluxos; 5 raias. Pool 3180 × 1510 px. Texto de 12 px ≈ 4.8 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_4` (XML L105) × `Flow_7` (XML L108).
- **Cruzamentos de fluxos sem junção:** 2 pares. `Flow_2` (XML L103) × `Flow_8` (XML L109); `Flow_4` (XML L105) × `Flow_8` (XML L109).
- **Trechos coincidentes de fluxos:** 3 pares. `Flow_3` (XML L104) × `Flow_4` (XML L105); `Flow_4` (XML L105) × `Flow_7` (XML L108); `Flow_7` (XML L108) × `Flow_8` (XML L109).
- **Leitura visual:** As operações auxiliares ocupam duas raias acima do tratamento; manter o caminho principal em primeiro plano.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_external` (XML L44): Yes, No; `Gateway_response` (XML L60): Approved for the current treatment, Returned or rejected. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Gatilho temporal incompleto:** `Event_alert_start` (XML L89) “Daily schedule”. Está como startEvent none, sem timerEventDefinition. O texto declara periodicidade, mas a notação não a representa; usar início timer com timeCycle, ou declarar que o agendador é externo ao escopo.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 6 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `risk-treatment-plan`, `risk-treatment-refer`, `risk-treatment-decide`, `risk-treatment-follow`, `risk-treatment-include`, `risk-treatment-alert`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 2; single-blank-start-event: 1; superfluous-label: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Tratamento local, encaminhamento externo, resposta, inclusão no programa e alertas aparecem. A autoridade externa não é participante explícito; uma colaboração exigiria outro pool e fluxos de mensagem.

**Leitura do caminho inicial:** Risk requires treatment or institutional escalation → Define treatment and actions → External decision required? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-risk-treatment-plan"></a>

### 214. risk-treatment-plan — Define treatment and actions

**Nível:** atividade · **Código:** GOVTIC-5.1.2.1 · **Arquivo:** [`risk-treatment-plan.bpmn`](../../governance/process_reference/diagrams/risk-treatment-plan.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/risk-treatment-plan.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/risk-treatment-plan.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Define treatment and actions” no processo risk-treatment. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancel`, `cancelled` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Define treatment and actions → Activity completed.

<a id="diagram-risk-treatment-refer"></a>

### 215. risk-treatment-refer — Send treatment for external decision

**Nível:** atividade · **Código:** GOVTIC-5.1.2.2 · **Arquivo:** [`risk-treatment-refer.bpmn`](../../governance/process_reference/diagrams/risk-treatment-refer.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/risk-treatment-refer.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/risk-treatment-refer.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Send treatment for external decision” no processo risk-treatment. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `return` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Send treatment for external decision → Activity completed.

<a id="diagram-risk-treatment-decide"></a>

### 216. risk-treatment-decide — Record authority response

**Nível:** atividade · **Código:** GOVTIC-5.1.2.3 · **Arquivo:** [`risk-treatment-decide.bpmn`](../../governance/process_reference/diagrams/risk-treatment-decide.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/risk-treatment-decide.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/risk-treatment-decide.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record authority response” no processo risk-treatment. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval`, `rejected`, `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Record authority response → Activity completed.

<a id="diagram-risk-treatment-follow"></a>

### 217. risk-treatment-follow — Follow treatment and reassess

**Nível:** atividade · **Código:** GOVTIC-5.1.2.4 · **Arquivo:** [`risk-treatment-follow.bpmn`](../../governance/process_reference/diagrams/risk-treatment-follow.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/risk-treatment-follow.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/risk-treatment-follow.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Follow treatment and reassess” no processo risk-treatment. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Follow treatment and reassess → Activity completed.

<a id="diagram-risk-treatment-alert"></a>

### 218. risk-treatment-alert — Schedule follow-up reminders

**Nível:** atividade · **Código:** GOVTIC-5.1.2.5 · **Arquivo:** [`risk-treatment-alert.bpmn`](../../governance/process_reference/diagrams/risk-treatment-alert.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/risk-treatment-alert.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/risk-treatment-alert.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Schedule follow-up reminders” no processo risk-treatment. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `return` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Schedule follow-up reminders → Activity completed.

<a id="diagram-risk-treatment-include"></a>

### 219. risk-treatment-include — Include a risk in the organizational program

**Nível:** atividade · **Código:** GOVTIC-5.1.2.6 · **Arquivo:** [`risk-treatment-include.bpmn`](../../governance/process_reference/diagrams/risk-treatment-include.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/risk-treatment-include.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/risk-treatment-include.png)

**Elementos:** 1 startEvent, 1 exclusiveGateway, 1 userTask, 1 serviceTask, 1 endEvent; 5 fluxos; 2 raias. Pool 1290 × 560 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_3` (XML L46) × `Flow_4` (XML L47).
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_4` (XML L47) × `Flow_5` (XML L48).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_origin` (XML L23): Manual inclusion, Linked to a finding. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Include a risk in the organizational program” no processo risk-treatment. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → How is it included? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-compliance-baseline"></a>

### 220. compliance-baseline — Activate compliance program baselines

**Nível:** processo · **Código:** GOVTIC-5.2.1 · **Arquivo:** [`compliance-baseline.bpmn`](../../governance/process_reference/diagrams/compliance-baseline.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/compliance-baseline.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/compliance-baseline.png)

**Elementos:** 2 startEvent, 7 callActivity, 1 exclusiveGateway, 3 endEvent; 12 fluxos; 2 raias. Pool 2970 × 588 px. Texto de 12 px ≈ 5.1 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 2 pares. `Flow_3` (XML L92) × `Flow_6` (XML L95); `Flow_4` (XML L93) × `Flow_6` (XML L95).
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_6` (XML L95) × `Flow_7` (XML L96).
- **Leitura visual:** A divisão em duas raias é clara, mas arquivamento e descarte ampliam o comprimento; posicionar resultados alternativos em colunas próprias.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_ready` (XML L47): All checks ready, Checks pending, Draft abandoned. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 7 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `compliance-baseline-prepare`, `compliance-baseline-scope`, `compliance-baseline-validate`, `compliance-baseline-activate`, `compliance-baseline-reconcile`, `compliance-baseline-discard`, `compliance-baseline-archive`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 1; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Prontidão, ativação, reconciliação, descarte de rascunho e arquivamento estão representados. O fim de arquivamento é separado da ativação, o que evita confundir os resultados.

**Leitura do caminho inicial:** Compliance program or baseline revision required → Prepare program and draft baseline → Define requirements and responsibilities → Check activation readiness → Ready to activate? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-compliance-baseline-prepare"></a>

### 221. compliance-baseline-prepare — Prepare program and draft baseline

**Nível:** atividade · **Código:** GOVTIC-5.2.1.1 · **Arquivo:** [`compliance-baseline-prepare.bpmn`](../../governance/process_reference/diagrams/compliance-baseline-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/compliance-baseline-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/compliance-baseline-prepare.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Prepare program and draft baseline” no processo compliance-baseline. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Prepare program and draft baseline → Activity completed.

<a id="diagram-compliance-baseline-scope"></a>

### 222. compliance-baseline-scope — Define requirements and responsibilities

**Nível:** atividade · **Código:** GOVTIC-5.2.1.2 · **Arquivo:** [`compliance-baseline-scope.bpmn`](../../governance/process_reference/diagrams/compliance-baseline-scope.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/compliance-baseline-scope.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/compliance-baseline-scope.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Define requirements and responsibilities” no processo compliance-baseline. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Define requirements and responsibilities → Activity completed.

<a id="diagram-compliance-baseline-validate"></a>

### 223. compliance-baseline-validate — Check activation readiness

**Nível:** atividade · **Código:** GOVTIC-5.2.1.3 · **Arquivo:** [`compliance-baseline-validate.bpmn`](../../governance/process_reference/diagrams/compliance-baseline-validate.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/compliance-baseline-validate.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/compliance-baseline-validate.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Check activation readiness” no processo compliance-baseline. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Check activation readiness → Activity completed.

<a id="diagram-compliance-baseline-activate"></a>

### 224. compliance-baseline-activate — Activate baseline

**Nível:** atividade · **Código:** GOVTIC-5.2.1.4 · **Arquivo:** [`compliance-baseline-activate.bpmn`](../../governance/process_reference/diagrams/compliance-baseline-activate.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/compliance-baseline-activate.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/compliance-baseline-activate.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Activate baseline” no processo compliance-baseline. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Activate baseline → Activity completed.

<a id="diagram-compliance-baseline-reconcile"></a>

### 225. compliance-baseline-reconcile — Reconcile risk/control references

**Nível:** atividade · **Código:** GOVTIC-5.2.1.5 · **Arquivo:** [`compliance-baseline-reconcile.bpmn`](../../governance/process_reference/diagrams/compliance-baseline-reconcile.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/compliance-baseline-reconcile.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/compliance-baseline-reconcile.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Reconcile risk/control references” no processo compliance-baseline. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `scheduled` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Reconcile risk/control references → Activity completed.

<a id="diagram-compliance-baseline-discard"></a>

### 226. compliance-baseline-discard — Discard a draft baseline

**Nível:** atividade · **Código:** GOVTIC-5.2.1.6 · **Arquivo:** [`compliance-baseline-discard.bpmn`](../../governance/process_reference/diagrams/compliance-baseline-discard.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/compliance-baseline-discard.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/compliance-baseline-discard.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Discard a draft baseline” no processo compliance-baseline. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `discard` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Discard a draft baseline → Activity completed.

<a id="diagram-compliance-baseline-archive"></a>

### 227. compliance-baseline-archive — Archive a compliance program

**Nível:** atividade · **Código:** GOVTIC-5.2.1.7 · **Arquivo:** [`compliance-baseline-archive.bpmn`](../../governance/process_reference/diagrams/compliance-baseline-archive.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/compliance-baseline-archive.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/compliance-baseline-archive.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Archive a compliance program” no processo compliance-baseline. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Archive a compliance program → Activity completed.

<a id="diagram-control-assessment"></a>

### 228. control-assessment — Execute and review control assessments

**Nível:** processo · **Código:** GOVTIC-5.2.2 · **Arquivo:** [`control-assessment.bpmn`](../../governance/process_reference/diagrams/control-assessment.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/control-assessment.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/control-assessment.png)

**Elementos:** 2 startEvent, 6 callActivity, 2 exclusiveGateway, 2 endEvent; 12 fluxos; 5 raias. Pool 2760 × 1400 px. Texto de 12 px ≈ 5.5 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 3 pares. `Flow_5` (XML L96) × `Flow_6` (XML L97); `Flow_5` (XML L96) × `Flow_8` (XML L99); `Flow_6` (XML L97) × `Flow_8` (XML L99).
- **Trechos coincidentes de fluxos:** 2 pares. `Flow_6` (XML L97) × `Flow_8` (XML L99); `Flow_8` (XML L99) × `Flow_9` (XML L100).
- **Leitura visual:** Cinco raias, duas delas com operações pequenas, reduzem a fonte; mover a gestão de campanhas para prancha própria.
- **Raias sem trabalho operacional:** `Worker`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_pending` (XML L48): Withdrawn by the executor, Left for review; `Gateway_decision` (XML L64): Return with reason, Approve. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 6 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `control-assessment-prepare`, `control-assessment-submit`, `control-assessment-withdraw`, `control-assessment-review`, `control-assessment-freeze`, `control-assessment-campaign`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 1; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Retirada antes da revisão, devolução, aprovação e manutenção de campanhas aparecem. Campaign starts or recurring assessment is due mistura gatilho por campanha e por tempo em um início none; distinguir os gatilhos.

**Leitura do caminho inicial:** Campaign starts or recurring assessment is due → Execute assessment and tests → Validate and submit assessment → Withdrawn before review? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-control-assessment-prepare"></a>

### 229. control-assessment-prepare — Execute assessment and tests

**Nível:** atividade · **Código:** GOVTIC-5.2.2.1 · **Arquivo:** [`control-assessment-prepare.bpmn`](../../governance/process_reference/diagrams/control-assessment-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/control-assessment-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/control-assessment-prepare.png)

**Elementos:** 1 startEvent, 2 userTask, 1 endEvent; 3 fluxos; 1 raias. Pool 1080 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Execute assessment and tests” no processo control-assessment. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Execute control tests → Record assessment evidence → Activity completed.

<a id="diagram-control-assessment-submit"></a>

### 230. control-assessment-submit — Validate and submit assessment

**Nível:** atividade · **Código:** GOVTIC-5.2.2.2 · **Arquivo:** [`control-assessment-submit.bpmn`](../../governance/process_reference/diagrams/control-assessment-submit.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/control-assessment-submit.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/control-assessment-submit.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Validate and submit assessment” no processo control-assessment. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Validate and submit assessment → Activity completed.

<a id="diagram-control-assessment-review"></a>

### 231. control-assessment-review — Review assessment independently

**Nível:** atividade · **Código:** GOVTIC-5.2.2.3 · **Arquivo:** [`control-assessment-review.bpmn`](../../governance/process_reference/diagrams/control-assessment-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/control-assessment-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/control-assessment-review.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Review assessment independently” no processo control-assessment. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Review assessment independently → Activity completed.

<a id="diagram-control-assessment-freeze"></a>

### 232. control-assessment-freeze — Preserve assessment and update campaign

**Nível:** atividade · **Código:** GOVTIC-5.2.2.4 · **Arquivo:** [`control-assessment-freeze.bpmn`](../../governance/process_reference/diagrams/control-assessment-freeze.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/control-assessment-freeze.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/control-assessment-freeze.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Preserve assessment and update campaign” no processo control-assessment. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Preserve assessment and update campaign → Activity completed.

<a id="diagram-control-assessment-campaign"></a>

### 233. control-assessment-campaign — Manage assessment campaigns

**Nível:** atividade · **Código:** GOVTIC-5.2.2.5 · **Arquivo:** [`control-assessment-campaign.bpmn`](../../governance/process_reference/diagrams/control-assessment-campaign.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/control-assessment-campaign.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/control-assessment-campaign.png)

**Elementos:** 1 startEvent, 6 userTask, 1 serviceTask, 1 endEvent, 1 exclusiveGateway; 15 fluxos; 3 raias. Pool 2340 × 1398 px. Texto de 12 px ≈ 6.5 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 9 pares. `Flow_3` (XML L88) × `Flow_2` (XML L87); `Flow_3` (XML L88) × `Flow_4` (XML L89); `Flow_4` (XML L89) × `Flow_2` (XML L87); `Flow_4` (XML L89) × `Flow_6` (XML L91); `Flow_5` (XML L90) × `Flow_2` (XML L87); `Flow_5` (XML L90) × `Flow_8` (XML L93); e mais 3 pares no JSON.
- **Cruzamentos de fluxos sem junção:** 33 pares. `Flow_3` (XML L88) × `Flow_4` (XML L89); `Flow_3` (XML L88) × `Flow_5` (XML L90); `Flow_3` (XML L88) × `Flow_6` (XML L91); `Flow_3` (XML L88) × `Flow_7` (XML L92); `Flow_3` (XML L88) × `Flow_8` (XML L93); `Flow_3` (XML L88) × `Flow_9` (XML L94); e mais 27 pares no JSON.
- **Trechos coincidentes de fluxos:** 30 pares. `Flow_3` (XML L88) × `Flow_4` (XML L89); `Flow_3` (XML L88) × `Flow_5` (XML L90); `Flow_3` (XML L88) × `Flow_6` (XML L91); `Flow_3` (XML L88) × `Flow_7` (XML L92); `Flow_3` (XML L88) × `Flow_8` (XML L93); `Flow_4` (XML L89) × `Flow_5` (XML L90); e mais 24 pares no JSON.
- **Leitura visual:** Sete alternativas saem do mesmo gateway e voltam ao mesmo fim. É o detalhe mais congestionado, com 33 pares de fluxos cruzados e 9 alertas de passagem em caixas de rótulos.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_operation` (XML L75): Schedule recurring assessments, Start campaign, Reassign executor or reviewer, Remove an assessment, Close with open assessments, Cancel campaign, Scheduled work. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** O gateway Campaign operation? reúne comandos independentes de gestão. O detalhamento não é um ciclo de avaliação completo: documentar que cada instância corresponde a uma operação. Desdobrar cadastro, geração, encerramento e ocorrência periódica reduzirá ambiguidade.

**Leitura do caminho inicial:** Maintenance requested → Campaign operation? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-control-assessment-withdraw"></a>

### 234. control-assessment-withdraw — Withdraw a submitted assessment

**Nível:** atividade · **Código:** GOVTIC-5.2.2.6 · **Arquivo:** [`control-assessment-withdraw.bpmn`](../../governance/process_reference/diagrams/control-assessment-withdraw.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/control-assessment-withdraw.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/control-assessment-withdraw.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Withdraw a submitted assessment” no processo control-assessment. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Withdraw a submitted assessment → Activity completed.

<a id="diagram-audit-diligence"></a>

### 235. audit-diligence — Respond to audit diligences

**Nível:** processo · **Código:** GOVTIC-5.3.1 · **Arquivo:** [`audit-diligence.bpmn`](../../governance/process_reference/diagrams/audit-diligence.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/audit-diligence.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/audit-diligence.png)

**Elementos:** 2 startEvent, 6 callActivity, 1 exclusiveGateway, 1 endEvent; 10 fluxos; 4 raias. Pool 2340 × 1120 px. Texto de 12 px ≈ 6.5 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_3` (XML L80) × `Flow_5` (XML L82).
- **Trechos coincidentes de fluxos:** 4 pares. `Flow_2` (XML L79) × `Flow_5` (XML L82); `Flow_2` (XML L79) × `Flow_10` (XML L87); `Flow_5` (XML L82) × `Flow_6` (XML L83); `Flow_5` (XML L82) × `Flow_10` (XML L87).
- **Leitura visual:** A distribuição de quatro raias torna o fluxo previsível, mas cria grandes subidas e descidas; encurtar transferências.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_decision` (XML L49): Return, Approve. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 6 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `audit-diligence-register`, `audit-diligence-prepare`, `audit-diligence-review`, `audit-diligence-send`, `audit-diligence-close`, `audit-diligence-reassign`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 1; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Preparação, revisão/devolução, despacho, fechamento e reatribuição aparecem. A solicitação de auditoria externa é só um rótulo: se o escopo incluir a comunicação externa, representar o auditor como outro participante.

**Leitura do caminho inicial:** External audit request received → Register engagement and diligence → Prepare response and evidence → Review formal response → Response approved? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-audit-diligence-register"></a>

### 236. audit-diligence-register — Register engagement and diligence

**Nível:** atividade · **Código:** GOVTIC-5.3.1.1 · **Arquivo:** [`audit-diligence-register.bpmn`](../../governance/process_reference/diagrams/audit-diligence-register.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/audit-diligence-register.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/audit-diligence-register.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Register engagement and diligence” no processo audit-diligence. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Register engagement and diligence → Activity completed.

<a id="diagram-audit-diligence-prepare"></a>

### 237. audit-diligence-prepare — Prepare response and evidence

**Nível:** atividade · **Código:** GOVTIC-5.3.1.2 · **Arquivo:** [`audit-diligence-prepare.bpmn`](../../governance/process_reference/diagrams/audit-diligence-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/audit-diligence-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/audit-diligence-prepare.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Prepare response and evidence” no processo audit-diligence. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `deadline` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Prepare response and evidence → Activity completed.

<a id="diagram-audit-diligence-review"></a>

### 238. audit-diligence-review — Review formal response

**Nível:** atividade · **Código:** GOVTIC-5.3.1.3 · **Arquivo:** [`audit-diligence-review.bpmn`](../../governance/process_reference/diagrams/audit-diligence-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/audit-diligence-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/audit-diligence-review.png)

**Elementos:** 1 startEvent, 2 userTask, 1 exclusiveGateway, 1 endEvent; 5 fluxos; 2 raias. Pool 1290 × 560 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_2` (XML L45) × `Flow_5` (XML L48).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_result` (XML L34): Approved, Returned for correction. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Review formal response” no processo audit-diligence. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Submit the formal response → Review the response independently → Response decision? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-audit-diligence-send"></a>

### 239. audit-diligence-send — Record response dispatch

**Nível:** atividade · **Código:** GOVTIC-5.3.1.4 · **Arquivo:** [`audit-diligence-send.bpmn`](../../governance/process_reference/diagrams/audit-diligence-send.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/audit-diligence-send.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/audit-diligence-send.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record response dispatch” no processo audit-diligence. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Record response dispatch → Activity completed.

<a id="diagram-audit-diligence-close"></a>

### 240. audit-diligence-close — Handle diligence and engagement closure

**Nível:** atividade · **Código:** GOVTIC-5.3.1.5 · **Arquivo:** [`audit-diligence-close.bpmn`](../../governance/process_reference/diagrams/audit-diligence-close.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/audit-diligence-close.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/audit-diligence-close.png)

**Elementos:** 1 startEvent, 2 userTask, 1 exclusiveGateway, 1 endEvent; 5 fluxos; 1 raias. Pool 1290 × 280 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_3` (XML L44) × `Flow_4` (XML L45).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_ready` (XML L26): Requests or finding replies still open, All diligences closed and replies sent. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Handle diligence and engagement closure” no processo audit-diligence. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Close the answered diligence → Engagement ready to close? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-audit-diligence-reassign"></a>

### 241. audit-diligence-reassign — Reassign the diligence owner

**Nível:** atividade · **Código:** GOVTIC-5.3.1.6 · **Arquivo:** [`audit-diligence-reassign.bpmn`](../../governance/process_reference/diagrams/audit-diligence-reassign.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/audit-diligence-reassign.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/audit-diligence-reassign.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Reassign the diligence owner” no processo audit-diligence. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Diligence owner must change → Reassign the diligence owner → Diligence reassigned.

<a id="diagram-finding-response"></a>

### 242. finding-response — Coordinate findings and formal responses

**Nível:** processo · **Código:** GOVTIC-5.3.2 · **Arquivo:** [`finding-response.bpmn`](../../governance/process_reference/diagrams/finding-response.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/finding-response.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/finding-response.png)

**Elementos:** 1 startEvent, 7 callActivity, 3 exclusiveGateway, 1 endEvent; 14 fluxos; 6 raias. Pool 2760 × 1764 px. Texto de 12 px ≈ 5.4 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 5 pares. `Flow_3` (XML L100) × `Flow_14` (XML L111); `Flow_5` (XML L102) × `Flow_14` (XML L111); `Flow_6` (XML L103) × `Flow_8` (XML L105); `Flow_6` (XML L103) × `Flow_14` (XML L111); `Flow_8` (XML L105) × `Flow_14` (XML L111).
- **Trechos coincidentes de fluxos:** 3 pares. `Flow_2` (XML L99) × `Flow_14` (XML L111); `Flow_5` (XML L102) × `Flow_10` (XML L107); `Flow_8` (XML L105) × `Flow_9` (XML L106).
- **Leitura visual:** Seis raias em diagonal deixam muito vazio e afastam a verificação do ciclo corretivo; apresentar resposta formal e correção em subprocessos separados.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_external` (XML L49): Yes, No; assessment finding; `Gateway_decision` (XML L66): Return, Approve; `Gateway_verified` (XML L88): Verified, Not verified. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Decomposição:** 7 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `finding-response-record`, `finding-response-correct`, `finding-response-respond`, `finding-response-review`, `finding-response-send`, `finding-response-verify`, `finding-response-confirm`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 3. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Achado externo/interno, resposta formal, revisão, execução corretiva e verificação posterior estão explícitos. A espera por avaliação posterior é encapsulada em chamada de serviço; esclarecer o gatilho da verificação, evitando sugerir confirmação imediata.

**Leitura do caminho inicial:** Finding raised by an assessment or an audit report → Register finding, owner and risk links → Plan corrective actions → External audit finding? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-finding-response-record"></a>

### 243. finding-response-record — Register finding, owner and risk links

**Nível:** atividade · **Código:** GOVTIC-5.3.2.1 · **Arquivo:** [`finding-response-record.bpmn`](../../governance/process_reference/diagrams/finding-response-record.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/finding-response-record.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/finding-response-record.png)

**Elementos:** 1 startEvent, 2 exclusiveGateway, 1 serviceTask, 3 userTask, 1 endEvent; 9 fluxos; 3 raias. Pool 1920 × 948 px. Texto de 12 px ≈ 7.9 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 2 pares. `Flow_2` (XML L67) × `Flow_3` (XML L68); `Flow_3` (XML L68) × `Flow_4` (XML L69).
- **Trechos coincidentes de fluxos:** 2 pares. `Flow_2` (XML L67) × `Flow_3` (XML L68); `Flow_4` (XML L69) × `Flow_5` (XML L70).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_origin` (XML L28): Approved assessment with deficiency, External audit report; `Gateway_owned` (XML L44): No, Yes. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Gateway misto:** unir e dividir no mesmo gateway é permitido com direção unspecified/mixed. Separar merge e decisão pode melhorar a clareza; este lint não prova infração BPMN.
- **bpmnlint recomendado:** fake-join: 1; no-gateway-join-fork: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 4 operação(ões) de “Register finding, owner and risk links” no processo finding-response. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Finding source? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-finding-response-correct"></a>

### 244. finding-response-correct — Plan corrective actions

**Nível:** atividade · **Código:** GOVTIC-5.3.2.2 · **Arquivo:** [`finding-response-correct.bpmn`](../../governance/process_reference/diagrams/finding-response-correct.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/finding-response-correct.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/finding-response-correct.png)

**Elementos:** 1 startEvent, 3 userTask, 1 exclusiveGateway, 1 endEvent; 6 fluxos; 3 raias. Pool 1500 × 840 px. Texto de 12 px ≈ 10.1 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Trechos coincidentes de fluxos:** 2 pares. `Flow_3` (XML L54) × `Flow_4` (XML L55); `Flow_3` (XML L54) × `Flow_6` (XML L57).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_extend` (XML L31): No, Yes. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 3 operação(ões) de “Plan corrective actions” no processo finding-response. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Create corrective actions → Deadline extension needed? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-finding-response-respond"></a>

### 245. finding-response-respond — Prepare formal response

**Nível:** atividade · **Código:** GOVTIC-5.3.2.3 · **Arquivo:** [`finding-response-respond.bpmn`](../../governance/process_reference/diagrams/finding-response-respond.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/finding-response-respond.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/finding-response-respond.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Response owner`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Prepare formal response” no processo finding-response. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Prepare formal response → Activity completed.

<a id="diagram-finding-response-review"></a>

### 246. finding-response-review — Review response

**Nível:** atividade · **Código:** GOVTIC-5.3.2.4 · **Arquivo:** [`finding-response-review.bpmn`](../../governance/process_reference/diagrams/finding-response-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/finding-response-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/finding-response-review.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Review response” no processo finding-response. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `deadline` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Review response → Activity completed.

<a id="diagram-finding-response-send"></a>

### 247. finding-response-send — Record formal dispatch

**Nível:** atividade · **Código:** GOVTIC-5.3.2.5 · **Arquivo:** [`finding-response-send.bpmn`](../../governance/process_reference/diagrams/finding-response-send.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/finding-response-send.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/finding-response-send.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record formal dispatch” no processo finding-response. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Record formal dispatch → Activity completed.

<a id="diagram-finding-response-verify"></a>

### 248. finding-response-verify — Carry out corrective actions

**Nível:** atividade · **Código:** GOVTIC-5.3.2.6 · **Arquivo:** [`finding-response-verify.bpmn`](../../governance/process_reference/diagrams/finding-response-verify.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/finding-response-verify.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/finding-response-verify.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Carry out corrective actions” no processo finding-response. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Carry out corrective actions → Activity completed.

<a id="diagram-finding-response-confirm"></a>

### 249. finding-response-confirm — Verify the correction in a later assessment

**Nível:** atividade · **Código:** GOVTIC-5.3.2.7 · **Arquivo:** [`finding-response-confirm.bpmn`](../../governance/process_reference/diagrams/finding-response-confirm.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/finding-response-confirm.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/finding-response-confirm.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Verify the correction in a later assessment” no processo finding-response. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Verify the correction in a later assessment → Activity completed.

<a id="diagram-control-exception"></a>

### 250. control-exception — Decide control exceptions

**Nível:** processo · **Código:** GOVTIC-5.2.3 · **Arquivo:** [`control-exception.bpmn`](../../governance/process_reference/diagrams/control-exception.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/control-exception.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/control-exception.png)

**Elementos:** 3 startEvent, 6 callActivity, 2 exclusiveGateway, 4 endEvent; 13 fluxos; 3 raias. Pool 3390 × 840 px. Texto de 12 px ≈ 4.5 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 2 pares. `Flow_2` (XML L103) × `Flow_8` (XML L109); `Flow_5` (XML L106) × `Flow_8` (XML L109).
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_5` (XML L106) × `Flow_6` (XML L107).
- **Leitura visual:** Três caminhos independentes dividem as mesmas raias; manutenção e encerramento competem com a análise da exceção.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_outcome` (XML L51): Approved, Rejected with reason; `Gateway_renew` (XML L66): Renewal requested, Validity ends. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Gatilho temporal incompleto:** `Event_expire_start` (XML L89) “Daily schedule”. Está como startEvent none, sem timerEventDefinition. O texto declara periodicidade, mas a notação não a representa; usar início timer com timeCycle, ou declarar que o agendador é externo ao escopo.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 6 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `control-exception-prepare`, `control-exception-assess`, `control-exception-decide`, `control-exception-monitor`, `control-exception-close`, `control-exception-expire`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 1; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Aprovação/rejeição, acompanhamento, renovação, retirada/revogação e expiração aparecem. Expiração diária usa evento none, e a validade termina apenas por rótulo; falta representar o vencimento como gatilho temporal se essa for a intenção.

**Leitura do caminho inicial:** Exception request prepared → Record exception request → Check mandatory requirement boundary → Record exception decision → Exception decision? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-control-exception-prepare"></a>

### 251. control-exception-prepare — Record exception request

**Nível:** atividade · **Código:** GOVTIC-5.2.3.1 · **Arquivo:** [`control-exception-prepare.bpmn`](../../governance/process_reference/diagrams/control-exception-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/control-exception-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/control-exception-prepare.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record exception request” no processo control-exception. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Record exception request → Activity completed.

<a id="diagram-control-exception-assess"></a>

### 252. control-exception-assess — Check mandatory requirement boundary

**Nível:** atividade · **Código:** GOVTIC-5.2.3.2 · **Arquivo:** [`control-exception-assess.bpmn`](../../governance/process_reference/diagrams/control-exception-assess.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/control-exception-assess.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/control-exception-assess.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Check mandatory requirement boundary” no processo control-exception. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval`, `reject` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Check mandatory requirement boundary → Activity completed.

<a id="diagram-control-exception-decide"></a>

### 253. control-exception-decide — Record exception decision

**Nível:** atividade · **Código:** GOVTIC-5.2.3.3 · **Arquivo:** [`control-exception-decide.bpmn`](../../governance/process_reference/diagrams/control-exception-decide.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/control-exception-decide.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/control-exception-decide.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record exception decision” no processo control-exception. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval`, `reject` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Record exception decision → Activity completed.

<a id="diagram-control-exception-monitor"></a>

### 254. control-exception-monitor — Follow an approved exception

**Nível:** atividade · **Código:** GOVTIC-5.2.3.4 · **Arquivo:** [`control-exception-monitor.bpmn`](../../governance/process_reference/diagrams/control-exception-monitor.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/control-exception-monitor.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/control-exception-monitor.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Follow an approved exception” no processo control-exception. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `expire` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Follow an approved exception → Activity completed.

<a id="diagram-control-exception-close"></a>

### 255. control-exception-close — Withdraw or revoke a control exception

**Nível:** atividade · **Código:** GOVTIC-5.2.3.5 · **Arquivo:** [`control-exception-close.bpmn`](../../governance/process_reference/diagrams/control-exception-close.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/control-exception-close.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/control-exception-close.png)

**Elementos:** 2 userTask, 1 startEvent, 1 endEvent, 1 exclusiveGateway; 5 fluxos; 4 raias. Pool 1290 × 1120 px. Texto de 12 px ≈ 8.4 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Cruzamentos de fluxos sem junção:** 2 pares. `Flow_2` (XML L49) × `Flow_3` (XML L50); `Flow_3` (XML L50) × `Flow_4` (XML L51).
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_2` (XML L49) × `Flow_3` (XML L50).
- **Raias sem trabalho operacional:** `Program manager`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_state` (XML L42): Requested, Approved. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Withdraw or revoke a control exception” no processo control-exception. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Exception withdrawal or revocation requested → Current exception state? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-control-exception-expire"></a>

### 256. control-exception-expire — Expire exceptions and send reminders

**Nível:** atividade · **Código:** GOVTIC-5.2.3.6 · **Arquivo:** [`control-exception-expire.bpmn`](../../governance/process_reference/diagrams/control-exception-expire.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/control-exception-expire.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/control-exception-expire.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Expire exceptions and send reminders” no processo control-exception. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Expire exceptions and send reminders → Activity completed.

<a id="diagram-compliance-reports"></a>

### 257. compliance-reports — Generate assurance and risk reports

**Nível:** processo · **Código:** GOVTIC-5.2.4 · **Arquivo:** [`compliance-reports.bpmn`](../../governance/process_reference/diagrams/compliance-reports.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/compliance-reports.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/compliance-reports.png)

**Elementos:** 5 startEvent, 11 callActivity, 3 exclusiveGateway, 2 endEvent; 23 fluxos; 8 raias. Pool 4650 × 2816 px. Texto de 12 px ≈ 3.3 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_4` (XML L159) × `Flow_8` (XML L163).
- **Cruzamentos de fluxos sem junção:** 12 pares. `Flow_3` (XML L158) × `Flow_4` (XML L159); `Flow_3` (XML L158) × `Flow_7` (XML L162); `Flow_3` (XML L158) × `Flow_19` (XML L174); `Flow_3` (XML L158) × `Flow_21` (XML L176); `Flow_4` (XML L159) × `Flow_7` (XML L162); `Flow_4` (XML L159) × `Flow_21` (XML L176); e mais 6 pares no JSON.
- **Trechos coincidentes de fluxos:** 13 pares. `Flow_3` (XML L158) × `Flow_4` (XML L159); `Flow_3` (XML L158) × `Flow_17` (XML L172); `Flow_3` (XML L158) × `Flow_21` (XML L176); `Flow_4` (XML L159) × `Flow_8` (XML L163); `Flow_5` (XML L160) × `Flow_19` (XML L174); `Flow_7` (XML L162) × `Flow_8` (XML L163); e mais 7 pares no JSON.
- **Leitura visual:** Oito raias e cinco entradas sobrecarregam a prancha; separar ciclo editorial, job de geração e correspondência.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_kind` (XML L57): Yes, Compliance export or approved RTA; `Gateway_decision` (XML L76): Return, Validate; `Gateway_result` (XML L95): Yes, Failed; attempts remain, Failed; attempts exhausted. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Gatilho temporal incompleto:** `Event_schedule_start` (XML L116) “Daily schedule”. Está como startEvent none, sem timerEventDefinition. O texto declara periodicidade, mas a notação não a representa; usar início timer com timeCycle, ou declarar que o agendador é externo ao escopo.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 11 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `compliance-reports-request`, `compliance-reports-submit`, `compliance-reports-review`, `compliance-reports-queue`, `compliance-reports-generate`, `compliance-reports-retry`, `compliance-reports-download`, `compliance-reports-schedule`, `compliance-reports-reassign`, `compliance-reports-revise`, `compliance-reports-correspond`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 5; single-blank-start-event: 1; superfluous-label: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Revisão, geração, falha/tentativa, download, periodicidade, reatribuição, nova versão e correspondência aparecem. Tipar a programação diária e definir como a geração assíncrona notifica sua conclusão, caso o hand-off do worker seja parte do escopo.

**Leitura do caminho inicial:** Authorized reporting request → Request report → Periodic GRC report? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-compliance-reports-request"></a>

### 258. compliance-reports-request — Request report

**Nível:** atividade · **Código:** GOVTIC-5.2.4.1 · **Arquivo:** [`compliance-reports-request.bpmn`](../../governance/process_reference/diagrams/compliance-reports-request.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/compliance-reports-request.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/compliance-reports-request.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Request report” no processo compliance-reports. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Request report → Activity completed.

<a id="diagram-compliance-reports-queue"></a>

### 259. compliance-reports-queue — Queue report generation

**Nível:** atividade · **Código:** GOVTIC-5.2.4.2 · **Arquivo:** [`compliance-reports-queue.bpmn`](../../governance/process_reference/diagrams/compliance-reports-queue.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/compliance-reports-queue.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/compliance-reports-queue.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Queue report generation” no processo compliance-reports. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Queue report generation → Activity completed.

<a id="diagram-compliance-reports-generate"></a>

### 260. compliance-reports-generate — Generate scoped artifact

**Nível:** atividade · **Código:** GOVTIC-5.2.4.3 · **Arquivo:** [`compliance-reports-generate.bpmn`](../../governance/process_reference/diagrams/compliance-reports-generate.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/compliance-reports-generate.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/compliance-reports-generate.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Generate scoped artifact” no processo compliance-reports. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `automatically` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Generate scoped artifact → Activity completed.

<a id="diagram-compliance-reports-retry"></a>

### 261. compliance-reports-retry — Handle failed generation

**Nível:** atividade · **Código:** GOVTIC-5.2.4.4 · **Arquivo:** [`compliance-reports-retry.bpmn`](../../governance/process_reference/diagrams/compliance-reports-retry.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/compliance-reports-retry.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/compliance-reports-retry.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Handle failed generation” no processo compliance-reports. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Handle failed generation → Activity completed.

<a id="diagram-compliance-reports-download"></a>

### 262. compliance-reports-download — Access completed report

**Nível:** atividade · **Código:** GOVTIC-5.2.4.5 · **Arquivo:** [`compliance-reports-download.bpmn`](../../governance/process_reference/diagrams/compliance-reports-download.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/compliance-reports-download.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/compliance-reports-download.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Access completed report” no processo compliance-reports. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Access completed report → Activity completed.

<a id="diagram-compliance-reports-submit"></a>

### 263. compliance-reports-submit — Submit report snapshot

**Nível:** atividade · **Código:** GOVTIC-5.2.4.6 · **Arquivo:** [`compliance-reports-submit.bpmn`](../../governance/process_reference/diagrams/compliance-reports-submit.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/compliance-reports-submit.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/compliance-reports-submit.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Submit report snapshot” no processo compliance-reports. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Submit report snapshot → Activity completed.

<a id="diagram-compliance-reports-review"></a>

### 264. compliance-reports-review — Review report snapshot

**Nível:** atividade · **Código:** GOVTIC-5.2.4.7 · **Arquivo:** [`compliance-reports-review.bpmn`](../../governance/process_reference/diagrams/compliance-reports-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/compliance-reports-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/compliance-reports-review.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Review report snapshot” no processo compliance-reports. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `return` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Review report snapshot → Activity completed.

<a id="diagram-compliance-reports-schedule"></a>

### 265. compliance-reports-schedule — Create due periodic report drafts

**Nível:** atividade · **Código:** GOVTIC-5.2.4.8 · **Arquivo:** [`compliance-reports-schedule.bpmn`](../../governance/process_reference/diagrams/compliance-reports-schedule.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/compliance-reports-schedule.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/compliance-reports-schedule.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Gatilho temporal incompleto:** `Event_start` (XML L15) “Daily schedule”. Está como startEvent none, sem timerEventDefinition. O texto declara periodicidade, mas a notação não a representa; usar início timer com timeCycle, ou declarar que o agendador é externo ao escopo.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Create due periodic report drafts” no processo compliance-reports. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Daily schedule → Create due periodic report drafts → Maintenance completed.

<a id="diagram-compliance-reports-reassign"></a>

### 266. compliance-reports-reassign — Reassign the report reviewer

**Nível:** atividade · **Código:** GOVTIC-5.2.4.9 · **Arquivo:** [`compliance-reports-reassign.bpmn`](../../governance/process_reference/diagrams/compliance-reports-reassign.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/compliance-reports-reassign.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/compliance-reports-reassign.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Reassign the report reviewer” no processo compliance-reports. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Reassign the report reviewer → Activity completed.

<a id="diagram-compliance-reports-revise"></a>

### 267. compliance-reports-revise — Create a new report version

**Nível:** atividade · **Código:** GOVTIC-5.2.4.10 · **Arquivo:** [`compliance-reports-revise.bpmn`](../../governance/process_reference/diagrams/compliance-reports-revise.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/compliance-reports-revise.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/compliance-reports-revise.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Create a new report version” no processo compliance-reports. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Create a new report version → Activity completed.

<a id="diagram-compliance-reports-correspond"></a>

### 268. compliance-reports-correspond — Record correspondence with the authority

**Nível:** atividade · **Código:** GOVTIC-5.2.4.11 · **Arquivo:** [`compliance-reports-correspond.bpmn`](../../governance/process_reference/diagrams/compliance-reports-correspond.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/compliance-reports-correspond.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/compliance-reports-correspond.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record correspondence with the authority” no processo compliance-reports. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Record correspondence with the authority → Activity completed.

<a id="diagram-continuity-plans"></a>

### 269. continuity-plans — Approve continuity plans

**Nível:** processo · **Código:** GOVTIC-5.4.1 · **Arquivo:** [`continuity-plans.bpmn`](../../governance/process_reference/diagrams/continuity-plans.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/continuity-plans.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/continuity-plans.png)

**Elementos:** 4 startEvent, 7 callActivity, 1 exclusiveGateway, 2 endEvent; 13 fluxos; 5 raias. Pool 3180 × 1400 px. Texto de 12 px ≈ 4.8 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_13` (XML L114) × `Flow_5` (XML L106).
- **Cruzamentos de fluxos sem junção:** 2 pares. `Flow_3` (XML L104) × `Flow_5` (XML L106); `Flow_5` (XML L106) × `Flow_13` (XML L114).
- **Trechos coincidentes de fluxos:** 3 pares. `Flow_3` (XML L104) × `Flow_13` (XML L114); `Flow_5` (XML L106) × `Flow_6` (XML L107); `Flow_5` (XML L106) × `Flow_11` (XML L112).
- **Leitura visual:** Cinco raias e múltiplas entradas dispersam o ciclo de revisão; mover aposentadoria e reatribuição para cenários próprios.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_decision` (XML L56): Return with reason, Approve. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 7 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `continuity-plans-prepare`, `continuity-plans-submit`, `continuity-plans-review`, `continuity-plans-freeze`, `continuity-plans-retire`, `continuity-plans-flag`, `continuity-plans-reassign`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 2; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Aprovação/devolução, aposentadoria, necessidade de nova revisão e reatribuição estão explícitos. O evento Approved plan edited or exercise fell short requer correlação com a versão do plano; o texto sozinho não a formaliza.

**Leitura do caminho inicial:** Continuity plan created or revised → Prepare recovery arrangements → Submit plan for review → Review continuity plan → Approve or return? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-continuity-plans-prepare"></a>

### 270. continuity-plans-prepare — Prepare recovery arrangements

**Nível:** atividade · **Código:** GOVTIC-5.4.1.1 · **Arquivo:** [`continuity-plans-prepare.bpmn`](../../governance/process_reference/diagrams/continuity-plans-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/continuity-plans-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/continuity-plans-prepare.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Prepare recovery arrangements” no processo continuity-plans. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Prepare recovery arrangements → Activity completed.

<a id="diagram-continuity-plans-submit"></a>

### 271. continuity-plans-submit — Submit plan for review

**Nível:** atividade · **Código:** GOVTIC-5.4.1.2 · **Arquivo:** [`continuity-plans-submit.bpmn`](../../governance/process_reference/diagrams/continuity-plans-submit.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/continuity-plans-submit.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/continuity-plans-submit.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Submit plan for review” no processo continuity-plans. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `independent` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Submit plan for review → Activity completed.

<a id="diagram-continuity-plans-review"></a>

### 272. continuity-plans-review — Review continuity plan

**Nível:** atividade · **Código:** GOVTIC-5.4.1.3 · **Arquivo:** [`continuity-plans-review.bpmn`](../../governance/process_reference/diagrams/continuity-plans-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/continuity-plans-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/continuity-plans-review.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Review continuity plan” no processo continuity-plans. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Review continuity plan → Activity completed.

<a id="diagram-continuity-plans-freeze"></a>

### 273. continuity-plans-freeze — Record approved plan

**Nível:** atividade · **Código:** GOVTIC-5.4.1.4 · **Arquivo:** [`continuity-plans-freeze.bpmn`](../../governance/process_reference/diagrams/continuity-plans-freeze.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/continuity-plans-freeze.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/continuity-plans-freeze.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record approved plan” no processo continuity-plans. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Record approved plan → Activity completed.

<a id="diagram-continuity-plans-retire"></a>

### 274. continuity-plans-retire — Retire a continuity plan

**Nível:** atividade · **Código:** GOVTIC-5.4.1.5 · **Arquivo:** [`continuity-plans-retire.bpmn`](../../governance/process_reference/diagrams/continuity-plans-retire.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/continuity-plans-retire.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/continuity-plans-retire.png)

**Elementos:** 1 userTask, 1 startEvent, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Retire a continuity plan” no processo continuity-plans. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancel` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Plan retirement requested → Retire the continuity plan → Retired continuity plan.

<a id="diagram-continuity-plans-flag"></a>

### 275. continuity-plans-flag — Require renewed plan review

**Nível:** atividade · **Código:** GOVTIC-5.4.1.6 · **Arquivo:** [`continuity-plans-flag.bpmn`](../../governance/process_reference/diagrams/continuity-plans-flag.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/continuity-plans-flag.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/continuity-plans-flag.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Require renewed plan review” no processo continuity-plans. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Require renewed plan review → Activity completed.

<a id="diagram-continuity-plans-reassign"></a>

### 276. continuity-plans-reassign — Reassign the plan reviewer

**Nível:** atividade · **Código:** GOVTIC-5.4.1.7 · **Arquivo:** [`continuity-plans-reassign.bpmn`](../../governance/process_reference/diagrams/continuity-plans-reassign.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/continuity-plans-reassign.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/continuity-plans-reassign.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Reassign the plan reviewer” no processo continuity-plans. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Reassign the plan reviewer → Activity completed.

<a id="diagram-continuity-exercises"></a>

### 277. continuity-exercises — Execute and evaluate continuity exercises

**Nível:** processo · **Código:** GOVTIC-5.4.2 · **Arquivo:** [`continuity-exercises.bpmn`](../../governance/process_reference/diagrams/continuity-exercises.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/continuity-exercises.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/continuity-exercises.png)

**Elementos:** 1 startEvent, 6 callActivity, 3 exclusiveGateway, 2 endEvent; 13 fluxos; 3 raias. Pool 2760 × 948 px. Texto de 12 px ≈ 5.5 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 2 pares. `Flow_3` (XML L92) × `Flow_4` (XML L93); `Flow_7` (XML L96) × `Flow_10` (XML L99).
- **Trechos coincidentes de fluxos:** 2 pares. `Flow_3` (XML L92) × `Flow_4` (XML L93); `Flow_6` (XML L95) × `Flow_10` (XML L99).
- **Leitura visual:** O desvio longo de cancelamento atravessa toda a prancha; aproximar o fim cancelado da decisão de prosseguir.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_held` (XML L37): Held, Cancelled; `Gateway_covered` (XML L68): Yes, No; result refused; `Gateway_targets` (XML L74): Success, Partial or failed. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Decomposição:** 6 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `continuity-exercises-prepare`, `continuity-exercises-cancel`, `continuity-exercises-execute`, `continuity-exercises-complete`, `continuity-exercises-authorize`, `continuity-exercises-deviation`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 2. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Cancelamento, execução, registro do resultado, cobertura de planejamento e abertura de melhoria aparecem. O gateway Exercise held? precede Carry out the exercise: trocar a pergunta para Proceed or cancel?, ou mover a constatação de realização para depois da execução.

**Leitura do caminho inicial:** Recovery exercise scheduled → Plan the exercise → Exercise held? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-continuity-exercises-prepare"></a>

### 278. continuity-exercises-prepare — Plan the exercise

**Nível:** atividade · **Código:** GOVTIC-5.4.2.1 · **Arquivo:** [`continuity-exercises-prepare.bpmn`](../../governance/process_reference/diagrams/continuity-exercises-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/continuity-exercises-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/continuity-exercises-prepare.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Plan the exercise” no processo continuity-exercises. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Plan the exercise → Activity completed.

<a id="diagram-continuity-exercises-authorize"></a>

### 279. continuity-exercises-authorize — Check planning coverage

**Nível:** atividade · **Código:** GOVTIC-5.4.2.2 · **Arquivo:** [`continuity-exercises-authorize.bpmn`](../../governance/process_reference/diagrams/continuity-exercises-authorize.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/continuity-exercises-authorize.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/continuity-exercises-authorize.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Check planning coverage” no processo continuity-exercises. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Check planning coverage → Activity completed.

<a id="diagram-continuity-exercises-execute"></a>

### 280. continuity-exercises-execute — Carry out the exercise

**Nível:** atividade · **Código:** GOVTIC-5.4.2.3 · **Arquivo:** [`continuity-exercises-execute.bpmn`](../../governance/process_reference/diagrams/continuity-exercises-execute.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/continuity-exercises-execute.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/continuity-exercises-execute.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Carry out the exercise” no processo continuity-exercises. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Carry out the exercise → Activity completed.

<a id="diagram-continuity-exercises-deviation"></a>

### 281. continuity-exercises-deviation — Open deviation improvement

**Nível:** atividade · **Código:** GOVTIC-5.4.2.4 · **Arquivo:** [`continuity-exercises-deviation.bpmn`](../../governance/process_reference/diagrams/continuity-exercises-deviation.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/continuity-exercises-deviation.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/continuity-exercises-deviation.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Continuity owner`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Open deviation improvement” no processo continuity-exercises. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `deadline` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Open deviation improvement → Activity completed.

<a id="diagram-continuity-exercises-complete"></a>

### 282. continuity-exercises-complete — Record the exercise result

**Nível:** atividade · **Código:** GOVTIC-5.4.2.5 · **Arquivo:** [`continuity-exercises-complete.bpmn`](../../governance/process_reference/diagrams/continuity-exercises-complete.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/continuity-exercises-complete.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/continuity-exercises-complete.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record the exercise result” no processo continuity-exercises. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `deadline` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Record the exercise result → Activity completed.

<a id="diagram-continuity-exercises-cancel"></a>

### 283. continuity-exercises-cancel — Cancel the exercise

**Nível:** atividade · **Código:** GOVTIC-5.4.2.6 · **Arquivo:** [`continuity-exercises-cancel.bpmn`](../../governance/process_reference/diagrams/continuity-exercises-cancel.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/continuity-exercises-cancel.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/continuity-exercises-cancel.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Cancel the exercise” no processo continuity-exercises. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancel` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Cancel the exercise → Activity completed.

<a id="diagram-measurement-approval"></a>

### 284. measurement-approval — Record and approve indicator measurements

**Nível:** processo · **Código:** GOVTIC-6.1.1 · **Arquivo:** [`measurement-approval.bpmn`](../../governance/process_reference/diagrams/measurement-approval.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/measurement-approval.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/measurement-approval.png)

**Elementos:** 1 startEvent, 6 callActivity, 2 exclusiveGateway, 2 endEvent; 12 fluxos; 4 raias. Pool 2550 × 1120 px. Texto de 12 px ≈ 6.0 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 6 pares. `Flow_4` (XML L89) × `Flow_8` (XML L93); `Flow_6` (XML L91) × `Flow_8` (XML L93); `Flow_8` (XML L93) × `Flow_11` (XML L96); `Flow_9` (XML L94) × `Flow_10` (XML L95); `Flow_9` (XML L94) × `Flow_11` (XML L96); `Flow_10` (XML L95) × `Flow_11` (XML L96).
- **Trechos coincidentes de fluxos:** 4 pares. `Flow_6` (XML L91) × `Flow_11` (XML L96); `Flow_8` (XML L93) × `Flow_9` (XML L94); `Flow_8` (XML L93) × `Flow_10` (XML L95); `Flow_9` (XML L94) × `Flow_10` (XML L95).
- **Leitura visual:** A reatribuição fica em quarta raia longe da revisão; compactar o ciclo normal e destacar as duas saídas terminais.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_ready` (XML L39): Submit, Discard; `Gateway_decision` (XML L65): Return with reason, Approve, Reassign reviewer. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Decomposição:** 6 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `measurement-approval-prepare`, `measurement-approval-discard`, `measurement-approval-submit`, `measurement-approval-review`, `measurement-approval-reassign`, `measurement-approval-freeze`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 2. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Descarte, submissão, devolução, aprovação e reatribuição estão representados. A revisão atômica no detalhe é coerente com o gateway de resultado no processo pai.

**Leitura do caminho inicial:** Individual indicator measurement due → Define indicator and record value → Submit or discard? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-measurement-approval-prepare"></a>

### 285. measurement-approval-prepare — Define indicator and record value

**Nível:** atividade · **Código:** GOVTIC-6.1.1.1 · **Arquivo:** [`measurement-approval-prepare.bpmn`](../../governance/process_reference/diagrams/measurement-approval-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/measurement-approval-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/measurement-approval-prepare.png)

**Elementos:** 1 startEvent, 2 userTask, 1 endEvent; 3 fluxos; 1 raias. Pool 1080 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Define indicator and record value” no processo measurement-approval. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Define indicator and institutional target → Record period measurement → Activity completed.

<a id="diagram-measurement-approval-submit"></a>

### 286. measurement-approval-submit — Submit measurement

**Nível:** atividade · **Código:** GOVTIC-6.1.1.2 · **Arquivo:** [`measurement-approval-submit.bpmn`](../../governance/process_reference/diagrams/measurement-approval-submit.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/measurement-approval-submit.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/measurement-approval-submit.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Submit measurement” no processo measurement-approval. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `independent` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Submit measurement → Activity completed.

<a id="diagram-measurement-approval-review"></a>

### 287. measurement-approval-review — Review value and evidence

**Nível:** atividade · **Código:** GOVTIC-6.1.1.3 · **Arquivo:** [`measurement-approval-review.bpmn`](../../governance/process_reference/diagrams/measurement-approval-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/measurement-approval-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/measurement-approval-review.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Review value and evidence” no processo measurement-approval. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Review value and evidence → Activity completed.

<a id="diagram-measurement-approval-freeze"></a>

### 288. measurement-approval-freeze — Freeze approved measurement

**Nível:** atividade · **Código:** GOVTIC-6.1.1.4 · **Arquivo:** [`measurement-approval-freeze.bpmn`](../../governance/process_reference/diagrams/measurement-approval-freeze.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/measurement-approval-freeze.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/measurement-approval-freeze.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Freeze approved measurement” no processo measurement-approval. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Freeze approved measurement → Activity completed.

<a id="diagram-measurement-approval-reassign"></a>

### 289. measurement-approval-reassign — Reassign measurement reviewer

**Nível:** atividade · **Código:** GOVTIC-6.1.1.5 · **Arquivo:** [`measurement-approval-reassign.bpmn`](../../governance/process_reference/diagrams/measurement-approval-reassign.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/measurement-approval-reassign.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/measurement-approval-reassign.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Reassign measurement reviewer” no processo measurement-approval. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Reassign measurement reviewer → Activity completed.

<a id="diagram-measurement-approval-discard"></a>

### 290. measurement-approval-discard — Discard draft or returned measurement

**Nível:** atividade · **Código:** GOVTIC-6.1.1.6 · **Arquivo:** [`measurement-approval-discard.bpmn`](../../governance/process_reference/diagrams/measurement-approval-discard.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/measurement-approval-discard.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/measurement-approval-discard.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Discard draft or returned measurement” no processo measurement-approval. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Discard draft or returned measurement → Activity completed.

<a id="diagram-planning-monitoring"></a>

### 291. planning-monitoring — Approve planning monitoring and management reviews

**Nível:** processo · **Código:** GOVTIC-6.1.2 · **Arquivo:** [`planning-monitoring.bpmn`](../../governance/process_reference/diagrams/planning-monitoring.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/planning-monitoring.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/planning-monitoring.png)

**Elementos:** 3 startEvent, 9 callActivity, 2 exclusiveGateway, 3 endEvent; 17 fluxos; 6 raias. Pool 3810 × 1680 px. Texto de 12 px ≈ 4.0 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 4 pares. `Flow_2` (XML L125) × `Flow_6` (XML L129); `Flow_6` (XML L129) × `Flow_9` (XML L132); `Flow_7` (XML L130) × `Flow_9` (XML L132); `Flow_8` (XML L131) × `Flow_9` (XML L132).
- **Trechos coincidentes de fluxos:** 5 pares. `Flow_4` (XML L127) × `Flow_9` (XML L132); `Flow_6` (XML L129) × `Flow_7` (XML L130); `Flow_6` (XML L129) × `Flow_8` (XML L131); `Flow_7` (XML L130) × `Flow_8` (XML L131); `Flow_12` (XML L135) × `Flow_13` (XML L136).
- **Leitura visual:** Seis raias e vários circuitos administrativos diminuem a visão geral. Manter monitoramento e decisão juntos, com manutenção em prancha separada.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_decision` (XML L65): Return with reason, Approve, Reassign recorder; `Gateway_improvements` (XML L82): Yes, No. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 9 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `planning-monitoring-prepare`, `planning-monitoring-improve`, `planning-monitoring-submit`, `planning-monitoring-review`, `planning-monitoring-reassign`, `planning-monitoring-freeze`, `planning-monitoring-verify`, `planning-monitoring-cancel`, `planning-monitoring-alerts`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 3; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Análise, melhorias, decisão, preservação, verificação, cancelamento por nova versão e alertas aparecem. Os eventos de manutenção e de nova versão precisam declarar seu significado e correlação.

**Leitura do caminho inicial:** Planning monitoring period opens → Record progress and evidence → Analyze results and register improvements → Consolidate monitoring period → Record management decision → Deliberation outcome? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-planning-monitoring-prepare"></a>

### 292. planning-monitoring-prepare — Record progress and evidence

**Nível:** atividade · **Código:** GOVTIC-6.1.2.1 · **Arquivo:** [`planning-monitoring-prepare.bpmn`](../../governance/process_reference/diagrams/planning-monitoring-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/planning-monitoring-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/planning-monitoring-prepare.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record progress and evidence” no processo planning-monitoring. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Record progress and evidence → Activity completed.

<a id="diagram-planning-monitoring-submit"></a>

### 293. planning-monitoring-submit — Consolidate monitoring period

**Nível:** atividade · **Código:** GOVTIC-6.1.2.2 · **Arquivo:** [`planning-monitoring-submit.bpmn`](../../governance/process_reference/diagrams/planning-monitoring-submit.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/planning-monitoring-submit.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/planning-monitoring-submit.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Planning manager`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Consolidate monitoring period” no processo planning-monitoring. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Consolidate monitoring period → Activity completed.

<a id="diagram-planning-monitoring-review"></a>

### 294. planning-monitoring-review — Record management decision

**Nível:** atividade · **Código:** GOVTIC-6.1.2.3 · **Arquivo:** [`planning-monitoring-review.bpmn`](../../governance/process_reference/diagrams/planning-monitoring-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/planning-monitoring-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/planning-monitoring-review.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record management decision” no processo planning-monitoring. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval`, `return` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Record management decision → Activity completed.

<a id="diagram-planning-monitoring-freeze"></a>

### 295. planning-monitoring-freeze — Preserve official monitoring snapshot

**Nível:** atividade · **Código:** GOVTIC-6.1.2.4 · **Arquivo:** [`planning-monitoring-freeze.bpmn`](../../governance/process_reference/diagrams/planning-monitoring-freeze.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/planning-monitoring-freeze.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/planning-monitoring-freeze.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Preserve official monitoring snapshot” no processo planning-monitoring. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval`, `return`, `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Preserve official monitoring snapshot → Activity completed.

<a id="diagram-planning-monitoring-alerts"></a>

### 296. planning-monitoring-alerts — Monitor planning deadlines

**Nível:** atividade · **Código:** GOVTIC-6.1.2.5 · **Arquivo:** [`planning-monitoring-alerts.bpmn`](../../governance/process_reference/diagrams/planning-monitoring-alerts.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/planning-monitoring-alerts.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/planning-monitoring-alerts.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Monitor planning deadlines” no processo planning-monitoring. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Maintenance requested → Issue planning alerts → Maintenance completed.

<a id="diagram-planning-monitoring-improve"></a>

### 297. planning-monitoring-improve — Analyze results and register improvements

**Nível:** atividade · **Código:** GOVTIC-6.1.2.6 · **Arquivo:** [`planning-monitoring-improve.bpmn`](../../governance/process_reference/diagrams/planning-monitoring-improve.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/planning-monitoring-improve.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/planning-monitoring-improve.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Analyze results and register improvements” no processo planning-monitoring. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `deadline`, `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Analyze results and register improvements → Activity completed.

<a id="diagram-planning-monitoring-verify"></a>

### 298. planning-monitoring-verify — Verify improvement results

**Nível:** atividade · **Código:** GOVTIC-6.1.2.7 · **Arquivo:** [`planning-monitoring-verify.bpmn`](../../governance/process_reference/diagrams/planning-monitoring-verify.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/planning-monitoring-verify.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/planning-monitoring-verify.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Verify improvement results” no processo planning-monitoring. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Verify improvement results → Activity completed.

<a id="diagram-planning-monitoring-reassign"></a>

### 299. planning-monitoring-reassign — Replace decision recorder

**Nível:** atividade · **Código:** GOVTIC-6.1.2.8 · **Arquivo:** [`planning-monitoring-reassign.bpmn`](../../governance/process_reference/diagrams/planning-monitoring-reassign.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/planning-monitoring-reassign.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/planning-monitoring-reassign.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Replace decision recorder” no processo planning-monitoring. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Replace decision recorder → Activity completed.

<a id="diagram-planning-monitoring-cancel"></a>

### 300. planning-monitoring-cancel — Cancel periods of the superseded plan revision

**Nível:** atividade · **Código:** GOVTIC-6.1.2.9 · **Arquivo:** [`planning-monitoring-cancel.bpmn`](../../governance/process_reference/diagrams/planning-monitoring-cancel.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/planning-monitoring-cancel.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/planning-monitoring-cancel.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Cancel periods of the superseded plan revision” no processo planning-monitoring. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancelled`, `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Cancel periods of the superseded plan revision → Activity completed.

<a id="diagram-execution-authorization"></a>

### 301. execution-authorization — Decide urgent execution authorizations

**Nível:** processo · **Código:** GOVTIC-6.1.3 · **Arquivo:** [`execution-authorization.bpmn`](../../governance/process_reference/diagrams/execution-authorization.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/execution-authorization.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/execution-authorization.png)

**Elementos:** 3 startEvent, 6 callActivity, 1 exclusiveGateway, 4 endEvent; 11 fluxos; 4 raias. Pool 3180 × 1120 px. Texto de 12 px ≈ 4.8 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas; visão geral ilegível em 1280 px.
- **Leitura visual:** Três entradas dividem quatro raias; os controles automáticos ficam distantes da decisão.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_decision` (XML L46): No, Yes. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Gatilho temporal incompleto:** `Event_alerts_start` (XML L70) “Daily schedule”. Está como startEvent none, sem timerEventDefinition. O texto declara periodicidade, mas a notação não a representa; usar início timer com timeCycle, ou declarar que o agendador é externo ao escopo.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 6 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `execution-authorization-request`, `execution-authorization-decide`, `execution-authorization-execute`, `execution-authorization-regularize`, `execution-authorization-alerts`, `execution-authorization-discard`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Autorização/rejeição, verificação na execução, regularização, expiração diária e expiração por descarte aparecem. O desenho representa a decisão e acompanhamento, sem detalhar a execução do objeto autorizado; tornar esse limite explícito.

**Leitura do caminho inicial:** Urgent execution needs authorization → Request urgent authorization → Record authorization decision → Authorized? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-execution-authorization-request"></a>

### 302. execution-authorization-request — Request urgent authorization

**Nível:** atividade · **Código:** GOVTIC-6.1.3.1 · **Arquivo:** [`execution-authorization-request.bpmn`](../../governance/process_reference/diagrams/execution-authorization-request.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/execution-authorization-request.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/execution-authorization-request.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Action owner`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Request urgent authorization” no processo execution-authorization. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Request urgent authorization → Activity completed.

<a id="diagram-execution-authorization-decide"></a>

### 303. execution-authorization-decide — Record authorization decision

**Nível:** atividade · **Código:** GOVTIC-6.1.3.2 · **Arquivo:** [`execution-authorization-decide.bpmn`](../../governance/process_reference/diagrams/execution-authorization-decide.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/execution-authorization-decide.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/execution-authorization-decide.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record authorization decision” no processo execution-authorization. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `reject`, `rejected` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Record authorization decision → Activity completed.

<a id="diagram-execution-authorization-execute"></a>

### 304. execution-authorization-execute — Check authorization at execution

**Nível:** atividade · **Código:** GOVTIC-6.1.3.3 · **Arquivo:** [`execution-authorization-execute.bpmn`](../../governance/process_reference/diagrams/execution-authorization-execute.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/execution-authorization-execute.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/execution-authorization-execute.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Check authorization at execution” no processo execution-authorization. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Check authorization at execution → Activity completed.

<a id="diagram-execution-authorization-regularize"></a>

### 305. execution-authorization-regularize — Follow regularization

**Nível:** atividade · **Código:** GOVTIC-6.1.3.4 · **Arquivo:** [`execution-authorization-regularize.bpmn`](../../governance/process_reference/diagrams/execution-authorization-regularize.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/execution-authorization-regularize.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/execution-authorization-regularize.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Action owner`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Follow regularization” no processo execution-authorization. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Follow regularization → Activity completed.

<a id="diagram-execution-authorization-alerts"></a>

### 306. execution-authorization-alerts — Expire requests and alert regularization

**Nível:** atividade · **Código:** GOVTIC-6.1.3.5 · **Arquivo:** [`execution-authorization-alerts.bpmn`](../../governance/process_reference/diagrams/execution-authorization-alerts.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/execution-authorization-alerts.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/execution-authorization-alerts.png)

**Elementos:** 1 startEvent, 2 serviceTask, 1 endEvent; 3 fluxos; 1 raias. Pool 1080 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Expire requests and alert regularization” no processo execution-authorization. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Expire overdue pending requests → Alert overdue regularization → Activity completed.

<a id="diagram-execution-authorization-discard"></a>

### 307. execution-authorization-discard — Expire requests of a discarded draft

**Nível:** atividade · **Código:** GOVTIC-6.1.3.6 · **Arquivo:** [`execution-authorization-discard.bpmn`](../../governance/process_reference/diagrams/execution-authorization-discard.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/execution-authorization-discard.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/execution-authorization-discard.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Expire requests of a discarded draft” no processo execution-authorization. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Expire requests of a discarded draft → Activity completed.

<a id="diagram-process-improvement"></a>

### 308. process-improvement — Analyze, redesign and improve processes

**Nível:** processo · **Código:** GOVTIC-6.2.1 · **Arquivo:** [`process-improvement.bpmn`](../../governance/process_reference/diagrams/process-improvement.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/process-improvement.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/process-improvement.png)

**Elementos:** 2 startEvent, 7 exclusiveGateway, 11 callActivity, 3 endEvent; 28 fluxos; 4 raias. Pool 5070 × 2272 px. Texto de 12 px ≈ 3.0 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_2` (XML L167) × `Flow_7` (XML L172).
- **Cruzamentos de fluxos sem junção:** 4 pares. `Flow_4` (XML L169) × `Flow_6` (XML L171); `Flow_8` (XML L173) × `Flow_10` (XML L175); `Flow_8` (XML L173) × `Flow_14` (XML L179); `Flow_10` (XML L175) × `Flow_14` (XML L179).
- **Trechos coincidentes de fluxos:** 13 pares. `Flow_2` (XML L167) × `Flow_7` (XML L172); `Flow_2` (XML L167) × `Flow_10` (XML L175); `Flow_2` (XML L167) × `Flow_14` (XML L179); `Flow_6` (XML L171) × `Flow_7` (XML L172); `Flow_7` (XML L172) × `Flow_10` (XML L175); `Flow_7` (XML L172) × `Flow_14` (XML L179); e mais 7 pares no JSON.
- **Leitura visual:** Separar o ciclo de melhoria e as operações de suspensão; o fluxo principal e o ramo de pausa ocupam uma prancha muito larga.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_hasbaseline` (XML L45): Yes, No; `Gateway_baseline_decision` (XML L62): Return, Approve; `Gateway_design_decision` (XML L81): Return, Approve; `Gateway_implemented` (XML L92): Ready to adopt, Return to design, Baseline changed; `Gateway_followup` (XML L109): Reviewed, Yes; `Gateway_hold` (XML L130): Defer, Cancel; `Gateway_deferred` (XML L141): Resume, Cancel while deferred. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 11 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `process-improvement-analyze`, `process-improvement-baseline`, `process-improvement-design`, `process-improvement-approve`, `process-improvement-implement`, `process-improvement-adopt`, `process-improvement-measure`, `process-improvement-follow`, `process-improvement-defer`, `process-improvement-resume`, `process-improvement-cancel`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 5; single-blank-start-event: 1; superfluous-label: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** AS IS/TO BE, revisões, implementação, adoção, eficácia, seguimento, adiamento e cancelamento estão presentes. Event_hold_start é início independente: não suspende nem cancela o caminho principal. Activity_resume termina em Event_resumed sem voltar à etapa salva; representa uma operação administrativa, não a retomada do token do ciclo.

**Leitura do caminho inicial:** Improvement opportunity or approved deviation → Operational baseline exists? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-process-improvement-analyze"></a>

### 309. process-improvement-analyze — Analyze current process

**Nível:** atividade · **Código:** GOVTIC-6.2.1.1 · **Arquivo:** [`process-improvement-analyze.bpmn`](../../governance/process_reference/diagrams/process-improvement-analyze.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/process-improvement-analyze.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/process-improvement-analyze.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Process owner`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Analyze current process” no processo process-improvement. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `independent` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Analyze current process → Activity completed.

<a id="diagram-process-improvement-baseline"></a>

### 310. process-improvement-baseline — Review AS IS baseline

**Nível:** atividade · **Código:** GOVTIC-6.2.1.2 · **Arquivo:** [`process-improvement-baseline.bpmn`](../../governance/process_reference/diagrams/process-improvement-baseline.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/process-improvement-baseline.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/process-improvement-baseline.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Review AS IS baseline” no processo process-improvement. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Review AS IS baseline → Activity completed.

<a id="diagram-process-improvement-design"></a>

### 311. process-improvement-design — Design TO BE and delivery scope

**Nível:** atividade · **Código:** GOVTIC-6.2.1.3 · **Arquivo:** [`process-improvement-design.bpmn`](../../governance/process_reference/diagrams/process-improvement-design.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/process-improvement-design.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/process-improvement-design.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Process owner`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Design TO BE and delivery scope” no processo process-improvement. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `independent` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Design TO BE and delivery scope → Activity completed.

<a id="diagram-process-improvement-approve"></a>

### 312. process-improvement-approve — Review TO BE and scope

**Nível:** atividade · **Código:** GOVTIC-6.2.1.4 · **Arquivo:** [`process-improvement-approve.bpmn`](../../governance/process_reference/diagrams/process-improvement-approve.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/process-improvement-approve.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/process-improvement-approve.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Review TO BE and scope” no processo process-improvement. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Review TO BE and scope → Activity completed.

<a id="diagram-process-improvement-implement"></a>

### 313. process-improvement-implement — Implement and satisfy readiness

**Nível:** atividade · **Código:** GOVTIC-6.2.1.5 · **Arquivo:** [`process-improvement-implement.bpmn`](../../governance/process_reference/diagrams/process-improvement-implement.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/process-improvement-implement.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/process-improvement-implement.png)

**Elementos:** 1 startEvent, 2 userTask, 1 exclusiveGateway, 1 endEvent; 5 fluxos; 2 raias. Pool 1290 × 560 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_4` (XML L47) × `Flow_5` (XML L48).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_declined` (XML L28): Yes, No. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Implement and satisfy readiness” no processo process-improvement. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Implement and satisfy readiness → Declined referral to waive? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-process-improvement-adopt"></a>

### 314. process-improvement-adopt — Adopt implemented baseline

**Nível:** atividade · **Código:** GOVTIC-6.2.1.6 · **Arquivo:** [`process-improvement-adopt.bpmn`](../../governance/process_reference/diagrams/process-improvement-adopt.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/process-improvement-adopt.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/process-improvement-adopt.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Adopt implemented baseline” no processo process-improvement. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Adopt implemented baseline → Activity completed.

<a id="diagram-process-improvement-measure"></a>

### 315. process-improvement-measure — Verify effectiveness

**Nível:** atividade · **Código:** GOVTIC-6.2.1.7 · **Arquivo:** [`process-improvement-measure.bpmn`](../../governance/process_reference/diagrams/process-improvement-measure.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/process-improvement-measure.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/process-improvement-measure.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Verify effectiveness” no processo process-improvement. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `independent` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Verify effectiveness → Activity completed.

<a id="diagram-process-improvement-follow"></a>

### 316. process-improvement-follow — Start linked follow-up

**Nível:** atividade · **Código:** GOVTIC-6.2.1.8 · **Arquivo:** [`process-improvement-follow.bpmn`](../../governance/process_reference/diagrams/process-improvement-follow.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/process-improvement-follow.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/process-improvement-follow.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Process owner`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Start linked follow-up” no processo process-improvement. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancelled` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Start linked follow-up → Activity completed.

<a id="diagram-process-improvement-defer"></a>

### 317. process-improvement-defer — Defer improvement cycle

**Nível:** atividade · **Código:** GOVTIC-6.2.1.9 · **Arquivo:** [`process-improvement-defer.bpmn`](../../governance/process_reference/diagrams/process-improvement-defer.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/process-improvement-defer.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/process-improvement-defer.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Defer improvement cycle” no processo process-improvement. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `resume` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Defer improvement cycle → Activity completed.

<a id="diagram-process-improvement-resume"></a>

### 318. process-improvement-resume — Resume deferred cycle

**Nível:** atividade · **Código:** GOVTIC-6.2.1.10 · **Arquivo:** [`process-improvement-resume.bpmn`](../../governance/process_reference/diagrams/process-improvement-resume.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/process-improvement-resume.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/process-improvement-resume.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Leitura visual:** Uma operação humana legível, com espaço livre que pode ser reduzido.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Representa apenas o comando de retomar. O evento Activity completed não restitui, por si, o token à etapa anterior do ciclo pai; a retomada precisa de ligação semântica ao estágio salvo.
O texto de documentação menciona `resume` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Resume deferred cycle → Activity completed.

<a id="diagram-process-improvement-cancel"></a>

### 319. process-improvement-cancel — Cancel improvement cycle

**Nível:** atividade · **Código:** GOVTIC-6.2.1.11 · **Arquivo:** [`process-improvement-cancel.bpmn`](../../governance/process_reference/diagrams/process-improvement-cancel.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/process-improvement-cancel.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/process-improvement-cancel.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Cancel improvement cycle” no processo process-improvement. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `automatically`, `cancel` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Cancel improvement cycle → Activity completed.

<a id="diagram-service-improvement"></a>

### 320. service-improvement — Verify service improvements and capability

**Nível:** processo · **Código:** GOVTIC-6.2.2 · **Arquivo:** [`service-improvement.bpmn`](../../governance/process_reference/diagrams/service-improvement.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-improvement.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-improvement.png)

**Elementos:** 4 startEvent, 7 callActivity, 2 exclusiveGateway, 3 endEvent; 15 fluxos; 6 raias. Pool 3600 × 1680 px. Texto de 12 px ≈ 4.2 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_8` (XML L123) × `Flow_11` (XML L126).
- **Trechos coincidentes de fluxos:** 3 pares. `Flow_6` (XML L121) × `Flow_7` (XML L122); `Flow_6` (XML L121) × `Flow_11` (XML L126); `Flow_7` (XML L122) × `Flow_11` (XML L126).
- **Leitura visual:** Seis raias separam operações pequenas e levam a fonte reduzida; manter correção e verificação próximas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_task_needed` (XML L56): Yes, No; `Gateway_effective` (XML L80): Effective, Further improvement required. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Gatilho temporal incompleto:** `Event_overdue_start` (XML L103) “Daily schedule”. Está como startEvent none, sem timerEventDefinition. O texto declara periodicidade, mas a notação não a representa; usar início timer com timeCycle, ou declarar que o agendador é externo ao escopo.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Gateway misto:** unir e dividir no mesmo gateway é permitido com direção unspecified/mixed. Separar merge e decisão pode melhorar a clareza; este lint não prova infração BPMN.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 7 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `service-improvement-assess`, `service-improvement-open`, `service-improvement-assign`, `service-improvement-deliver`, `service-improvement-verify`, `service-improvement-follow`, `service-improvement-overdue`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 1; no-gateway-join-fork: 1; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Criação manual/automática, tarefa opcional, correção, verificação, retorno e alertas estão explícitos. O gatilho diário precisa de timer; o desvio monitorado precisa explicar se é condição, sinal ou chamada.

**Leitura do caminho inicial:** Service deviation or capability review → Record capability or improvement → Create linked task? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-service-improvement-assess"></a>

### 321. service-improvement-assess — Record capability or improvement

**Nível:** atividade · **Código:** GOVTIC-6.2.2.1 · **Arquivo:** [`service-improvement-assess.bpmn`](../../governance/process_reference/diagrams/service-improvement-assess.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-improvement-assess.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-improvement-assess.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Service manager`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record capability or improvement” no processo service-improvement. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Record capability or improvement → Activity completed.

<a id="diagram-service-improvement-assign"></a>

### 322. service-improvement-assign — Create improvement work

**Nível:** atividade · **Código:** GOVTIC-6.2.2.2 · **Arquivo:** [`service-improvement-assign.bpmn`](../../governance/process_reference/diagrams/service-improvement-assign.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-improvement-assign.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-improvement-assign.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Service manager`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Create improvement work” no processo service-improvement. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Create improvement work → Activity completed.

<a id="diagram-service-improvement-deliver"></a>

### 323. service-improvement-deliver — Carry out corrective work

**Nível:** atividade · **Código:** GOVTIC-6.2.2.3 · **Arquivo:** [`service-improvement-deliver.bpmn`](../../governance/process_reference/diagrams/service-improvement-deliver.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-improvement-deliver.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-improvement-deliver.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Carry out corrective work” no processo service-improvement. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `independent` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Carry out corrective work → Activity completed.

<a id="diagram-service-improvement-verify"></a>

### 324. service-improvement-verify — Verify effectiveness

**Nível:** atividade · **Código:** GOVTIC-6.2.2.4 · **Arquivo:** [`service-improvement-verify.bpmn`](../../governance/process_reference/diagrams/service-improvement-verify.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-improvement-verify.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-improvement-verify.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Verify effectiveness” no processo service-improvement. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Verify effectiveness → Activity completed.

<a id="diagram-service-improvement-follow"></a>

### 325. service-improvement-follow — Review remaining gaps

**Nível:** atividade · **Código:** GOVTIC-6.2.2.5 · **Arquivo:** [`service-improvement-follow.bpmn`](../../governance/process_reference/diagrams/service-improvement-follow.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-improvement-follow.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-improvement-follow.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Review remaining gaps” no processo service-improvement. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Review remaining gaps → Activity completed.

<a id="diagram-service-improvement-open"></a>

### 326. service-improvement-open — Open improvement from a monitored deviation

**Nível:** atividade · **Código:** GOVTIC-6.2.2.6 · **Arquivo:** [`service-improvement-open.bpmn`](../../governance/process_reference/diagrams/service-improvement-open.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-improvement-open.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-improvement-open.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Open improvement from a monitored deviation” no processo service-improvement. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Open improvement from a monitored deviation → Activity completed.

<a id="diagram-service-improvement-overdue"></a>

### 327. service-improvement-overdue — Alert overdue improvements

**Nível:** atividade · **Código:** GOVTIC-6.2.2.7 · **Arquivo:** [`service-improvement-overdue.bpmn`](../../governance/process_reference/diagrams/service-improvement-overdue.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/service-improvement-overdue.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/service-improvement-overdue.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Alert overdue improvements” no processo service-improvement. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Alert overdue improvements → Activity completed.

<a id="diagram-publication"></a>

### 328. publication — Publish institutional information

**Nível:** processo · **Código:** GOVTIC-7.1.1 · **Arquivo:** [`publication.bpmn`](../../governance/process_reference/diagrams/publication.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/publication.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/publication.png)

**Elementos:** 3 startEvent, 6 callActivity, 1 exclusiveGateway, 2 endEvent; 12 fluxos; 4 raias. Pool 2760 × 1120 px. Texto de 12 px ≈ 5.5 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 3 pares. `Flow_4` (XML L93) × `Flow_6` (XML L95); `Flow_6` (XML L95) × `Flow_9` (XML L98); `Flow_8` (XML L97) × `Flow_9` (XML L98).
- **Trechos coincidentes de fluxos:** 5 pares. `Flow_2` (XML L91) × `Flow_6` (XML L95); `Flow_4` (XML L93) × `Flow_9` (XML L98); `Flow_6` (XML L95) × `Flow_7` (XML L96); `Flow_6` (XML L95) × `Flow_8` (XML L97); `Flow_7` (XML L96) × `Flow_8` (XML L97).
- **Leitura visual:** Entradas de atualização e retirada quebram a ordem de leitura; separar publicação normal e manutenção de conteúdo publicado.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_decision` (XML L52): Return with reason, Approve, Reassign publisher. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 6 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `publication-prepare`, `publication-submit`, `publication-review`, `publication-publish`, `publication-withdraw`, `publication-reassign`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 2; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Preparação, revisão/devolução, publicação, retirada, atualização e reatribuição aparecem. A atualização entra por novo início e retorna à preparação; esse limite de nova instância deve ser explicado.

**Leitura do caminho inicial:** Approved content ready for publication → Prepare publication draft → Submit editorial review → Review public content → Review outcome? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-publication-prepare"></a>

### 329. publication-prepare — Prepare publication draft

**Nível:** atividade · **Código:** GOVTIC-7.1.1.1 · **Arquivo:** [`publication-prepare.bpmn`](../../governance/process_reference/diagrams/publication-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/publication-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/publication-prepare.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Prepare publication draft” no processo publication. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `return` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Prepare publication draft → Activity completed.

<a id="diagram-publication-submit"></a>

### 330. publication-submit — Submit editorial review

**Nível:** atividade · **Código:** GOVTIC-7.1.1.2 · **Arquivo:** [`publication-submit.bpmn`](../../governance/process_reference/diagrams/publication-submit.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/publication-submit.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/publication-submit.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Submit editorial review” no processo publication. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `independent` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Submit editorial review → Activity completed.

<a id="diagram-publication-review"></a>

### 331. publication-review — Review public content

**Nível:** atividade · **Código:** GOVTIC-7.1.1.3 · **Arquivo:** [`publication-review.bpmn`](../../governance/process_reference/diagrams/publication-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/publication-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/publication-review.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Review public content” no processo publication. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `return` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Review public content → Activity completed.

<a id="diagram-publication-publish"></a>

### 332. publication-publish — Create immutable public snapshot

**Nível:** atividade · **Código:** GOVTIC-7.1.1.4 · **Arquivo:** [`publication-publish.bpmn`](../../governance/process_reference/diagrams/publication-publish.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/publication-publish.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/publication-publish.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Create immutable public snapshot” no processo publication. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Create immutable public snapshot → Activity completed.

<a id="diagram-publication-withdraw"></a>

### 333. publication-withdraw — Withdraw published information

**Nível:** atividade · **Código:** GOVTIC-7.1.1.5 · **Arquivo:** [`publication-withdraw.bpmn`](../../governance/process_reference/diagrams/publication-withdraw.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/publication-withdraw.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/publication-withdraw.png)

**Elementos:** 1 userTask, 1 startEvent, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Withdraw published information” no processo publication. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `withdraw` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Publication withdrawal requested → Withdraw the current public snapshot → Withdrawn publication.

<a id="diagram-publication-reassign"></a>

### 334. publication-reassign — Reassign publisher

**Nível:** atividade · **Código:** GOVTIC-7.1.1.6 · **Arquivo:** [`publication-reassign.bpmn`](../../governance/process_reference/diagrams/publication-reassign.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/publication-reassign.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/publication-reassign.png)

**Elementos:** 1 startEvent, 1 endEvent, 1 userTask; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Reassign publisher” no processo publication. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Reassign the designated publisher → Activity completed.

<a id="diagram-audit-inspection"></a>

### 335. audit-inspection — Inspect and verify audit evidence

**Nível:** processo · **Código:** GOVTIC-7.1.2 · **Arquivo:** [`audit-inspection.bpmn`](../../governance/process_reference/diagrams/audit-inspection.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/audit-inspection.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/audit-inspection.png)

**Elementos:** 1 startEvent, 4 callActivity, 1 exclusiveGateway, 1 endEvent; 7 fluxos; 2 raias. Pool 1710 × 560 px. Texto de 12 px ≈ 8.9 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Cruzamentos de fluxos sem junção:** 2 pares. `Flow_4` (XML L59) × `Flow_7` (XML L62); `Flow_6` (XML L61) × `Flow_7` (XML L62).
- **Trechos coincidentes de fluxos:** 2 pares. `Flow_4` (XML L59) × `Flow_7` (XML L62); `Flow_6` (XML L61) × `Flow_7` (XML L62).
- **Leitura visual:** É comparativamente simples; apenas a ida e volta à raia da verificação automática alonga o conector.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_integrity` (XML L35): Yes, No. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Decomposição:** 4 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `audit-inspection-select`, `audit-inspection-inspect`, `audit-inspection-verify`, `audit-inspection-record`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Consulta, inspeção, verificação opcional de integridade e registro de conclusão estão completos no escopo desenhado. A bifurcação é exclusiva, sem necessidade demonstrada de paralelismo.

**Leitura do caminho inicial:** Audit query or integrity verification needed → Select audit scope → Inspect event lineage → Integrity verification needed? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-audit-inspection-select"></a>

### 336. audit-inspection-select — Select audit scope

**Nível:** atividade · **Código:** GOVTIC-7.1.2.1 · **Arquivo:** [`audit-inspection-select.bpmn`](../../governance/process_reference/diagrams/audit-inspection-select.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/audit-inspection-select.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/audit-inspection-select.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Select audit scope” no processo audit-inspection. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Select audit scope → Activity completed.

<a id="diagram-audit-inspection-inspect"></a>

### 337. audit-inspection-inspect — Inspect event lineage

**Nível:** atividade · **Código:** GOVTIC-7.1.2.2 · **Arquivo:** [`audit-inspection-inspect.bpmn`](../../governance/process_reference/diagrams/audit-inspection-inspect.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/audit-inspection-inspect.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/audit-inspection-inspect.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Inspect event lineage” no processo audit-inspection. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Inspect event lineage → Activity completed.

<a id="diagram-audit-inspection-verify"></a>

### 338. audit-inspection-verify — Verify audit-chain integrity

**Nível:** atividade · **Código:** GOVTIC-7.1.2.3 · **Arquivo:** [`audit-inspection-verify.bpmn`](../../governance/process_reference/diagrams/audit-inspection-verify.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/audit-inspection-verify.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/audit-inspection-verify.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Verify audit-chain integrity” no processo audit-inspection. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Verify audit-chain integrity → Activity completed.

<a id="diagram-audit-inspection-record"></a>

### 339. audit-inspection-record — Record review conclusion

**Nível:** atividade · **Código:** GOVTIC-7.1.2.4 · **Arquivo:** [`audit-inspection-record.bpmn`](../../governance/process_reference/diagrams/audit-inspection-record.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/audit-inspection-record.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/audit-inspection-record.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record review conclusion” no processo audit-inspection. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Record review conclusion → Activity completed.

<a id="diagram-identity-access"></a>

### 340. identity-access — Administer units, roles and access

**Nível:** processo · **Código:** GOVTIC-7.2.1 · **Arquivo:** [`identity-access.bpmn`](../../governance/process_reference/diagrams/identity-access.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/identity-access.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/identity-access.png)

**Elementos:** 2 startEvent, 6 callActivity, 1 endEvent, 1 exclusiveGateway; 10 fluxos; 3 raias. Pool 2340 × 840 px. Texto de 12 px ≈ 6.5 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 3 pares. `Flow_3` (XML L78) × `Flow_5` (XML L80); `Flow_3` (XML L78) × `Flow_8` (XML L83); `Flow_5` (XML L80) × `Flow_8` (XML L83).
- **Trechos coincidentes de fluxos:** 2 pares. `Flow_3` (XML L78) × `Flow_5` (XML L80); `Flow_7` (XML L82) × `Flow_8` (XML L83).
- **Leitura visual:** Três raias, duas entradas e um retorno superior: alinhar sincronização e validação para reduzir distância.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_accepted` (XML L70): Accepted, Rejected by segregation of duties. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 6 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `identity-access-structure`, `identity-access-assign`, `identity-access-validate`, `identity-access-authenticate`, `identity-access-review`, `identity-access-sync`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 2; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Estrutura, concessão, validação, autenticação, revisão e sincronização automática estão presentes. A rejeição por segregação retorna à atribuição. Directory sign-in or position change mistura dois disparadores; explicitar ambos se a automação for detalhada.

**Leitura do caminho inicial:** Joiner, mover or access review request → Maintain units and roles → Assign scoped responsibility → Validate access and segregation → Assignment accepted? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-identity-access-structure"></a>

### 341. identity-access-structure — Maintain units and roles

**Nível:** atividade · **Código:** GOVTIC-7.2.1.1 · **Arquivo:** [`identity-access-structure.bpmn`](../../governance/process_reference/diagrams/identity-access-structure.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/identity-access-structure.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/identity-access-structure.png)

**Elementos:** 1 startEvent, 2 userTask, 1 endEvent; 3 fluxos; 1 raias. Pool 1080 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Maintain units and roles” no processo identity-access. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Maintain units and roles → Maintain segregation of duties rules → Activity completed.

<a id="diagram-identity-access-assign"></a>

### 342. identity-access-assign — Assign scoped responsibility

**Nível:** atividade · **Código:** GOVTIC-7.2.1.2 · **Arquivo:** [`identity-access-assign.bpmn`](../../governance/process_reference/diagrams/identity-access-assign.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/identity-access-assign.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/identity-access-assign.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Assign scoped responsibility” no processo identity-access. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Assign scoped responsibility → Activity completed.

<a id="diagram-identity-access-validate"></a>

### 343. identity-access-validate — Validate access and segregation

**Nível:** atividade · **Código:** GOVTIC-7.2.1.3 · **Arquivo:** [`identity-access-validate.bpmn`](../../governance/process_reference/diagrams/identity-access-validate.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/identity-access-validate.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/identity-access-validate.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Validate access and segregation” no processo identity-access. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Validate access and segregation → Activity completed.

<a id="diagram-identity-access-authenticate"></a>

### 344. identity-access-authenticate — Maintain authentication controls

**Nível:** atividade · **Código:** GOVTIC-7.2.1.4 · **Arquivo:** [`identity-access-authenticate.bpmn`](../../governance/process_reference/diagrams/identity-access-authenticate.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/identity-access-authenticate.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/identity-access-authenticate.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Access administrator`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Maintain authentication controls” no processo identity-access. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Maintain authentication controls → Activity completed.

<a id="diagram-identity-access-review"></a>

### 345. identity-access-review — Review effective access

**Nível:** atividade · **Código:** GOVTIC-7.2.1.5 · **Arquivo:** [`identity-access-review.bpmn`](../../governance/process_reference/diagrams/identity-access-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/identity-access-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/identity-access-review.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Review effective access” no processo identity-access. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Review effective access → Activity completed.

<a id="diagram-identity-access-sync"></a>

### 346. identity-access-sync — Synchronize directory and position roles

**Nível:** atividade · **Código:** GOVTIC-7.2.1.6 · **Arquivo:** [`identity-access-sync.bpmn`](../../governance/process_reference/diagrams/identity-access-sync.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/identity-access-sync.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/identity-access-sync.png)

**Elementos:** 1 startEvent, 1 endEvent, 2 serviceTask; 3 fluxos; 1 raias. Pool 1080 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Synchronize directory and position roles” no processo identity-access. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Synchronize directory group roles → Grant position default roles → Activity completed.

<a id="diagram-project-changes"></a>

### 347. project-changes — Decide project change requests

**Nível:** processo · **Código:** GOVTIC-3.1.6 · **Arquivo:** [`project-changes.bpmn`](../../governance/process_reference/diagrams/project-changes.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/project-changes.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/project-changes.png)

**Elementos:** 2 startEvent, 5 callActivity, 1 exclusiveGateway, 1 endEvent; 9 fluxos; 3 raias. Pool 2130 × 840 px. Texto de 12 px ≈ 7.1 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 3 pares. `Flow_5` (XML L74) × `Flow_6` (XML L75); `Flow_5` (XML L74) × `Flow_9` (XML L78); `Flow_6` (XML L75) × `Flow_9` (XML L78).
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_5` (XML L74) × `Flow_9` (XML L78).
- **Leitura visual:** O caminho automático superior cruza a decisão principal; separar expiração administrativa ou usar evento associado ao escopo do pedido.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_decision` (XML L39): No, Yes. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 5 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `project-changes-request`, `project-changes-review`, `project-changes-reject`, `project-changes-apply`, `project-changes-expire`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 1; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Rejeição, aprovação/aplicação e rejeição automática pelo fechamento do projeto aparecem. O início de fechamento independente não interrompe formalmente a revisão em curso; documentar a correlação ao mesmo pedido.

**Leitura do caminho inicial:** Project change request recorded → Record project change request → Review impact and schedule → Approve requested change? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-project-changes-request"></a>

### 348. project-changes-request — Record project change request

**Nível:** atividade · **Código:** GOVTIC-3.1.6.1 · **Arquivo:** [`project-changes-request.bpmn`](../../governance/process_reference/diagrams/project-changes-request.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/project-changes-request.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/project-changes-request.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Project manager`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record project change request” no processo project-changes. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Record project change request → Activity completed.

<a id="diagram-project-changes-review"></a>

### 349. project-changes-review — Review impact and schedule

**Nível:** atividade · **Código:** GOVTIC-3.1.6.2 · **Arquivo:** [`project-changes-review.bpmn`](../../governance/process_reference/diagrams/project-changes-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/project-changes-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/project-changes-review.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Project manager`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Review impact and schedule” no processo project-changes. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Review impact and schedule → Activity completed.

<a id="diagram-project-changes-reject"></a>

### 350. project-changes-reject — Record rejection

**Nível:** atividade · **Código:** GOVTIC-3.1.6.3 · **Arquivo:** [`project-changes-reject.bpmn`](../../governance/process_reference/diagrams/project-changes-reject.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/project-changes-reject.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/project-changes-reject.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 2 raias. Pool 870 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Raias sem trabalho operacional:** `Project manager`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record rejection” no processo project-changes. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `reject` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Record rejection → Activity completed.

<a id="diagram-project-changes-apply"></a>

### 351. project-changes-apply — Apply validated change

**Nível:** atividade · **Código:** GOVTIC-3.1.6.4 · **Arquivo:** [`project-changes-apply.bpmn`](../../governance/process_reference/diagrams/project-changes-apply.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/project-changes-apply.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/project-changes-apply.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Apply validated change” no processo project-changes. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Apply validated change → Activity completed.

<a id="diagram-project-changes-expire"></a>

### 352. project-changes-expire — Reject pending requests with the project

**Nível:** atividade · **Código:** GOVTIC-3.1.6.5 · **Arquivo:** [`project-changes-expire.bpmn`](../../governance/process_reference/diagrams/project-changes-expire.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/project-changes-expire.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/project-changes-expire.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Reject pending requests with the project” no processo project-changes. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancelled`, `reject` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Reject pending requests with the project → Activity completed.

<a id="diagram-routine-lifecycle"></a>

### 353. routine-lifecycle — Recurring work and routine lifecycle

**Nível:** processo · **Código:** GOVTIC-3.1.7 · **Arquivo:** [`routine-lifecycle.bpmn`](../../governance/process_reference/diagrams/routine-lifecycle.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/routine-lifecycle.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/routine-lifecycle.png)

**Elementos:** 1 startEvent, 7 callActivity, 3 exclusiveGateway, 1 endEvent; 17 fluxos; 3 raias. Pool 2760 × 1314 px. Texto de 12 px ≈ 5.5 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 2 pares. `Flow_5` (XML L102) × `Flow_9` (XML L106); `Flow_8` (XML L105) × `Flow_9` (XML L106).
- **Cruzamentos de fluxos sem junção:** 11 pares. `Flow_4` (XML L101) × `Flow_9` (XML L106); `Flow_5` (XML L102) × `Flow_9` (XML L106); `Flow_5` (XML L102) × `Flow_17` (XML L114); `Flow_7` (XML L104) × `Flow_8` (XML L105); `Flow_7` (XML L104) × `Flow_9` (XML L106); `Flow_7` (XML L104) × `Flow_15` (XML L112); e mais 5 pares no JSON.
- **Trechos coincidentes de fluxos:** 13 pares. `Flow_4` (XML L101) × `Flow_11` (XML L108); `Flow_4` (XML L101) × `Flow_14` (XML L111); `Flow_4` (XML L101) × `Flow_17` (XML L114); `Flow_5` (XML L102) × `Flow_8` (XML L105); `Flow_5` (XML L102) × `Flow_15` (XML L112); `Flow_5` (XML L102) × `Flow_17` (XML L114); e mais 7 pares no JSON.
- **Leitura visual:** Uma raia concentra decisões e retornos e outras duas recebem um passo cada; aproximar geração/execução e simplificar os circuitos superiores.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_choice` (XML L73): Activate draft, Close draft, Active routine updated; `Gateway_operation` (XML L80): Next eligible date, Future schedule change, Pause, Close; `Gateway_paused_operation` (XML L88): Resume, Close while paused. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Decomposição:** 7 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `routine-lifecycle-define`, `routine-lifecycle-activate`, `routine-lifecycle-generate`, `routine-lifecycle-execute`, `routine-lifecycle-pause`, `routine-lifecycle-resume`, `routine-lifecycle-close`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 3. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Definição, ativação, geração, execução, pausa, retomada e encerramento têm gateways explícitos. A periodicidade não tem espera/timer; o laço sugere nova geração imediata. Se representar ocorrências ao longo do tempo, adicionar disparo periódico ou separar gerador e executor.

**Leitura do caminho inicial:** Work requested → Define and preview the routine → Activate or close? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-routine-lifecycle-define"></a>

### 354. routine-lifecycle-define — Define and preview the routine

**Nível:** atividade · **Código:** GOVTIC-3.1.7.1 · **Arquivo:** [`routine-lifecycle-define.bpmn`](../../governance/process_reference/diagrams/routine-lifecycle-define.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/routine-lifecycle-define.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/routine-lifecycle-define.png)

**Elementos:** 1 startEvent, 2 userTask, 1 endEvent; 3 fluxos; 1 raias. Pool 1080 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Define and preview the routine” no processo routine-lifecycle. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Save routine and schedule → Preview expected occurrences → Activity completed.

<a id="diagram-routine-lifecycle-activate"></a>

### 355. routine-lifecycle-activate — Activate scheduled work

**Nível:** atividade · **Código:** GOVTIC-3.1.7.2 · **Arquivo:** [`routine-lifecycle-activate.bpmn`](../../governance/process_reference/diagrams/routine-lifecycle-activate.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/routine-lifecycle-activate.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/routine-lifecycle-activate.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Activate scheduled work” no processo routine-lifecycle. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Activate the routine → Activity completed.

<a id="diagram-routine-lifecycle-generate"></a>

### 356. routine-lifecycle-generate — Generate task occurrences

**Nível:** atividade · **Código:** GOVTIC-3.1.7.3 · **Arquivo:** [`routine-lifecycle-generate.bpmn`](../../governance/process_reference/diagrams/routine-lifecycle-generate.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/routine-lifecycle-generate.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/routine-lifecycle-generate.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Leitura visual:** Uma tarefa de serviço, percurso direto e legível.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** A operação automática gera ocorrências devidas. O início Activity ready não mostra a periodicidade; esta deve estar no chamador, que também não tem timer. Acrescentar o disparador ao gerador, sem tornar cada tarefa de ocorrência uma instância da rotina inteira.

**Leitura do caminho inicial:** Activity ready → Generate due occurrences → Activity completed.

<a id="diagram-routine-lifecycle-execute"></a>

### 357. routine-lifecycle-execute — Perform recurring work

**Nível:** atividade · **Código:** GOVTIC-3.1.7.4 · **Arquivo:** [`routine-lifecycle-execute.bpmn`](../../governance/process_reference/diagrams/routine-lifecycle-execute.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/routine-lifecycle-execute.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/routine-lifecycle-execute.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Perform recurring work” no processo routine-lifecycle. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Execute the occurrence task → Activity completed.

<a id="diagram-routine-lifecycle-pause"></a>

### 358. routine-lifecycle-pause — Pause generation

**Nível:** atividade · **Código:** GOVTIC-3.1.7.5 · **Arquivo:** [`routine-lifecycle-pause.bpmn`](../../governance/process_reference/diagrams/routine-lifecycle-pause.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/routine-lifecycle-pause.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/routine-lifecycle-pause.png)

**Elementos:** 1 startEvent, 2 userTask, 1 exclusiveGateway, 1 endEvent; 5 fluxos; 1 raias. Pool 1290 × 280 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_change` (XML L26): Edit routine, No change. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Pause generation” no processo routine-lifecycle. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Pause a routine → Change the paused routine? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-routine-lifecycle-resume"></a>

### 359. routine-lifecycle-resume — Resume generation

**Nível:** atividade · **Código:** GOVTIC-3.1.7.6 · **Arquivo:** [`routine-lifecycle-resume.bpmn`](../../governance/process_reference/diagrams/routine-lifecycle-resume.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/routine-lifecycle-resume.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/routine-lifecycle-resume.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Resume generation” no processo routine-lifecycle. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `pause` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Resume a paused routine → Activity completed.

<a id="diagram-routine-lifecycle-close"></a>

### 360. routine-lifecycle-close — Close the routine

**Nível:** atividade · **Código:** GOVTIC-3.1.7.7 · **Arquivo:** [`routine-lifecycle-close.bpmn`](../../governance/process_reference/diagrams/routine-lifecycle-close.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/routine-lifecycle-close.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/routine-lifecycle-close.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Close the routine” no processo routine-lifecycle. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Close recurring generation → Activity completed.

<a id="diagram-procurement-flow"></a>

### 361. procurement-flow — Procurement and configured delivery flow

**Nível:** processo · **Código:** GOVTIC-4.1.3 · **Arquivo:** [`procurement-flow.bpmn`](../../governance/process_reference/diagrams/procurement-flow.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/procurement-flow.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/procurement-flow.png)

**Elementos:** 2 startEvent, 11 callActivity, 3 exclusiveGateway, 3 endEvent; 22 fluxos; 4 raias. Pool 4230 × 1608 px. Texto de 12 px ≈ 3.6 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_7` (XML L144) × `Flow_8` (XML L145).
- **Cruzamentos de fluxos sem junção:** 2 pares. `Flow_8` (XML L145) × `Flow_9` (XML L146); `Flow_15` (XML L152) × `Flow_17` (XML L154).
- **Trechos coincidentes de fluxos:** 12 pares. `Flow_4` (XML L141) × `Flow_11` (XML L148); `Flow_7` (XML L144) × `Flow_8` (XML L145); `Flow_7` (XML L144) × `Flow_9` (XML L146); `Flow_8` (XML L145) × `Flow_9` (XML L146); `Flow_14` (XML L151) × `Flow_17` (XML L154); `Flow_17` (XML L154) × `Flow_18` (XML L155); e mais 6 pares no JSON.
- **Leitura visual:** O fluxo configurado e o ciclo de contratação dividem quatro raias e muitos retornos; duas pranchas seriam mais legíveis.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_phase` (XML L46): Start supplier selection, Cancel the procurement; `Gateway_lots` (XML L63): Lots still open, A lot awarded and none open, Every lot ended without an award; `Gateway_status` (XML L114): More steps, Cancel flow, Flow complete, Steps or procurement cancelled. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 11 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `procurement-flow-prepare`, `procurement-flow-select`, `procurement-flow-award`, `procurement-flow-conclude`, `procurement-flow-pending`, `procurement-flow-terminate`, `procurement-flow-start`, `procurement-flow-perform`, `procurement-flow-project`, `procurement-flow-cancel`, `procurement-flow-autocancel`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 4; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Contratação e execução configurada têm inícios/fins próprios, com cancelamento manual/automático e lotes sem adjudicação. São dois cenários independentes na mesma prancha, sem vínculo BPMN de chamada entre eles; esclarecer ou separar.

**Leitura do caminho inicial:** Procurement registered → Prepare the procurement → Procurement decision? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-procurement-flow-prepare"></a>

### 362. procurement-flow-prepare — Prepare the procurement

**Nível:** atividade · **Código:** GOVTIC-4.1.3.1 · **Arquivo:** [`procurement-flow-prepare.bpmn`](../../governance/process_reference/diagrams/procurement-flow-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/procurement-flow-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/procurement-flow-prepare.png)

**Elementos:** 1 startEvent, 2 userTask, 1 endEvent; 3 fluxos; 1 raias. Pool 1080 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Prepare the procurement” no processo procurement-flow. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Organize scope, lots and documents → Link the planning authorization → Activity completed.

<a id="diagram-procurement-flow-start"></a>

### 363. procurement-flow-start — Start the configured flow

**Nível:** atividade · **Código:** GOVTIC-4.1.3.2 · **Arquivo:** [`procurement-flow-start.bpmn`](../../governance/process_reference/diagrams/procurement-flow-start.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/procurement-flow-start.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/procurement-flow-start.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Start the configured flow” no processo procurement-flow. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancelled` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Start a saved template → Activity completed.

<a id="diagram-procurement-flow-perform"></a>

### 364. procurement-flow-perform — Perform the configured tasks

**Nível:** atividade · **Código:** GOVTIC-4.1.3.3 · **Arquivo:** [`procurement-flow-perform.bpmn`](../../governance/process_reference/diagrams/procurement-flow-perform.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/procurement-flow-perform.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/procurement-flow-perform.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Perform the configured tasks” no processo procurement-flow. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Execute a saved flow step → Activity completed.

<a id="diagram-procurement-flow-project"></a>

### 365. procurement-flow-project — Project progress and completion

**Nível:** atividade · **Código:** GOVTIC-4.1.3.4 · **Arquivo:** [`procurement-flow-project.bpmn`](../../governance/process_reference/diagrams/procurement-flow-project.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/procurement-flow-project.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/procurement-flow-project.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Project progress and completion” no processo procurement-flow. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Reproject the running flow → Activity completed.

<a id="diagram-procurement-flow-cancel"></a>

### 366. procurement-flow-cancel — Cancel an open flow

**Nível:** atividade · **Código:** GOVTIC-4.1.3.5 · **Arquivo:** [`procurement-flow-cancel.bpmn`](../../governance/process_reference/diagrams/procurement-flow-cancel.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/procurement-flow-cancel.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/procurement-flow-cancel.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Cancel an open flow” no processo procurement-flow. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancelled` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Request flow cancellation → Activity completed.

<a id="diagram-procurement-flow-award"></a>

### 367. procurement-flow-award — Conclude procurement lots

**Nível:** atividade · **Código:** GOVTIC-4.1.3.6 · **Arquivo:** [`procurement-flow-award.bpmn`](../../governance/process_reference/diagrams/procurement-flow-award.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/procurement-flow-award.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/procurement-flow-award.png)

**Elementos:** 1 startEvent, 2 userTask, 1 endEvent, 1 exclusiveGateway; 5 fluxos; 1 raias. Pool 1290 × 280 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_3` (XML L44) × `Flow_4` (XML L45).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_outcome` (XML L36): Award, Failed, deserted or cancelled. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Conclude procurement lots” no processo procurement-flow. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Lot outcome? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-procurement-flow-select"></a>

### 368. procurement-flow-select — Start supplier selection

**Nível:** atividade · **Código:** GOVTIC-4.1.3.7 · **Arquivo:** [`procurement-flow-select.bpmn`](../../governance/process_reference/diagrams/procurement-flow-select.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/procurement-flow-select.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/procurement-flow-select.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Start supplier selection” no processo procurement-flow. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `return` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Move the procurement to supplier selection → Activity completed.

<a id="diagram-procurement-flow-conclude"></a>

### 369. procurement-flow-conclude — Mark the procurement contracted

**Nível:** atividade · **Código:** GOVTIC-4.1.3.8 · **Arquivo:** [`procurement-flow-conclude.bpmn`](../../governance/process_reference/diagrams/procurement-flow-conclude.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/procurement-flow-conclude.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/procurement-flow-conclude.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Mark the procurement contracted” no processo procurement-flow. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Mark the procurement contracted → Activity completed.

<a id="diagram-procurement-flow-pending"></a>

### 370. procurement-flow-pending — Flag the unawarded procurement on the demand

**Nível:** atividade · **Código:** GOVTIC-4.1.3.9 · **Arquivo:** [`procurement-flow-pending.bpmn`](../../governance/process_reference/diagrams/procurement-flow-pending.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/procurement-flow-pending.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/procurement-flow-pending.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Flag the unawarded procurement on the demand” no processo procurement-flow. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancel`, `cancelled` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Flag the unawarded procurement on the demand → Activity completed.

<a id="diagram-procurement-flow-terminate"></a>

### 371. procurement-flow-terminate — Cancel the procurement

**Nível:** atividade · **Código:** GOVTIC-4.1.3.10 · **Arquivo:** [`procurement-flow-terminate.bpmn`](../../governance/process_reference/diagrams/procurement-flow-terminate.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/procurement-flow-terminate.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/procurement-flow-terminate.png)

**Elementos:** 1 startEvent, 1 userTask, 1 serviceTask, 1 endEvent; 3 fluxos; 2 raias. Pool 1080 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Cancel the procurement” no processo procurement-flow. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancelled` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Cancel the procurement → Cancel open lots and the running flow → Activity completed.

<a id="diagram-procurement-flow-autocancel"></a>

### 372. procurement-flow-autocancel — Cancel the flow automatically

**Nível:** atividade · **Código:** GOVTIC-4.1.3.11 · **Arquivo:** [`procurement-flow-autocancel.bpmn`](../../governance/process_reference/diagrams/procurement-flow-autocancel.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/procurement-flow-autocancel.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/procurement-flow-autocancel.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Cancel the flow automatically” no processo procurement-flow. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancelled` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Cancel the flow automatically → Activity completed.

<a id="diagram-contract-renewal"></a>

### 373. contract-renewal — Contract renewal and configured flow

**Nível:** processo · **Código:** GOVTIC-4.2.4 · **Arquivo:** [`contract-renewal.bpmn`](../../governance/process_reference/diagrams/contract-renewal.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-renewal.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-renewal.png)

**Elementos:** 2 startEvent, 10 callActivity, 3 exclusiveGateway, 5 endEvent; 21 fluxos; 5 raias. Pool 4440 × 1760 px. Texto de 12 px ≈ 3.4 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_14` (XML L155) × `Flow_5` (XML L146).
- **Cruzamentos de fluxos sem junção:** 18 pares. `Flow_5` (XML L146) × `Flow_6` (XML L147); `Flow_5` (XML L146) × `Flow_11` (XML L152); `Flow_5` (XML L146) × `Flow_13` (XML L154); `Flow_5` (XML L146) × `Flow_14` (XML L155); `Flow_5` (XML L146) × `Flow_15` (XML L156); `Flow_5` (XML L146) × `Flow_18` (XML L159); e mais 12 pares no JSON.
- **Trechos coincidentes de fluxos:** 10 pares. `Flow_5` (XML L146) × `Flow_6` (XML L147); `Flow_9` (XML L150) × `Flow_15` (XML L156); `Flow_10` (XML L151) × `Flow_13` (XML L154); `Flow_13` (XML L154) × `Flow_14` (XML L155); `Flow_13` (XML L154) × `Flow_15` (XML L156); `Flow_13` (XML L154) × `Flow_16` (XML L157); e mais 4 pares no JSON.
- **Leitura visual:** Cinco raias e três cenários alongam o desenho; separar decisão, execução da renovação e manutenção.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_decision` (XML L54): Renew, New procurement, No renewal; `Gateway_route` (XML L74): Start configured flow, Formalize without a flow; `Gateway_status` (XML L96): More steps, Cancel flow, Flow complete, Steps cancelled or renewal ended. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Gatilho temporal incompleto:** `Event_alerts_begin` (XML L129) “Daily schedule”. Está como startEvent none, sem timerEventDefinition. O texto declara periodicidade, mas a notação não a representa; usar início timer com timeCycle, ou declarar que o agendador é externo ao escopo.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 10 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `contract-renewal-prepare`, `contract-renewal-decide`, `contract-renewal-plan`, `contract-renewal-start`, `contract-renewal-perform`, `contract-renewal-project`, `contract-renewal-cancel`, `contract-renewal-autocancel`, `contract-renewal-extend`, `contract-renewal-alerts`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 3; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Renovar, nova contratação, não renovar, fluxo configurado, cancelamento e prorrogação estão representados. A janela de renovação e os alertas diários não têm evento temporal tipado. A nova rodada da renovação é mencionada no fim, sem laço/evento específico.

**Leitura do caminho inicial:** Renewal window opens → Prepare the renewal decision → Record the renewal decision → Renewal decision? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-contract-renewal-prepare"></a>

### 374. contract-renewal-prepare — Prepare the renewal decision

**Nível:** atividade · **Código:** GOVTIC-4.2.4.1 · **Arquivo:** [`contract-renewal-prepare.bpmn`](../../governance/process_reference/diagrams/contract-renewal-prepare.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-renewal-prepare.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-renewal-prepare.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Prepare the renewal decision” no processo contract-renewal. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Review renewal eligibility → Activity completed.

<a id="diagram-contract-renewal-start"></a>

### 375. contract-renewal-start — Start the configured flow

**Nível:** atividade · **Código:** GOVTIC-4.2.4.2 · **Arquivo:** [`contract-renewal-start.bpmn`](../../governance/process_reference/diagrams/contract-renewal-start.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-renewal-start.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-renewal-start.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Start the configured flow” no processo contract-renewal. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Start a saved template → Activity completed.

<a id="diagram-contract-renewal-perform"></a>

### 376. contract-renewal-perform — Perform the configured tasks

**Nível:** atividade · **Código:** GOVTIC-4.2.4.3 · **Arquivo:** [`contract-renewal-perform.bpmn`](../../governance/process_reference/diagrams/contract-renewal-perform.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-renewal-perform.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-renewal-perform.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Perform the configured tasks” no processo contract-renewal. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Execute a saved flow step → Activity completed.

<a id="diagram-contract-renewal-project"></a>

### 377. contract-renewal-project — Project progress and completion

**Nível:** atividade · **Código:** GOVTIC-4.2.4.4 · **Arquivo:** [`contract-renewal-project.bpmn`](../../governance/process_reference/diagrams/contract-renewal-project.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-renewal-project.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-renewal-project.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Project progress and completion” no processo contract-renewal. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Reproject the running flow → Activity completed.

<a id="diagram-contract-renewal-cancel"></a>

### 378. contract-renewal-cancel — Cancel an open flow

**Nível:** atividade · **Código:** GOVTIC-4.2.4.5 · **Arquivo:** [`contract-renewal-cancel.bpmn`](../../governance/process_reference/diagrams/contract-renewal-cancel.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-renewal-cancel.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-renewal-cancel.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Cancel an open flow” no processo contract-renewal. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancelled` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Request flow cancellation → Activity completed.

<a id="diagram-contract-renewal-alerts"></a>

### 379. contract-renewal-alerts — Monitor renewal deadlines

**Nível:** atividade · **Código:** GOVTIC-4.2.4.6 · **Arquivo:** [`contract-renewal-alerts.bpmn`](../../governance/process_reference/diagrams/contract-renewal-alerts.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-renewal-alerts.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-renewal-alerts.png)

**Elementos:** 1 startEvent, 2 serviceTask, 1 exclusiveGateway, 1 endEvent; 5 fluxos; 1 raias. Pool 1290 × 280 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_3` (XML L44) × `Flow_4` (XML L45).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_job` (XML L31): Term alerts, Flow start alerts. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Monitor renewal deadlines” no processo contract-renewal. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Daily job? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-contract-renewal-decide"></a>

### 380. contract-renewal-decide — Record the renewal decision

**Nível:** atividade · **Código:** GOVTIC-4.2.4.7 · **Arquivo:** [`contract-renewal-decide.bpmn`](../../governance/process_reference/diagrams/contract-renewal-decide.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-renewal-decide.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-renewal-decide.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record the renewal decision” no processo contract-renewal. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Record the renewal decision → Activity completed.

<a id="diagram-contract-renewal-plan"></a>

### 381. contract-renewal-plan — Plan the renewal or new procurement demand

**Nível:** atividade · **Código:** GOVTIC-4.2.4.8 · **Arquivo:** [`contract-renewal-plan.bpmn`](../../governance/process_reference/diagrams/contract-renewal-plan.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-renewal-plan.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-renewal-plan.png)

**Elementos:** 1 startEvent, 1 exclusiveGateway, 2 userTask, 1 endEvent; 5 fluxos; 2 raias. Pool 1290 × 560 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_2` (XML L45) × `Flow_3` (XML L46).
- **Trechos coincidentes de fluxos:** 2 pares. `Flow_2` (XML L45) × `Flow_3` (XML L46); `Flow_3` (XML L46) × `Flow_4` (XML L47).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_who` (XML L23): Contract manager without planning access, Planning manager. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Plan the renewal or new procurement demand” no processo contract-renewal. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Who registers? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-contract-renewal-autocancel"></a>

### 382. contract-renewal-autocancel — Cancel the flow automatically

**Nível:** atividade · **Código:** GOVTIC-4.2.4.9 · **Arquivo:** [`contract-renewal-autocancel.bpmn`](../../governance/process_reference/diagrams/contract-renewal-autocancel.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-renewal-autocancel.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-renewal-autocancel.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Cancel the flow automatically” no processo contract-renewal. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `cancelled` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Cancel the flow automatically → Activity completed.

<a id="diagram-contract-renewal-extend"></a>

### 383. contract-renewal-extend — Formalize the term extension

**Nível:** atividade · **Código:** GOVTIC-4.2.4.10 · **Arquivo:** [`contract-renewal-extend.bpmn`](../../governance/process_reference/diagrams/contract-renewal-extend.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/contract-renewal-extend.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/contract-renewal-extend.png)

**Elementos:** 1 startEvent, 1 userTask, 1 serviceTask, 1 endEvent; 3 fluxos; 2 raias. Pool 1080 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Formalize the term extension” no processo contract-renewal. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Add the term-extension addendum → Start the next renewal cycle → Activity completed.

<a id="diagram-budget-appropriations"></a>

### 384. budget-appropriations — Budget appropriations and movements

**Nível:** processo · **Código:** GOVTIC-2.4.1 · **Arquivo:** [`budget-appropriations.bpmn`](../../governance/process_reference/diagrams/budget-appropriations.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/budget-appropriations.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/budget-appropriations.png)

**Elementos:** 1 startEvent, 4 callActivity, 2 exclusiveGateway, 1 endEvent; 9 fluxos; 3 raias. Pool 1920 × 840 px. Texto de 12 px ≈ 7.9 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_4` (XML L69) × `Flow_3` (XML L68).
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_7` (XML L72) × `Flow_8` (XML L73).
- **Trechos coincidentes de fluxos:** 3 pares. `Flow_4` (XML L69) × `Flow_5` (XML L70); `Flow_7` (XML L72) × `Flow_8` (XML L73); `Flow_8` (XML L73) × `Flow_9` (XML L74).
- **Leitura visual:** O caminho é curto, porém três raias para registro/consulta/exportação deixam excesso de vazio; aproximar hand-offs.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_credit` (XML L33): Supplement, reduce or transfer, No change; `Gateway_share` (XML L50): Export, No export. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Decomposição:** 4 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `budget-appropriations-define`, `budget-appropriations-move`, `budget-appropriations-inspect`, `budget-appropriations-export`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 2. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Movimentação opcional, consulta e exportação opcional têm gateways claros. Não é necessária mensagem ou evento de erro apenas por existir exportação.

**Leitura do caminho inicial:** Work requested → Define an appropriation → Credit change? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-budget-appropriations-define"></a>

### 385. budget-appropriations-define — Define an appropriation

**Nível:** atividade · **Código:** GOVTIC-2.4.1.1 · **Arquivo:** [`budget-appropriations-define.bpmn`](../../governance/process_reference/diagrams/budget-appropriations-define.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/budget-appropriations-define.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/budget-appropriations-define.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Define an appropriation” no processo budget-appropriations. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Register the appropriation → Activity completed.

<a id="diagram-budget-appropriations-move"></a>

### 386. budget-appropriations-move — Record budget movements

**Nível:** atividade · **Código:** GOVTIC-2.4.1.2 · **Arquivo:** [`budget-appropriations-move.bpmn`](../../governance/process_reference/diagrams/budget-appropriations-move.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/budget-appropriations-move.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/budget-appropriations-move.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record budget movements” no processo budget-appropriations. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Record supplement, reduction or transfer → Activity completed.

<a id="diagram-budget-appropriations-inspect"></a>

### 387. budget-appropriations-inspect — Inspect available budget

**Nível:** atividade · **Código:** GOVTIC-2.4.1.3 · **Arquivo:** [`budget-appropriations-inspect.bpmn`](../../governance/process_reference/diagrams/budget-appropriations-inspect.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/budget-appropriations-inspect.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/budget-appropriations-inspect.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Inspect available budget” no processo budget-appropriations. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Review appropriation position → Activity completed.

<a id="diagram-budget-appropriations-export"></a>

### 388. budget-appropriations-export — Export the appropriation position

**Nível:** atividade · **Código:** GOVTIC-2.4.1.4 · **Arquivo:** [`budget-appropriations-export.bpmn`](../../governance/process_reference/diagrams/budget-appropriations-export.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/budget-appropriations-export.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/budget-appropriations-export.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Export the appropriation position” no processo budget-appropriations. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Export the appropriation position → Activity completed.

<a id="diagram-financial-ledger"></a>

### 389. financial-ledger — Financial commitment, recognition and payment

**Nível:** processo · **Código:** GOVTIC-2.4.2 · **Arquivo:** [`financial-ledger.bpmn`](../../governance/process_reference/diagrams/financial-ledger.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/financial-ledger.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/financial-ledger.png)

**Elementos:** 1 startEvent, 7 callActivity, 1 exclusiveGateway, 1 endEvent; 15 fluxos; 3 raias. Pool 2340 × 1482 px. Texto de 12 px ≈ 6.4 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Fluxos atravessando caixas de rótulos:** 9 pares. `Flow_3` (XML L88) × `Flow_2` (XML L87); `Flow_3` (XML L88) × `Flow_4` (XML L89); `Flow_4` (XML L89) × `Flow_2` (XML L87); `Flow_4` (XML L89) × `Flow_6` (XML L91); `Flow_5` (XML L90) × `Flow_2` (XML L87); `Flow_5` (XML L90) × `Flow_8` (XML L93); e mais 3 pares no JSON.
- **Cruzamentos de fluxos sem junção:** 36 pares. `Flow_3` (XML L88) × `Flow_4` (XML L89); `Flow_3` (XML L88) × `Flow_5` (XML L90); `Flow_3` (XML L88) × `Flow_6` (XML L91); `Flow_3` (XML L88) × `Flow_7` (XML L92); `Flow_3` (XML L88) × `Flow_8` (XML L93); `Flow_3` (XML L88) × `Flow_9` (XML L94); e mais 30 pares no JSON.
- **Trechos coincidentes de fluxos:** 36 pares. `Flow_3` (XML L88) × `Flow_4` (XML L89); `Flow_3` (XML L88) × `Flow_5` (XML L90); `Flow_3` (XML L88) × `Flow_6` (XML L91); `Flow_3` (XML L88) × `Flow_7` (XML L92); `Flow_3` (XML L88) × `Flow_8` (XML L93); `Flow_4` (XML L89) × `Flow_5` (XML L90); e mais 30 pares no JSON.
- **Leitura visual:** Vários ramos saem do mesmo gateway e regressam ao mesmo fim por trilhas sobrepostas; usar agrupamentos ou diagramas por operação.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_method` (XML L65): Commitment or adjustment, Recognition against commitment, Payment against recognition, Reverse a recorded entry, Edit references or notes, Import file, Export entries. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Decomposição:** 7 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `financial-ledger-commit`, `financial-ledger-recognize`, `financial-ledger-pay`, `financial-ledger-reverse`, `financial-ledger-edit`, `financial-ledger-import`, `financial-ledger-export`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Operações de empenho, reconhecimento, pagamento, reversão, edição, importação e exportação estão desenhadas como alternativas. Isso é um catálogo de operações, não o encadeamento temporal obrigatório de uma despesa; explicitar esse escopo.

**Leitura do caminho inicial:** Work requested → Ledger operation? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-financial-ledger-commit"></a>

### 390. financial-ledger-commit — Record commitment or adjustment

**Nível:** atividade · **Código:** GOVTIC-2.4.2.1 · **Arquivo:** [`financial-ledger-commit.bpmn`](../../governance/process_reference/diagrams/financial-ledger-commit.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/financial-ledger-commit.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/financial-ledger-commit.png)

**Elementos:** 1 startEvent, 2 userTask, 1 endEvent, 1 exclusiveGateway; 5 fluxos; 1 raias. Pool 1290 × 280 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_3` (XML L44) × `Flow_4` (XML L45).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_kind` (XML L36): Commit expenditure, Adjust contract balance. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Record commitment or adjustment” no processo financial-ledger. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Financial operation? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-financial-ledger-recognize"></a>

### 391. financial-ledger-recognize — Recognize the obligation

**Nível:** atividade · **Código:** GOVTIC-2.4.2.2 · **Arquivo:** [`financial-ledger-recognize.bpmn`](../../governance/process_reference/diagrams/financial-ledger-recognize.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/financial-ledger-recognize.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/financial-ledger-recognize.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Recognize the obligation” no processo financial-ledger. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Record obligation recognition → Activity completed.

<a id="diagram-financial-ledger-pay"></a>

### 392. financial-ledger-pay — Record payment

**Nível:** atividade · **Código:** GOVTIC-2.4.2.3 · **Arquivo:** [`financial-ledger-pay.bpmn`](../../governance/process_reference/diagrams/financial-ledger-pay.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/financial-ledger-pay.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/financial-ledger-pay.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Record payment” no processo financial-ledger. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Record the payment → Activity completed.

<a id="diagram-financial-ledger-reverse"></a>

### 393. financial-ledger-reverse — Correct through a linked reversal

**Nível:** atividade · **Código:** GOVTIC-2.4.2.4 · **Arquivo:** [`financial-ledger-reverse.bpmn`](../../governance/process_reference/diagrams/financial-ledger-reverse.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/financial-ledger-reverse.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/financial-ledger-reverse.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Correct through a linked reversal” no processo financial-ledger. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Reverse a financial entry → Activity completed.

<a id="diagram-financial-ledger-import"></a>

### 394. financial-ledger-import — Preview and import ledger entries

**Nível:** atividade · **Código:** GOVTIC-2.4.2.5 · **Arquivo:** [`financial-ledger-import.bpmn`](../../governance/process_reference/diagrams/financial-ledger-import.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/financial-ledger-import.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/financial-ledger-import.png)

**Elementos:** 1 startEvent, 2 userTask, 1 exclusiveGateway, 1 endEvent; 5 fluxos; 1 raias. Pool 1290 × 280 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_rows` (XML L27): All rows accepted, Rows rejected. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Preview and import ledger entries” no processo financial-ledger. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Validate financial import → Every row accepted? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-financial-ledger-edit"></a>

### 395. financial-ledger-edit — Edit an entry's references and notes

**Nível:** atividade · **Código:** GOVTIC-2.4.2.6 · **Arquivo:** [`financial-ledger-edit.bpmn`](../../governance/process_reference/diagrams/financial-ledger-edit.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/financial-ledger-edit.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/financial-ledger-edit.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Edit an entry's references and notes” no processo financial-ledger. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Edit an entry's references and notes → Activity completed.

<a id="diagram-financial-ledger-export"></a>

### 396. financial-ledger-export — Export financial entries

**Nível:** atividade · **Código:** GOVTIC-2.4.2.7 · **Arquivo:** [`financial-ledger-export.bpmn`](../../governance/process_reference/diagrams/financial-ledger-export.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/financial-ledger-export.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/financial-ledger-export.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Export financial entries” no processo financial-ledger. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Export financial entries → Activity completed.

<a id="diagram-financial-reporting"></a>

### 397. financial-reporting — Financial forecasts and reporting

**Nível:** processo · **Código:** GOVTIC-2.4.3 · **Arquivo:** [`financial-reporting.bpmn`](../../governance/process_reference/diagrams/financial-reporting.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/financial-reporting.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/financial-reporting.png)

**Elementos:** 1 startEvent, 3 callActivity, 1 endEvent; 4 fluxos; 4 raias. Pool 1290 × 1120 px. Texto de 12 px ≈ 8.4 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Leitura visual:** Diagrama simples em escada, mas quatro raias para três chamadas geram muita altura e uma raia apenas de eventos.
- **Raias sem trabalho operacional:** `Authorized financial exporter`. Contêm somente eventos; revisar se o ator genérico de início/fim está criando uma raia extra sem responsabilidade de trabalho.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decomposição:** 3 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `financial-reporting-forecast`, `financial-reporting-project`, `financial-reporting-review`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Previsão, projeção automática e inspeção/exportação aparecem. O detalhe financial-reporting-project distingue cálculo e alertas; não falta gateway só por haver duas tarefas automáticas consecutivas.

**Leitura do caminho inicial:** Work requested → Maintain monthly forecasts → Calculate scoped projections → Review and export financial evidence → Work concluded.

<a id="diagram-financial-reporting-forecast"></a>

### 398. financial-reporting-forecast — Maintain monthly forecasts

**Nível:** atividade · **Código:** GOVTIC-2.4.3.1 · **Arquivo:** [`financial-reporting-forecast.bpmn`](../../governance/process_reference/diagrams/financial-reporting-forecast.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/financial-reporting-forecast.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/financial-reporting-forecast.png)

**Elementos:** 1 startEvent, 1 exclusiveGateway, 2 userTask, 1 endEvent; 5 fluxos; 1 raias. Pool 1290 × 280 px. Texto de 12 px ≈ 11.7 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_3` (XML L44) × `Flow_4` (XML L45).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_change` (XML L21): Record or adjust, Remove. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Maintain monthly forecasts” no processo financial-reporting. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Forecast change? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-financial-reporting-project"></a>

### 399. financial-reporting-project — Calculate scoped projections

**Nível:** atividade · **Código:** GOVTIC-2.4.3.2 · **Arquivo:** [`financial-reporting-project.bpmn`](../../governance/process_reference/diagrams/financial-reporting-project.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/financial-reporting-project.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/financial-reporting-project.png)

**Elementos:** 1 startEvent, 2 serviceTask, 1 endEvent; 3 fluxos; 1 raias. Pool 1080 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Calculate scoped projections” no processo financial-reporting. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Build accrual or cash projection → Raise finance alerts → Activity completed.

<a id="diagram-financial-reporting-review"></a>

### 400. financial-reporting-review — Review and export financial evidence

**Nível:** atividade · **Código:** GOVTIC-2.4.3.3 · **Arquivo:** [`financial-reporting-review.bpmn`](../../governance/process_reference/diagrams/financial-reporting-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/financial-reporting-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/financial-reporting-review.png)

**Elementos:** 1 startEvent, 2 userTask, 1 endEvent; 3 fluxos; 2 raias. Pool 1080 × 560 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Review and export financial evidence” no processo financial-reporting. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Inspect carried commitments → Export the authorized projection → Activity completed.

<a id="diagram-control-test-procedures"></a>

### 401. control-test-procedures — Control-test procedure review

**Nível:** processo · **Código:** GOVTIC-5.2.5 · **Arquivo:** [`control-test-procedures.bpmn`](../../governance/process_reference/diagrams/control-test-procedures.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/control-test-procedures.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/control-test-procedures.png)

**Elementos:** 2 startEvent, 4 callActivity, 1 exclusiveGateway, 2 endEvent; 8 fluxos; 4 raias. Pool 2130 × 1120 px. Texto de 12 px ≈ 7.1 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade; visão geral ilegível em 1280 px.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_2` (XML L71) × `Flow_5` (XML L74).
- **Leitura visual:** Quatro raias e duas entradas para um ciclo pequeno; separar o uso do procedimento do processo de aprovação.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_decision` (XML L47): Returned, Approved. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 4 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `control-test-procedures-draft`, `control-test-procedures-submit`, `control-test-procedures-review`, `control-test-procedures-use`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 1; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Elaboração, submissão, decisão/devolução e captura da revisão aprovada para avaliação estão presentes. A captura usa início separado e não altera a revisão aprovada.

**Leitura do caminho inicial:** Test procedure needed → Prepare test procedures → Submit independent review → Review and publish the procedure → Procedure decision? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-control-test-procedures-draft"></a>

### 402. control-test-procedures-draft — Prepare test procedures

**Nível:** atividade · **Código:** GOVTIC-5.2.5.1 · **Arquivo:** [`control-test-procedures-draft.bpmn`](../../governance/process_reference/diagrams/control-test-procedures-draft.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/control-test-procedures-draft.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/control-test-procedures-draft.png)

**Elementos:** 1 startEvent, 3 userTask, 1 endEvent, 1 exclusiveGateway; 7 fluxos; 2 raias. Pool 1500 × 560 px. Texto de 12 px ≈ 10.1 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Fluxos atravessando caixas de rótulos:** 1 pares. `Flow_3` (XML L54) × `Flow_4` (XML L55).
- **Cruzamentos de fluxos sem junção:** 2 pares. `Flow_3` (XML L54) × `Flow_4` (XML L55); `Flow_3` (XML L54) × `Flow_5` (XML L56).
- **Trechos coincidentes de fluxos:** 4 pares. `Flow_3` (XML L54) × `Flow_4` (XML L55); `Flow_4` (XML L55) × `Flow_5` (XML L56); `Flow_4` (XML L55) × `Flow_6` (XML L57); `Flow_5` (XML L56) × `Flow_6` (XML L57).

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_origin` (XML L45): Generate missing tests, New test, Existing or carried-over test. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **bpmnlint recomendado:** fake-join: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Este detalhe representa 3 operação(ões) de “Prepare test procedures” no processo control-test-procedures. As alternativas deste detalhe estão materializadas nos gateways listados acima. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Procedure origin? → [ramificação; consultar SVG e gateway acima].

<a id="diagram-control-test-procedures-submit"></a>

### 403. control-test-procedures-submit — Submit independent review

**Nível:** atividade · **Código:** GOVTIC-5.2.5.2 · **Arquivo:** [`control-test-procedures-submit.bpmn`](../../governance/process_reference/diagrams/control-test-procedures-submit.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/control-test-procedures-submit.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/control-test-procedures-submit.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Submit independent review” no processo control-test-procedures. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `returned` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Submit the procedure revision → Activity completed.

<a id="diagram-control-test-procedures-review"></a>

### 404. control-test-procedures-review — Review and publish the procedure

**Nível:** atividade · **Código:** GOVTIC-5.2.5.3 · **Arquivo:** [`control-test-procedures-review.bpmn`](../../governance/process_reference/diagrams/control-test-procedures-review.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/control-test-procedures-review.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/control-test-procedures-review.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Review and publish the procedure” no processo control-test-procedures. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval`, `return` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Decide procedure approval → Activity completed.

<a id="diagram-control-test-procedures-use"></a>

### 405. control-test-procedures-use — Freeze the assessed procedure

**Nível:** atividade · **Código:** GOVTIC-5.2.5.4 · **Arquivo:** [`control-test-procedures-use.bpmn`](../../governance/process_reference/diagrams/control-test-procedures-use.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/control-test-procedures-use.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/control-test-procedures-use.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Freeze the assessed procedure” no processo control-test-procedures. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Capture the approved procedure for testing → Activity completed.

<a id="diagram-finding-dispositions"></a>

### 406. finding-dispositions — Finding disposition and control adjustment

**Nível:** processo · **Código:** GOVTIC-5.3.3 · **Arquivo:** [`finding-dispositions.bpmn`](../../governance/process_reference/diagrams/finding-dispositions.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/finding-dispositions.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/finding-dispositions.png)

**Elementos:** 2 startEvent, 3 callActivity, 1 endEvent; 5 fluxos; 2 raias. Pool 1500 × 560 px. Texto de 12 px ≈ 10.1 px ao ajustar a 1280 × 800.

**Visual:** Requer ajustes de roteamento/legibilidade.
- **Cruzamentos de fluxos sem junção:** 1 pares. `Flow_2` (XML L49) × `Flow_5` (XML L52).
- **Trechos coincidentes de fluxos:** 1 pares. `Flow_2` (XML L49) × `Flow_5` (XML L52).
- **Leitura visual:** Duas raias tornam o fluxo enxuto; o início pela página percorre um grande arco até a mesma decisão.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Interpretação de convergência:** múltiplas entradas não sincronizam tokens. Como os gateways existentes são XOR, não foi demonstrada necessidade de AND-join; o alerta fake-join é uma orientação de revisão, não erro automaticamente confirmado.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 3 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `finding-dispositions-queue`, `finding-dispositions-decide`, `finding-dispositions-apply`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** fake-join: 1; single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Atribuição de responsabilidade, decisão e aplicação aparecem, inclusive acesso direto pela página do achado. CORRECT/REPLAN/KEEP estão somente no rótulo da tarefa detalhada; a semântica de suas consequências está na documentação, não em gateways.
O texto de documentação menciona `deadline` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Deficient control assessment approved → Assign the pending disposition → Decide the finding disposition → Apply the disposition result → Work concluded.

<a id="diagram-finding-dispositions-queue"></a>

### 407. finding-dispositions-queue — Assign the pending disposition

**Nível:** atividade · **Código:** GOVTIC-5.3.3.1 · **Arquivo:** [`finding-dispositions-queue.bpmn`](../../governance/process_reference/diagrams/finding-dispositions-queue.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/finding-dispositions-queue.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/finding-dispositions-queue.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Assign the pending disposition” no processo finding-dispositions. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Create or refresh disposition responsibility → Activity completed.

<a id="diagram-finding-dispositions-decide"></a>

### 408. finding-dispositions-decide — Decide the finding disposition

**Nível:** atividade · **Código:** GOVTIC-5.3.3.2 · **Arquivo:** [`finding-dispositions-decide.bpmn`](../../governance/process_reference/diagrams/finding-dispositions-decide.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/finding-dispositions-decide.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/finding-dispositions-decide.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Leitura visual:** Tarefa única e legível; o nome informa opções, sem exibir seus desfechos.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** CORRECT, REPLAN e KEEP aparecem agrupados em uma userTask. A decisão pode permanecer atômica, mas os efeitos distintos precisam ser visíveis no processo pai ou no detalhe apply se o objetivo for explicar o fluxo de cada alternativa.
O texto de documentação menciona `deadline` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Choose CORRECT, REPLAN or KEEP → Activity completed.

<a id="diagram-finding-dispositions-apply"></a>

### 409. finding-dispositions-apply — Apply the disposition result

**Nível:** atividade · **Código:** GOVTIC-5.3.3.3 · **Arquivo:** [`finding-dispositions-apply.bpmn`](../../governance/process_reference/diagrams/finding-dispositions-apply.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/finding-dispositions-apply.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/finding-dispositions-apply.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.
- **Leitura visual:** Percurso automático direto; faltam distinções visuais dos resultados da disposição.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Aplicação dos diferentes resultados foi resumida em uma tarefa automática Link the action and draft baseline. Se o objetivo incluir explicar efeitos de CORRECT/REPLAN/KEEP, dividir as alternativas; a ausência não viola o XSD, mas reduz a completude explicativa.

**Leitura do caminho inicial:** Activity ready → Link the action and draft baseline → Activity completed.

<a id="diagram-execution-monitoring-maintenance"></a>

### 410. execution-monitoring-maintenance — Execution-monitoring maintenance

**Nível:** processo · **Código:** GOVTIC-6.1.4 · **Arquivo:** [`execution-monitoring-maintenance.bpmn`](../../governance/process_reference/diagrams/execution-monitoring-maintenance.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/execution-monitoring-maintenance.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/execution-monitoring-maintenance.png)

**Elementos:** 3 startEvent, 5 callActivity, 4 endEvent, 1 exclusiveGateway; 10 fluxos; 4 raias. Pool 2970 × 1120 px. Texto de 12 px ≈ 5.1 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas; visão geral ilegível em 1280 px.
- **Leitura visual:** Quatro raias representam três cenários independentes com muito vazio; separar ingestão, manutenção horária e análise manual.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **Decisões explícitas:** `Gateway_operation` (XML L66): Correction justified, Prepare measurement. Há 0 `conditionExpression` e 0 saídas `default`. Os rótulos documentam as alternativas, mas não são condições formais; explicitar predicados/saída residual se o modelo for intercambiado para execução.
- **Gatilho temporal incompleto:** `Event_hourly_start` (XML L44) “Hourly schedule”. Está como startEvent none, sem timerEventDefinition. O texto declara periodicidade, mas a notação não a representa; usar início timer com timeCycle, ou declarar que o agendador é externo ao escopo.
- **Inícios múltiplos:** são permitidos no BPMN, mas cada gatilho inicia uma instância. Os inícios none não formalizam relógio, comunicação nem interrupção de uma instância existente.
- **Decomposição:** 5 `callActivity` referenciam processos fora deste XML, sem declaração `import`. Destinos encontrados no conjunto local: `execution-monitoring-maintenance-collect`, `execution-monitoring-maintenance-recover`, `execution-monitoring-maintenance-reconcile`, `execution-monitoring-maintenance-correct`, `execution-monitoring-maintenance-measure`. Para intercâmbio autocontido, empacotar/importar as definições ou usar subprocesso local conforme a intenção.
- **bpmnlint recomendado:** single-blank-start-event: 1. As regras de estilo não equivalem, isoladamente, a infrações normativas.

**Completude e orientação:** Coleta por evento, recuperação/reconciliação horária e ações de análise estão separados por inícios. Hourly schedule precisa de timer; o evento de auditoria precisa de indicação de sinal/chamada se o objetivo for comunicar a automação.

**Leitura do caminho inicial:** Audited operation recorded → Collect observed process events → Process event recorded.

<a id="diagram-execution-monitoring-maintenance-collect"></a>

### 411. execution-monitoring-maintenance-collect — Collect observed process events

**Nível:** atividade · **Código:** GOVTIC-6.1.4.1 · **Arquivo:** [`execution-monitoring-maintenance-collect.bpmn`](../../governance/process_reference/diagrams/execution-monitoring-maintenance-collect.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/execution-monitoring-maintenance-collect.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/execution-monitoring-maintenance-collect.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Collect observed process events” no processo execution-monitoring-maintenance. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Ingest audited transitions → Activity completed.

<a id="diagram-execution-monitoring-maintenance-recover"></a>

### 412. execution-monitoring-maintenance-recover — Recover missing observations

**Nível:** atividade · **Código:** GOVTIC-6.1.4.2 · **Arquivo:** [`execution-monitoring-maintenance-recover.bpmn`](../../governance/process_reference/diagrams/execution-monitoring-maintenance-recover.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/execution-monitoring-maintenance-recover.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/execution-monitoring-maintenance-recover.png)

**Elementos:** 1 startEvent, 1 serviceTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Recover missing observations” no processo execution-monitoring-maintenance. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Recover from immutable audit evidence → Activity completed.

<a id="diagram-execution-monitoring-maintenance-reconcile"></a>

### 413. execution-monitoring-maintenance-reconcile — Rebuild and reconcile projections

**Nível:** atividade · **Código:** GOVTIC-6.1.4.3 · **Arquivo:** [`execution-monitoring-maintenance-reconcile.bpmn`](../../governance/process_reference/diagrams/execution-monitoring-maintenance-reconcile.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/execution-monitoring-maintenance-reconcile.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/execution-monitoring-maintenance-reconcile.png)

**Elementos:** 1 startEvent, 2 serviceTask, 1 endEvent; 3 fluxos; 1 raias. Pool 1080 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 2 operação(ões) de “Rebuild and reconcile projections” no processo execution-monitoring-maintenance. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Replay pending execution projections → Reconcile source and observed execution → Activity completed.

<a id="diagram-execution-monitoring-maintenance-correct"></a>

### 414. execution-monitoring-maintenance-correct — Correct observed event time

**Nível:** atividade · **Código:** GOVTIC-6.1.4.4 · **Arquivo:** [`execution-monitoring-maintenance-correct.bpmn`](../../governance/process_reference/diagrams/execution-monitoring-maintenance-correct.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/execution-monitoring-maintenance-correct.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/execution-monitoring-maintenance-correct.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Correct observed event time” no processo execution-monitoring-maintenance. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.

**Leitura do caminho inicial:** Activity ready → Record an event-time correction → Activity completed.

<a id="diagram-execution-monitoring-maintenance-measure"></a>

### 415. execution-monitoring-maintenance-measure — Prepare monitoring evidence

**Nível:** atividade · **Código:** GOVTIC-6.1.4.5 · **Arquivo:** [`execution-monitoring-maintenance-measure.bpmn`](../../governance/process_reference/diagrams/execution-monitoring-maintenance-measure.bpmn) · [SVG](../../artifacts/bpmn-audit-2026-10-14/svg/execution-monitoring-maintenance-measure.svg) · [PNG](../../artifacts/bpmn-audit-2026-10-14/png/execution-monitoring-maintenance-measure.png)

**Elementos:** 1 startEvent, 1 userTask, 1 endEvent; 2 fluxos; 1 raias. Pool 870 × 280 px. Texto de 12 px ≈ 12.0 px ao ajustar a 1280 × 800.

**Visual:** Organização simples, sem colisões detectadas.

**Notação:** XML válido no XSD; eventos e conectividade básicos presentes. Não há nós inalcançáveis nem nós sem caminho possível até um fim.
- **bpmnlint recomendado:** sem apontamentos.

**Completude e orientação:** Este detalhe representa 1 operação(ões) de “Prepare monitoring evidence” no processo execution-monitoring-maintenance. A ausência de gateway é aceitável para uma operação atômica; o resultado de negócio pode ser roteado no processo pai. Não se certificou a equivalência de todas as guardas internas com o runtime.
O texto de documentação menciona `approval`, `independent` sem gateway neste arquivo. Isso é uma pista para revisão de granularidade, não uma conclusão automática de elemento ausente: a tarefa pode encapsular a regra e o processo pai pode representar a decisão.

**Leitura do caminho inicial:** Activity ready → Prepare a period measurement → Activity completed.
