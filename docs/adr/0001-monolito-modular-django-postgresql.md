# ADR 0001: Monólito modular Django com PostgreSQL

- Estado: Aceito
- Data: 2026-08-19

## Contexto

O produto reúne catálogo, contratos, topologia, publicação, auditoria e integração GLPI. Esses recursos compartilham identidade, autorização por unidade e transações de negócio. Separá-los em serviços independentes nesta etapa adicionaria coordenação distribuída, contratos internos e operação sem uma necessidade comprovada.

Há requisitos PostgreSQL específicos: travas consultivas, `SKIP LOCKED`, CTE recursiva, triggers de imutabilidade e índices `pg_trgm`.

## Decisão

Adotar um monólito modular Django, dividido nos aplicativos `core`, `governance` e `integrations`, com PostgreSQL como única base de produção.

A mesma imagem é usada por processos `web` e `worker`, que podem ser dimensionados separadamente. A comunicação assíncrona ocorre por registros persistidos no banco. SQLite é permitido somente como infraestrutura portátil da suíte automatizada.

## Consequências

- Transações, autorização e implantação permanecem simples.
- Os limites entre módulos continuam explícitos no código, sem chamadas de rede internas.
- Web e worker compartilham versão de código e esquema.
- PostgreSQL é parte da arquitetura, não uma dependência substituível em produção.
- Crescimento que exija isolamento operacional deverá demonstrar o limite e criar novo ADR antes de extrair um serviço.
