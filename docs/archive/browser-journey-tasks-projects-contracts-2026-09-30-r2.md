# Jornada de navegador — Tasks, Projetos e Contratos (rodada 2)

Data: 30/09/2026. Instância local: http://127.0.0.1:8084/ (`govtic-acceptance`).

## Método e contexto

Jornada real de navegador, logins pela interface, contas públicas de demonstração e registros sintéticos identificados. Achados registrados incrementalmente assim que confirmados. O levantamento inicial não alterou a aplicação; as correções solicitadas posteriormente estão registradas ao final.

O [relatório anterior](browser-journey-acceptance-tasks-projects-contracts-2026-09-30.md) foi preservado. Durante o levantamento, a imagem servida era `6129a13f116f2a88ec709539f448d5995dfdd08c291bf3be2f0be7a201c7b935`, container criado em 30/09/2026 às 00:55 -03. A atualização posterior está documentada na seção de correções.

Evidências: `artifacts/tests/browser-journey-2026-09-30-r2/` (ignorado pelo Git). Git inicialmente limpo. A avaliação incide na instância servida.

## Problemas confirmados

### R01 — Texto interno continua exposto como responsável da revisão (P2)

- Perfil: `elena.contratos`.
- Caminho: Contratos → Revisões contratuais.
- Observado: `== sync, corrected by elderman ==` entre autor e revisor.
- Esperado: identificação institucional clara do revisor. Reconfirma A03 do relatório anterior na versão servida.
- URL: `/manage/portfolio/contracts/performance-reviews/`.
- Evidência: [R01.png](../../artifacts/tests/browser-journey-2026-09-30-r2/R01.png).

Registrado em: 2026-09-30T11:58:15.892Z.

### R02 — Filtro de contratos emprega termos de ativos e críticos em inglês (P3)

- Perfil: `elena.contratos`. Contratos → Filters → Focus.
- Observado: `Assets`, `Assets requiring action`, `Critics That Require Action`.
- Esperado: termos que descrevam contratos ativos e contratos críticos que exigem ação. Reconfirma A04.
- Evidência: [R02.png](../../artifacts/tests/browser-journey-2026-09-30-r2/R02.png).

Registrado em: 2026-09-30T11:59:31.486Z.

### R03 — Título de revisões contratuais duplicado em português (P3)

- Perfil: `operator.local`. Contratos → Revisões contratuais.
- Observado: título `Revisões contratuais contratuais`. Esperado: `Revisões contratuais`. Reconfirma A01.
- Evidência: [R03.png](../../artifacts/tests/browser-journey-2026-09-30-r2/R03.png).

Registrado em: 2026-09-30T11:59:45.248Z.

### R04 — Abas de situação com gênero e número inconsistentes (P3)

- Perfil: `operator.local`, interface em português.
- Projetos: `Ativo`, `Planejada`, `Pausado`, `Concluída`, `Cancelada`, `Todas`. Contratos: `Encerrada`, `Todas`.
- Esperado: concordância com projetos/contratos. Reconfirma A02.
- Evidência: [R04.png](../../artifacts/tests/browser-journey-2026-09-30-r2/R04.png), `operator.local.json`.

Registrado em: 2026-09-30T11:59:45.661Z.

### R05 — Consulta avançada aplicada fica invisível e sem limpeza direta (P2)

- Perfil: `elena.contratos`. Tasks → Filters → Query = `priority = LOW` → Filter.
- Observado: lista vazia, filtros recolhidos, sem chip da consulta nem Clear Filters.
- Esperado: exibir consulta ativa e permitir removê-la pela ação usual. Reconfirma A05.
- Evidência: [R05.png](../../artifacts/tests/browser-journey-2026-09-30-r2/R05.png).

Registrado em: 2026-09-30T11:59:56.680Z.

### R06 — Ação Fix do vínculo de planejamento retorna à mesma configuração sem resolver pendência (P2)

