# Jornada na instância de aceitação local — Tasks, Projetos e Contratos

Data: 2026-09-30. Instância: http://127.0.0.1:8084/.

## Escopo

Jornadas reais de Chromium com login pelos usuários de demonstração, menus, listas, detalhes, formulários, ações e limites de permissão. Os achados são adicionados assim que confirmados. Esta revisão observa a versão efetivamente servida na aceitação; alterações presentes somente na árvore de trabalho não são consideradas implantadas.

## Problemas confirmados

Seis achados: três P2 (impacto funcional/clareza operacional) e três P3 (texto/localização). Cada achado foi gravado durante sua confirmação, sem aguardar o fechamento da jornada.

### A01 — Título duplicado nas revisões contratuais em português (P3)

- Perfil: `operator.local`.
- Reprodução: Contratos → Revisões contratuais, em português.
- Observado: título “Revisões contratuais contratuais”. Esperado: “Revisões contratuais”.
- URL: `/manage/portfolio/contracts/performance-reviews/`.
- Evidência: [A01.png](../../artifacts/tests/browser-journey-acceptance-2026-09-30/A01.png).

### A03 — Texto interno exposto na identificação da pessoa revisora (P2)

- Perfil: `elena.contratos`; também visível a `joao.multifuncao`.
- Reprodução: abrir a lista de revisões contratuais com revisões que possuem revisor.
- Observado: “Elena Contratos == sync, corrected by elderman == Joao Multifuncao” na coluna de responsável.
- Esperado: rótulo institucional “Reviewer”/“Revisor(a)”; o texto interno deixa ambígua a responsabilidade pela decisão.
- URL: `/manage/portfolio/contracts/performance-reviews/`.
- Evidência: [A03.png](../../artifacts/tests/browser-journey-acceptance-2026-09-30/A03.png).

### A04 — Filtro Focus usa termos incorretos para contratos em inglês (P3)

- Perfil: `elena.contratos`.
- Reprodução: Contratos → Filters → Focus.
- Observado: “Assets”, “Assets requiring action” e “Critics That Require Action”.
- Esperado: “Active contracts”, “Contracts requiring action” e “Critical contracts requiring action”. Os rótulos atuais não descrevem o conjunto filtrado.
- URL: `/manage/portfolio/contracts/`.
- Evidência: [A04.png](../../artifacts/tests/browser-journey-acceptance-2026-09-30/A04.png).

### A05 — Consulta avançada ativa não aparece entre os filtros e não pode ser limpa pela ação usual (P2)

- Perfil: `elena.contratos`.
- Reprodução: Tasks → Filters → Query = `priority = LOW` → Filter.
- Observado: lista sem resultados, opções recolhidas, sem chip da consulta e sem “Clear Filters”.
- Esperado: mostrar a consulta aplicada e disponibilizar limpeza. Sem isso, a ausência de tarefas não tem explicação visível e exige reabrir as opções e apagar o campo.
- URL: `/manage/tasks/?query=priority%20%3D%20LOW`.
- Evidência: [A05.png](../../artifacts/tests/browser-journey-acceptance-2026-09-30/A05.png).

### A02 — Abas de situação com gênero e número inconsistentes em português (P3)

- Perfil: `operator.local`.
- Reprodução: abrir Projetos e Contratos em português.
- Projetos: “Ativo”, “Planejada”, “Pausado”, “Concluída”, “Cancelada”, “Todas”; Contratos usa “Encerrada” e “Todas”.
- Esperado: rótulos coerentes com os substantivos de cada módulo.
- Evidência: [A02.png](../../artifacts/tests/browser-journey-acceptance-2026-09-30/A02.png).

### A06 — Tarefa manual criada sem caminho para atender ao requisito de planejamento (P2)

