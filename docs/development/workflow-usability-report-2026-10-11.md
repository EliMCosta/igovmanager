# Jornada dos usuários e adequação da UI — simulação de 11/10/2026

**Conclusão: a UI é adequada para o uso cotidiano, com ressalvas; a jornada é compreensível na maioria dos cenários simulados, mas ainda não é simples de forma consistente.** Publicação, avaliações de conformidade e tarefas apresentam ações identificáveis, responsabilidades e feedback. Três problemas confirmados prejudicam a interpretação do estado vigente e a escolha do próximo passo. A prioridade é corrigir essa orientação, preservando as regras de autorização e de execução que funcionaram nos cenários testados.

Esta é uma avaliação técnica por simulação com personas, não uma pesquisa com usuários iniciantes. Não foram medidos taxa de sucesso espontânea, tempo de aprendizado ou satisfação. Portanto, os resultados sustentam uma avaliação de clareza e funcionamento observados, sem demonstrar que qualquer pessoa conseguiria executar os processos sem treinamento.

[Relatório visual e galeria de evidências](../../artifacts/tests/workflow-usability-2026-10-11/visual-report/index.html). A pasta `artifacts/` é ignorada pelo Git: este link e as capturas citadas abaixo existem apenas no checkout usado na execução.

## Ambiente e método

- Código avaliado: `522a4fc5934ef7962a7908a084fa447676971b80`, sem alterações de produto.
- Dois clones PostgreSQL independentes: demonstração fictícia e aceitação. Banco, mídia e processos próprios; dados existentes dos testers preservados. A autenticação LDAP da aceitação consultou o diretório local já existente; os arquivos S3 foram copiados por leitura para armazenamento local do clone.
- A base de aceitação já tinha o esquema do checkout. No clone da demonstração foram aplicadas seis migrações pendentes, documentadas em `testbed/migrate.log`. **Esta avaliação corresponde ao checkout atual, não certifica que a imagem já implantada na demonstração tenha o mesmo comportamento.** Nenhuma migração foi aplicada nas bases originais.
- 14 contas da demonstração, com sessões separadas. As suítes complementares também exercitaram administrador, operador de aceitação, personas LDAP e rejeição de identidade com papéis incompatíveis.
- Inspeção principal em português, Chromium, 1440×960 e 390×844. Inspeção adicional em tema escuro, Chromium e Firefox, 1440 e 390 px, além de verificações pontuais de Tab e fechamento do menu por Escape. Os testes de navegação também cobriram 768 px; o cronograma incluiu aplicação por teclado.
- Ações pela interface foram combinadas com conferência de estados persistidos, jobs e arquivos baixados. Preparações por API, sessão de fixture e serviço de teste são identificadas abaixo; não foram tratadas como interação do usuário.

## Resultados de execução, sem esconder as falhas de roteiro

| Verificação | Resultado observado |
| --- | --- |
| Suíte principal, sem adaptar os testes existentes | **61 passaram / 65 executados; 4 falharam** |
| Revalidação de aceitação de risco com proprietário elegível | **1 passou** |
| Revalidação de avaliação/exportação e cancelamento de campanha | **2 passaram**, após ajustar preparação e expectativa de botão desabilitado |
| Suítes adicionais com bancos novos | **6 testes passaram**, em 5 suítes: aquisição, Scrum, gestão de serviços, portfólio e cronograma |
| Jornada específica de projeto e tarefa | Concluída pela UI, com autorização de planejamento preparada por fixture; detalhes abaixo |
| Renovação contratual sequencial | Quatro tarefas concluídas e fluxo persistido como concluído; tentativa fora de ordem recusada |
| Inspeção principal | 52 visitas: 46 páginas acessíveis, 5 negativas esperadas e 1 URL antiga do roteiro |
| Inspeção adicional em tema escuro | **36 verificações**, sem erros do roteiro final |
| Axe em temas claro/escuro | **140 análises; nenhuma violação detectada** nos conjuntos selecionados `wcag2a`, `wcag2aa`, `wcag21aa` |
| Responsividade | Nenhum overflow horizontal do documento nas inspeções principal e adicional; tabelas e quadros podem usar rolagem interna |
| Texto ampliado | Cinco formulários a 390 px com tamanho de fonte raiz em 200%, sem overflow do documento; não equivale a testar todo o sistema com zoom do navegador |
| Downloads | PDF e CSV de conformidade com SHA-256 igual ao persistido; CSV de contratos reaberto e contendo o registro importado nesta execução |

Os resultados brutos e tentativas anteriores foram preservados. Não se deve converter a suíte original em “65/65 passou”: os três casos revalidados usam ajustes de roteiro e a jornada de projeto utiliza um cenário próprio.