- Perfil: `marta.projetos`. Projeto `JRN-R2-0930` → Settings → Before starting the project.
- A pendência pede vínculo com ação planejada e oferece `Fix`; clicar retorna à própria página `edit/`, sem campo para associar ação de plano.
- Esperado: destino que permita resolver o vínculo ou explicação de quem deve fazê-lo. O gerente fica sem caminho útil para liberar o início.
- URL: `/manage/portfolio/projects/fdb7f4f7-5bc1-4516-8f5a-b522954f11da/edit/`.
- Evidência: [R06.png](../../artifacts/tests/browser-journey-2026-09-30-r2/R06.png) e project-settings.json.

Registrado em: 2026-09-30T12:01:14.605Z.

### R07 — Ação do cenário de aceitação não permite vincular novo projeto (P2, dados de aceitação)

- Perfis: `marta.projetos` criou projeto; `bruno.governanca` tentou associá-lo à ação demonstrativa `ACE-ACAO-01`.
- Caminho: planejamento institucional → Plan → Actions and delivery → ACE-ACAO-01 → Action execution → selecionar `JRN-R2-0930` → Link Project.
- Observado: `Define the chosen solution and authorized execution scope before linking work.` O projeto continua com Start Project desabilitado.
- Impacto: cenário de aceitação não oferece o pré-requisito necessário para percorrer criação → vinculação → execução. O bloqueio de integridade é esperado; o problema é a fixture incompleta para essa jornada.
- Evidência: [R07.png](../../artifacts/tests/browser-journey-2026-09-30-r2/R07.png), planning-link-rejected.json. Nenhum vínculo foi fabricado no banco.

Registrado em: 2026-09-30T12:03:34.360Z.

### R08 — Tarefa manual pode ser criada mas não oferece caminho para liberar execução (P2)

- Perfil: `marta.projetos`. Tasks → New Task → título `JRN-R2 atividade individual` → Save → Start/resume.
- Observado: erro `Link this activity or its routine to an authorized plan action before starting.` O detalhe não orienta como associar o plano; Edit não oferece vínculo.
- Esperado: informar requisito e encaminhar para vínculo autorizado. Reconfirma A06 do relatório anterior.
- Registro: `ebae9b76-1217-4672-9495-014abb817940`.
- Evidência: [R08.png](../../artifacts/tests/browser-journey-2026-09-30-r2/R08.png), manual-task-edit.json.

Registrado em: 2026-09-30T12:04:20.381Z.

### R09 — Exportação fica pendente e rotina não gera ocorrências: worker ausente na aceitação (P2, ambiente)

- Perfis: `elena.contratos` (CSV) e `marta.projetos` (rotina).
- Contratos → Export contracts → Full CSV: job `934036d3-e7c9-471f-a08a-6b7f7de35702` permaneceu Pending após 60 segundos e recarga. A página afirma que o worker está gerando o arquivo.
- Rotina ativa `JRN-R2 rotina semanal` mantém uma ocorrência de 30/09 aguardando geração e Last successful generation sem valor.
- Diagnóstico local: `podman ps -a --filter name=govtic-acceptance_worker` não retorna container; web executa somente Gunicorn.
- Esperado: worker de aceitação operacional, geração de ocorrência e download do CSV; comunicar indisponibilidade quando não há processamento. Não atribuído defeito ao algoritmo gerador.
- Evidência: [R09.png](../../artifacts/tests/browser-journey-2026-09-30-r2/R09.png), export-requested.json e routine.json.

Registrado em: 2026-09-30T12:06:31.238Z.

**Complemento de R07:** no projeto ágil já ativo `ACE-PRJ-03`, Bruno criou a tarefa sintética `43a00cf3-7094-40c6-9f8c-7918abf2fcee`. Change status também bloqueia In progress e Completed com a mesma mensagem de solução/escopo. Portanto o impedimento afeta tarefas novas em projeto demonstrativo preexistente, além da associação de projeto novo. Evidência: `agile-blocked.png`.

## Resultado consolidado

**9 achados confirmados: 6 P2 e 3 P3.** Sete são problemas de interface/jornada (R01–R06 e R08); dois são impedimentos de ambiente/dados de aceitação (R07 e R09). Seis revalidam achados anteriores. Não foi feito rebuild; portanto a persistência desses seis achados não comprova falha das correções que existem no repositório.

