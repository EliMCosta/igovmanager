# Verificação de ponta a ponta — 2026-10-02

Estado: rodada de diagnóstico encerrada, com cobertura parcial e bloqueios identificados. **Liberação funcional não recomendada** enquanto as jornadas essenciais bloqueadas não forem reexecutadas. Foco: funcionalidade e integridade; nenhuma correção da aplicação nesta rodada.

Três defeitos de produto confirmados, todos médios: perda de centavos no XLSX para valores extremos (E04), alteração silenciosa do select no Firefox (E07) e botão do Gantt inacessível ao ponteiro em tela móvel (E08). Não foram confirmados vazamento, corrupção do banco ou bypass de autorização nos cenários executados. Isso não elimina os riscos das lacunas registradas.

## Proveniência e método

- Commit inicial: `c2ee777be5e960e9c52abb07114a36431acc52ef`; código e índice sem alterações; relatório novo e artefatos de diagnóstico locais.
- Evidências: `artifacts/tests/e2e-verification-2026-10-02/`.
- Ambientes existentes de aceitação/testbed preservados. Novas bases, volumes e portas isolados.
- Resultados anteriores não contam como validação atual.
- Capacidade, backup/restauração e recuperação operacional fora do escopo.

## Cobertura

| Jornada | Evidência atual | Resultado e limite |
| --- | --- | --- |
| Identidade, contexto e autorização | Login/logout, MFA real, LDAP, unidades, matriz de 20 perfis, cidadão/API, módulos | Aprovado nos casos executados; combinação exaustiva de mutações por papel/unidade não executada |
| Catálogos e arquitetura | Python navegador, topologia, grafo/matriz/impacto, versões, serviços; baseline de invariantes | Parcial; suítes de versões/links interrompem em expectativas de href sem querystring |
| Estratégia e planejamento | Necessidade → solução → resultado, aprovação e monitoramento; dois formatos de plano | Parcial; dois fluxos finais bloqueados por fixture de orçamento manual obsoleta; PDF/publicação posteriores sem resultado nessas jornadas |
| Projetos, tarefas e processos | PPM, scheduling, Scrum, Gantt integrado, execução flexível, PDCA, rotinas/fluxos no baseline | Falho E07/E08; BPM completo bloqueado por tarefa sem autorização de plano; estados intermediários preservados |
| Aquisições, fornecedores e contratos | Baseline, constraints/migrations, contratos mensais em três idiomas, limites/acesso, exportação sob carga | Parcial; demanda → lotes → contratação → fiscalização → renovação → encerramento não comprovada integralmente com trocas de responsáveis nos três motores |
| Orçamento e finanças | Jornada UI nos três motores, oracle decimal, CSV atômico, 50 disputas por saldo, relatórios API/XLSX | Aprovado com valores comuns; falho E04 no intervalo extremo aceito; todos os cruzamentos de períodos/unidades/tributações não executados |
| Riscos, continuidade e conformidade | GRC institucional, conformidade/tutorial, baseline, leitura por perfil | Parcial; seis suítes JS interrompidas no login por URL obsoleta; seletor antigo de responsável/maturidade bloqueia outros dois fluxos; continuidade completa não comprovada no navegador |
| Publicação e integrações | Aprovação independente/snapshots, callbacks/webhooks, importação, worker/SMTP/GLPI/S3 com falhas reais, GLPI 10 oficial | Parcial; ativação de release sem autorização de execução rejeitada; GLPI 11 sem ambiente configurado |
| Concorrência com 50 usuários | 900 s, leitura/edição/comentário/exportação e reconciliação PostgreSQL | Aprovado nas operações verificadas; latências altas como diagnóstico; não qualifica capacidade |

Matrizes e inventário detalhados em `artifacts/tests/e2e-verification-2026-10-02/`:

- `access-coverage.csv`: jornada × perfil × unidade × operação × esperado × observado × motor; 2.151 verificações, incluindo 96 probes adicionais de cidadão/API.
- `route-coverage.csv`: 1.987 entradas de rota, incluindo variantes DRF; 35 padrões têm evidência da matriz de leitura. As demais estão explicitamente marcadas **não executadas individualmente**. A suíte Python e os fluxos de navegador cobrem outras rotas, mas não autorizam inferir cobertura de todas as ações.
- `module-coverage.csv`: 60 módulos/submódulos do catálogo; resultados parciais remetem à jornada e aos casos. O inventário inclui 273 modelos, estados/constraints, 74 arquivos de serviços e 32 handlers de jobs (`models.json`, `services.json`, `jobs.json`).
- `test-results.csv`: resultado individual de cada execução pytest/Playwright original, incluindo falhas preexistentes e rodadas contaminadas; reexecuções são linhas separadas, não somadas como testes únicos.
- `seeded-coverage.csv`: 36 grupos com fixtures próprias; `browser-failure-triage.csv`: 102 falhas das suítes JS originais com causa imediata/classificação/evidência.