- Perfil: `marta.projetos`.
- Reprodução: New Task → preencher título e responsável padrão → Save → Start/resume.
- Observado: criação aceita sem vínculo; execução recusada com “Link this activity or its routine to an authorized plan action before starting.” O formulário Edit não possui campo de ação de plano; o detalhe não oferece ação/link para estabelecer o vínculo.
- Esperado: informar o requisito antes da criação e oferecer o caminho autorizado para vincular a tarefa. A validação de planejamento deve permanecer; o problema é o impasse na jornada.
- Registro: `ee0c7b79-0108-4bcf-950c-81abc5de0999`. Evidência: [A06.png](../../artifacts/tests/browser-journey-acceptance-2026-09-30/A06.png).

## Cobertura e resultados

### Ambiente e método

- Chromium real com contextos separados, login pela interface e senha da fixture. Não houve injeção de sessão nem cópia do banco.
- Servidor efetivamente acessado: `http://127.0.0.1:8084/`, stack `govtic-acceptance`.
- Imagem web: `6129a13f116f2a88ec709539f448d5995dfdd08c291bf3be2f0be7a201c7b935`; criada em 2026-09-30 00:52:35 (America/Sao_Paulo). O relatório descreve essa implantação, não comprova o estado das alterações staged.
- Dez usuários distintos. Matriz observada de acesso às listas abaixo; “200” indica abertura, sem presumir permissão de alteração.

| Usuário / cenário | Tasks | Projetos | Contratos | Revisões |
| --- | --- | --- | --- | --- |
| admin.local / administração | 200 | 403 | 403 | 403 |
| marta.projetos / gestão de projeto | 200 | 200 | 403 | 403 |
| bruno.governanca / governança | 200 | 200 | 200 | 200 |
| elena.contratos / gestão contratual | 200 | 403 | 200 | 200 |
| fabio.fiscal / fiscalização ADM e leitura geral | 200 | 200 | 200 | 200 |
| iris.leitora / leitura | 200 | 200 | 200 | 200 |
| katia.tic / gestão com escopo TIC | 200 | 200 | 200 | 200 |
| joao.multifuncao / múltiplos papéis | 200 | 403 | 200 | 200 |
| hugo.auditor / auditoria | 200 | 403 | 403 | 403 |
| operator.local / operação em português | 200 | 200 | 200 | 200 |

Os nomes dos usuários são cenários de demonstração; a autorização observada é a configuração atual da instância. Administração e auditoria não foram tratadas como acesso universal.

### Tasks

- Menus/listas e acesso direto com todos os usuários; consulta avançada e estado vazio (A05).
- Rotinas e fluxos abriram para Marta, Elena e Iris. Políticas de pool abriram para Marta e recusaram Elena/Iris (403).
- Marta criou tarefa manual própria, adicionou item de checklist e comentário, verificou sua presença no Kanban. Tentativa de iniciar manteve “To do” com erro de planejamento (A06).
- Leitor, auditor e administrador não acessaram a tarefa privada de Marta por URL direta (403).
- Não foram detectados erros JavaScript nas aberturas da matriz.

### Projetos

- No projeto próprio de Marta: Overview, Scope and tasks/Gantt, Team, Management, Settings, History e registro de mudanças abriram com 200.
- Novo projeto planejado criado pela interface, com unidade TIC, Marta como gerente e período de 01/10 a 30/11/2026.
- Item criado com responsável, quatro horas estimadas e datas de 01/10 a 07/10/2026. Gantt renderizou; alternância Day/Month/Week funcionou sem erro JavaScript.
- “More Schedule Actions” → “Export to MS Project” baixou XML válido e contendo a entrega, o item, datas e recurso Marta. Arquivo em `artifacts/tests/browser-journey-acceptance-2026-09-30/project-export.xml`.
- Iris abriu o resumo do projeto (200), não abriu o Gantt interno (404), não editou nem criou item por URL direta (403).

### Contratos e revisão entre usuários