As falhas iniciais foram: criação de campanhas sobre controles já em campanha ativa, em dois casos; tentativa de selecionar `operator.local` como responsável elegível de projeto e de risco, em outros dois. As repetições também encontraram expectativas antigas: submissão de avaliação incompleta agora fica desabilitada com orientação, e a vinculação do projeto não estava disponível para o ator/estado da ação escolhidos pelo teste. Na jornada específica, foram ajustados seletores para os menus atuais e aceita a confirmação de encerramento. Esses erros de automação não foram classificados como defeitos do produto.

A URL digitada pelo roteiro `/manage/management/compliance/reports/create/` retornou 404 porque a criação de relatório é vinculada a um programa. A navegação real pela lista levou ao formulário correto e foi verificada nos dois navegadores. Não foi encontrado link quebrado correspondente na interface.

## Matriz das jornadas simuladas

| Jornada / perfis | Caminho observado e conclusão | Limite da evidência |
| --- | --- | --- |
| Entrada e escopo — administrador, leitor, fiscal, auditor e gestor de TIC | Login, destino inicial, acesso ao módulo, sessões simultâneas, ausência de ações de alteração para leitores e negativas por unidade/perfil funcionaram nos testes. | Matriz representativa; não é combinação exaustiva de todas as permissões. |
| Publicação — Gina e João | Criação de página, preparação, envio, devolução com motivo, reenvio e publicação independente. Plano aprovado também passou pelo fluxo editorial. | O cenário de devolução valida o reenvio e a segregação; não mede a qualidade editorial da correção humana. |
| Fiscalização contratual — Fábio, Elena e João | Criar/editar acompanhamento, devolver, corrigir, obter aprovação independente e consultar anexos/resultados. | Documentos e decisões são fictícios. |
| Mudanças e continuidade — Diego e João | Envio, devolução, reenvio e decisão segregada, com conferência do resultado. | Sem executar uma mudança real de infraestrutura ou um exercício real de recuperação. |
| Conformidade — Bruno, Diego, Carla e Hugo | Programa/baseline, responsabilidades, avaliação, testes, evidência válida, recusa de alteração indevida, revisão independente e relatórios CSV/PDF. Diligências, achados externos, exceções e cancelamento também foram exercitados. | Parte da preparação e das provas negativas usa API. As ações de execução, devolução/aprovação e cancelamento especificadas nos roteiros passam pela UI. |
| Riscos — Bruno | Aceitação sem validade recusada; formulário preservado, complementado com justificativa e prazo e então salvo. Detalhes e próxima ação também inspecionados em tema escuro. | Não percorre todas as modalidades de decisão externa, aceite acima do apetite e encerramento residual. |
| Projeto e tarefa — Bruno | Projeto criado na UI; início, tarefa, checklist obrigatório, impedimento de encerramento prematuro, início/bloqueio/retomada, comentário, conclusão da tarefa e encerramento do projeto. | Autorização e vínculo ao planejamento foram preparados com `tests.support.planning_helpers.plan_execution`; não demonstram uma nova deliberação de planejamento pela UI. |
| Renovação — Elena | Assumir tarefa, tentar iniciar etapa 2 antes da 1, receber recusa, concluir as quatro etapas em ordem e conferir fluxo concluído. | Conclusão do acompanhamento do fluxo não formaliza o aditivo contratual. |
| Aquisição — executor e aprovador de fixture | Necessidade/plano, fornecimento explícito, recebimentos, aceite e estorno passaram. | Banco novo e sessões de fixture; login humano não integra esse teste específico. |
| Scrum, portfólio e cronograma | Backlog/sprints, trabalho pendente e leitura; programas/portfólios, informes, vínculos e sugestões revisáveis; prévia, cancelamento e aplicação de cronograma por teclado passaram. | Cenários sintéticos específicos, preparados por fixtures. |
| Gestão de serviços | Aprovação e verificação de eficácia passaram. | Não integra uma ferramenta externa de atendimento. |
| Importação/exportação — Elena | Arquivo inválido recusado; CSV validado, prévia conferida e importação confirmada; worker concluiu exportação contendo o contrato importado. | Não testa todos os formatos e volumes máximos. |
| Planejamento, finanças, rotinas e BPM | Listas/detalhes, navegação, estados, formulários e apresentação responsiva inspecionados. Planejamento também foi cruzado com publicação, aquisição e autorização de execução. | Não foi criado um ciclo inteiro do zero pela UI; lançamentos financeiros completos, nova rotina recorrente e ciclo BPM completo não foram executados. |

## O que está adequado na UI

A identidade visual, a hierarquia de títulos, as marcações de situação e o agrupamento de formulários são consistentes nas telas inspecionadas. No celular, a navegação muda para seletores/menus, as ações continuam identificáveis e o documento não estoura a largura da tela. As telas densas de análise usam rolagem interna; isso preserva o layout, mas continua exigindo esforço maior para comparação de muitas colunas.