## Achados e bloqueios registrados

As ocorrências de infraestrutura/testes abaixo preservam a classificação própria. Gravidade de um bloqueio de verificação não equivale à gravidade de defeito de produção.

### E01 — Fixture sintética incompatível com validação de fornecedor bloqueado

- Classificação: defeito de fixture; bloqueio alto para a verificação, sem evidência isolada de defeito em produção.
- Perfil/unidade: inicializador da aceitação; fornecedor sintético de reconciliação.
- Pré-condições: banco novo, imagem do commit registrado, `LOAD_SYNTHETIC_DATA=true`.
- Reprodução: iniciar a stack isolada e acompanhar `init`; `_seed_contracts()` cria Supplier com `status=BLOCKED`, sem `sanction`/`sanction_reason`.
- Esperado: dados sintéticos respeitam as invariantes e a inicialização termina.
- Observado: ValidationError em Supplier.clean(); web/worker/proxy permanecem sem inicialização completa.
- Impacto: impede validar jornadas contra uma base nova; ambientes retidos podem ocultar a incompatibilidade.
- Evidência: `initialization-original.log`; `tests/support/synthetic_data.py:795`, `governance/models.py:835`.
- Recomendação: atualizar os dados do fornecedor sintético com fundamento e justificativa; adicionar regressão de inicialização a partir de banco vazio.
- Continuação da análise: wrapper exclusivo em artifacts fornece BARRED e justificativa sintética ao fornecedor bloqueado. Nenhuma validação/modelo da aplicação é desabilitada. Resultados posteriores usam essa fixture ajustada, identificada como tal.

### E02 — Expectativas obsoletas de URL e destino do administrador nas suítes de navegador

- Classificação: defeito de teste; médio para cobertura, sem defeito funcional confirmado na navegação.
- Perfis: conformidade, administrador e usuários de Help; contexto institucional selecionado.
- Reprodução: executar `compliance.spec.js`, `english-canonical.spec.js` e `help.spec.js` em Chromium.
- Esperado: validar o pathname e os parâmetros institucionais; ADMIN entra em Settings conforme o contrato documentado.
- Observado: regex ancorada rejeita `?scope_unit=all&scope_mode=subtree&scope_content=local`; testes de idiomas ainda esperam Tasks para ADMIN.
- Impacto: testes interrompem antes de avaliar o workflow anunciado, produzindo falsa impressão de cobertura funcional.
- Evidência: `browser-chromium.log`, screenshots e traces em `browser-chromium/results/`.
- Localização: `tests/acceptance/compliance.spec.js:17`, `english-canonical.spec.js:109`, `help.spec.js:22`.
- Recomendação: expectativas por pathname mais verificações explícitas do contexto; alinhar o destino administrativo ao contrato atual e repetir os fluxos.

### E03 — Helper de teste remove funções de localização e quebra simulação do Gantt

- Classificação: defeito de teste; médio para cobertura do editor.
- Pré-condições: cenário artificial de Gantt com `loadTranslations()`.
- Reprodução: executar o cenário de revisão/aplicação de rascunho do Gantt em Chromium.
- Esperado: a fixture inicializa o mesmo serviço de localização da página real.
- Observado: `window.govticLocale` recebe somente JSON; `date` não existe e a revisão mostra `window.govticLocale.date is not a function`.
- Impacto: impede avaliar alterações indiretas do cronograma no cenário artificial. A página real carrega `static/js/localization.js`, que fornece `date`, `money` e `number`; a falha artificial não comprova defeito do produto.
- Evidência: `browser-chromium.log`; `tests/acceptance/helpers.js:18`, `gantt-editor.spec.js:3`, `static/js/localization.js:4`.
- Recomendação: inicializar a localização real na fixture, mantendo formato/moeda/fuso, e repetir a revisão/aplicação integrada.

## Baseline registrado

