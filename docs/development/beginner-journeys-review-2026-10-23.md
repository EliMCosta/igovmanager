# Revisão das três melhorias de usabilidade

23/10/2026 · planejamento de TI, conformidade e vínculo de riscos

## Escopo e preservação

Revisão das alterações da [simplificação das tarefas](beginner-journeys-2026-10-23.md), com correção dos problemas reproduzidos. Serviços de aprovação, autorização e gravação permanecem como autoridade das operações. As alterações anteriores de documentação, BPMNs, catálogo e traduções foram preservadas; as correções desta revisão ficam fora do índice do Git.

SHA-256 do patch staged no início da revisão: `7559fdce9453411867059883213d07cd87bd4899b7ba3df8e5f4395fe22190df`. O mesmo checksum é conferido ao terminar a revisão. Nenhum commit, migração da base operacional ou implantação faz parte desta revisão.

## Problemas confirmados e corrigidos

| Prioridade | Reprodução e impacto | Correção |
|---|---|---|
| P2 | Uma necessidade incluída sem cobertura, adiada ainda coberta por ação ou adiada sem justificativa mantém pendência de domínio, mas o painel de destinação ficava recolhido. | A projeção de abertura considera esses estados, além da ausência de decisão. Nove combinações são comparadas com as pendências efetivas do domínio. A jornada corrige uma destinação inconsistente pelo formulário e confirma o recolhimento somente após a resolução. |
| P2 | Digitar na pesquisa de riscos, sem alterar a seleção, marcava a avaliação como modificada e acionava o aviso de saída. | Pesquisas e filtros do seletor não marcam dados como alterados. Selecionar um risco continua acionando a proteção de alterações não salvas. |
| P3 | Após busca sem correspondência, uma atualização HTMX das opções limpava o texto da pesquisa, mas mantinha a mensagem de ausência de opções. | O seletor refaz o filtro e o estado da mensagem após a atualização das opções. O teste utiliza o contrato do evento HTMX com `target` e `elt`. |
| P2 | Com o painel de decisões aberto, 320 px e texto a 200%, textos e botões dos grupos de planejamento podiam provocar rolagem horizontal. | Quebra de texto nos painéis de planejamento e limite de largura dos botões dos grupos, sem esconder campos ou cortar conteúdo. CSS compilado atualizado. |

A primeira reprodução de destinação teve **3 falhas e 6 sucessos**, correspondendo às três variações não contempladas. O teste de navegador reproduziu os dois defeitos do seletor antes das correções. A ampliação de texto revelou o quarto problema quando o painel passou a abrir no estado inconsistente. Uma tentativa intermediária também apresentou erro do roteiro por emitir evento HTMX sem `detail`; esse evento foi ajustado ao contrato real, sem adicionar tolerância a eventos inválidos no produto.

A revisão das filas de conformidade não encontrou outro defeito confirmado no escopo. Foram mantidos os filtros por papel, revisão independente, prioridade da próxima ação, histórico e restrições por unidade.

## Verificação

- **1.585 testes passaram** na regressão final: planejamento, destinações, soluções, conformidade, avaliações, revisão, arquivamento, GRC e contratos de referência de processos.
- A regressão focal inicial passou em **115 testes**, com quatro cenários de infraestrutura desmarcados; esse número não deve ser somado à regressão final.
- As jornadas de navegador usam PostgreSQL descartável e os motores Chromium, Firefox e WebKit. O resultado final, as 48 verificações de superfícies e as capturas estão no [índice desta revisão](../../artifacts/tests/acceptance/beginner-journeys-review/index.html).
- O roteiro verifica a seção inconsistente aberta, correção de unidade executora e destinação pelo formulário, mesma revisão após navegação, abertura de itens internos, pesquisa sem falso aviso de alterações, atualização de opções, seleção real protegida, devolução de avaliação, vínculos persistidos, recusa de auditor/outra unidade e seletor sem JavaScript.
- São verificadas larguras 1440/768/390/320 px, Axe no conteúdo principal e texto a 200% em 320 px. A autenticação é preparada por fixture e cada perfil utiliza uma sessão independente.
- Ruff, formatação, sintaxe JavaScript, compilação do CSS e whitespace staged/unstaged são conferidos. Os consumidores do seletor compartilhado e os painéis expandidos mantêm os controles nativos.

Os logs de reprodução e de validação ficam em `artifacts/tests/acceptance/beginner-journeys-review/validation/`. Capturas de tentativas intermediárias ficam em `attempts/`, separadas dos resultados finais. O manifesto SHA-256 permite conferir os arquivos da evidência.

## Limites

A revisão não constitui teste com pessoas iniciantes nem certificação de acessibilidade. Não houve sessão manual com leitor de tela. Foram verificadas as três melhorias e suas transições conectadas; o ciclo completo de publicação, exportações e encerramento de risco não foi repetido nesta revisão. Não há alegação de ganho de desempenho.

O PostgreSQL usado pelos navegadores é descartável e exclusivo desta revisão. A base e os serviços de aceitação existentes são preservados. As sessões de teste são transmitidas pela entrada padrão e não integram os arquivos de evidência.

## Reprodução

```sh
.venv/bin/pytest tests/integration/test_beginner_journeys.py tests/integration/test_planning_need_dispositions.py -n0
.venv/bin/pytest tests/acceptance/test_beginner_journeys.py --run-browser --ds=tests.settings.postgres -n0
```

O segundo comando exige a imagem local de Playwright e as variáveis de um PostgreSQL descartável previstas em `tests/settings/postgres.py`.