O melhor padrão observado é o bloco **“Próxima ação”** das avaliações de conformidade e dos riscos: ele apresenta etapa, responsável e pendências com destino de resolução. A avaliação incompleta não oferece submissão executável, e a interface informa o que falta. Tarefas apresentam a ação principal diretamente e deixam operações secundárias no menu. Formulários de importação apresentam modelo e colunas aceitas. O painel financeiro distingue totais com dotação de valores sem dotação, evitando uma leitura única enganosa.

Captura: [Tarefa em tela estreita, com ação principal e contexto preservados](../../artifacts/tests/workflow-usability-2026-10-11/screenshots/049-rafael.execucao-management-task-detail-390.png)

Captura: [Formulário de relatório em tema escuro e tela estreita](../../artifacts/tests/workflow-usability-2026-10-11/screenshots/supp-chromium-carla.conformidade-2-390-dark.png)

## Problemas confirmados e prioridades

### UX-01 — A lista e o filtro confundem minuta com situação vigente — prioridade média

**Perfil:** Bruno Governança. **Reprodução:** abrir Planejamento de TI; observar o plano `DEMO-PLAN-2026` marcado “Rascunho”; clicar no próprio plano; observar a versão 1 aprovada e a versão 2 em elaboração; voltar e filtrar situação “Aprovada”. **Observado:** o plano desaparece e o filtro informa zero resultados, embora exista versão aprovada vigente.

**Impacto:** a pessoa pode interpretar que o planejamento não foi aprovado ou não localizar o plano pelo filtro que descreve sua situação de negócio. O detalhe explica a coexistência das versões, mas a lista não faz essa distinção.

**Causa conferida:** `governance/management_views/planning.py:269–281` calcula o estado exibido pela revisão mais recente não descartada; o filtro de situação usa esse mesmo estado. O link abre o workspace que pode priorizar a versão aprovada. Não há perda da aprovação no banco; há ambiguidade entre os conceitos apresentados.

**Recomendação:** apresentar “Vigente: aprovada · v1” e “Minuta: rascunho · v2”, com destinos correspondentes. Separar o filtro de situação vigente do filtro de revisão em elaboração, ou explicar explicitamente qual dimensão é filtrada.

Captura: [Lista apresenta rascunho](../../artifacts/tests/workflow-usability-2026-10-11/screenshots/planning-lista-rascunho.png)

Captura: [Filtro Aprovada exclui o plano com versão vigente aprovada](../../artifacts/tests/workflow-usability-2026-10-11/screenshots/planning-filtro-aprovada.png)

Evidência de transição entre as telas: `planning-observation.json` e captura `planning-link-abre-aprovada.png`.

### UX-02 — O pré-requisito do fluxo aparece depois da tentativa — prioridade média

**Perfil:** Elena Contratos. **Reprodução:** abrir a renovação de `DEMO-002/2026`, assumir “Coletar pesquisa de preços” antes de concluir a avaliação da necessidade e tentar “Iniciar/retomar”. **Observado:** “Iniciar/retomar” e “Concluir” são oferecidos normalmente; só depois do envio a aplicação informa: “Conclua antes as etapas anteriores do fluxo: Avaliar a necessidade de renovação e o desempenho do fornecedor.” A tarefa continua “A fazer”.

**Impacto:** a UI convida a uma ação que o sistema já sabe que recusará. A mensagem protege o processo, mas adiciona tentativa e retorno evitáveis; também não fornece um link direto para resolver a dependência.

**Causa conferida:** `templates/management/task_detail.html:58–60` oferece ações de tarefas de módulo sem antecipar a pendência do fluxo. `work/flows.py:253–271` impõe corretamente a ordem no servidor.

**Recomendação:** mostrar o pré-requisito antes da ação, com link para a etapa anterior; desabilitar início/conclusão enquanto houver dependência; destacar a próxima etapa disponível e seu responsável na visão do fluxo. Preservar a validação no servidor.

Captura: [A etapa futura oferece ações antes de explicar o bloqueio](../../artifacts/tests/workflow-usability-2026-10-11/screenshots/flow-01-etapa2-assumida.png)

Captura: [Mensagem depois da tentativa fora de ordem](../../artifacts/tests/workflow-usability-2026-10-11/screenshots/flow-03-etapa2-bloqueada-por-predecessor.png)

Evidência: `flow-journey.json`; o snapshot persistido final confirma as quatro tarefas e o fluxo concluídos após respeitar a sequência.

### UX-03 — Dependências usam códigos sem correspondência visível — prioridade baixa

