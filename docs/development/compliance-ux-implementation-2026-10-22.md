# Gestão de conformidade: implementação e validação

## Resultado e limites

Implementação do plano de UX, regras compartilhadas e integrações de conformidade. [Índice consolidado de evidências](../../artifacts/tests/acceptance/compliance-journey/evidence.html). A aceitação automatizada é registrada abaixo; a verificação manual com leitor de tela permanece bloqueada neste ambiente. Não houve commit, implantação ou escrita no banco operacional. As jornadas com login real usam cópias descartáveis da base de demonstração, armazenamento isolado e caixa de correio local.

O índice inicial contém 55 arquivos da implementação de arquivamento. SHA-256 do `git diff --cached --binary`: `9a5115921a771e425e916facff43c6636b4a8dcfcff1713b51010c469ce95fba`. O novo trabalho permanece fora do índice, inclusive nos arquivos que já tinham alterações staged. A migração de produção fica para a implantação separada.

## Alterações entregues

### Jornada e telas

- Navegação local reorganizada em **Visão geral**, **Preparar**, **Avaliar**, **Corrigir e verificar**, **Auditorias externas** e **Relatórios**, preservando rotas existentes.
- **Meu trabalho** antecede os indicadores do escopo; o acesso à caixa de tarefas permanece disponível.
- O programa apresenta a revisão em preparação ao lado da operação da revisão ativa. Criar um rascunho não esconde campanhas em execução.
- Preparação organizada em escopo/fontes, configuração/responsáveis, planejamento, procedimentos e ativação/programação. A cobertura distingue ausência, espera por aprovação e incompatibilidade; a solicitação de cobertura existente continua respeitando permissões.
- Prévia de campanha não grava dados. Mostra os controles selecionados, elegibilidade e motivo do impedimento, mantendo a seleção. A confirmação refaz as verificações dentro do serviço de escrita.
- Orientação de avaliações e achados compartilhada entre página e API: próxima ação, responsável, prazo e link permitido ao leitor. Quem não pode executar recebe orientação de espera.
- Achado reúne obrigações, decisão sobre providências e vínculo com ação existente. Conteúdo secundário fica expansível; a próxima ação precede os formulários no celular.
- Textos em português atualizados; grade responsiva corrigida para reflow a 320 px e texto ampliado. Links de contexto continuam usando os mecanismos existentes de escopo e módulos.

### Prontidão e procedimentos

- `compliance/services/journey.py` centraliza a projeção da jornada e a prontidão dos controles, reutilizada por formulário, campanha e recorrência.
- **Pode ativar**, **pode avaliar** e **está programado** são condições distintas. Ativação e aprovação de planejamento não iniciam campanhas. Procedimentos de controles não selecionados não bloqueiam uma campanha elegível.
- A aprovação independente captura um contexto versionado. O contexto inclui programa/unidade, controle e versão SCF, conteúdo, fontes, classificação, orientação local, execução, maturidade, periodicidade, RASCI, responsável, executor e os seis vínculos de recursos.
- `ProcedureReuse` registra origem, destino, ator, data e contexto, sem fabricar nova aprovação. Reutilização exige identidade no mesmo programa e controle; adoção entre programas não reaproveita aprovação.
- Datas operacionais e identificadores da nova revisão não invalidam identidade. Alterações nos componentes relevantes exigem nova aprovação. Aprovações antigas sem contexto continuam válidas no procedimento original, mas não podem ser reaproveitadas.
- Campanha e recorrência revalidam o procedimento reaproveitado; avaliações já criadas conservam seus snapshots.
- Migração aditiva: `compliance/migrations/0004_controltestrevision_approval_context_procedurereuse.py`. Não há migração de dados que reescreva aprovações, hashes ou relatórios históricos.

### Achados, trabalho e relatórios

