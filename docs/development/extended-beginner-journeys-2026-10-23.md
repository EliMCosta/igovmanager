# Continuidade das melhorias para pessoas iniciantes

23/10/2026 · lista de avaliações, execução de processos, acompanhamento contratual e vínculos de controles

A [revisão posterior e suas correções](extended-beginner-journeys-review-2026-10-23.md) registra a validação atual. Os números e as evidências abaixo preservam a rodada inicial.

## Resultado

A entrega estende os padrões do commit `3f1cf0d8` às quatro superfícies identificadas na revisão.

- **Lista geral de avaliações:** abre nas pendências e oferece as entradas “Minha vez” e histórico. Cada linha mostra a próxima etapa e seu responsável; quem pode revisar recebe o botão correspondente. A orientação usa `assessment_guidance`, a mesma projeção do detalhe e da campanha, inclusive revisor designado, segregação do executor/remetente, permissões e arquivamento. O primeiro trabalho acionável aparece com programa e controle. Os filtros, o escopo e a ordenação são preservados ao trocar de entrada; a página volta à primeira. Links existentes com foco, estado ou campanha inativa mantêm sua finalidade. O histórico permanece paginado no banco.
- **Execução de processos:** a atividade atual e os incidentes abertos precedem o diagrama. Incidentes resolvidos ficam em histórico recolhido, sem esconder os abertos pelo número de registros. Correção de variável, reprocessamento e resolução conservam suas permissões e serviços.
- **Acompanhamento contratual:** registros em elaboração, devolvidos e em revisão permanecem visíveis, independentemente de haver mais de cinco registros. Aprovados com reconhecimento financeiro pendente também continuam no trabalho corrente. Concluídos e cancelados ficam em histórico recolhido; contrato encerrado conserva seus registros históricos, e o reconhecimento financeiro pendente continua visível, pois o livro financeiro segue operando após o encerramento. Os formulários de envio e decisão reutilizam os controles de workflow existentes.
- **Configuração de controles:** responsável, serviços, produtos, aplicações, itens de configuração, processos e contratos usam o seletor pesquisável compartilhado. A busca ignora acentos e caixa; seleções permanecem visíveis e são gravadas normalmente. Seletores nativos continuam disponíveis sem JavaScript. Os filtros e validações de escopo do servidor são preservados.

A verificação de texto ampliado revelou problemas de layout nos painéis abertos. A configuração de controles usa uma coluna na largura estreita, evitando que os espaços de uma grade de doze colunas ultrapassem a tela. Textos, referências e ações do contrato também passam a quebrar dentro da largura disponível. Nenhum conteúdo foi cortado para acomodar a tela.

## Verificação

O resultado final e as capturas estão no [índice de evidências](../../artifacts/tests/acceptance/extended-beginner-journeys/index.html).

| Verificação | Resultado |
|---|---|
| Regressão ampla dos módulos e referências de processo | **1.548 testes passaram** |
| Rechecagem focal após o ajuste de contrato encerrado | **1.406 testes passaram** |
| Jornadas em PostgreSQL descartável, Chromium/Firefox/WebKit | **3 cenários passaram** |
| Sete superfícies/estados × quatro larguras × três motores | **84 verificações sem violações Axe no conteúdo principal e sem transbordamento da página** |
| Texto a 200%, em 320 px | **21 verificações sem transbordamento da página** |
| Ruff, formatação, sintaxe JavaScript, catálogos pt-BR/es, CSS, Django, ausência de migrações e whitespace | **Passaram** |

A rodada focal se sobrepõe à regressão ampla; os totais não são somados. O cenário Chromium foi repetido após o ajuste visual final; Firefox e WebKit já usam o CSS final. As tentativas de ajuste ficam fora da matriz final.


A regressão final inclui avaliações, campanhas, revisões de conformidade, arquivamento, contratos, glosas, execução BPMN e contratos de referência dos processos. Testes específicos verificam a identidade da próxima ação, os filtros e o histórico, o impedimento do remetente/revisor incompatível, a separação de incidentes e acompanhamentos, reconhecimento financeiro ainda pendente e a recusa de vínculos de outra unidade.

O teste preexistente de avaliações bloqueadas passa a pedir explicitamente o histórico, mantendo a conferência de acesso ao detalhe e a recusa de execução. A entrada inicial agora representa as pendências.

### Fluxos reais exercitados

- Bruno consulta sua vez na lista geral. Carla abre a avaliação pelo botão de revisão e a devolve com justificativa. A avaliação sai de sua vez e retorna à fila do executor.
- O gestor pesquisa serviços por nome sem acento, seleciona dois serviços e um contrato, mantém escolhas após uma busca sem correspondências e salva. Um envio forjado com serviço de outra unidade é recusado sem alterar os vínculos. O mesmo formulário é salvo pelos controles nativos, com JavaScript desativado.
- O responsável pelo acompanhamento encontra um registro pendente junto de cinco registros concluídos, envia-o a outro revisor e recebe a devolução justificada. O registro permanece aberto e o histórico é preservado.
- Um processo chega a um incidente real de gateway sem caminho aplicável. Cinco reprocessamentos anteriores formam o histórico resolvido. Pelo navegador, o operador corrige a variável e reprocessa o incidente corrente; o runner executa os jobs do motor e confere a conclusão persistida e os seis incidentes resolvidos. Outra visita em navegador confirma o estado final.
- Auditor e pessoa de outra unidade não recebem ações indevidas. A URL de edição do controle e um POST com CSRF válido recusam o auditor; a instância de processo recusa quem está fora do escopo.

São usadas sessões separadas por pessoa e dados fictícios. Os estados, vínculos, justificativas e a auditoria do reprocessamento são conferidos no banco após as ações do navegador.

### Referências de processo

O processo `contract-administration` e suas atividades de acompanhamento foram comparados com a implementação. A mudança organiza a apresentação de pendências e histórico; não altera transições, responsáveis institucionais, critérios de decisão ou regras financeiras. A atestação AST do arquivo de views foi atualizada após essa revisão sem redesenhar o BPMN. Os contratos de referência são executados na regressão.

## Reprodução

```sh
.venv/bin/pytest tests/integration/test_extended_beginner_journeys.py -n0
.venv/bin/pytest tests/acceptance/test_extended_beginner_journeys.py --run-browser --ds=tests.settings.postgres -n0 --create-db
.venv/bin/pytest tests/unit/test_process_reference_contract.py -n4
```

O navegador exige a imagem local `localhost/govtic-playwright:1.62.1` e as variáveis de uma base PostgreSQL descartável definidas em `tests/settings/postgres.py`. As sessões são enviadas pela entrada padrão do runner e não integram os arquivos de evidência. Não usar a base operacional para esses testes.

## Limites

A validação cobre estas quatro melhorias e suas transições conectadas. Login e SSO não são repetidos; a autenticação é preparada por fixture. Axe, teclado e inspeção das capturas oferecem evidência amostral, sem pesquisa com pessoas iniciantes nem sessão manual com leitor de tela. Não se trata de certificação de acessibilidade ou medição de desempenho.

As tentativas intermediárias são preservadas separadamente das evidências finais. A base e os serviços operacionais foram preservados. Não houve implantação ou commit nesta entrega.