- Python portátil: **5.906 aprovados, 2 falhos**, incluindo testes lentos; 981,12 s, 65 avisos. JUnit: `portable.xml`.
- Falha de carga sintética: E01, reproduzida também na stack nova.
- Falha de navegação de contratos: teste espera apenas estados persistidos e omite o filtro derivado `EXPIRED`, presente na versão atual. Classificada como expectativa de teste obsoleta; o filtro de vencimento será conferido com registros reais.
- Django, OpenAPI e divergência de migrations: aprovados.
- Ruff lint: aprovado. Ruff format: divergência preexistente em `governance/process_reference/__init__.py`, sem alteração nesta rodada.
- Chromium original: **125 aprovados, 31 falhos, 30 ignorados**; 7,8 min. Falhas individuais e artefatos em `browser-chromium/results.json`.
- Cenários ignorados por falta de fixture própria não contam como aprovados; serão tratados pelo executor de suítes com bases descartáveis.

### E04 — XLSX financeiro perde centavos em valores altos aceitos pela aplicação

- Classificação: defeito funcional confirmado; médio, condição de borda com valores muito altos.
- Perfil/unidade: gestor de orçamento; dotação em TIC; exercício 2024.
- Pré-condições: dotação validada por `full_clean()`, persistida em PostgreSQL, permissão de exportação.
- Reprodução: definir `initial_amount=100000000000000.01`, exportar `/manage/management/finance/appropriations/export.xlsx?year=2024` e ler a coluna Initial com openpyxl.
- Esperado: o arquivo preserva o valor financeiro aceito, sem perder centavos.
- Observado: banco `100000000000000.0100`; XLSX `100000000000000`. Segundo exemplo: banco `999999999999999.9900`; XLSX `1000000000000000`. Controle `1000.10` preservado.
- Impacto: divergência entre registro oficial e arquivo exportado no intervalo alto permitido pelo modelo; não foi observada alteração do saldo persistido.
- Evidências: `large-money-results.json`, `large-money-probe.log`, `money-0.xlsx`, `money-1.xlsx`, `money-2.xlsx`.
- Localização provável: `governance/management_views/finance.py:258`, conversão de Decimal para float e serialização numérica do XLSX.
- Recomendação: garantir representação exata para valores além da precisão numérica da planilha, preservando o contrato financeiro atual. Testar importação/consumo posterior do arquivo. Nenhuma mudança de API, modelo ou migration foi implementada ou proposta nesta rodada.
- Regressão: `test_xlsx_preserves_accepted_large_money_without_cent_loss` no arquivo de probes, com dois valores altos e controle de valor comum. Probe independente executado dentro de transação revertida, sem resíduos de dados.

## PostgreSQL e probes independentes — atualização

- Primeira rodada PostgreSQL: 39 aprovados, 3 falhos, 61 erros; 707,04 s. Oito workers excederam a reserva de locks do servidor descartável (`out of shared memory`, `max_locks_per_transaction`), impedindo flush e provocando colisões nas fixtures seguintes. Resultados contaminados são inconclusivos. Reexecução serial em bases novas: 57 aprovados em PostgreSQL; migrations 12 aprovadas e uma falha de ordem de testes, confirmada em E09. Fixtures transacionais fora de migrations restauradas entre casos.
- Probes financeiros independentes: **17 aprovados e 2 falhos**, 223,97 s. As duas falhas são regressões reproduzíveis de E04. Aprovações incluem datas bissextas, precisão decimal comum, cinco entradas inválidas com rollback integral do CSV, prévia sem persistência, sete combinações de papel/unidade via HTML e API, reconciliação do XLSX e disputa de 50 transações por saldo de 10: exatamente 10 gravações válidas, saldo zero.
- Firefox original: **117 aprovados, 39 falhos, 30 ignorados**, 10,6 min. Triagem por cenário concluída em `browser-failure-triage.csv`; contagens não equivalem a defeitos confirmados.

### E05 — Paralelismo da suíte PostgreSQL excede a reserva de locks da infraestrutura de teste

- Classificação: infraestrutura de verificação; médio; não comprova falha de produção.
- Perfil/unidade: executor automatizado, bases PostgreSQL independentes por worker.
- Pré-condições: servidor descartável com configuração original, oito workers, schema com 273 modelos e testes que fazem flush/migrações.
- Reprodução: comando `postgres` registrado em `executions.jsonl`.
- Esperado: cada caso inicia e termina com base válida e isolada.
- Observado: esgotamento de locks, flush recusado e fixtures subsequentes com duplicidades ou catálogo de papéis incompleto.
- Impacto: resultados seguintes não identificam de forma confiável comportamento da aplicação.
- Evidência: `postgres.log`, `postgres.xml`.
- Localização provável: configuração PostgreSQL do ambiente descartável e paralelismo de pytest; isolamento transacional em `tests/conftest.py` restaura template apenas para SQLite.
- Recomendação: dimensionar locks para a suíte ou reduzir workers; assegurar restauração do catálogo inicial nos testes transacionais; repetir em bases novas. Reexecução usa `pg_recheck.py` e plugin de fixture `pg_isolation.py`, ambos fora do código da aplicação.

