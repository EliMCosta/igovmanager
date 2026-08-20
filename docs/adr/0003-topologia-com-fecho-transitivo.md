# ADR 0003: Topologia com fecho transitivo materializado

- Estado: Aceito
- Data: 2026-08-19

## Contexto

A análise de impacto consulta repetidamente ancestrais e descendentes de serviços, componentes, contratos e fornecedores. Um banco de grafos separado aumentaria a operação e criaria sincronização entre fontes de verdade. Consultas recursivas em todas as leituras também tornam o custo menos previsível.

## Decisão

Manter as arestas canônicas em `TopologyEdge` e materializar os caminhos mínimos em `TopologyReachability`.

O grafo é dirigido e acíclico. Regras por tipo e detecção de ciclo são aplicadas antes de salvar arestas. Inclusões expandem o fecho; alterações e exclusões o reconstroem. PostgreSQL usa CTE recursiva e trava consultiva; SQLite usa busca em largura nos testes.

## Consequências

- Impacto, grafo e matriz usam consultas relacionais simples e rápidas.
- Escritas custam mais e alterações podem reconstruir todo o fecho.
- A consistência depende de todas as alterações de aresta passarem pelos sinais da aplicação.
- Concorrência e desempenho em grandes grafos devem ser medidos no PostgreSQL; os limites de resposta protegem a interface, mas não substituem testes de carga.
- Um banco de grafos só será adotado após evidência de que esta estratégia não atende aos volumes reais.
