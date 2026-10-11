# Testbed fictícia: implementação e validação de 10/10/2026

A testbed foi recriada com o dataset `testbed-demo-v1`, com data de referência em **10/10/2026**. A base anterior foi preservada em backup e restaurada em PostgreSQL descartável antes da substituição. Configuração, certificados e senhas vigentes do administrador e dos cinco testers foram preservados. O ambiente de aceitação permaneceu separado.

## Resultado aplicado

| Conteúdo | Resultado |
|---|---|
| Organização | Oito unidades; `ORG` é a única raiz; nenhuma unidade fora de sua árvore |
| Contas | Cinco testers, treze personas locais, administrador de configuração e operador técnico sem login |
| Planejamento | Plano aprovado, revisão em elaboração, necessidade priorizada, soluções, recursos, orçamento e monitoramento com desvio |
| Trabalho | Três projetos: tradicional, Scrum e tradicional com Kanban; 145 tarefas iniciais, 146 após execução dos jobs |
| Gestão do trabalho | Portfólio institucional, programa de projetos, relatos executivos, rotina semanal, fluxo de renovação e melhoria BPM |
| Contratos | Seis contratos fictícios, três fornecedores, aditivo, responsabilidades, finanças, fiscalização e aquisição recebida/aceita |
| Conformidade | Onze controles fictícios, dois programas, baselines, campanha, avaliações em três estados, evidências, exceção, achados e auditoria |
| Publicação | Sete publicações aprovadas; exemplos em elaboração, revisão e devolução; consultas e CSV públicos |
| Integrações | Nenhuma dependência padrão de planilha privada, LDAP, GLPI ou serviço externo |

Os exemplos conectam **Desenvolvimento do GovTIC** e **Modernização do Atendimento Digital**. A hierarquia aplicada é `ORG → TIC → COINT → DISEG/DISID`, com `ADM`, `ASCOM` e `DIRAU` também subordinadas a `ORG`. O seletor de escopo apresenta a raiz antes de seus descendentes, com níveis de indentação conferidos no navegador.

As personas, os cenários e os procedimentos operacionais estão em [testbed.md](testbed.md). Senhas individuais foram geradas no arquivo local ignorado pelo Git; nenhuma credencial foi incluída neste relatório.

## Correções realizadas

1. **Carga independente e organizada por domínio.** `load_testbed_data` passou a orquestrar conteúdo fictício versionado em `tests/support/testbed_data/`. As unidades são criadas antes dos contratos. A organização específica da demo não foi imposta ao importador geral.
2. **Detecção de importação anterior.** A carga exige hash correspondente e lote `COMPLETED`. Mesmo nome com outro conteúdo, ou tentativa incompleta, não é tratado como importação concluída; os contratos passam pelo estágio e confirmação reais da aplicação.
3. **Planejamento e responsabilidades.** Os helpers de fixture foram substituídos por um planejamento demonstrativo completo. Aprovações, avaliações, fiscalização, publicação, BPM e execução usam serviços de domínio e atores distintos. O operador técnico não recebe administração de configuração nem senha utilizável.
4. **Retomada e integridade.** A carga usa transação, exclusão mútua no PostgreSQL, manifesto de versão/data/objetos e hashes dos arquivos. Uma falha remove os arquivos novos; nova tentativa é possível. Reexecuções verificam a demo existente e preservam alterações dos testers. `--verify-only` valida hierarquia, vínculos, responsáveis ativos, estados, arquivos e cadeia de auditoria sem modificar dados.
5. **Inicialização e arquivos.** Init, web e worker compartilham mídia privada. A inicialização só conclui depois de carga, reconciliação e verificação; web e worker dependem desse sucesso. Isso corrigiu a indisponibilidade de arquivos gerados no init.
6. **Datas e auditoria.** A reprodução de eventos históricos usa horários UTC, evitando divergência de hash após a normalização do PostgreSQL. As datas de negócio usam o fuso de São Paulo, inclusive na rotina semanal perto da virada do dia em UTC.
7. **Valores e localização.** A demo configura português e BRL antes de criar os registros. O CSV foi reconciliado com o instrumento vigente e a execução financeira: no contrato `DEMO-001`, valor atual e empenho de R$ 1.200.000,00, liquidação e pagamento de R$ 100.000,00 e saldo disponível de R$ 0,00. O instrumento anterior não é somado ao vigente.
8. **Catálogo identificado corretamente.** O catálogo pequeno usa o formato suportado de importação, mas indica expressamente que é fictício e não oficial. A testbed tem aviso próprio nas páginas e nos novos PDFs de conformidade, sem alterar os templates usados pela aceitação.
9. **Avisos controlados.** Avisos inesperados de carga impedem a conclusão. Permanecem documentados apenas os avisos da versão fixada do WeasyPrint sobre seletores opcionais de notas e fallback suportado para fontTools. As depreciações de Django/ldap3 observadas no pytest são anteriores à carga e constam nos logs.

As falhas encontradas durante a construção também revelaram pré-condições de domínio: teto contratual calculado pelo instrumento atual, planejamento de aquisição antes da aprovação, atualização de versão após iniciar BPM e responsabilidade/autoridade correta para executar tarefas. Os seeders foram ajustados para cumprir essas regras, sem atalhos de permissão.

## Verificação reproduzida

