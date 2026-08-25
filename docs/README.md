# Documentação do GovTIC

O GovTIC é uma aplicação Django para governança de serviços, contratos, fornecedores e dependências de TIC, com portal público, API autenticada e sincronização com o GLPI.

## Guias

- [Arquitetura](architecture.md): componentes, domínios, fluxos, segurança e limites atuais.
- [Fluxos da plataforma](fluxos.md): diagramas Mermaid dos fluxos principais 01–12.
- [Desenvolvimento e testes](development.md): preparação do ambiente, execução local e verificações de qualidade.
- [Operação](operations.md): implantação, configuração, autenticação, monitoramento, backup e restauração.
- [Decisões arquiteturais](adr/README.md): índice dos ADRs aceitos.

A especificação de requisitos existente na raiz do repositório descreve a visão de produto. Estes documentos descrevem a implementação atual e devem prevalecer para decisões operacionais.

## Convenções de manutenção

- Mudanças de comportamento devem incluir testes automatizados.
- Mudanças de arquitetura ou de uma decisão já aceita devem criar um novo ADR; ADRs anteriores não são reescritos para ocultar o histórico.
- Variáveis e comandos documentados devem continuar alinhados a `.env.example`, `compose.yml`, `pyproject.toml` e `package.json`.
- Segredos, dados reais, planilhas institucionais e artefatos gerados não devem ser versionados.