- `compliance/services/followup.py` define a projeção comum de responsável, riscos, decisão, ações, verificação e resposta externa. Detalhe, listas, indicadores, API, tarefas e novas exportações usam as mesmas condições.
- **Concluir ações não verifica a correção.** É necessária avaliação posterior aprovada e conforme dos controles relacionados. Resultado não aplicável não comprova correção.
- Verificação favorável não elimina risco obrigatório, decisão ou resposta externa. Essas pendências podem ser regularizadas depois, preservando a avaliação comprobatória.
- **Manter planejamento** não aceita risco nem transforma resultado em conforme. Encerramento do risco continua no módulo de riscos.
- Uma ação existente pode atender à decisão do achado. A confirmação bloqueia a linha e rejeita ação cancelada após a seleção ou pertencente a outro achado.
- O código derivado `CLOSED` só aparece quando não restam obrigações aplicáveis; o achado continua histórico. Consumidores antigos mantêm os mesmos códigos e recebem campos adicionais somente de leitura.
- Reconciliação idempotente cria trabalho de organizar a verificação para gestores habilitados. O início das reavaliações necessárias encerra essa tarefa; uma avaliação em andamento não oculta outro controle ainda sem reavaliação; revisão só é responsabilidade quando existe avaliação submetida. Arquivados saem das filas operacionais.
- Notificações de verificação usam a mesma elegibilidade e se vinculam à tarefa reconciliada. Reexecução não duplica a responsabilidade.
- PDF e CSV novos mostram dimensões do acompanhamento. Relatórios prontos, downloads e histórico arquivado permanecem preservados. Fechar auditoria ou enviar resposta não conclui a correção.

### Contratos e documentação

- Consulta adicionada em `GET /api/v1/compliance/programs/{id}/journey/`, com rota canônica em `/api/v1/management/compliance/programs/{id}/journey/`.
- Campos somente de leitura: `next_action`, `followup`, contexto de aprovação, compatibilidade do procedimento e eventos de reaproveitamento, conforme o recurso.
- O endpoint aplica escopo de leitura e omite ações não autorizadas. REST e MCP usam os serviços comuns; testes verificam descoberta, equivalência de resposta e propriedades tipadas do contrato OpenAPI, incluindo prazo e dimensões do acompanhamento.
- Atualizados `docs/workflows/compliance.md`, catálogo de processos, BPMNs de preparação/base, procedimentos, decisões de providências e respostas, além das assinaturas de fontes revisadas.
- Mantidas as integrações com planejamento, riscos, normativos e recursos existentes. Nenhuma sincronização externa nova foi criada.

## Decisões técnicas relevantes

1. A projeção é somente de leitura. Serviços transacionais continuam sendo a autoridade de escrita; a prévia não constitui autorização.
2. O contexto de aprovação tem versão explícita. A comparação normaliza apenas identificadores de origem que mudam entre revisões, preservando o conteúdo das fontes.
3. Aprovação original e reaproveitamento são eventos diferentes. Não se atribui ao responsável pelo reaproveitamento uma decisão de revisão que ele não tomou.
4. O acompanhamento agrega obrigações independentes, sem introduzir um encerramento manual do achado que dispense alguma delas.
5. A consulta de recursos para compatibilidade só acontece para procedimentos reaproveitados. O detalhe do achado recebe a projeção já anotada, evitando repetir a consulta de acompanhamento.
6. A API preserva links das decisões que o leitor pode tomar, mesmo quando a ação principal pertence a outra pessoa; auditores recebem a mesma pendência sem link de execução.
7. O roteiro de aceitação foi atualizado para estados legítimos já existentes: configuração sem alteração, escolha de solução herdada, resposta de risco por pessoa diferente do remetente, justificativa de mudança de situação, identificação da tarefa com seu prefixo de origem, conclusão com justificativa/evidência, expansão das ações secundárias e recusa 403 para operação em programa arquivado. O roteiro também usa o rótulo operacional “Generate report” e inicia a amostra de tabulação dentro da página, evitando confundir foco na barra do navegador com perda de foco da aplicação. Não foram relaxadas regras para fazer a jornada passar.

## Verificação executada

Os totais abaixo são de execuções identificadas, não devem ser somados: há sobreposição entre suítes.

