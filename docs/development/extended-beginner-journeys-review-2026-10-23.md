# Revisão das quatro melhorias de usabilidade

23/10/2026 · revisão e reparos antes do commit · base `3f1cf0d8`

## Simplificação solicitada

A lista geral e o detalhe de campanha agora oferecem somente “Avaliações pendentes” e “Todas as avaliações e histórico”. A aba “Minha vez” foi removida das duas telas. Cada avaliação informa **Seu papel**, combinando executor, revisor, gestor do programa, auditor ou leitor conforme os vínculos e o escopo da pessoa naquele registro. Quem acumula papéis vê todos eles. A verificação de papéis por unidade é reaproveitada durante a página, sem consulta por linha.

As ações de execução e revisão permanecem na própria lista de pendências, com as regras existentes de autorização e revisão independente. Os itens acionáveis continuam priorizados. Links antigos com `assessments=mine` abrem a entrada padrão correspondente (pendências em campanha ativa; histórico quando arquivado/inativo), sem recriar uma terceira fila. A orientação da lista foi reescrita para esse comportamento.

## Problemas confirmados e correções

- **Filtros históricos conflitavam com a fila.** O formulário preservava `assessments=mine/pending` ao pedir avaliações aprovadas, programas arquivados ou a última avaliação aprovada por controle. A interseção produzia uma lista vazia. O formulário agora identifica sua entrada de origem separadamente; critérios históricos abrem o histórico. Links explícitos de abas continuam preservando os filtros. Resultados vazios por filtros oferecem ajuste/limpeza e não afirmam que a pessoa está sem trabalho. Limpar os filtros conserva a aba escolhida.
- **A lista projetava todas as pendências antes de paginar.** A identificação dos itens acionáveis passou ao banco, reutilizando a fila autorizada de revisão e a permissão de execução por programa. A orientação compartilhada é calculada apenas para a página e, se necessário, para a próxima ação. Uma matriz de executor, remetente, revisor designado e leitor compara a próxima ação e a prioridade das linhas com as mesmas permissões do detalhe.
- **O histórico contratual era chamado de concluído.** Contratos encerrados também conservam registros em elaboração ou devolvidos; o rótulo e a descrição agora dizem “Histórico de acompanhamentos”. Os estados persistidos, as regras financeiras e os controles de workflow foram preservados.
- **Os botões repetidos perderam o contexto acessível.** Os nomes acessíveis de executar e revisar voltaram a incluir o código do controle, mantendo os textos visíveis curtos. As traduções pt-BR/es foram verificadas.
- **Filtros ativos transbordavam com texto ampliado.** O novo caminho de histórico filtrado reproduziu transbordamento em 320 px com texto a 200%. As etiquetas compartilhadas de filtros agora quebram dentro da largura disponível e mantêm o botão de remoção sem encolher.

Os nove casos de regressão inicialmente executados reproduziram as falhas de filtros, mensagem vazia, rótulo contratual e projeção sem limite antes dos reparos. O problema das etiquetas foi reproduzido no navegador e sua tentativa fica separada dos resultados finais.

## Medição da lista

Mesmo teste, mesmas 500 avaliações sintéticas adicionais, mesma página de 30 linhas, três requisições completas por entrada antes e depois; mediana do tempo no cliente Django com SQLite descartável.

| Entrada | Antes | Depois | Orientações calculadas antes/depois | Consultas antes/depois |
|---|---:|---:|---:|---:|
| Pendências | 167,3 ms | 71,4 ms | 502 / 30 | 29 / 33 |
| Histórico | 161,9 ms | 65,2 ms | 503 / 30 | 29 / 33 |

Houve redução de 57–60% nas medianas desta amostra, ao custo de quatro consultas adicionais. A medição posterior já inclui os papéis por linha e as duas entradas finais. O teste de regressão impõe o limite de orientações igual ao tamanho da página mais uma próxima ação; não impõe tempo de execução. A medição demonstra o custo removido neste conjunto sintético, sem estimar latência de produção ou comprovar escalabilidade para qualquer distribuição de programas.

## Validação

- **1.558 testes passaram** na regressão de avaliações, campanhas, revisões, arquivamento, contratos, glosas, BPMN e referências de processo. A bateria focal final de **40 testes passou**, incluindo duas novas verificações de papel atribuído em outra unidade. As baterias se sobrepõem e não são somadas. O teste com 500 avaliações e medição também passou.
- Chromium, Firefox e WebKit exercitam as duas entradas e os papéis por linha na lista geral e na campanha, filtros históricos e recuperação de busca vazia, devolução de avaliação ao executor, salvamento de vínculos pesquisáveis e nativos, recusa de vínculo de outra unidade, envio/devolução de acompanhamento e correção/reprocessamento de incidente. Estados, vínculos e auditoria são conferidos no PostgreSQL descartável após as ações.
- O conjunto de navegador verifica nove superfícies em quatro larguras (1440, 768, 390 e 320 px), além de texto a 200% em 320 px. Os resultados finais e as capturas estão no [índice de evidências da revisão](../../artifacts/tests/acceptance/extended-beginner-journeys-review/index.html).
- A semântica de `contract-administration` foi novamente comparada com o código antes de atualizar a atestação AST. A organização visual e os rótulos não alteram suas transições ou critérios institucionais. Os testes de referência passaram na regressão.

As evidências da [entrega inicial](extended-beginner-journeys-2026-10-23.md) foram preservadas. A revisão usa outra pasta de artefatos e separa as tentativas intermediárias da matriz final.

### Reprodução

```sh
.venv/bin/pytest tests/integration/test_extended_beginner_journeys.py -n0
GOVTIC_REVIEW_BACKLOG=500 GOVTIC_REVIEW_MEASUREMENTS=/tmp/assessment-measurements.json .venv/bin/pytest tests/integration/test_extended_beginner_journeys.py -k guidance_is_bounded -n0
.venv/bin/pytest tests/acceptance/test_extended_beginner_journeys.py --run-browser --ds=tests.settings.postgres -n0 --create-db
```

O navegador exige a imagem local `localhost/govtic-playwright:1.62.1` e uma base PostgreSQL descartável configurada conforme `tests/settings/postgres.py`. Não usar os serviços operacionais para executar esses testes.

Autenticação preparada por fixture, sessões separadas e dados fictícios. Cookies são transmitidos pela entrada padrão, sem integrar as evidências. A verificação é automatizada e visual; não inclui estudo com iniciantes ou sessão manual com leitor de tela. Alterações mantidas fora do índice, sem implantação ou commit.
