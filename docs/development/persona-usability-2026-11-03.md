# Correções de usabilidade por persona — 3/11/2026

Implementação dos dez achados da avaliação de 2/11 e das quatro melhorias complementares. A entrada inicial, as caixas de decisões e tarefas, a autorização por escopo e a aprovação independente foram preservadas. O trabalho permanece local, sem commit ou publicação no ambiente compartilhado.

## Mudanças entregues

| Referência | Personas e comportamento |
| --- | --- |
| UXA-01 | A ajuda obtém os caminhos de riscos, preparação de conformidade e publicações da navegação compartilhada. Permissão e disponibilidade do módulo determinam os links. |
| UXA-02 | Quem executa uma avaliação vê “Pendências da última gravação”. Alterações exibem uma orientação única sobre a atualização ao salvar/enviar. A validação continua no servidor. |
| UXA-03 | Fiscais encontram o motivo da devolução e a edição do acompanhamento no topo do contrato. Pendências próprias e de outras pessoas ficam separadas. Encerramento, cadastro incompleto e renovação mantêm sua precedência. |
| UXA-04 | Revisores identificam a mesma responsabilidade nas caixas de decisões e tarefas, inclusive nas listas de decisão e no quadro. O vínculo usa tipo, identificador e responsabilidade da origem; decisões distintas continuam distintas. |
| UXA-05 | A exportação de resultados filtrados registra os filtros efetivos, incluindo padrões implícitos, e informa quantidade gerada, exclusões e data. Critérios históricos ausentes são identificados. A regeneração continua revalidando permissões. |
| UXA-06 | A caixa pessoal vazia oferece Projetos e Gerenciadas por mim quando autorizados. O destino inicial permanece igual. |
| UXA-07 | O acionador da busca anuncia páginas e registros e oferece exemplo de código. Busca existente, teclado e retorno de foco foram preservados. |
| UXA-08 | Pedidos de exportação recebem identificação legível na auditoria: recurso, formato, data e identificador curto. Eventos e hashes históricos não são reescritos. |
| UXA-09 | O gráfico nomeia diretamente a cobertura de avaliações aprovadas, usa azul para cobertura e mantém cores de resultado para conformidade. O cartão redundante foi removido onde o gráfico já aparece. |
| UXA-10 | O cidadão encontra Solicitar serviço junto à apresentação e às instruções. Dados técnicos ficam em seção expansível. A apresentação continua usando o snapshot publicado. |
| Complementar: proposta | Destinação, justificativa e ação aparecem antes de visibilidade e ordenação. Validações, valores e contexto da revisão permanecem no formulário existente. |
| Complementar: Gantt | A consulta informa os impedimentos efetivos de edição e a gestão do projeto, sem revelar projetos ou tarefas restritos. Os campos `can_edit` e `reason` foram mantidos. |
| Complementar: busca local | Um único botão de aplicação permanece visível, mesmo com os filtros avançados fechados. A aplicação é manual e mantém escopo e ordenação. |
| Complementar: editorial | A equipe editorial encaminha a correção à pessoa autorizada na origem, acompanha a resposta e confirma o atendimento ou solicita complemento. |

## Encaminhamento editorial

A solicitação pertence à publicação e preserva descrição, solicitante, responsável, resposta e datas. Os estados são Aberta, Respondida, Encerrada e Cancelada. Complemento retorna a Aberta; cancelamento e reatribuição exigem justificativa. Transições e respostas permanecem na auditoria.

Uma restrição no banco permite apenas uma solicitação ativa por publicação. Bloqueios transacionais evitam duplicação concorrente; a versão do registro protege as ações de formulários antigos. A pessoa responsável precisa estar ativa e autorizada a alterar a origem. Cada ação revalida a autorização atual.

A tarefa de correção e a tarefa de conferência são projeções do módulo. Suas transições não podem ser executadas diretamente na central de tarefas. Responder encerra a primeira e cria a conferência; complemento reabre a correção; conclusão e cancelamento encerram o trabalho correspondente e suas notificações.

O destinatário acessa o pedido e a origem permitida, sem receber o rascunho editorial privado. O editor mantém seu acesso editorial. A página da publicação mostra apenas links de solicitações que a pessoa pode abrir. Atualização do rascunho e aprovação independente continuam no fluxo existente; pedidos abertos não acrescentam bloqueios à publicação.

## Persistência e compatibilidade

- Migração aditiva `governance/0010_publication_correction_request`: nova entidade, restrição de unicidade ativa e instalação das proteções de identidade existentes, inclusive no retorno da migração.
- O ensaio PostgreSQL retorna a 0009 e reaplica 0010, comparando publicação, serviço e hashes de auditoria. Também testa recusa à alteração do identificador da nova entidade.
- Filtros e resumo da exportação são metadados opcionais no JSON existente. Pedidos antigos continuam legíveis, sem inferir critérios históricos a partir do banco atual.
- Os contratos REST/MCP existentes foram mantidos. As novas ações têm telas internas e serviços próprios.
- A correção foi documentada como atividade do processo de publicação. Permanecem os 54 processos da plataforma e os identificadores das referências anteriores. As atestações de publicação, acompanhamento contratual e avaliação de controles foram revistas semanticamente.

## Verificação

