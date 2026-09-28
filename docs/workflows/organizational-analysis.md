# Recorte organizacional de análise

O seletor **Escopo de análise** restringe consultas, sem conceder nem retirar permissões sobre objetos. O padrão é **Todo o meu escopo**. Uma atribuição em determinada unidade continua permitindo leitura hierárquica conforme a política do recurso; escrita, aprovação e exportação mantêm suas regras específicas. Administração de configuração não equivale a acesso aos dados de negócio.

## Uso

- Selecione uma unidade, escolha **Unidade e subordinadas** ou **Somente esta unidade** e pressione **Aplicar**. A raiz também pode ser selecionada. A busca aceita código e nome; **Incluir unidades inativas** permite consulta histórica.
- Copie a URL para reproduzir uma consulta. Cada aba conserva seu recorte. Abrir um link não muda a preferência usada para iniciar novas consultas.
- **No recorte** reúne resultados locais. **Contexto institucional** reúne conteúdo institucional autorizado, com contagem própria. Fornecedores oferecem acesso separado ao catálogo compartilhado. Percentuais continuam sendo calculados pelo domínio, sem somar percentuais entre unidades.
- **Limpar filtros** conserva o recorte. A troca de recorte reinicia a paginação e retira seleções incompatíveis de unidade, projeto, contrato, programa e portfólio; busca e ordenação permanecem.
- As listas mostram 30 linhas por página, com links para a primeira e a última página. Nas listas principais, clicar no cabeçalho de uma coluna ordena (e inverte) a lista; a ordenação acompanha os filtros e reinicia a paginação.
- Formulários de melhoria de processos (BPM), PDCA, garantia do planejamento, gestão de serviços e importação de arquitetura usam o mesmo layout de campos das demais telas e confirmam cada gravação com uma mensagem; datas e horários aparecem no formato curto do idioma.
- Detalhes autorizados abrem mesmo fora do recorte, com aviso. Os formulários preservam a autorização das referências e só sugerem a unidade escolhida quando ela é um destino permitido.
- **Minhas** e **Acompanhando** mostram todas as responsabilidades autorizadas. O filtro **Unidade na visão pessoal** é independente. Lista, Kanban e contadores utilizam a mesma consulta da aba ativa.
- Páginas de configuração e processamento global explicam que têm escopo próprio. Escopos inválidos retornam erro com recuperação explícita; nunca ampliam silenciosamente a consulta.

## Contrato para desenvolvimento

`core/unit_scope.py` contém o contexto imutável `UnitScope`, a classificação das páginas e as políticas de particionamento. A ordem é **autorizar → aplicar análise na coleção → apresentar local/institucional**. Use `authorized_queryset` para referências, formulários e serviços de autorização; `scope_queryset` acrescenta a análise somente onde a política da requisição a habilita.

| Parâmetro | Valores e significado |
| --- | --- |
| `scope_unit` | `all` ou UUID de unidade disponível ao usuário |
| `scope_mode` | `subtree` (padrão) ou `own` |
| `scope_content` | `local` (padrão) ou `institutional`, nas coleções com particionamento |
| `personal_unit`, `personal_mode` | Filtro independente nas abas pessoais |

As coleções web sem parâmetros redirecionam para uma URL explícita, usando a preferência válida ou `all`. Somente o POST no endpoint de seleção atualiza essa preferência. A API aceita o filtro opcional nas coleções; sem parâmetros mantém a consulta autorizada anterior e não utiliza a sessão para escolher o recorte. Detalhes e operações não recebem restrições analíticas.

Links são produzidos no servidor com `scope_url` / `{% scope_link %}`; formulários GET usam `{% scope_fields %}`. Fragmentos HTMX e redirecionamentos preservam o contexto. Não há reescrita de links no navegador. O JavaScript apenas melhora a busca, simplifica o modo em folhas e alerta sobre formulários modificados. Sem JavaScript, aplicar um recorte em páginas de detalhe/formulário ou configuração abre outra aba, preservando os dados não salvos na aba original.

A classificação institucional é explícita: um campo `unit` vazio não basta. Programas de conformidade institucionais continuam exigindo a autorização global já existente. Planos multiunidade usam interseção e `DISTINCT`. Relacionamentos e derivados continuam sujeitos à autorização da origem e às restrições do domínio.

Exportações de contratos armazenam `analysis_scope` (unidade, modo, unidades resolvidas e abrangência), filtros e rótulo no JSON de parâmetros. O processamento reaplica a autorização atual de leitura e exportação; unidades criadas posteriormente não ampliam o conjunto solicitado. Exclusões por falta de permissão de exportar são informadas. Solicitações antigas com apenas `unit_id` continuam aceitas. PDF e propriedades do XLSX identificam o recorte; o JSON da solicitação conserva os metadados para todos os formatos.

## Verificação

- `tests/security/test_unit_scope.py`: os 22 casos existentes, com as expectativas deliberadamente substituídas atualizadas.
- `tests/security/test_analysis_scope.py`: URLs independentes, modos, recuperação, detalhes, API, particionamento, responsabilidades pessoais e revogação antes de exportar.
- `tests/acceptance/test_analysis_scope.py --run-browser`: Chromium, Firefox e WebKit; 390, 768 e 1440 px; português, inglês e espanhol; teclado, zoom de 200%, nomes longos e seleção sem JavaScript.
- Evidências locais: `artifacts/tests/analysis-scope/`, incluindo capturas, log por motor e resultados do axe no seletor. Essas verificações não comprovam conformidade completa de acessibilidade nem substituem avaliação com leitor de tela real.

Nenhuma migração de dados, permissão nova ou alteração do organograma é necessária.

### Evidência registrada em 27/09/2026

`pytest tests/security tests/integration -n8`: **4.357 aprovados**, incluindo os 22 casos anteriores de escopo; 57 avisos do conjunto de testes. Execução com as configurações SQLite de teste. A suíte focalizada anterior também passou (2.251 casos).

Navegador: nove combinações de motor/largura, com três idiomas, teclado, zoom, histórico, duas abas e proteção de formulários. Os resultados do axe sobre o seletor não apontaram violações. Foram inspecionadas capturas em desktop, tablet, celular e com ampliação; a avaliação com leitor de tela real permanece pendente.

Ruff, sintaxe dos scripts, compilação dos templates, `manage.py check`, `makemigrations --check --dry-run` e `git diff --check` passaram. Não há migração nova nem alterações preparadas no índice ou commit desta entrega.
