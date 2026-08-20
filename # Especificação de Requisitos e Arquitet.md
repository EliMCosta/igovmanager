# Especificação de Requisitos e Arquitetura: Módulo/Sistema de Governança de Serviços e Dependências Integrado ao GLPI

Este documento define a especificação técnica, arquitetural e funcional para um sistema/módulo focado em **Gestão de Serviços, Componentes, Contratos e Análise de Dependências**, fundamentado nos princípios de Arquitetura Empresarial (**TOGAF / ArchiMate**) e Governança de TI (**ITIL v4 / COBIT 2019 / ISO/IEC 20000**), com integração bidirecional ao **GLPI (REST API)**.

---

## 1. Arquitetura Conceitual e Modelo de Dados

### 1.1 Camadas do Metamodelo (Baseado em ArchiMate & ITIL)

```
+-------------------------------------------------------------------------+
| CAMADA DE NEGÓCIO (Business Layer)                                     |
|  - Processos de Negócio / Capacidades Organizacionais                  |
|  - Serviços de Negócio (Business Services - Catálogo de Negócio)       |
+-------------------------------------------------------------------------+
                                    ▲
                         [Depends on / Composed of]
                                    │
+-------------------------------------------------------------------------+
| CAMADA DE APLICAÇÃO & SERVIÇOS TÉCNICOS (Application / Technical Layer) |
|  - Serviços Técnicos (ex: Autenticação, Banco de Dados, APIs)          |
|  - Aplicações / Softwares / Sistemas                                   |
+-------------------------------------------------------------------------+
                                    ▲
                         [Underpinned by / Hosted on]
                                    │
+-------------------------------------------------------------------------+
| CAMADA DE INFRAESTRUTURA & FORNECEDORES (Infrastructure & Supply Layer)|
|  - Ativos Físicos / CIs (Servidores, Redes, Storage do GLPI)           |
|  - Contratos & Fornecedores (Underpinning Contracts / IMR / Licenças)   |
+-------------------------------------------------------------------------+

```

### 1.2 Mapeamento de Entidades e Relacionamentos com GLPI

| Entidade do Sistema | Objeto Correspondente no GLPI | Tipo de Relação / Cardinalidade |
| --- | --- | --- |
| **Serviço de Negócio** | Plugin ServiceCatalog / Generic Object / Ticket Category | `1 : N` com Serviços Técnicos |
| **Serviço Técnico** | Plugin ServiceCatalog / Software / Appliance | `N : M` com Itens de Configuração (CIs) |
| **Item de Configuração (CI)** | `Computer`, `NetworkEquipment`, `Database`, `Appliance` | `N : M` com outros CIs |
| **Contrato de TI (UC)** | `Contract` / `Supplier` (GLPI nativo) | `N : M` com CIs e Serviços |
| **SLA / IMR** | `SLM` / `SLA` / `OLA` (GLPI nativo) | `1 : N` com Contratos e Tickets |

---

## 2. Épicos e Histórias de Usuário (User Stories)

### Épico 1: Catálogo de Serviços e Mapeamento de Dependências (CMDB Top-Down)

#### US01 - Mapeamento Visual de Dependências e Árvore de Impacto

* **Como:** Gestor de Serviços / Arquiteto de TI.
* **Quero:** Modelar e visualizar graficamente as dependências top-down entre Serviços de Negócio, Serviços Técnicos, CIs de Infraestrutura e Contratos vinculados.
* **Para:** Realizar análise de impacto de incidentes, mudanças (RDM) e indisponibilidades operacionais.
* **Critérios de Aceitação:**
* Permitir criação de nós dos tipos: *Serviço de Negócio*, *Serviço Técnico*, *CI de Infraestrutura*, *Contrato/Fornecedor*.
* Suportar relações tipadas: `depende_de`, `composto_por`, `sustentado_por`, `hospedado_em`.
* Permitir simulação de indisponibilidade (*Blast Radius*): ao selecionar um CI ou Contrato, destacar em vermelho todos os serviços de negócio impactados.



#### US02 - Sincronização e Federação com CMDB do GLPI

* **Como:** Administrador do Sistema.
* **Quero:** Sincronizar automaticamente inventário de hardware, software, appliances e contratos cadastrados no GLPI.
* **Para:** Evitar duplicidade de cadastro e manter a base de ativos federada em tempo real.
* **Critérios de Aceitação:**
* Sincronização periódica ou via Webhook dos endpoints `/Computer`, `/NetworkEquipment`, `/Appliance`, `/Software`, `/Contract` da REST API do GLPI.
* Preservar o `glpi_id` e atributos de estado (Status: Ativo, Em Manutenção, Desativado).



---

### Épico 2: Gestão de Contratos de TI como Dependência de Serviços

#### US03 - Associação de Contratos e IMR aos Serviços

* **Como:** Fiscal de Contrato / Gestor de TIC.
* **Quero:** Vincular contratos de fornecedores (licenças, nuvem, sustentação, links) diretamente aos serviços que eles suportam, configurando metas de IMR (Instrumento de Medição de Resultado) e SLAs contratuais.
* **Para:** Rastrear a dependência de terceiros e fiscalizar a entrega com base na criticidade do serviço de negócio.
* **Critérios de Aceitação:**
* Cadastro de vigência, saldo financeiro, fiscal técnico, fiscal administrativo e penalidades contratuais.
* Vinculação de contratos aos CIs e Serviços correspondentes no grafo de dependências.
* Alertas automáticos com antecedência parametrizável (ex: 180, 120, 90, 60, 30 dias) para término de vigência e renovação tempestiva.



