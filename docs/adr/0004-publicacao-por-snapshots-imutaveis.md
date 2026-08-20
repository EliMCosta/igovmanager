# ADR 0004: Publicação por snapshots imutáveis

- Estado: Aceito
- Data: 2026-08-19

## Contexto

O portal público não pode refletir alterações operacionais ainda não revisadas, nem campos internos de contratos, serviços ou fornecedores. Também é necessário manter evidência da versão aprovada e separar edição de aprovação.

## Decisão

Usar `Publication` para o fluxo de rascunho e revisão e `PublishedSnapshot` para cada versão pública aprovada.

O payload é uma lista explícita de campos autorizados por tipo de recurso. Um publicador diferente do editor cria o snapshot, seu checksum e sua revisão. O portal consulta somente snapshots ativos. Conteúdo aprovado é imutável no modelo e por trigger PostgreSQL; retirada altera apenas `withdrawn_at`.

## Consequências

- O portal permanece estável enquanto o dado operacional muda ou um novo rascunho é revisto.
- Campos novos não se tornam públicos por acidente; precisam ser adicionados explicitamente ao payload.
- O histórico ocupa espaço adicional e não deve ser apagado por rotinas comuns.
- Correções públicas exigem nova revisão; snapshots anteriores continuam como evidência.
- Cache e ETags podem usar o checksum da versão aprovada.