A exportação de R09 continuou pendente na última consulta, **450 segundos** depois da solicitação (`export-final.json`). A rotina foi pausada ao final para não gerar ocorrências futuras do cenário sintético.

## Perfis e acesso observado

Login real pela interface, contextos separados, sem injetar sessões. Chromium: dez perfis e 40 aberturas na matriz inicial. HTTP 200 significa abertura, não autorização irrestrita de alteração.

| Perfil | Tasks | Projetos | Contratos | Revisões contratuais |
| --- | --- | --- | --- | --- |
| admin.local | 200 | 403 | 403 | 403 |
| marta.projetos | 200 | 200 | 403 | 403 |
| bruno.governanca | 200 | 200 | 200 | 200 |
| elena.contratos | 200 | 403 | 200 | 200 |
| fabio.fiscal | 200 | 200 | 200 | 200 |
| iris.leitora | 200 | 200 | 200 | 200 |
| katia.tic | 200 | 200 | 200 | 200 |
| joao.multifuncao | 200 | 403 | 200 | 200 |
| hugo.auditor | 200 | 403 | 403 | 403 |
| operator.local | 200 | 200 | 200 | 200 |

A documentação genérica de personas não contém todos os papéis adicionais da carga sintética. Verificação somente de leitura no banco de aceitação confirmou que Katia também possui `ACCEPTANCE_WORK_MANAGER` global: ela pode ler/gerir tarefas locais e baixar seu anexo. Isso **não foi classificado como vazamento entre unidades**. Seu papel de gestão contratual continua limitado a TIC; o contrato ADM foi corretamente recusado.

Evidências: `matrix.json`, arquivos por usuário e `direct-access.json`.

## Jornadas realizadas

### Tasks e submenus

- Listas, Kanban e caixas Mine, Task pools, Following, Managed by me e Operation; Rotinas, Fluxos e Políticas de filas. Foram 90 navegações complementares entre Tasks, detalhes e subpáginas de Projetos/Contratos com seis perfis (`navigation.json`). Recusas de URLs diretas sem autorização foram separadas de links quebrados; nenhum erro 5xx apareceu nesse levantamento.
- Marta criou tarefa própria; validou impedimento de início (R08), acompanhamento e presença em Following.
- Envio e download real de arquivo TXT pelo navegador, com conteúdo conferido. Iris e Fabio receberam 403 no detalhe e download direto da tarefa. Katia teve acesso conforme seu papel adicional global.
- Rotina semanal criada, prévia de calendário conferida, ativada e posteriormente pausada com motivo. A ocorrência não foi gerada (R09).
- Fluxos abriram, mas a lista estava vazia. Políticas de filas foram percorridas como consulta; não foram alteradas políticas institucionais.
- Bruno criou tarefa sintética no projeto ágil ativo ACE-PRJ-03. Incluiu item de checklist, marcou-o e adicionou comentário. Bloqueio com justificativa funcionou; cancelamento com justificativa funcionou. Início e conclusão ficaram impedidos por R07.
- Arrastar essa tarefa no Kanban para In progress exibiu a mensagem de impedimento e restaurou o cartão em To do; nenhuma mudança indevida de status foi observada. Evidência: `kanban-rejected.png`.

### Projetos

- Marta criou projeto tradicional, vinculou serviço pelo formulário, configurou exigência de checklist, criou item com responsável, estimativa de quatro horas e datas de 01/10 a 07/10/2026.
- Tentativa de vínculo com ação do planejamento usando Bruno foi rejeitada por R07. O botão de início do projeto permaneceu desabilitado.
- Gantt: escalas Month/Day/Week, Collapse all/Expand All, baseline inicial e exportação MS Project exercitados. XML baixado e analisado com parser; contém a tarefa criada. Evidências: `project-export.xml`, `gantt.png`, `baseline-created.json`.
- Navegação pelas páginas visíveis de resumo, trabalho, equipe, gestão e histórico conforme perfil. Backlog e Sprints do projeto ágil abriram para Katia, proprietária de produto; os papéis de participação não foram confundidos com gestão do projeto.
- Katia, Iris e Fabio receberam 403 ao tentar editar o projeto de Marta ou criar item nele por URL direta.

