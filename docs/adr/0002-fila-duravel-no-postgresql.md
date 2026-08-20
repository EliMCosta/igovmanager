# ADR 0002: Fila durável no PostgreSQL

- Estado: Aceito
- Data: 2026-08-19

## Contexto

Importações, exportações, notificações e chamadas GLPI não devem bloquear requisições web. O sistema já depende de PostgreSQL e a carga inicial não justifica operar Redis, RabbitMQ ou outro broker.

## Decisão

Persistir trabalhos em `BackgroundJob` e processá-los com `manage.py runworker`.

- A reivindicação usa transação e `SELECT ... FOR UPDATE SKIP LOCKED` quando disponível.
- `unique_key` fornece idempotência de enfileiramento.
- Falhas usam backoff exponencial limitado a uma hora.
- Trabalhos sem sucesso após o limite ficam `DEAD` e exigem repetição administrativa explícita.
- O próprio worker agenda tarefas periódicas sob trava consultiva PostgreSQL e recupera travas expiradas.

## Consequências

- Não existe serviço adicional de fila para instalar e monitorar.
- Enfileiramento e alteração de domínio podem participar da mesma transação.
- Polling e retenção de trabalhos aumentam a carga e o volume do banco.
- Handlers devem ser idempotentes e payloads devem conter referências, não segredos ou arquivos grandes.
- Escala, roteamento ou isolamento que excedam esse modelo exigem novo ADR e migração deliberada para um broker.