### E06 — Snapshot da carga sintética rejeita jobs históricos criados pela própria fixture

- Classificação: defeito confirmado do executor de verificação; médio.
- Perfil/unidade: executor de consistência com 50 usuários.
- Pré-condições: fixture de performance recém-criada; notificações sintéticas ainda em processamento.
- Reprodução: `performance.py prepare`, etapa `snapshot`.
- Esperado: aguardar processamento dos jobs reais, distinguindo histórico sintético de falhas atuais.
- Observado: `Resolve failed fixture jobs before taking a snapshot`; os únicos `DEAD` são 20 registros `performance.fixture` com zero tentativas, criados propositalmente pelo seed. Os 10.034 emails e demais jobs reais chegaram a `SUCCEEDED`.
- Impacto: bloqueia a preparação reprodutível da sessão de consistência quando a fila ainda não drenou.
- Evidência: `performance-prepare.log`; `tests/performance/seed.py:271`; `tests/performance/run.py:170`.
- Recomendação: distinguir histórico sintético dos jobs atuais na condição de erro; manter detecção de falhas reais. Continuação desta rodada: fila real drenada e snapshot retomado, sem modificar registros históricos nem a aplicação.

### E07 — Firefox altera silenciosamente a permissão escolhida ao filtrar um select

- Classificação: defeito funcional confirmado; médio.
- Perfil/unidade: gestor de governança global (`bruno.governanca`), formulário de criação de tarefa; campo de permissão exigida.
- Pré-condições: Firefox, página real `/manage/tasks/create/`, seção de requisitos aberta.
- Passos: filtrar por “Release execution — Approve”; escolher `governance.release_execution.approve`; digitar uma busca sem correspondências; limpar a busca; conferir o valor enviado pelo formulário.
- Esperado: a pesquisa limita as opções apresentadas e preserva a escolha, inclusive no payload.
- Observado: a seleção muda para `settings.units.update`. `FormData(form).get('required_capability')` contém o valor alterado. Chromium e WebKit preservam `governance.release_execution.approve` no mesmo cenário.
- Impacto: o usuário pode enviar requisito diferente daquele escolhido, alterando os responsáveis habilitados para a tarefa ou provocando validação inesperada. Não foi demonstrado bypass de autorização.
- Evidência: seis falhas Firefox nos cenários inglês/português/espanhol e desktop/móvel; reprodução mínima em `select-probe.json`, `select-probe.cjs`, `select-firefox.png`. Payload capturado sem persistir tarefa de teste.
- Localização provável: `static/js/app.js:729`, substituição das opções originais com `select.replaceChildren(...)` sem restauração explícita da seleção; comportamento específico do Firefox.
- Recomendação: capturar e restaurar os valores selecionados após reconstruir as opções, preservando também multi-select; verificar teclado, filtragem repetida e submissão real nos três motores.
- Roteiro de regressão: executar `select-probe.cjs` com a sessão sintética do gestor; exigir igualdade do valor antes, depois da busca, depois de limpá-la e no payload.

## Jornadas adicionais concluídas

- Matriz de navegação e objetos: **2.055 verificações aprovadas** em Chromium, Firefox e WebKit; 20 perfis; 30 renderizações com axe, teclado e viewports 1440/390; sem overflow, violações WCAG detectadas ou erros JavaScript nessas renderizações. Resultado inicial do probe previa incorretamente negar leitura de contratos ao gestor de orçamento da própria unidade: 21 falsos negativos reconciliados com o contrato explícito `contracts.records.read` em `core/access_control.py:323-332`. Respostas originais preservadas em `actor-matrix-original.json`; nenhuma mudança na aplicação.
- Essa matriz comprova navegação/leitura amostrada, não todas as ações de cada rota. Expectativas de coleções usam o catálogo declarativo de acesso; testes financeiros usam combinações de unidade independentes.
- Jornada financeira pela UI, três motores: criar dotação 1.000,10; suplementar 10,01 em 29/02/2024; empenhar 100,10; liquidar 60,05; pagar 40,02; estornar 10,01. Resultado: autorizado 1.010,11, disponível 910,01, pagamento líquido 30,01. Lista, detalhe, API e XLSX reconciliados. Pagamento excessivo rejeitado sem quinto registro. Desktop/móvel conferidos, screenshot Firefox móvel inspecionado visualmente. Arquivos: `finance-journeys.json`, `finance-xlsx-reconciliation.json`, `finance-*.xlsx`, `finance-*-detail.png`, `finance-*-mobile.png`.
- A primeira tentativa da carga de 50 usuários mostrou outra expectativa obsoleta do executor: redirects de contexto tratados como páginas inválidas, sucesso de comentário com querystring tratado como rejeição e link de download montado após a querystring. Janela interrompida e marcada inconclusiva em `consistency50/first-load-invalid.json`. Reexecução de 15 minutos usa somente cópia ajustada do harness em `consistency50/locust_user.py`; snapshot original e aplicação preservados. Latência não qualificará capacidade.

