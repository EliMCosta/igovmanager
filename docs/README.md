# Documentação do GovTIC

O GovTIC é uma aplicação Django para governança de TIC: portfólio, contratos, documentos institucionais, planejamento, riscos, conformidade, projetos e tarefas, com portal público, API autenticada e sincronização com o GLPI.

## Guias

- [Histórias de usuário](historias-de-usuario.md): atores, objetivos, critérios de aceitação e referências ao código e aos testes.
- [Arquitetura](architecture.md): componentes, domínios, interfaces, segurança e limites atuais.
- [Modelagem de dados](modelagem-de-dados.md): entidades, relacionamentos, diagramas ER e regras de integridade.
- [Fluxo de dados](fluxo-de-dados.md): entradas, transformações, persistência, saídas e processamento assíncrono.
- [Fluxos da plataforma](fluxos.md): diagramas Mermaid dos ciclos de negócio, incluindo planejamento e trabalho.
- [Desenvolvimento e testes](development.md): preparação do ambiente, execução local e verificações de qualidade.
- [Operação](operations.md): implantação, configuração, autenticação, monitoramento, backup e restauração.
- [Decisões arquiteturais](adr/README.md): índice dos ADRs aceitos.

Para uma primeira leitura, siga histórias → arquitetura → modelagem → fluxo de dados; consulte os fluxos de negócio para detalhar as transições. Desenvolvimento e operação orientam execução e manutenção.

Esta documentação descreve a implementação inspecionada no repositório. Os modelos, migrações, serviços, permissões e testes referenciados permitem verificar suas afirmações. A API detalhada é gerada a partir do código em `/api/v1/schema/` e `/api/v1/docs/`, com autenticação.

## Convenções de manutenção

- Mudanças de comportamento devem incluir testes automatizados.
- Ao alterar um fluxo, revise a história e seus critérios, as relações de dados e os diagramas afetados. Novas histórias devem manter identificadores estáveis (`HU-xx`).
- Diagramas são visões resumidas; preserve os nomes dos modelos e diferencie relações físicas, referências lógicas e dados derivados. Não descreva planos futuros como recursos implementados.
- Mudanças de arquitetura ou de uma decisão já aceita devem criar um novo ADR; ADRs anteriores não são reescritos para ocultar o histórico.
- Variáveis e comandos documentados devem continuar alinhados a `.env.example`, `compose.yml`, `pyproject.toml` e `package.json`.
- Segredos, dados reais, planilhas institucionais e artefatos gerados não devem ser versionados.
