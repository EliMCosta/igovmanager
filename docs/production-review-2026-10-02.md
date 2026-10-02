# Revisão funcional para produção — 2 de outubro de 2026

Estado atual: R01–R05 corrigidos e validados após o pedido “corrija tudo”. As alterações já preparadas no índice foram preservadas. Os achados e resultados da revisão original permanecem como histórico; a seção de correções identifica a implementação e as verificações posteriores.

## Método e preservação

Inspeção de processamento financeiro, importações, projetos/tarefas, rotinas/fluxos, planejamento, publicação, conformidade, autorização e exportações; suíte portátil de lógica/HTTP; testes PostgreSQL de concorrência/integridade; cenários de navegador e fixtures PostgreSQL próprias nos três motores. As bases existentes de aceitação e testbed foram preservadas. Não foram encontrados novos desvios de autorização ou bloqueios sem saída nos workflows executados; a cobertura detalhada e seus limites estão abaixo. A stack existente contém JavaScript anterior ao checkout, portanto não serve para aprovar as correções de frontend atuais.

Evidências desta rodada: `artifacts/tests/production-review-2026-10-02/`. O patch do índice e o estado inicial foram capturados antes das verificações. Durante a fase de revisão, não houve correção de produto, staging, commit ou migration em bases existentes. Os reparos posteriores estão descritos na seção de correções. Mutações e migrations de QA ocorrem somente em bases descartáveis.

## Defeitos confirmados

### R01 — CSV financeiro sobrescreve colunas repetidas silenciosamente [P2]

- Local: `governance/services/finance_imports.py:61-81`; o mesmo padrão aparece em `governance/services/planning_spreadsheets.py:403-426`.
- Pré-condição: usuário autorizado a importar lançamentos; dotação de 1.000,00 e fornecedor válido.
- Reprodução: enviar CSV com os campos obrigatórios e duas colunas `amount` e ` AMOUNT `; a linha informa respectivamente 100 e 999. A normalização produz dois nomes idênticos, e `dict(zip(...))` descarta a primeira ocorrência.
- Observado: importação confirmada sem erro, lançamento e empenho persistidos em 999,00; nenhuma mensagem informa a ambiguidade ou o descarte de 100,00.
- Esperado: rejeitar cabeçalhos duplicados após normalização, antes de interpretar ou persistir linhas.
- Impacto: arquivo ambíguo é aceito como válido e pode importar valores ou referências diferentes dos esperados. A atomicidade não detecta esse erro porque o valor final é válido para o modelo.
- Evidência atual: `probes-sqlite.xml` e `probes-sqlite.log`, caso `test_duplicate_financial_amount_is_silently_overwritten`. `projection-sqlite.xml`/`projection-sqlite-rerun.log` também reproduzem o descarte de um título no parser de necessidades. O importador de contratos já rejeita cabeçalhos duplicados (`governance/services/imports.py:415`): há inconsistência entre importadores. É uma reprodução de defeito: a asserção descreve o comportamento errado atual, e não uma regressão de aprovação para release.

### R02 — IDs repetidos no XML alteram o grafo importado e a contagem [P2]

- Local: `work/msproject.py:323-336`; o parser não rejeita UID duplicado ou vazio antes da criação.
- Reprodução: arquivo com três atividades: A/UID 1, B/UID 1, C/UID 2; C declara predecessor UID 1.
- Observado: as três atividades e uma entrega são gravadas; a dependência é associada a B, porque o dicionário `created` sobrescreve A; o resultado anuncia três tarefas, embora quatro tenham sido criadas.
- Esperado: recusar identificadores vazios ou repetidos e preservar integralmente o projeto; o usuário deve resolver a ambiguidade no arquivo.
- Impacto: arquivo inválido é importado com sucesso, a revisão do cronograma recebe uma estrutura ambígua e a mensagem/auditoria de importação subcontam os registros criados.
- Evidência atual: `probes-sqlite.xml` e `probes-sqlite.log`, caso `test_duplicate_xml_uid_mislinks_dependency_and_underreports_import`.