| Verificação | Resultado | Evidência |
|---|---|---|
| Suíte ampliada de conformidade, GRC, dashboard, responsabilidades, APIs/MCP e BPMNs | **APROVADO: 1.808 testes** | `govtic-compliance-broad-clean.log` |
| Mesma projeção no detalhe, API, snapshot, CSV e conteúdo do PDF; snapshot anterior preservado | **APROVADO: 1 teste de integração** | `govtic-compliance-report-consistency.log` |
| Obrigações com vários controles, links de decisão por papel e API/MCP | **APROVADO: 85 testes** | `govtic-compliance-obligations-final.log` |
| OpenAPI com campos tipados, REST e MCP após consolidação do contrato | **APROVADO: 1.324 testes** | `govtic-compliance-schema-delivery.log` |
| Rechecagem após inclusão do prazo no contrato de orientação | **APROVADO: 1.327 testes** | `govtic-compliance-final-guidance.log` |
| PostgreSQL: regras e concorrência real | **APROVADO: 96 testes; 1 cenário de navegador fora desta execução** | `govtic-compliance-postgres-delivery.log` |
| Matriz visual: 5 telas × 4 larguras × 3 motores | **APROVADO: 60 combinações** | `artifacts/tests/acceptance/compliance-journey/results.json`; `govtic-compliance-matrix-final.log` |
| Prioridade de ações e orientação após ajuste visual final | **APROVADO: 60 testes** | `govtic-compliance-journey-final.log` |
| Português, teclado, foco, expansão por Enter e texto a 200% | **APROVADO nas telas exercitadas** | PNGs e snapshots de acessibilidade da matriz |
| Axe | **APROVADO nas telas/estados exercitados** | Resultados da matriz; não equivale a certificação global |
| Arquivamento no navegador, com gestor, revisor e auditor | **APROVADO: 1 teste** | `govtic-compliance-archive-browser-delivery.log` |
| Auditor sem permissão de mutação | **APROVADO** | POST autenticado com CSRF válido na matriz |
| Casos complementares nos três motores | **APROVADO: 6 por motor, sem skips ou falhas** | `validation/complementary-browsers.json` |
| Jornada integrada simplificada e tutorial | **APROVADO: 2 testes** | `govtic-compliance-workflow-browser.log`; tutorial com screenshots e arquivos |
| Planejamento PDCA → aprovação → ativação | **APROVADO: 1 teste** | `govtic-compliance-planning-browser.log` |
| GRC institucional, procedimento, disposição, risco e download | **APROVADO: 1 teste** | `govtic-compliance-grc-browser-final.log` |
| Jornada completa com login real, workers e resultados persistidos no Chromium | **APROVADO: 107 etapas, 56 jobs, 6 downloads, 48 notificações locais** | `validation/real-journey.json`; índice consolidado |
| Leitor de tela operado manualmente | **BLOQUEADO** | O ambiente permite automação e inspeção da árvore acessível, mas não uma sessão assistiva manual verificável |
| Migrações pendentes não declaradas | **APROVADO** | `makemigrations --check --dry-run`: nenhuma alteração |
| Ruff, formatação, compilação de traduções/CSS, whitespace e índice preservado | **APROVADO** | Checagens locais; hash do índice acima |

### Cobertura funcional

Os testes exercitam programa institucional e unidade, controles locais e centrais, campanha manual e recorrência, escopo negativo, executor inelegível, procedimento não aprovado/incompatível, cobertura de planejamento, evidência e exceção vencidas, arquivamento, segregação das duas revisões, risco obrigatório e preservação de histórico.

Os testes de reaproveitamento alteram isoladamente conteúdo, classificação, orientação, maturidade, periodicidade, responsável, RASCI, executor, fontes, identidade do programa/controle/versão e cada tipo de recurso. Também cobrem aprovação antiga, evento imutável e datas operacionais. Os testes PostgreSQL observam espera real por locks em campanha versus recorrência, reaproveitamento versus mudança de contexto e revisão versus cancelamento/arquivamento.

### Resultado da jornada persistida

Nove identidades fictícias participaram, incluindo verificações negativas de leitura/edição e login incompatível. A jornada comprovou aprovação independente do planejamento e do procedimento, avaliação devolvida/corrigida, achado ligado a risco, decisão vinculada à ação existente, evidência de execução, reavaliação conforme aprovada e acompanhamento interno sem pendências. A auditoria externa foi fechada administrativamente antes da conclusão da ação; o risco foi encerrado depois de avaliação residual própria e justificativa.

A aplicação gerou dois arquivos da campanha e quatro arquivos de duas versões do relatório de riscos. Os seis downloads foram reconciliados com hashes persistidos. A versão anterior permaneceu idêntica depois da versão corrigida. Foram conferidos 56 jobs concluídos, 48 mensagens na caixa local, histórico da base original e trilha de auditoria. Os oito estados da jornada examinados pelo Axe tiveram zero violações. A matriz separada e os seis cenários complementares por motor cobrem Firefox e WebKit; a jornada longa final foi executada no Chromium.

**REPROVADO nas tentativas intermediárias:** o roteiro anterior pressupunha ações/rótulos/estados que já não correspondiam à interface ou às exigências de revisão, justificativa e evidência. Esses pontos foram corrigidos e a jornada final passou. Os resultados intermediários não são contados como aceite. Nenhuma falha funcional confirmada permanece aberta nos cenários executados; o teste assistivo manual continua bloqueado.

### Evidências visuais

