# Filtros de listas

Os filtros categóricos aceitam várias opções. As opções de um campo se combinam com **OU**; campos diferentes se combinam com **E**. O usuário prepara as seleções e envia o formulário com **Aplicar filtros**. O texto de busca e as datas do mesmo formulário são enviados juntos.

## Parâmetros e compatibilidade

- Use parâmetros repetidos: `priority=HIGH&priority=URGENT&due=overdue`.
- Uma URL com um único valor continua válida. Não se usa uma lista separada por vírgulas.
- Seleção vazia significa ausência de restrição. O campo múltiplo tem um input oculto vazio para distinguir a limpeza explícita de um parâmetro ausente que possui padrão.
- Nas situações com abas, parâmetro ausente conserva a situação padrão da tela. `status=` representa Todas. As abas substituem as situações selecionadas e preservam os demais filtros compatíveis.
- Exportações novas armazenam listas quando há várias opções, incluindo os padrões implícitos da visualização. Os leitores continuam aceitando snapshots antigos com valores escalares.

## Componentes e consultas

`core.list_filters.filter_values` normaliza QueryDict e snapshots, remove valores vazios e repetidos e pode restringir as opções permitidas. `filter_field` aplica um único `IN` a campos diretos. `filter_options` une os resultados das alternativas calculadas sobre o mesmo conjunto autorizado; os campos seguintes continuam restringindo esse conjunto.

Construa primeiro o conjunto autorizado para a pessoa e o contexto. Não amplie permissões a partir dos IDs recebidos. Os formulários de portfólio usam escolhas múltiplas validadas contra seus querysets visíveis.

`choice_filter` habilita multisseleção por padrão. Use `multiple=False` para seletores que definem um único contexto, como o exercício de uma dotação ou o tipo de tabela do inventário. Unidade de navegação, cobertura institucional, versão, baseline, datas livres e ordenação conservam seus próprios contratos.

As telas específicas usam `select[multiple][data-filter-multiple]` e `filter_option_selected` para restaurar os valores no servidor. O Tom Select aprimora esses controles com busca, marcação e remoção individual; o HTML nativo permanece utilizável sem JavaScript. Formulários com `data-filter-manual` não participam do envio automático.

Os chips representam as seleções aplicadas, não alterações ainda não enviadas. Remover um chip conserva as outras alternativas, o contexto e a ordenação e reinicia a paginação. O contador de filtros conta campos preenchidos.