### R03 — Número não finito no XML provoca erro 500 no formulário [P2]

- Local: `work/msproject.py:187-192,214`; `work/project_views.py:693-700` trata apenas ValidationError.
- Reprodução: usuário gestor autorizado envia XML com `PercentComplete` igual a `INF` ou `1e309` pelo formulário real de importação.
- Observado: `int(float(...))` lança OverflowError, que escapa do parser e da view. Ambas as requisições respondem HTTP 500.
- Esperado: rejeitar o valor não finito com erro de validação associado ao arquivo/tarefa.
- Impacto: o usuário fica sem feedback de correção e o processamento falha. O rollback preservou a contagem anterior de tarefas nos dois casos; não se observou importação parcial.
- Evidência atual: `probes-sqlite.xml` e `probes-sqlite.log`, casos `test_xml_nonfinite_percent_causes_http_500[INF]` e `[1e309]`; valor 50 foi aceito no controle válido.

### R04 — Projeção mensal perde ou acrescenta centavos ao ratear alocações [P3]

- Local: `governance/services/finance.py:389-399`.
- Pré-condição: contratação planejada válida, ainda não adjudicada, com alocação anual de 100,00 e início esperado em janeiro.
- Reprodução: calcular a projeção por competência e exportá-la para XLSX.
- Observado: o sistema arredonda `100 / 12` para 8,33 e repete esse valor nos 12 meses; o total da linha e do XLSX é 99,96. A alocação persistida continua em 100,00.
- Esperado: distribuir o resíduo de arredondamento entre os meses, mantendo o total anual correspondente à alocação que originou a previsão.
- Impacto: pequena divergência entre orçamento e previsão; várias contratações podem acumular diferenças. O achado não demonstra corrupção do ledger, nem diferença de 0,04 em pagamentos reais.
- Evidência atual: `projection-sqlite.xml` e `projection-sqlite-rerun.log`, caso `test_pipeline_rounding_does_not_reconcile_with_allocation`, com criação por serviços de domínio, cálculo e abertura do XLSX real.

### R05 — XML válido do próprio GovTIC troca responsáveis homônimos [P2]

- Local: `work/msproject.py:255-259,299`; exportação de recursos em `work/msproject.py:126-148`.
- Pré-condição: gerente e integrante do projeto têm nomes completos iguais e usuários distintos. Cada pessoa é responsável por uma atividade diferente.
- Reprodução: exportar o projeto para XML pelo serviço real do GovTIC; reimportar esse arquivo no mesmo projeto, sem modificá-lo.
- Observado: o XML contém recursos e atribuições distintos, mas o parser resolve o recurso pelo nome, e `people.setdefault(nome, usuário)` conserva só o primeiro usuário homônimo. As duas atividades importadas ficam com uma única pessoa. A importação retorna sucesso sem avisar sobre o responsável ambíguo.
- Esperado: preservar os responsáveis por um identificador inequívoco, ou exigir/rejeitar explicitamente o mapeamento ambíguo.
- Impacto: perda da identidade dos responsáveis na troca de cronogramas, alteração de carga de trabalho e encaminhamento de tarefas à pessoa errada. Trata-se de arquivo válido produzido pela aplicação, não de XML manipulado ou inválido.
- Evidência atual: `assignee-sqlite-recheck.xml`/`assignee-sqlite-recheck.log` e `assignee-postgres.xml`/`assignee-postgres.log`, caso `test_valid_xml_roundtrip_reassigns_tasks_of_people_with_same_full_name`. Confirmado nos dois bancos.

## Resultados da revisão antes das correções

Verificações Django e Ruff aprovadas; nenhuma mudança de modelo exige nova migration. Schema OpenAPI validado, com aviso sobre o tipo de um limite numérico do DRF.