- Elena criou contrato sintético ADM; detalhe mostrou corretamente pendências de duração, valor e gestor.
- Fabio criou revisão de setembro/2026 com valor bruto R$ 1.000 e recomendação “Accept fully”; salvou rascunho, enviou a Elena e verificou “In review”. O autor não recebeu botão de aprovação na linha.
- Elena recebeu a revisão, confirmou a ação na interface e verificou “Approved”. O texto interno A03 também reapareceu nessa revisão nova.
- Katia/TIC: contrato ADM recusado no detalhe (404), edição/criação de revisão (403), revisão ausente na lista com `mine=0`.
- Iris: contrato ADM e revisão final visíveis; edição/criação de revisão recusadas (403).
- Fabio: detalhe permitido, edição recusada (403), formulário de revisão autorizado para ADM (200).

### Responsividade e acessibilidade

- Listas Tasks, Projetos e Contratos verificadas com `operator.local` a 1440×900 e 390×900.
- Axe, regras WCAG 2 A/AA e 2.1 AA: nenhuma violação nessas seis páginas. Não houve overflow horizontal do documento; tabelas usam área interna de rolagem.
- Capturas das listas foram preservadas; a captura móvel de Contratos foi inspecionada visualmente.

### Registros de teste mantidos na aceitação

| Registro | Identificação | Resultado |
| --- | --- | --- |
| Tarefa manual | `ee0c7b79-0108-4bcf-950c-81abc5de0999` — JRN-ACE-0930 validar entrega individual | To do; checklist e comentário sintéticos |
| Projeto | `482e5f80-ae33-4742-b8a3-d08e9a2b3a38` — JRN-ACE-0930 | Planned, TIC; item JRN-ACE item do projeto |
| Contrato | `9cfa0c8b-22ce-4e87-ba89-251c28570988` — JRN-ACE-ADM-0930/2026 | Active, ADM |
| Revisão | Setembro/2026 do contrato acima | Approved; Fabio autor, Elena revisora |
| Exportação CSV contratual | `ea9e2ebc-02ea-4504-9ab7-c4eaecda97f4` | Pendente |

Os registros sintéticos ficaram identificados para permitir reprodução. Os registros preexistentes não foram alterados nestas ações. Evidências e saídas resumidas estão em `artifacts/tests/browser-journey-acceptance-2026-09-30/` (diretório ignorado pelo Git).

## Limitações

- Exportações CSV de Tasks e Contratos foram solicitadas pela interface; não houve validação do arquivo assíncrono final. A exportação contratual permaneceu “Pendente”, embora a página diga que o worker está gerando o arquivo. Não foi encontrado container de worker ativo; o container web executava apenas Gunicorn. Isso foi registrado como limitação operacional do ambiente, sem atribuir falha ao gerador de exportações.
- O ciclo completo iniciar/bloquear/retomar/concluir da tarefa manual ficou impedido pelo requisito de planejamento descrito em A06. Não foi removida a validação nem fabricado vínculo no banco.
- Esta jornada não cobre exaustivamente todas as combinações de papel, campo e estado, concorrência, Scrum/sprints, importação MS Project, anexos, renovação contratual e integração GLPI. Chromium foi o navegador usado; não houve execução Firefox/WebKit.
- Não foram feitas correções de aplicação, rebuild da aceitação, migrations, staging ou commit. O relatório foi mantido como arquivo novo; alterações staged preexistentes foram preservadas.

## Situação das correções (árvore de trabalho, 2026-09-30)

Ainda não implantadas na aceitação; revalidar após rebuild.

- A01 — msgstr pt_BR de “Contractual reviews” corrigido para “Revisões contratuais”.
- A02 — abas usam `pgettext` com contextos “project status tab”/“contract status tab” (Ativos, Planejados, Concluídos, Encerrados, Todos…).
- A03 — coluna Responsável mostra “Reviewer: <nome>” / “Revisor: <nome>”.
- A04 — Focus usa “Active contracts”, “Contracts requiring action” e “Critical contracts requiring action”.
- A05 — consulta avançada gera chip “Query” e habilita “Clear Filters”.
- A06 — o detalhe de atividade manual sem ação de plano exibe aviso “Plan action required to start” com o caminho (vínculos de execução da ação de plano) e link para o planejamento; o formulário New Task informa o requisito quando o módulo Planning está ativo. A validação de início foi mantida. Teste: `test_unlinked_manual_task_explains_planning_requirement`.