### Contratos

- Elena criou contrato ADM; adicionou instrumento original com vigência 01/10/2026–30/09/2027 e valor R$ 12.000; cadastrou a si como gestora. Pendências de vigência, valor e gestor desapareceram após esses cadastros.
- Fabio criou revisão de outubro/2026: valor bruto R$ 1.000, glosa justificada de R$ 100 e aceito R$ 900. Enviou para Elena; ela devolveu com motivo; Fabio corrigiu o relatório e reenviou; Elena aprovou pela confirmação da interface.
- Valor aceito permaneceu R$ 900. Mensagem de aprovação informa congelamento da memória de cálculo. Tentativa posterior de edição pelo autor retornou 403 com explicação de revisão não editável (`approved-review-edit.json`).
- Elena registrou liquidação de R$ 900 pelo link da revisão. O formulário preencheu valor/referência; a página alertou corretamente que o liquidado excedia o empenhado, pois esse cenário não tinha empenho.
- Elena alterou situação para Renewal e informou a data de início. Não houve criação observada de fluxo de renovação; a seção permaneceu sem fluxo iniciado.
- Encerramento: ausência de justificativa bloqueada pelo formulário; com estágio e justificativa preenchidos, contrato passou a Closed/Completed e ofereceu Reopen contract (`contract-closed.json`).
- Katia não abriu contrato ADM (404), edição ou nova revisão (403). Iris leu o contrato, mas recebeu 403 na edição/criação de revisão. Fabio abriu revisão no seu escopo e não editou o cadastro principal. Os subformulários de instrumentos, responsáveis, lançamentos e obrigações abriram com 200 para Fabio, conforme ações expostas naquele escopo (`inspector-subforms.json`); não foram confundidos com edição do cadastro principal.
- Exportação CSV solicitada pela interface, sem arquivo disponível até o fim (R09).

### Navegadores, responsividade e acessibilidade

- Chromium foi usado para as jornadas de escrita e revisão entre usuários.
- Firefox: mais 12 aberturas com Marta, Elena e Iris, nas quatro listas principais; resultados de acesso iguais aos de Chromium, sem erro JavaScript capturado (`firefox.json`).
- Oito páginas em 1440×900 e 390×900: Tasks, detalhe da tarefa, rotina, Projetos, Gantt, Contratos, detalhe contratual e revisões. **16 análises axe** com regras WCAG 2 A/AA e 2.1 AA: nenhuma violação detectada; nenhum overflow horizontal do documento. Gantt móvel foi capturado ainda no estado vazio, antes do cadastro do item.
- Capturas móveis de Gantt e contrato inspecionadas visualmente. Menu móvel abriu; Escape fechou o menu; seção de filtros abriu por foco + Enter.
- Nenhum erro JavaScript foi capturado nas sessões registradas (`session-errors.json`). Não equivale a avaliação com leitor de tela ou certificação WCAG.

## Registros sintéticos e efeitos da jornada

| Registro | Identificador | Estado final |
| --- | --- | --- |
| Tarefa própria de Marta | `ebae9b76-1217-4672-9495-014abb817940` | To do; acompanhada, com anexo TXT |
| Rotina semanal | `a6e34e94-a3ae-4907-a79f-1f85aaca1b54` | Paused; nenhuma ocorrência gerada |
| Projeto tradicional | `fdb7f4f7-5bc1-4516-8f5a-b522954f11da` | Planned; serviço associado e baseline registrada |
| Item do projeto novo | `b9c05893-5763-4ace-b6df-94bce3548bb4` | To do, datas e quatro horas estimadas |
| Tarefa no ACE-PRJ-03 preexistente | `43a00cf3-7094-40c6-9f8c-7918abf2fcee` | Cancelled; checklist concluído e comentário |
| Contrato ADM | `901db6c2-da2f-414e-bde9-42172d952e83` | Closed; instrumento, gestora e lançamento sintéticos |
| Revisão contratual | `6f2225d3-df03-4fc7-a1a2-323795c22404` | Approved; R$ 900 aceitos |
| Exportação contratual | `934036d3-e7c9-471f-a08a-6b7f7de35702` | Pending |