## Integrações com falhas transitórias reais

Quatro probes concluídos na stack isolada; serviços retomados ao fim, sem alterar as stacks existentes (`live-faults.json`, script e log remoto):

1. Worker parado: exportação financeira permaneceu PENDING; após partida, job SUCCEEDED na primeira tentativa. XLSX aberto com openpyxl, 15 linhas, contendo os lançamentos da jornada. Download: gestor 200, usuário sem papel 403, cidadão 302 para login; arquivo preservado em `async-financial.xlsx` com SHA-256 registrado.
2. SMTP parado: falha de conexão/DNS, job RETRY; após retomada, SUCCEEDED na segunda tentativa, email SENT. Repetição do handler retornou `already_sent=True`.
3. GLPI parado: initsession recebeu HTTP 502, job RETRY; retomada levou a SUCCEEDED na segunda tentativa, oito registros processados, um enviado, zero falhas.
4. Armazenamento privado parado: upload pelo backend S3 recusado com erro de conexão; retomada permitiu gravação e leitura byte a byte do payload esperado. Objeto de teste removido e ausência confirmada. Este probe avalia o backend de armazenamento; não substitui todos os formulários de anexos e regras de negócio.

PostgreSQL reexecutado com isolamento de fixtures: **57 aprovados**, 908,69 s, três avisos, zero falhas. Migrations: 12 aprovadas e uma falha na sequência completa; caso isolado aprovado, reprodução de ordem em E09. Reexecução de jornadas Python de navegador usa o mesmo ajuste de fixture transacional, distinguindo erro de preparação de falha de produto.

## Triagem das jornadas Python de navegador

Reexecução com fixtures transacionais isoladas: **18 aprovadas, seis falhas**, zero erros de preparação, 1.102,69 s. As 18 aprovações incluem arquitetura, escopo organizacional, conformidade e tutorial, contratos nos três idiomas, execução flexível, GRC institucional, PDCA, soluções, necessidade até resultado verificado, monitoramento, adoção do catálogo de processos e modos de projeto. JUnit: `browser-recheck.xml`.

Falhas ainda registradas:

- Fixture de frontend fornece tuplas com três itens onde o template atual espera quatro; não é resposta de uma página real.
- Fixture de menu tenta clicar um `<h1>` vazio, sem área visível.
- Navegação contextual espera URL de planejamento tático ao abrir plano estratégico, cuja rota canônica é `/management/strategy/plans/`.
- Duas jornadas de planejamento alcançaram plano aprovado e monitoramento aprovado; a asserção posterior exige 50% vindo de atualização manual de orçamento. O fluxo atual não recebe novos relatos manuais: integra empenhos e obrigações reconhecidas no ledger. A fixture não lança essas despesas, portanto 0% é coerente. Contrato explícito: `docs/workflows/planning-and-work.md`, seção de monitoramento. Os passos posteriores à asserção permanecem bloqueados pelo teste obsoleto.
- Jornada BPM bloqueada antes da revisão de eficácia. A tarefa derivada da fixture não recebe a autorização de execução exigida atualmente; o teste tenta iniciar, concluir e adotar sem conferir o resultado intermediário. A revisão só é oferecida no estado MEASURE após adoção válida. Confirmado na reprodução mínima `bpm-probe.py`/`bpm-probe.log`: ciclo IMPLEMENT, tarefa TODO; start rejeitado com “Link this activity or its routine to an authorized plan action before starting.”; adoção rejeitada com “Resolve the required referral: Task”; estados permanecem IMPLEMENT/TODO e transação de probe revertida. Bloqueio de fixture; o gate não foi relaxado.

96 probes adicionais de cidadão/API concluídos. Quatro expectativas iniciais de 403 em listagem de projetos foram reconciliadas: a API retorna 200 com queryset autorizado vazio para esses perfis, sem revelar registros (`work/api.py:119`). Respostas originais preservadas; demais verificações de unidade, objetos reais, financeiro, HTML privado e GET/POST anônimo passaram. Não se usa status HTTP isoladamente como prova de autorização.