| Execução atual | Resultado | Evidência |
| --- | --- | --- |
| Suíte portátil, 4 workers, sem browser/PostgreSQL/migrations | 5.896 aprovados; zero falhas/erros | `baseline.xml`/`baseline.log` |
| PostgreSQL, testes marcados `postgres`, base própria, 4 workers | 58 aprovados; zero falhas/erros | `postgres.xml`/`postgres.log` |
| Cenários Python de navegador | 24 aprovados; zero falhas/erros; 2 casos externos desselecionados | `browser.xml`/`browser.log`; `browser-cases.json` |
| Fixtures PostgreSQL, 12 suítes × 3 motores | 36 execuções de suíte aprovadas; 30 casos em cada motor, 90 no total; zero casos omitidos | `artifacts/tests/acceptance/seeded-7f0ef72b4b/summary.json`; `artifacts/tests/acceptance/seeded-85e6598bca/summary.json` |
| Aquisições, catálogo e execução, 2 suítes × 3 motores | 6 jornadas aprovadas após ajustes de seletores nas cópias de diagnóstico | `extra-acquisitions-results.json`; logs originais e reexecuções preservados |
| Histórico de migrations em PostgreSQL, base própria | 13 aprovados; zero falhas/erros; 1 aviso | `migrations.xml`/`migrations.log` |
| Reproduções adicionais em PostgreSQL | 6 casos reproduziram R01–R04 e 1 controle válido passou; R05 reproduzido na reexecução isolada; primeira falha de preparação preservada | `probes-postgres.xml`/`probes-postgres.log`; `assignee-postgres.xml`/`assignee-postgres.log` |

Os 5.896 casos compreendem 4.912 de integração, 756 unitários, 190 de segurança, 31 do harness de performance, cinco de arquitetura e dois de auditoria. Testes do harness não representam uma nova medição de capacidade. A varredura de rotas cobre GET anônimo/sem papéis e ausência de dados nessa condição; não equivale a todas as mutações de todas as rotas com objetos reais.

Os 24 cenários Python incluem planejamento consolidado e separado até as etapas finais, necessidade → resultado verificado, solução antes de ação, BPM com autorização de execução, PDCA, conformidade, GRC institucional, arquitetura/importação, escopo/navegação, menus/formulários, monitoramento e relatórios de contratos em EN/PT/ES. Algumas jornadas executam três motores dentro de um único teste; o total é de casos pytest, não uma multiplicação artificial por motor.

A varredura atual alcançou 1.671 caminhos nomeados distintos, cada um como anônimo e autenticado sem papéis: 3.342 respostas verificadas dentro dos quatro casos da suíte. Usa IDs de amostra e base vazia; não autoriza inferir acesso a objetos reais ou todas as operações.

As suítes adicionais de aquisições usam cópias de diagnóstico em `extra-acquisitions/`: acrescentam os dois cenários ao runner e iniciam seu worker. Foram adaptadas expectativas de URL/contexto, extração de ID por pathname e seleção do registro de aceite na região History, evitando a opção oculta do filtro; nenhum gate, modelo ou serviço da aplicação foi alterado. A primeira tentativa de execução parou nos seletores do teste: Chromium/Firefox escolheram uma opção oculta do filtro, e WebKit encontrou também a opção oculta da paleta de comandos. Os aceites estavam gravados e visíveis no histórico. As cópias passaram a limitar as consultas ao histórico/conteúdo principal e a reconhecer o querystring de contexto também nas asserções negativas; `extra-acquisitions/diagnostic-selector-changes.patch` documenta essas diferenças. Reexecuções completas de recebimento → aceite → estorno aprovadas nos três motores. O cenário rejeitou quantidade acima do teto, validou o aceite e verificou que o estorno retirou o item dos filtros de consumidos/aceitos, mantendo-o em contratados. Resultados finais em `extra-acquisitions-results.json`; tentativas anteriores preservadas em `artifacts/tests/acceptance/seeded-1f1a39b46d/`.