**Perfil:** Elena Contratos. Na visão do fluxo aparecem “Depois ASSESS”, “Depois PRICES” e “Depois LEGAL”. Os títulos completos estão na tabela, mas a coluna de etapas não exibe a associação de cada título a esses códigos. O usuário precisa inferir a relação pela ordem ou conhecer a configuração.

**Causa conferida:** `templates/management/flow_run_detail.html:54–55` imprime `predecessor_codes` diretamente.

**Recomendação:** apresentar o título da etapa predecessora como link, por exemplo “Após: Avaliar a necessidade de renovação…”. Manter o código como informação secundária quando útil a administradores.

Captura: [Fluxo apresenta códigos internos de predecessores](../../artifacts/tests/workflow-usability-2026-10-11/screenshots/022-elena.contratos-flows-697c8f65-faac-46ac-94b5-16213ea0d855-1440.png)

## Situação das correções

As referências de linha acima correspondem ao commit avaliado (`522a4fc5`). Depois da simulação, o mesmo commit deste relatório corrigiu:

- **UX-01:** a lista mostra “Vigente” e “Em elaboração” com versão, período e link próprios; o filtro passou a se chamar “Situação vigente ou em elaboração” e encontra o plano por qualquer das duas versões.
- **UX-02:** a tarefa informa as etapas anteriores pendentes antes da tentativa, com link quando a pessoa pode abri-las, e desabilita iniciar/concluir; a validação no servidor foi mantida.
- **UX-03:** a visão do fluxo lista os títulos das etapas predecessoras como links (código no `title`) e marca “Pronta para iniciar” a etapa a fazer cujas predecessoras estão encerradas.
- **Recomendação 3:** a exportação de conformidade usa o botão “Gerar relatório”.

A rodada com usuários representativos (recomendação 4) continua pendente.

## Recomendações de evolução

1. Corrigir UX-01 e UX-02 primeiro: afetam a interpretação da situação e a decisão imediata do usuário. UX-03 pode acompanhar a revisão da visão do fluxo.
2. Estender o padrão já existente de próxima ação às jornadas sequenciais: ação disponível, responsável, impedimento e destino de resolução. Não transformar uma sugestão em aprovação automática.
3. Usar verbos que descrevam o resultado. No formulário de exportação de conformidade, “Gerar relatório” seria mais preciso que “Salvar”. É refinamento de comunicação, não falha funcional confirmada.
4. Depois dos ajustes, fazer uma rodada com usuários representativos sem instruções prévias: localizar plano vigente, resolver devolução, iniciar próxima etapa e obter relatório. Medir conclusão, pedidos de ajuda e erros para validar a intuitividade que a simulação técnica não mede.

## Evidências, integridade e limites

Os diretórios de resultados preservam screenshots, traces, logs, relatórios Playwright, estados persistidos e tentativas malsucedidas. Arquivos principais estão em `artifacts/tests/workflow-usability-2026-10-11/`: `ui-results.json`, `supplemental-ui.json`, `functional-results.json`, `retry1-results.json`, `retry2-results.json`, `retry-results.json`, `project-journey.json`, `flow-journey.json`, `download-checks.json`, `csv-inspection.json` e snapshots `*-persisted-state.json`. As cinco suítes adicionais estão em `artifacts/tests/acceptance/seeded-2e8d6e7e8c/`. `MANIFEST.sha256` registra os hashes dos artefatos ao finalizar.

As cadeias de auditoria dos dois clones passaram em `verify_audit` depois das jornadas, e os snapshots finais confirmam projeto/tarefa e renovação concluídos. Os logs `acceptance-final-audit.log` e `testbed-final-audit.log` preservam os resultados.

O PDF foi renderizado e inspecionado visualmente, e os CSVs foram reabertos. O PDF/CSV de conformidade mostram o controle avaliado, a conclusão, o aprovador e o hash da evidência. O CSV de contratos contém o registro importado; os hashes dos relatórios de conformidade coincidem com os persistidos. Isso comprova esses arquivos específicos, não todos os modelos de relatório.

Não houve teste com leitor de tela, WebKit, dispositivo físico, carga concorrente, indisponibilidade real, todos os estados de todas as funções ou integrações GLPI/executor de liberação. O e-mail dos clones usou backend local em memória: entrega externa de notificações não foi validada. Os avisos de atraso e desvios nos dados fictícios não foram classificados automaticamente como defeitos. Nenhuma ausência de violação no Axe equivale a certificação de acessibilidade.

**Decisão sugerida:** manter a avaliação de UI como adequada com ressalvas e priorizar a orientação de estado/próxima ação antes de declarar a jornada simples para usuários novos. Esta revisão não constitui aprovação geral de release. A simulação produziu somente relatório e evidências, sem alterar ou migrar as bases existentes; as correções posteriores estão em “Situação das correções”.