### E08 — Botão de localização no Gantt móvel fica sob a coluna de progresso

- Classificação: defeito funcional confirmado; médio.
- Perfil/unidade: gestor de projetos com permissões da fixture, projeto tradicional sintético; viewport 390 × 844.
- Pré-condições: página real de Gantt com colunas padrão e tarefa “Prepare integration”; fixture própria, PostgreSQL descartável.
- Passos: abrir `/manage/portfolio/projects/<id>/views/gantt/`; localizar o botão “Locate in schedule: Prepare integration”; tentar clique; focar o mesmo botão e pressionar Enter.
- Esperado: o controle visível recebe o clique e seleciona a tarefa.
- Observado: Chromium, Firefox e WebKit rejeitam o clique porque `span.gantt-column-cell[data-gantt-column-cell=progress]` intercepta o ponteiro. Enter funciona e seleciona a tarefa.
- Impacto: ação inacessível ao mouse/toque na largura móvel; teclado oferece alternativa, mas o fluxo de toque permanece bloqueado. Não houve perda de registros.
- Evidência: `pointer-reproduction/acceptance/seeded-d8de4f1152/{chromium,firefox,webkit}-gantt-pointer/pointer.json` e `pointer.png`; reprodução própria independente da asserção de texto obsoleta da suíte original. Screenshot Chromium inspecionado visualmente.
- Localização provável: geometria das colunas em `static/css/project-workspace.css:364`, botão na linha 371 e redimensionamento em `static/js/gantt-columns.js:67`.
- Recomendação: reservar área de interação para o botão dentro da primeira coluna e impedir sobreposição pela coluna de progresso; conferir larguras estreitas e redimensionamento persistido.
- Regressão: `.venv/bin/python artifacts/tests/e2e-verification-2026-10-02/pointer_repro.py`; os três `pointer.json` devem registrar `mouse=true` e `keyboard=true`; repetir após atualização dinâmica do Gantt.

### E09 — Downgrade esperado deixa schema parcial e contamina o teste seguinte

- Classificação: defeito confirmado de isolamento de teste; médio para verificação.
- Perfil/unidade: executor de migrations em base PostgreSQL descartável; papel ADMIN no caso subsequente.
- Pré-condições: schema atual, caso `test_routine_data_blocks_lossy_downgrade` seguido por `test_existing_admin_gains_flow_access_on_upgrade_and_reapply`.
- Passos: executar `migration-order.py`, que cria base própria por clone do schema limpo e roda apenas esses dois testes.
- Esperado: a recusa do downgrade preserva os dados e o teardown do teste restaura todas as migrations atuais antes do próximo caso.
- Observado: primeiro teste passa ao detectar a recusa, mas migrations posteriores já foram revertidas; não há restauração em finally. O teste seguinte exige avanços e reversões no mesmo plano e falha com `InvalidMigrationPlan`. Dois casos reproduzem a falha em 34,02 s.
- Impacto: falso negativo da suíte de migrations e contaminação da sequência de testes; não demonstra falha de upgrade normal da aplicação.
- Evidência: `migration-recheck.xml` (12 aprovados/1 falho), `migration-order.xml` (1 aprovado/1 falho), `migration-flow-repro.xml` (caso isolado aprovado em 152,92 s). Bases distintas.
- Localização: `tests/migrations/test_flexible_planning.py`, `test_routine_data_blocks_lossy_downgrade`, sem finally de restauração; o teste anterior do mesmo arquivo já reconhece que migrations posteriores podem ter sido revertidas antes da recusa.
- Recomendação: restaurar as folhas atuais no teardown/finally ou isolar testes de reversão em bases individuais; repetir a suíte na mesma ordem. Nenhuma migration de produto proposta.

## Resultado final das suítes de navegador e integrações

| Execução | Aprovados | Falhos | Ignorados / erro de preparação | Evidência |
| --- | ---: | ---: | ---: | --- |
| Playwright original Chromium | 125 | 31 | 30 ignorados | `browser-chromium/results.json` |
| Playwright original Firefox | 117 | 39 | 30 ignorados | `browser-firefox/results.json` |
| Playwright original WebKit | 124 | 32 | 30 ignorados | `browser-webkit/results.json` |
| Fixtures próprias, 36 grupos nos três motores | 45 | 45 | 0 grupos pendentes | `seeded-coverage.csv` |
| Python navegador com fixture isolada | 18 | 6 | 0 erros; 2 desselecionados | `browser-recheck.xml` |
| GLPI 10 oficial com TLS validado | 1 | 0 | GLPI 11 não configurado | `external-glpi.xml` |