- [Jornada consolidada, screenshots, PDFs/CSVs e manifesto SHA-256](../../artifacts/tests/acceptance/compliance-journey/evidence.html)
- [Programa em português, 390 px](../../artifacts/tests/acceptance/compliance-journey/chromium-program-pt-BR-390.png)
- [Achado em português, 390 px](../../artifacts/tests/acceptance/compliance-journey/chromium-finding-pt-BR-390.png)
- [Programa, 1440 px](../../artifacts/tests/acceptance/compliance-journey/chromium-program-1440.png)
- [Preparação, 1440 px](../../artifacts/tests/acceptance/compliance-journey/chromium-baseline-1440.png)
- [Procedimentos, 390 px](../../artifacts/tests/acceptance/compliance-journey/chromium-procedures-390.png)
- [Índice do tutorial integrado](../../artifacts/tests/compliance-tutorial/index.html)

A matriz cobre Chromium, Firefox e WebKit em 390, 768, 1440 e 320 px; a ampliação de texto é exercitada a 200% em 320 px. Screenshots de 390/1440 px, estados em português e árvores acessíveis ficam no diretório de evidências. A inspeção visual confirmou orientação antes do formulário, ausência de transbordamento da grade e conteúdo secundário expansível.

## Desempenho

Medição comparável em árvore isolada do índice original e árvore implementada, com a mesma fixture, sessão autenticada, um aquecimento e dez requisições por tela. São tempos de renderização Django local e contagem de consultas, não métricas de navegador nem estimativa de capacidade de produção. A base pequena não substitui ensaio com volume e carga representativos.

A primeira medição detectou pré-carregamento desnecessário dos seis tipos de recurso para controles sem reaproveitamento. Esse carregamento foi condicionado ao reaproveitamento; o detalhe do achado também passou a reutilizar a projeção. A comparação após esses ajustes está abaixo. Os tempos variam com a carga do host compartilhado; contagens de consultas são determinísticas para esta fixture.

| Tela | Consultas antes → depois | Mediana antes → depois (ms) |
|---|---:|---:|
| Programa | 33 → 48 | 46.28 → 94.21 |
| Visão geral | 34 → 34 | 82.96 → 96.57 |
| Avaliação | 25 → 25 | 78.03 → 65.16 |
| Base de controles | 36 → 34 | 47.44 → 52.07 |
| Procedimentos | 13 → 14 | 50.32 → 55.27 |
| Achado | 23 → 25 | 40.03 → 59.86 |
| Nova campanha | 13 → 28 | 52.10 → 79.11 |

O programa e a prévia de campanha passaram a consultar prontidão, planejamento e responsáveis, acrescentando 15 consultas nesta base. O painel manteve 34 consultas; a base caiu de 36 para 34. O achado acrescentou duas consultas e a projeção correlacionada de obrigações. Há custo adicional de leitura: não se declara ganho geral de desempenho. O carregamento desnecessário observado foi removido; otimizações adicionais exigem medição com volume representativo.

Dados brutos: [antes](../../artifacts/tests/acceptance/compliance-journey/validation/performance-before.json) e [depois](../../artifacts/tests/acceptance/compliance-journey/validation/performance-after.json).

## Pendências para aceite integral

- Executar a jornada com leitor de tela real e registrar leitor, navegador, comandos, anúncios e eventuais falhas.
- Aferir desempenho sob volume e concorrência representativos do ambiente de implantação; os números locais delimitam o custo desta alteração, sem promessa de capacidade.
- Commit, aplicação da migração e implantação continuam separados e não foram executados.

Não considerar o aceite integral encerrado enquanto a verificação assistiva manual permanecer bloqueada.

## Reprodução das verificações

```sh
.venv/bin/pytest tests/integration/test_compliance_*.py tests/integration/test_mcp_risk_compliance.py tests/integration/test_page_read_apis_compliance_finance.py tests/integration/test_grc_*.py tests/integration/test_management_dashboard_*.py tests/integration/test_project_responsibilities.py tests/unit/test_process_reference_contract.py -n8
.venv/bin/pytest tests/acceptance/test_compliance_journey.py tests/integration/test_compliance_archival.py::test_archive_browser_journey --run-browser -n0
.venv/bin/python -m tests.acceptance.compliance_risk --browser all --output artifacts/tests/acceptance/compliance-ux-local
```

PostgreSQL exige as variáveis de uma base descartável e `--ds=tests.settings.postgres`; nunca apontar essa suíte para a base operacional. A jornada com login real requer a instalação local de demonstração, seus usuários fictícios e os motores de navegador. Logs de verificação selecionados ficam em `artifacts/tests/acceptance/compliance-journey/validation/`.