| Verificação | Resultado final |
| --- | --- |
| Suíte portátil completa (`pytest`) | **10.003 aprovados, zero falhas**; execução concluída após as correções. |
| PostgreSQL: serviços editoriais, permissões, exportações, concorrência, reversão/reaplicação da migração e proteções de identidade | **20 aprovados**. |
| Jornada integrada de personas em PostgreSQL e Chromium | **1 aprovado**, incluindo worker, download e comparação do CSV. |
| Seções de formulários e Gantt em navegador | **3 aprovados**, com Chromium/Firefox/WebKit nas seções e Chromium/Firefox no Gantt. |
| Referências BPMN | Publicação e atividade de correção geradas e renderizadas; contratos e traduções verificados pela suíte. |
| Verificações de entrega | Build, Django check, ausência de migrações pendentes na definição dos modelos, Ruff nos arquivos alterados, sintaxe JavaScript e ambos os `git diff --check`: aprovados. |

A suíte portátil emite 79 avisos de dependências/framework, principalmente descontinuações e paginação sem ordenação. Não há falhas pendentes na execução final.

As jornadas de navegador usam dados sintéticos e identidades separadas. Elas completam avaliação → envio → devolução → correção → aprovação; pedido editorial → alteração da origem → resposta → atualização do rascunho → conferência; e exportação → worker → arquivo pronto → download.

Os resultados persistidos confirmam avaliação aprovada, solicitação editorial encerrada, duas tarefas concluídas, rascunho atualizado, snapshot público anterior preservado, job concluído e CSV com o registro esperado. A busca local foi aplicada pelo botão com teclado, preservando o escopo; a busca global localizou um código e devolveu o foco ao fechar.

São nove superfícies em 1440, 390 e 320 px: 27 verificações Axe sem violações nos conteúdos examinados. As nove também passaram na ampliação de texto a 200%, sem transbordamento horizontal. Há 36 capturas. A navegação de seções dos formulários inclui a proposta de melhoria e foi exercitada em Chromium, Firefox e WebKit; o Gantt foi verificado em Chromium e Firefox.

## Evidências e limites

- Evidências locais: `artifacts/ux-personas-implementation-20261103/`.
- Resultados de jornadas e arquivo: `browser/journeys-results.json`, `browser/export-results.json`, `browser/persisted-results.json` e `browser/contracts.csv`.
- Manifesto da implementação e confirmação de preservação do índice: `reviewed-manifest.json` e `preservation.json`.

A inspeção de acessibilidade combina automação, teclado e revisão visual. Não houve sessão com leitor de tela humano nem estudo de aprendizagem com usuários iniciantes. O novo encaminhamento editorial foi exercitado em navegador sobre serviço; outros tipos de origem reutilizam suas regras de acesso e alteração. O endereço externo de solicitação do serviço é sintético e não foi acionado. Não houve implantação, migração em banco compartilhado, envio real de e-mail ou medição de desempenho em produção.

## Ajustes após a revisão staged

O encerramento de uma tarefa derivada preserva a atribuição histórica mesmo quando a identidade do responsável foi desativada externamente. Isso permite cancelar o pedido sem designar outra pessoa para um trabalho que será encerrado. Criação, reabertura e reatribuição continuam validando a elegibilidade atual.

A conferência de uma resposta acompanha o editor atual, tanto ao preparar outro rascunho quanto ao editar pela tela com autorização de administração editorial. Publicação e tarefa são atualizadas na mesma transação, mantendo a identidade da tarefa e encerrando os avisos da atribuição anterior. A sincronização repetida não duplica notificações.

A seleção de responsáveis filtra primeiro as permissões e o escopo no banco e mantém a validação final de acesso e alteração da origem. Para planos compartilhados, a permissão continua sendo exigida em todas as unidades abrangidas, além da participação na equipe do ciclo. Contas técnicas, identidades inativas e pessoas sem a permissão necessária não são oferecidas.

O mesmo GET de criação do pedido foi medido com uma pessoa elegível e leitores adicionais na mesma unidade:

| Pessoas ativas | Consultas SQL antes | Consultas SQL depois |
| --- | ---: | ---: |
| 3 | 32 | 23 |
| 103 | 732 | 23 |

As medidas são de consultas em SQLite com dados sintéticos; não representam latência de produção. A validação individual permanece para os candidatos com permissão, de modo que seu custo acompanha esse conjunto, em vez de toda a base de usuários.

Os processos de publicação e execução de tarefas foram comparados com as correções. Permanecem os mesmos atores, decisões, transições e requisitos de aprovação independente. Os diagramas continuam aplicáveis; as atestações das implementações alteradas foram renovadas.

A validação final após esses ajustes concluiu **10.046 testes portáteis aprovados**, **132 testes em PostgreSQL aprovados** e **uma jornada integrada em Chromium aprovada**. O ensaio PostgreSQL inclui a resposta concorrente com a troca de editor, a migração de ida e volta e as proteções de identidade. Também passaram Ruff, Django check, ausência de alterações de modelos que exijam migração e ambos os checks de whitespace do Git. Evidências: `artifacts/publication-correction-fixes-lh4uo3i3/`. O índice foi preservado; as correções permanecem sem commit, sem implantação e sem migração em banco da aplicação.