Os 90 casos com fixtures próprias correspondem aos cenários ignorados na suíte original; não foram aprovados por ausência de execução. Quinze grupos aprovados: PPM, scheduling, Scrum, service-management e Gantt integrado, cada um nos três motores. O primeiro executor foi interrompido após WebKit releases; quatro grupos restantes terminaram em nova execução. Dados e logs originais preservados em `artifacts/tests/e2e-verification-2026-10-02/seeded-c0ace27a98/`; complemento em `seeded-4b14f35ade/`. Caminhos originais de geração em `artifacts/tests/acceptance/` mantidos por symlinks, para os traces continuarem localizáveis.

Triagem adicional das fixtures próprias:

- Project-workspace: texto de dependência mudou; clique móvel confirmado em E08.
- Project-configuration: o teste usa `table.last()`, que agora é a tabela de carga/alocação; Marina consta na tabela de equipe e nos vínculos de catálogo. Resposta HTML real extraída do trace em `team-trace-tables.json` comprova isso. Não se concluiu que a proprietária foi perdida.
- Links de catálogo, approaches e versions: expectativas de href/URL rejeitam contexto por querystring; etapas posteriores não executadas.
- Releases: ativação de tarefa sem ação de plano autorizada corretamente rejeitada; fixture precisa respeitar o mesmo gate operacional dos usuários.
- Security-patch: a página HTML limita exportações com aviso e redirect, não com a resposta 429 esperada pelo teste. Probe com worker parado, ator novo e três POSTs confirmou apenas dois jobs, terceiro redirecionado à lista e aviso “Too many requests in progress. Try again in 1 minute.” (`admission.json`). Jobs retomados ao ligar o worker. `core/admission.py` e `governance/management_views/operations.py` documentam o contrato atual. A fixture também não controla a conclusão rápida dos jobs antes da terceira solicitação.
- GLPI 10: leitura das entidades, criação de fornecedor/computador, sincronização bidirecional e desativação passaram. Primeiro bloqueio de conexão foi de infraestrutura: localhost resolveu IPv6 enquanto a porta estava em IPv4; endpoint IP com certificado e SNI padrão configurados somente no proxy descartável. Validação TLS permaneceu habilitada, CA local copiada. GLPI 11 permanece **não executado**, por ausência de fixture oficial dessa versão.

## Consistência com 50 usuários — resultado e reconciliação

Execução válida: `consistency50/20261002-144423-load-4cpu-8gb-2w2t-default/`, commit/imagem acima; 50 sessões, aquecimento de 60 s e janela medida de **900 s**. Leitura, comentários, edição API com leitura antes/depois e exportação CSV com acompanhamento e abertura do download.

- Zero falhas em todas as linhas de operação da janela; 880 POSTs de comentário, 640 PATCHs de tarefa e 162 workflows de exportação concluídos/verificados na janela. Contadores de etapas podem divergir nas fronteiras por operações iniciadas antes ou terminadas após a medição.
- Reconciliação posterior, incluindo aquecimento e drenagem: 949 comentários, 50 autores, nenhum token duplicado; 50 tarefas com descrição final de edição correspondente à sessão; vínculos autor/tarefa corretos. Totais de tarefas (11.447) e contratos (100) preservados contra o manifesto. `consistency50/reconciliation.json` registra IDs/resultados.
- Fila final: 192 `export.generate` SUCCEEDED; sem jobs reais DEAD ou pendentes. Os 20 DEAD são o histórico proposital `performance.fixture`, já existente no snapshot. O `passed=false` do harness combina SLOs de latência e esse histórico; **não deve ser interpretado como falha funcional da sessão**.
- Auditoria verificada ao fim: 111.118 eventos, cadeia válida, hash e horário em `consistency50/audit-final.json`.
- Latência p95: comentários 6,2 s; edição 7,1 s; listagens de serviços/dashboard 12 s; workflow de CSV 17 s. Recomenda-se investigar consultas, filas e tempo de resposta em rodada dedicada, com ambiente controlado.
- Configuração da sessão: orçamento declarado de 4 CPUs/8 GiB, web 2 workers × 2 threads, fixture SMTP externa; gerador no mesmo host, outras verificações simultâneas e aquecimento curto. `qualifying=false` no manifesto. Não estima capacidade de produção e não substitui teste de carga qualificado.

## Hipóteses e limites de interpretação