Os cinco probes iniciais concluíram com as reproduções e o controle válido descritos acima. Sucesso de um probe que exige o defeito atual comprova a reprodução, não a saúde do produto.

R01–R04 foram reproduzidos também em PostgreSQL, incluindo persistência do valor importado, associação da dependência, duas respostas HTTP 500 e abertura da exportação com diferença de centavos. A primeira execução do probe de homônimos passou `assignee` duas vezes a um helper de testes e falhou antes da reprodução; isso é erro do probe, não da aplicação. Essa evidência foi preservada; o caso corrigido confirmou R05 em SQLite e PostgreSQL. Uma tentativa anterior de projeção foi interrompida durante preparação e substituída pela execução concluída; não conta como falha de produto.

Os probes seguintes documentam o estado anterior à correção e devem deixar de passar no código corrigido. Para reproduzir os achados naquele estado: `.venv/bin/python artifacts/tests/production-review-2026-10-02/run_probes.py`. Para PostgreSQL, fornecer as cinco variáveis de testes documentadas em `docs/development/testing.md` e acrescentar `--postgres`, com banco descartável cujo nome comece por `test_govtic_`. O runner não corrige nada: suas asserções demonstram os defeitos atuais.

A suíte também emitou avisos de paginação sem ordenação em algumas coleções HTML/API. Isso merece uniformizar a ordem e adicionar desempate estável por PK; ainda não foi reproduzida duplicação/omissão de registros em navegação real, portanto não é contado como defeito confirmado. Os 53 avisos da suíte portátil e os 13 de PostgreSQL não foram ocultados.

Na primeira rodada das fixtures, WebKit local falhou antes de abrir as páginas por ausência de bibliotecas nativas. A execução foi interrompida após classificar esse bloqueio de preparação. Chromium/Firefox concluídos foram preservados; as 12 suítes WebKit concluíram aprovadas por conexão ao navegador da imagem Playwright já instalada, sem instalar bibliotecas no host. Os cenários Python que já usavam essa imagem passaram nos três motores que invocam.

O checkout analisado parte de `c2ee777be5e960e9c52abb07114a36431acc52ef` e inclui o patch já preparado, SHA-256 `d55f68f5d53a23f4cefdbe580dcd4ec71fc3a520f7ed1e5cff3aba9d44d7ba05`. Na conclusão da revisão, antes dos reparos, a comparação confirmou o índice idêntico ao inicial e nenhum diff em arquivos rastreados fora do índice. Naquele momento, este relatório era o único arquivo novo não ignorado. O contêiner temporário usado pelo WebKit foi encerrado; as stacks preexistentes foram preservadas.

## Hipóteses descartadas

A seleção de dotação por código/exercício não é ambígua entre unidades: a constraint `uniq_budget_appropriation` torna esse par único na instituição. Não há achado a corrigir nesse ponto. Compatibilidade com relatos orçamentários legados e exigência de autorização do plano são contratos de domínio documentados, não redundância ou workflow sem sentido por si sós.

## Correções autorizadas após a revisão

O pedido “corrija tudo” autorizou os reparos de R01–R05. As alterações foram mantidas fora do índice; as bases existentes continuam preservadas. Evidências desta fase: `artifacts/tests/production-repair-2026-10-02/`.