| Verificação | Evidência / resultado |
|---|---|
| Regressões da demo | `testbed-tests.log`: **10 passaram**, incluindo 1–5 testers, reexecução, falha/retomada, importação e avisos |
| Responsabilidade e auditoria após ajuste final | `responsibilities-test.log`: **1 passou** |
| Compatibilidade com código existente e aceitação | `compatibility-tests.log`: **17 passaram**, um caso não relacionado excluído |
| Instalação limpa em PostgreSQL | `postgresql-clean-load.log`: carga completa, 145 tarefas, reconciliação sem falhas e auditoria válida |
| Falha intermediária em PostgreSQL | `postgresql-failure-retry.log`: rollback, limpeza de arquivos novos, nova tentativa e segunda execução aprovados |
| HTTP, serviços e permissões | `live-functional/results.json`: **37 verificações**, com atores separados e execução persistida |
| Navegador autenticado | `browser-results.json` e `extra-browser-results.json`: **67 verificações**, sem erros JavaScript |
| Contas interativas | Login real dos treze perfis, dos cinco testers e do administrador; operador técnico sem login |
| Acesso público | `public-browser-results.json`: seis páginas e CSV público; contrato não publicado ausente |
| Job e PDF de conformidade | `report-journey.json`: solicitação por Carla, conclusão pelo worker e download HTTP 200; PDF aberto e renderizado |
| Downloads e valores | CSV de contratos e conformidade, PDF de auditoria e PDF de conformidade abertos; `financial-reconciliation.json` aprovado |
| Integridade aplicada | `live-verify-only.log`, `live-audit.log` e `live-state.json`: verificação aprovada, cadeia válida, nenhum usuário de fixture |
| Reexecução aplicada | `live-reexecution.log`: nenhum reseed; senhas, títulos/estados de tarefas e contagem da auditoria inalterados |
| Migrações | `live-migrations.log`: nenhuma migração pendente; nenhuma migração nova foi necessária |
| Código | Ruff, formatação, `sh -n`, `git diff --check` e verificação do diff staged aprovados |

As negativas incluem edição de contratos por leitora, exportação sem capacidade, acesso direto de Katia a contrato da ADM e alteração de tarefa por usuário sem execução. O administrador continua direcionado à configuração. A carga exerceu submissões/aprovações, tratamento de achados e publicação pelos serviços; a validação funcional também executou uma tarefa como Rafael. Os testes não pressupõem que HTTP 200 ou contêiner saudável comprovem autorização.

Para repetir as regressões locais:

```sh
.venv/bin/pytest -q -n0 tests/integration/test_testbed_demo.py
podman exec govtic-testbed_web_1 python manage.py load_testbed_data --verify-only
podman exec govtic-testbed_web_1 python manage.py verify_audit
podman exec govtic-testbed_web_1 python manage.py migrate --check
```

Os ensaios descartáveis usaram mídia e bancos próprios. A execução limpa em PostgreSQL usou hash de senha rápido somente no ensaio; a testbed aplicada mantém os hashers normais. Os seis bancos e o contêiner/volume descartáveis foram removidos após a coleta das evidências.

## Backup e preservação

Backup utilizado:

```text
/home/eli/Documentos/govtic/backups/testbed-before-fictional-demo-20261010T221047
```

O dump customizado foi restaurado em outro banco e comparado com as **367 tabelas** da origem. SHA-256 do dump: `db5e74415e490340087f8f5e074d27edb80710073b5d35e5a217ff93fb9afd6e`. A mídia privada anterior estava vazia; isso foi registrado, e a nova mídia foi criada pela demo.

Os hashes de senha de `admin.local` e `tester1`–`tester5` foram reaplicados aos mesmos logins e comparados: os seis permaneceram idênticos. Todos os valores previamente existentes do `.env` foram preservados; somente as treze senhas adicionais foram acrescentadas. O hash da CA do Caddy antes/depois também permaneceu igual. As provas sanitizadas estão em `backup-verification.json`, `credentials-preserved.json` e `caddy-ca-*.sha256`; o backup protegido contém os dados necessários à restauração.

Os escritores foram interrompidos durante backup/substituição. Somente banco e mídia de dados da testbed foram recriados. Os serviços foram reativados, o init terminou com código zero e os jobs relevantes concluíram com sucesso. O ambiente de aceitação não foi recriado nem teve seus dados modificados.

## Evidências visuais e limites intencionais

Os logs, JSONs, downloads e screenshots estão em [`artifacts/testbed-demo-2026-10-10/`](../../artifacts/testbed-demo-2026-10-10/) no checkout usado na execução. Essa pasta é ignorada pelo Git. Exemplos:

- [Árvore no seletor de escopo](../../artifacts/testbed-demo-2026-10-10/escopo-org.png)
- [Planejamento aprovado](../../artifacts/testbed-demo-2026-10-10/04-bruno.governanca-planning-cycle-detail.png)
- [Contratos em tela de 390 px](../../artifacts/testbed-demo-2026-10-10/contratos-mobile.png)
- [Programa e projetos](../../artifacts/testbed-demo-2026-10-10/extra-01-marta.projetos.png)
- [Portal público](../../artifacts/testbed-demo-2026-10-10/publico-inicio.png)
- [PDF demonstrativo conferido](../../artifacts/testbed-demo-2026-10-10/conformidade-demonstrativa.pdf)

URLs `example.invalid` são referências fictícias. O executor de release está desativado e não dispara chamadas externas; documentos, evidências e relatórios locais permitem downloads reais. Pendências, bloqueios, avaliações devolvidas e desvios de SLA fazem parte dos cenários demonstrativos.

Durante a validação foi gerado um primeiro PDF com a atribuição antiga ao SCF. O template da testbed foi corrigido e um novo PDF foi solicitado, concluído pelo worker e conferido com o aviso **“Catálogo fictício de demonstração — não oficial”**. O primeiro relatório permanece no histórico imutável da aplicação; não foi reescrito nem removido por SQL. O PDF indicado nas evidências é o corrigido, e as novas instalações/solicitações usam o template corrigido.

As alterações de código e documentação foram mantidas **sem staging e sem commit**.