O projeto ágil preexistente recebeu apenas a nova tarefa sintética, posteriormente cancelada; as atividades anteriores não foram editadas. Criações e transições podem atualizar agregados, histórico e notificações internos da aceitação. Os registros foram mantidos para reprodução.

## Limitações e verificação do trabalho

- A jornada cobre os cenários acima, não todas as combinações de papel, registro, campo e estado. Não foram exercitados importação MS Project, criação/fechamento de Sprint, configuração de templates de fluxo, integração GLPI, concorrência, entrega de e-mail ou WebKit.
- O ciclo iniciar/retomar/concluir de tarefas ficou impedido por R07/R08; CSV e ocorrências de rotina, por R09. Não foram removidas as validações nem inseridos vínculos diretamente no banco para contornar os bloqueios.
- Tentativa inicial de executar `work.spec.js`: os dois testes falharam por seletores em inglês contra a preferência persistida em português de `operator.local` (Tasks e Code). Essas falhas do ensaio automatizado não foram contadas como defeitos funcionais. As jornadas descritas foram executadas separadamente com perfis/seletores adequados. Não houve execução da suíte completa.
- Nenhuma alteração de código de aplicação, migração, rebuild, staging ou commit. Relatório anterior preservado; esta rodada acrescenta este arquivo Markdown e evidências ignoradas pelo Git.

## Correção dos achados — 30/09/2026

Solicitação posterior: corrigir um a um. O levantamento acima permanece como histórico da imagem anterior.

- R01–R05 e R08: correções já existiam no código; foram implantadas com a atualização da imagem local e revalidadas no navegador.
- R06: fallback do aviso de planejamento aponta para o planejamento tático e informa que um gestor de planejamento deve criar o vínculo na ação. Eliminado o link circular para Settings; testes de configuração ampliados.
- R07: verificação da carga sintética passa a exigir planejamento executável para cada projeto demonstrativo, incluindo escopo, solução selecionada e confirmação do vínculo. A base anterior também tinha inconsistência entre indicador e nível de objetivo, detectada ao tentar revisão pelos serviços normais. Foi preservada como `govtic_acceptance_before_r2_20260930` no mesmo PostgreSQL; uma nova base `govtic_acceptance` recebeu as migrations existentes e o cenário atualizado. Nenhuma aprovação antiga foi alterada e nenhum bloqueio de planejamento foi desativado. Dump adicional: `artifacts/tests/browser-journey-2026-09-30-r2/pre-fix-acceptance.dump`. Os identificadores do levantamento inicial permanecem na base arquivada; não são os identificadores do cenário atual.
- R09: a página agora distingue exportação na fila de processamento iniciado. O worker foi iniciado e validado com exportação e geração de ocorrência reais.

### Resultado individual

