# Planejamento, conformidade e riscos: simplificação das tarefas

23/10/2026 · implementação local e validação em navegador

## Resultado entregue

**Planejamento de TI.** O roteiro destaca uma pendência com responsável e botão para abri-la. As outras permanecem acessíveis em uma expansão. A orientação distingue a pendência da própria pessoa daquela acompanhada por outro responsável. Conteúdo complementar, opções de configuração e resumo de portfólio começam recolhidos; metas, ações, orçamento e riscos continuam abertos. A destinação das necessidades fica aberta quando há decisão pendente e recolhida quando resolvida. Links para itens internos abrem todas as expansões ancestrais, preservando revisão e contexto. Nenhum item é removido do plano.

**Campanhas de conformidade.** A entrada de uma campanha ativa apresenta as avaliações pendentes, priorizando as que a pessoa pode executar ou revisar e depois o prazo. Há filtros explícitos para pendências, “Minha vez” e todas as avaliações/histórico. Cada avaliação apresenta próxima etapa, responsável, prazo, resultado e situação. O topo aponta para uma avaliação realmente acionável pela pessoa; quem não pode agir recebe orientação de espera. As regras vêm da mesma projeção usada no detalhe, incluindo revisor designado, segregação entre executor/remetente e revisor, permissões e arquivamento. Administração e ações sensíveis permanecem em expansões. Campanhas inativas e programas arquivados abrem o histórico. Os indicadores continuam considerando a campanha inteira, independentemente do filtro.

**Vínculo de riscos.** O formulário do achado e o formulário de execução da avaliação permitem pesquisar por código ou título, sem diferenciar acentos e maiúsculas. Seleções existentes permanecem visíveis e selecionadas durante outras buscas. Uma busca sem correspondências é informada sem apagar escolhas. O seletor nativo permite múltipla seleção e funciona sem JavaScript. Os mesmos filtros de autorização e de riscos encerrados continuam sendo aplicados no servidor. Vínculos existentes com riscos encerrados permanecem disponíveis.

A interface foi exercitada em português brasileiro. O filtro usa a tradução específica “Avaliações pendentes”, evitando reutilizar o termo “Pareceres” de outro contexto.

## Verificação executada

| Verificação | Resultado |
|---|---|
| Suíte final de regressão de planejamento, soluções, conformidade, revisões, arquivamento, usabilidade GRC e contratos de processos | **1.573 testes passaram** |
| Jornada das três melhorias, PostgreSQL descartável, Chromium/Firefox/WebKit | **3 testes passaram** |
| Teste de navegador preexistente dos atalhos e da revisão do planejamento | **1 teste passou** |
| Quatro superfícies × quatro larguras × três motores | **48 verificações, sem transbordamento horizontal ou violações Axe no conteúdo principal** |
| Texto a 200%, em 320 px | **12 verificações sem transbordamento horizontal** |
| Ruff, formatação, sintaxe JavaScript, compilação do catálogo pt-BR, CSS e whitespace staged/unstaged | **Passaram** |

Os totais das rodadas intermediárias não são somados aos da suíte final. As 48 verificações de superfícies fazem parte dos três testes de navegador.

### Operações e perfis no navegador

- **Kátia, planejamento:** abre a pendência com Enter, navega mantendo a revisão, corrige a unidade executora pelo formulário e confirma o desaparecimento da pendência. Links para grupo e item interno abrem o conteúdo recolhido.
- **Bruno, gestor/executor da unidade:** consulta pendências, “Minha vez” e histórico; abre a execução; pesquisa riscos por título sem acento e por código; mantém duas seleções durante uma busca sem resultados e grava os vínculos.
- **Carla, revisora da unidade:** encontra somente a avaliação que pode revisar e a devolve com justificativa. A avaliação sai de sua vez e passa para Bruno. O estado e a justificativa são conferidos no PostgreSQL após a jornada.
- **Hugo, auditor:** consulta a campanha, não recebe ação de execução nem formulário de vínculo de riscos. A URL direta de execução e um POST com CSRF válido são recusados.
- **Lia, gestora de outra unidade:** tem o acesso à campanha recusado. Um risco de sua unidade não aparece na seleção de Bruno; uma tentativa de enviá-lo diretamente não altera os vínculos gravados.
- **Sem JavaScript:** o seletor nativo continua permitindo selecionar e gravar dois riscos.

Os testes também conferem a preservação dos estados aprovado e removido do histórico. A regressão cobre revisor diferente do designado, impedimento do remetente após reatribuição de executor, programa arquivado, riscos encerrados já vinculados e decisão de necessidade ainda pendente.

### Evidências

[Índice de resultados e capturas](../../artifacts/tests/acceptance/beginner-journeys/index.html). Cada motor tem `results.json` e capturas de planejamento, campanha pendente, histórico e vínculo de riscos em 1440/390 px, além de texto ampliado. A matriz também verifica 768/320 px. Os logs finais e o manifesto SHA-256 estão no mesmo diretório.

As tentativas intermediárias identificaram um pequeno transbordamento com texto ampliado, resolvido na reorganização do conteúdo secundário, e seletores do roteiro que não consideravam os parâmetros de escopo dos formulários. As jornadas finais usam os formulários reais com esses parâmetros; não foram relaxadas regras de negócio. Evidências de tentativas anteriores ficam separadas em `attempts/`.

## Limites e preservação

A autenticação é preparada pela fixture e cada perfil usa uma sessão independente; esta entrega não revalida login, SSO ou expiração da sessão. A jornada cobre as três alterações e suas transições conectadas, não repete o ciclo institucional completo de publicação, campanhas, relatórios e encerramento de risco. Nenhum processamento ou formato de exportação foi alterado.

Os testes usam dados fictícios e banco PostgreSQL descartável. Não houve escrita na base operacional nem implantação. As alterações desta entrega permanecem fora do índice do Git, junto das alterações preexistentes preservadas.

Axe e inspeção visual são evidências amostrais. Não houve teste manual com leitor de tela nem pesquisa com pessoas iniciantes; portanto, a entrega melhora a orientação e reduz conteúdo simultâneo, mas não constitui comprovação de aprendizado sem treinamento ou certificação de acessibilidade. Não há alegação de ganho de desempenho.

## Reprodução

```sh
.venv/bin/pytest tests/integration/test_beginner_journeys.py -n4
.venv/bin/pytest tests/acceptance/test_beginner_journeys.py --run-browser --ds=tests.settings.postgres -n0
.venv/bin/pytest tests/acceptance/test_planning_roadmap.py --run-browser -n0
```

O segundo comando exige as variáveis de uma base PostgreSQL descartável previstas em `tests/settings/postgres.py` e a imagem local de Playwright. Nunca usar a base operacional como banco de testes. O runner fornece as sessões somente pela entrada padrão do processo; elas não fazem parte dos arquivos de evidência.

## Revisão posterior

A [revisão das três melhorias](beginner-journeys-review-2026-10-23.md) registra as correções de pendências recolhidas, estado da pesquisa e texto ampliado, além da nova validação em navegador. As evidências desta implementação inicial são preservadas separadamente.