- H01, baixo/provisório: popover de dependência Kanban difere cerca de 0,9 px da coordenada esperada (tolerância do teste 0,5 px). Não foi demonstrado impacto funcional; a asserção interrompe o restante da interação após refresh. Evidência nas três suítes originais.
- H02, baixo/provisório: splitter Gantt em Firefox/WebKit difere menos de 1 px em cenário artificial. Não confirmado como defeito funcional; verificar arredondamento e resize na página real antes de recomendar correção. Casos individuais em `browser-failure-triage.csv`.
- Não foi confirmado workflow sem saída da aplicação nos casos executados. No BPM/release, o bloqueio observado corresponde à autorização obrigatória ausente da fixture. Isso não valida todos os caminhos de devolução, cancelamento e reentrada.
- Duas fontes orçamentárias (relatos legados e ledger atual) são contrato explícito de compatibilidade, não redundância confirmada. Os testes de planejamento ainda esperam criação de relato manual, já retirada do fluxo atual. Não se propõe reintroduzi-la.
- A matriz de leitura usa catálogo de acesso declarativo para algumas expectativas; não constitui oracle de todas as decisões de negócio. Os probes financeiros e de disputa por saldo usam resultados independentes.

## Lacunas e roteiro necessário para liberação funcional

| ID | Resultado | Causa / ação necessária |
| --- | --- | --- |
| C01 | Bloqueado | Corrigir fixtures/expectativas de URL, destino ADMIN, rótulos e responsáveis; rerodar as jornadas completas que pararam na primeira asserção. |
| C02 | Bloqueado | Planejamento: registrar despesas no ledger real e reconciliar os 50% esperados; executar os passos finais de PDF/publicação nos dois formatos de plano. |
| C03 | Bloqueado | BPM/releases: preparar autorização de execução e conferir cada transição antes da adoção/ativação; concluir aceite, eficácia independente e retirada. |
| C04 | Não executado integralmente | Jornada de aquisição até encerramento e continuidade completa com responsáveis diferentes em cada motor; há regras unitárias e leitura, falta comprovação ponta a ponta integral. |
| C05 | Não executado exaustivamente | Todas as ações de 1.987 rotas/60 módulos × todos os papéis/unidades/combinações, busca/agregação/anexos/exportações; priorizar mutações e objetos sensíveis. |
| C06 | Não executado | GLPI 11 oficial, por falta de ambiente configurado; GLPI 10 aprovado. |
| C07 | Parcial | Retries reais worker/SMTP/GLPI/S3 aprovados; faltam todas as falhas parciais, múltiplos workers ativos e repetição simultânea de todos os callbacks/importadores. Baseline/concurrency cobre casos específicos, sem equivalência a essa matriz inteira. |
| C08 | Parcial | PT/EN/ES e desktop/móvel exercitados; algumas fixtures de idioma param antes do fluxo. Zero violações axe na amostra não comprova acessibilidade integral. Datas bissextas e valores comuns reconciliados; todos os limites temporais/financeiros e formatos de importação não executados com oracle independente. |

Correções posteriores devem tratar E07/E08 e a exatidão de exportação E04, preservando gates, escopo por unidade e trilha de auditoria. E01/E02/E03/E05/E06/E09 e as fixtures descritas precisam ser reparadas para recuperar cobertura, sem registrar falsas aprovações nem relaxar invariantes.

## Encerramento e preservação

A entrega registra resultados e causas para todas as jornadas da matriz e os inventários, inclusive **bloqueados e não executados**. A aprovação ponta a ponta integral do plano não foi alcançada; a rodada entrega diagnóstico reproduzível e roteiro das lacunas. Não recomendar liberação funcional até completar as jornadas essenciais e resolver achados críticos/altos que venham a aparecer.

Código, API, modelos e migrations da aplicação preservados; nenhuma migration aplicada em ambientes existentes, nenhum commit ou staging. Migrations e mutações de QA ocorreram somente em bases descartáveis próprias. Alterações de executores/fixtures ficam sob artifacts e estão descritas nesta entrega. Evidências volumosas são ignoradas pelo Git; o relatório permanece arquivo novo para revisão.

Ambientes criados nesta rodada têm prefixos `govtic-e2e-20261002` e `govtic-e2e-perf-20261002`; containers parados ao fim, volumes retidos para reprodução (`preservation.json`). Stacks existentes `govtic-acceptance`, `govtic-testbed` e `govtic-performance-tests` preservadas. Proveniência completa, comandos, hashes, logs e instruções em `artifacts/tests/e2e-verification-2026-10-02/README.md` e `evidence-manifest.json`.