| Achado | Estado após correção | Evidência de revalidação |
| --- | --- | --- |
| R01 | Resolvido na aceitação | Elena visualiza `Reviewer: Joao Multifuncao`; texto interno removido. `fix-R01.json`. |
| R02 | Resolvido na aceitação | Opções `Active contracts`, `Contracts requiring action` e `Critical contracts requiring action`. `fix-R02.json`. |
| R03 | Resolvido na aceitação | Título em português `Revisões contratuais`, sem duplicação. `fix-R03.json`. |
| R04 | Resolvido na aceitação | Abas de Projetos: Ativos, Planejados, Pausados, Concluídos, Cancelados, Todos; Contratos inclui Encerrados. `fix-R04-projects.json`, `fix-R04-contracts.json`. |
| R05 | Resolvido na aceitação | Aplicar `priority = LOW` mostra chip Query; Clear Filters remove consulta e chip. `fix-R05-active.json`, `fix-R05-cleared.json`. |
| R06 | Resolvido na aceitação | Aviso explica quem faz o vínculo; Fix aponta para planejamento tático. Botão de início continua desabilitado enquanto não vinculado. Regressão em `work.spec.js`, Chromium e Firefox. |
| R07 | Resolvido no cenário atual | Bruno vinculou novos projetos à ação ACE-ACAO-01; operador iniciou projeto, executou tarefa e concluiu projeto. Verificador da carga e teste de regressão rejeitam escopo vazio e solução em rascunho. |
| R08 | Resolvido na aceitação | Marta recebeu orientação na criação/detalhe; início sem vínculo foi recusado. Bruno vinculou pela interface; Marta iniciou e concluiu a tarefa. `fix-R08-guidance.json`, `fix-R08-blocked.json`, `fix-R08-completed.json/png`. |
| R09 | Resolvido na aceitação | Página mostrou Pending com mensagem de fila antes de iniciar o worker, depois Ready. CSV de contratos baixado (996 bytes, cabeçalho e registros conferidos). Rotina gerou uma ocorrência e zerou pendências. `fix-export-pending.json/png`, `fix-export-ready.json`, `fix-contracts.csv`, `fix-routine-generated.json/png`. |

### Validação final e efeitos

- **105 testes Python aprovados**: 67 em aceitação sintética/configuração de projetos/consultas/execução flexível, incluindo caso lento de carga completa; 38 em importação/exportação e registro de exportadores. Logs: `fix-regressions.log` e `export-regressions.log`.
- **4 testes de navegador aprovados** em Chromium e Firefox: navegação e ciclo completo de projeto/tarefa. Incluem vínculo por outro papel, impedimento de fechar projeto com tarefa aberta, checklist, início, bloqueio com motivo, retomada, comentário, conclusão da tarefa e conclusão do projeto. Larguras de 390, 768 e 1440 px. Log: `fix-work-browser.log`.
- Corrigida a automação de `work.spec.js`: idioma explicitado pela interface, caminho do projeto separado da query de escopo e seletores compatíveis com parâmetros de URL. As falhas intermediárias desses seletores não foram atribuídas à aplicação.
- Repetidas **40 navegações com dez perfis**, mantendo os mesmos resultados de acesso do levantamento original e nenhum erro JavaScript capturado (`fix-matrix.json`).
- **8 análises axe**, em 1440×900 e 390×900, nas páginas de tarefa, rotina, exportação e revisões contratuais: nenhuma violação nas regras WCAG 2 A/AA e 2.1 AA, nenhum overflow horizontal (`fix-axe.json`). Não equivale a certificação de acessibilidade.
- Imagem atual de web e worker: `ce6d1f3366bc46b1d4320afc026ec2f1c5e4f3f393a5821bbfde0a0def769a8f`. Inicialização, aplicação, proxy, worker e dependências saudáveis. TLS do GLPI foi reiniciado para recuperar falha do runtime Podman; volumes preservados.
- Nenhuma migration nova. As migrations existentes foram aplicadas à nova base local; `migrate --check` passou. Cadeia de auditoria verificada: `status=ok`, 3.418 eventos, em 30/09/2026 às 12:31:38 UTC.
- `verify_synthetic_data()` passou também no PostgreSQL da aceitação, após as jornadas, incluindo os três projetos demonstrativos e seus vínculos executáveis (`fix-seed-verify.log`).
- Tarefa manual de revalidação: `ba96cf70-dd0b-4504-9877-334747831e1b`, Completed. Rotina: `ae180f82-cf48-4811-8d6b-645801df0c08`, pausada após comprovar geração para não continuar criando tarefas. Exportação: `d6b8edad-7bd5-49e7-8abc-b8b3e46ac3db`, Ready. Registros de ensaio foram mantidos na aceitação.
- Ruff e `git diff --check` aprovados. Alterações sem staging e sem commit; relatório anterior preservado. Não foi executada a suíte completa nem WebKit nesta correção.