- **R01:** os importadores financeiros e de necessidades rejeitam cabeçalhos repetidos depois de remover espaços e normalizar maiúsculas/minúsculas. A rejeição ocorre antes de gravar qualquer linha, tanto no preview quanto na confirmação. A mensagem já tem tradução em português e espanhol.
- **R02:** o parser exige um UID preenchido e único para cada tarefa importável. XMLs com tarefa duplicada, UID vazio/ausente ou duplicado com espaços retornam erro no formulário e preservam as tarefas e dependências anteriores.
- **R03:** OverflowError passa a ser tratado como validação de valores da tarefa. INF, -INF, NaN e 1e309 são cobertos em PercentComplete e LinkLag; o formulário responde com o erro esperado, sem HTTP 500 ou gravações parciais.
- **R04:** o rateio divide o total em unidades mínimas da moeda e distribui o resto entre os primeiros meses elegíveis. Por exemplo, 100,00 em BRL resulta em quatro meses de 8,34 e oito de 8,33: a projeção e o XLSX totalizam 100,00. Foram acrescentados cenários JPY/BRL/KWD/CLF, valores pequenos e inícios em janeiro, julho e dezembro; nenhum mês fica negativo.
- **R05:** a exportação inclui `govtic:USERNAME` no [campo nativo Resource/Code do MSPDI](https://learn.microsoft.com/en-us/office-project/xml-data-interchange/resource-element?view=project-client-2016). A importação resolve esse código somente entre integrantes ativos do projeto, antes de criar tarefas. Arquivos antigos continuam usando nomes únicos; nomes ambíguos são rejeitados explicitamente. Códigos de outros sistemas mantêm a compatibilidade com a resolução por nome. O arquivo exportado preserva a atribuição de duas pessoas homônimas ao ser reimportado; códigos de pessoas inativas ou externas ao projeto são recusados.

As três mensagens novas de XML receberam traduções pt_BR/es e foram compiladas/verificadas. Os ajustes de seletores de aquisições foram incorporados nos testes oficiais; o runner agora inclui os cenários de catálogo e execução, ativa a fixture de execução apenas quando necessária e inicia o worker para essas jornadas. Isso permite executar os caminhos completos sem cópias de diagnóstico.

| Validação das correções | Resultado | Evidência |
| --- | --- | --- |
| MS Project, finanças, planilhas de necessidades e localização em SQLite | 142 aprovados; zero falhas/erros | `sqlite.xml`/`sqlite.log` |
| Mesmos módulos em PostgreSQL descartável | 142 aprovados; zero falhas/erros | `postgres.xml`/`postgres.log` |
| Project workspace e nova regressão de importação, nos três motores | 6 casos por motor, 18 aprovados; zero falhas/omissões | `browser.log`; `project-browser-results.json` |
| Aquisições com testes e runner oficiais, nos três motores | 6 jornadas aprovadas; zero falhas/omissões | `acquisitions-browser.log`; `acquisitions-browser-results.json` |
| Django, drift de migrations, Ruff/format, sintaxe JavaScript e traduções | Aprovados; nenhuma migration necessária | logs desta fase |

A comparação final dos reparos confirmou novamente o patch do índice idêntico ao inicial; as correções e os testes estão sem staging/commit. Foram acrescentados 47 casos de regressão de backend; os 142 casos executados em cada banco incluem esses casos e 95 anteriores. O formulário de erro foi inspecionado visualmente no WebKit. Nenhuma migration foi aplicada às bases da aplicação. Os resultados gerais da revisão anterior permanecem como registro histórico; as linhas acima identificam exatamente o que foi reexecutado após os reparos.

## Limites

Os dois casos externos não executados são a sincronização completa contra imagens oficiais do GLPI 10 e 11. Os endpoints `GLPI10_E2E_URL` e `GLPI11_E2E_URL` não estão configurados nesta sessão. O contêiner de TLS do GLPI na stack de aceitação já existente está unhealthy, com healthcheck saindo em 125; isso é observação do laboratório, não evidência de falha em produção. Registro: `external-environment.json`.

Nenhuma verificação amostrada ou suíte automatizada comprova todas as combinações de papéis, unidades, estados, datas e integrações reais. A aprovação para produção também exige qualificação operacional própria: capacidade, recuperação, backup/restauração e dependências externas não são inferidos destas verificações funcionais.