#### US04 - Correlação Contratual de Incidentes do GLPI

* **Como:** Fiscal Técnico de Contrato.
* **Quero:** Que chamados/incidentes registrados no GLPI associados a CIs contratuais gerem métricas automáticas de apuração de IMR.
* **Para:** Subsidiar a emissão do termo de recebimento e aplicação de glosas quando o fornecedor descumprir o SLA.
* **Critérios de Aceitação:**
* Leitura de tickets do GLPI associados aos contratos ou CIs vinculados.
* Cálculo automatizado de tempo de indisponibilidade (Downtime) e MTBF/MTTR vs. metas contratuais.



---

### Épico 3: Gestão de Mudanças, Riscos e Continuidade

#### US05 - Avaliação Automatizada de Risco em RDM (Requisição de Mudança)

* **Como:** Comitê Consultivo de Mudanças (CAB / Gestor de Mudanças).
* **Quero:** Consultar a árvore de dependências do GLPI antes de aprovar uma mudança em um CI ou contrato.
* **Para:** Identificar serviços críticos em risco, janelas de manutenção concorrentes e contratos de suporte em vigor.
* **Critérios de Aceitação:**
* Ao criar uma mudança (`/Change`) no GLPI, o sistema expõe uma visão de criticidade e cálculo do risco com base na quantidade de serviços de negócio a jusante (*downstream*).
* Exibir informações de contato do suporte/fornecedor vinculado ao CI alterado.



---

## 3. Especificação Funcional dos Módulos

### 3.1 Módulo de Modelagem e Topologia (Service Topology Engine)

* **Funções:**
* Editor de grafos interativo (Canvas drag-and-drop) para desenho da arquitetura de serviços.
* Cálculo dinâmico de criticidade de serviço (ex.: Nível 1 - Vital / Missão Crítica a Nível 4 - Baixo Impacto).
* Matriz de Rastreabilidade (Visualização matricial: Linhas = Serviços de Negócio; Colunas = CIs / Contratos).



### 3.2 Módulo de Conector GLPI (Integration Bridge)

* **Protocolo:** REST API do GLPI (com autenticação via `App-Token` e `User-Token`).
* **Endpoints Mapeados:**
* `GET /initSession` e `GET /killSession`
* `GET /Computer`, `GET /NetworkEquipment`, `GET /Appliance`, `GET /Contract`, `GET /Supplier`
* `GET /Ticket` e `GET /Change`
* `POST /PluginGenericobject*` ou escrita em campos customizados via *Fields Plugin* para enriquecimento de contexto.


* **Mecanismo de Webhooks:** Recepção de eventos de criação/atualização de tickets e mudanças para recálculo de status de disponibilidade.

### 3.3 Módulo de Governança Contratual e IMR

* **Funções:**
* Painel de acompanhamento de vigência, saldo empenhado x liquidado e aditivos.
* Motor de cálculo de IMR com fórmulas customizáveis (ex.: $\text{Disponibilidade Mensal} = \frac{\text{Tempo Total} - \text{Downtime}}{\text{Tempo Total}} \times 100$).
* Emissão de relatório de fiscalização mensal cruzando chamados do GLPI.



---

## 4. Requisitos Não Funcionais (RNF)

1. **Arquitetura Aberta e Extensível:** Backend baseado em microserviços/APIs RESTful (FastAPI / Node.js / Go) com banco de dados relacional para metadados e banco de grafos (ex.: Neo4j / Apache AGE / Dgraph) ou modelo Adjacency List para cálculo veloz de caminhos e árvores de impacto.
2. **Segurança e Conformidade:**
* Autenticação via OpenID Connect / SAML (Keycloak, Gov.br ou Active Directory / LDAP corporativo).
* Controle de Acesso Baseado em Papéis (RBAC): *Administrador*, *Arquiteto de Serviços*, *Fiscal de Contrato*, *Auditor/Leitor*.
* Trilha de auditoria imutável (Audit Trail) para alterações de dependências e parâmetros contratuais.


3. **Performance:** Resolução da árvore de impacto e cálculo de raio de alcance (*Blast Radius*) em grafos com mais de 50.000 nós em menos de 200ms.
4. **Resiliência na Integração:** Fila assíncrona (RabbitMQ / Redis Queue) com política de *retry* com backoff exponencial para chamadas à API do GLPI em caso de sobrecarga ou instabilidade do servidor ITSM.

---

## 5. Roteiro de Implementação Sugerido (Fases)

1. **Fase 1 - Federação Básica e Catálogo de Serviços:** Mapeamento dos serviços de negócio e técnicos e integração inicial com a API do GLPI (leitura de CIs e contratos).
2. **Fase 2 - Grafo de Dependências e Visualização:** Implementação do motor de topologia e análise de impacto visual para suporte à operação de incidentes e mudanças.
3. **Fase 3 - Painel de IMR e Governança Contratual:** Integração do fluxo de tickets do GLPI com os indicadores e metas contratuais para fiscalização automatizada.
4. **Fase 4 - Automações Avançadas:** Notificações preditivas de renovação, simulações de contingência (Disaster Recovery) e geração automatizada de relatórios para órgãos de controle interno/externo.