# Fluxos principais da plataforma

Estes diagramas Mermaid descrevem os fluxos implementados no GovTIC. Para objetivos e critérios, consulte [Histórias de usuário](historias-de-usuario.md); para trajetórias técnicas de entrada, persistência e saída, consulte [Fluxo de dados](fluxo-de-dados.md).

Notação Mermaid usada aqui:

| Forma | Significado |
| --- | --- |
| Círculo | Evento de início ou fim |
| Hexágono | Temporizador |
| Retângulo | Atividade |
| Retângulo de borda dupla | Atividade executada pelo worker |
| Losango | Decisão |
| Cilindro | Persistência no GovTIC |

Azul-claro marca atividade de usuário; laranja-claro, atividade de sistema.

## Índice

1. [Catálogo de serviços, processos e topologia](#1-catálogo-de-serviços-processos-e-topologia)
2. [Ciclo de vida de documentos direcionadores](#2-ciclo-de-vida-de-documentos-direcionadores)
3. [OETICs, riscos e decisões de governança](#3-oetics-riscos-e-decisões-de-governança)
4. [Indicadores e fiscalização contratual](#4-indicadores-e-fiscalização-contratual)
5. [Avaliação e decisão de mudanças](#5-avaliação-e-decisão-de-mudanças)
6. [Continuidade e avaliação de fornecedores](#6-continuidade-e-avaliação-de-fornecedores)
7. [Publicação editorial no portal](#7-publicação-editorial-no-portal)
8. [Programa e linha de base de conformidade](#8-programa-e-baseline-de-conformidade)
9. [Campanha e avaliação de controles](#9-campanha-e-avaliação-de-controles)
10. [Auditoria externa, diligências, achados, exceções e relatórios](#10-auditoria-externa-diligências-achados-exceções-e-relatórios)
11. [Importações, exportações e fila persistente](#11-importações-exportações-e-fila-persistente)
12. [Sincronização e webhook do GLPI](#12-sincronização-e-webhook-do-glpi)
13. [Planejamento PETI/PDTI](#13-planejamento-petipdti)
14. [Projetos e tarefas](#14-projetos-e-tarefas)

## 1. Catálogo de serviços, processos e topologia

Nós canônicos por sinal, relações acíclicas tipadas e consulta independente de grafo, matriz e impacto.

**Atores:** arquiteto de serviços, gestor de contrato, GovTIC, consulta autenticada.

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartA(("Mapear processo<br/>ou serviço"))
  TaskSvc["Cadastrar ou atualizar<br/>processo ou serviço"]:::user
  StartB(("Mapear contrato<br/>ou fornecedor"))
  TaskCtr["Cadastrar ou atualizar<br/>contrato ou fornecedor"]:::user
  TaskNode["Criar ou atualizar<br/>o nó canônico"]:::svc
  TaskRel["Definir relação tipada<br/>entre nós visíveis"]:::user
  TaskVal["Validar tipos,<br/>auto-relação e<br/>ausência de ciclo"]:::svc
  GwRel{"Relação válida?"}
  TaskOk["Gravar aresta e<br/>atualizar o fecho<br/>transitivo"]:::svc
  TaskNo["Informar inconsistência<br/>e manter a edição"]:::svc
  EndRel(("Grafo atualizado"))
  StoreC[("GovTIC<br/>nós, arestas e<br/>fecho transitivo")]:::store

  StartA --> TaskSvc --> TaskNode
  StartB --> TaskCtr --> TaskNode
  TaskNode --> TaskRel --> TaskVal --> GwRel
  GwRel -->|"Sim"| TaskOk --> EndRel
  TaskOk --- StoreC
  GwRel -->|"Não"| TaskNo -->|"Corrigir"| TaskRel
```

```mermaid
flowchart LR
  classDef user fill:#e8f0fe,stroke:#1565c0

  StartQ(("Consulta no escopo"))
  TaskQ["Consultar grafo, matriz<br/>ou raio de impacto"]:::user
  EndQ(("Impacto visível<br/>na unidade"))
  StartQ --> TaskQ --> EndQ
```

- Tipos de relação: depende de, composto por, sustentado por, hospedado em, fornecido por.
- CIs do GLPI também viram nós; a relação processo–serviço pode nascer no cadastro do processo.
- A aresta exige nós visíveis ao ator. Unidades diferentes são permitidas se houver escrita nos dois.

## 2. Ciclo de vida de documentos direcionadores

Planos institucionais, políticas e demais fontes direcionadoras compartilham versionamento, revisão segregada, integridade, alertas e revogação. Planos institucionais mantêm OEIs; documentos normativos mantêm o mapeamento SCF.

**Atores:** gestor de documentos direcionadores, revisor designado, GovTIC.

### Aprovação

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartN(("Novo documento<br/>direcionador"))
  TaskInst["Criar documento e<br/>revisão em rascunho"]:::user
  TaskFonte["Validar PDF seguro<br/>ou registrar link e hash"]:::svc
  GwTipo{"Plano<br/>institucional?"}
  TaskOEI["Manter Objetivos Estratégicos<br/>Institucionais (OEIs)"]:::user
  TaskMap["Mapear controles<br/>do catálogo SCF"]:::user
  TaskSub["Submeter, congelar e<br/>designar revisor distinto"]:::user
  TaskRev["Conferir revisão<br/>em REVIEW"]:::user
  GwN{"Decisão"}
  TaskDev["Devolver com motivo"]:::user
  TaskApr["Aprovar revisão"]:::user
  TaskAtv["Validar hash e conteúdo,<br/>marcar APPROVED e<br/>substituir a anterior"]:::svc
  EndN(("Revisão APPROVED"))
  StoreN[("GovTIC<br/>fonte, content_hash,<br/>OEIs ou mapeamento SCF")]:::store

  StartN --> TaskInst --> TaskFonte --> GwTipo
  GwTipo -->|"Sim"| TaskOEI --> TaskSub
  GwTipo -->|"Não"| TaskMap --> TaskSub
  TaskSub --> TaskRev --> GwN
  TaskFonte --- StoreN
  GwN -->|"Devolver"| TaskDev -->|"RETURNED"| GwTipo
  GwN -->|"Aprovar"| TaskApr --> TaskAtv --> EndN
```

- Revisor diferente do autor/criador. Só o designado decide. ADMIN pode reatribuir. `RETURNED` reabre o conteúdo.
- Link oficial: hash SHA-256 da URL, sem baixar o conteúdo. PDF até 20 MiB, sem conteúdo ativo.
- Plano institucional exige vigência completa, instância aprovadora e ao menos um OEI; não aceita catálogo ou controles SCF.
- Uma nova revisão institucional conserva as identidades dos OEIs, substitui somente a versão vigente e sinaliza os ciclos de TIC que precisam de realinhamento.

### Manutenção

```mermaid
flowchart LR
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef timer fill:#f3e5f5,stroke:#6a1b9a

  TimerN{{"Revisão ou vigência<br/>em até 30 dias"}}:::timer
  TaskAlert["Notificação e e-mail<br/>deduplicados"]:::svc
  EndAlert(("Owner e revisores<br/>avisados"))
  TimerN --> TaskAlert --> EndAlert

  StartRevog(("Decisão de revogar"))
  TaskRevog["Revogar revisão<br/>APPROVED atual"]:::user
  TaskRet["Retirar snapshot<br/>se houver publicação"]:::svc
  EndRevog(("REVOKED"))
  StartRevog --> TaskRevog --> TaskRet --> EndRevog
```

## 3. OETICs, riscos e decisões de governança

Objetivos e decisões articulam o planejamento; riscos mantêm política institucional, histórico de avaliações e vínculos com os controles de conformidade e ações do plano.

**Atores:** gestor de governança, consulta autenticada.

### Objetivos Estratégicos de TIC (OETICs)

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00

  StartO(("Ciclo de<br/>planejamento"))
  TaskO1["Registrar OETIC,<br/>resultado, prazo<br/>e responsável"]:::user
  TaskO2["Atualizar progresso<br/>e situação"]:::user
  GwO{"Marcar alcançado?"}
  TaskO3["Exigir progresso 100%<br/>para ACHIEVED"]:::svc
  EndO1(("ACHIEVED"))
  TaskO4["Manter PLANNED, ACTIVE,<br/>AT_RISK ou CANCELLED"]:::user

  StartO --> TaskO1 --> TaskO2 --> GwO
  GwO -->|"Sim"| TaskO3 --> EndO1
  GwO -->|"Não"| TaskO4 -->|"Reavaliar"| TaskO2
```

- Sem evidência no OETIC. 100% não força `ACHIEVED`. O acompanhamento formal atualiza a identidade estável do OETIC; risco e decisão não são obrigatórios.

### Riscos

```mermaid
flowchart LR
  classDef user fill:#e8f0fe,stroke:#1565c0

  StartR(("Identificar risco"))
  TaskR1["Cadastrar probabilidade,<br/>impacto e escopo"]:::user
  TaskR2["Resposta, plano residual<br/>e próxima revisão<br/>no mesmo registro"]:::user
  EndR(("OPEN / TREATING /<br/>MONITORING / CLOSED"))
  StartR --> TaskR1 --> TaskR2 --> EndR
```

- Não há FK direta de risco para OETIC; a ligação ocorre pelas ações do planejamento. Avaliações e aceitações mantêm histórico imutável.
- Aceitação exige validade futura e revisão até o vencimento, dentro da tolerância e abaixo do limiar de escalada. Fora desses limites, é necessário tratar o risco ou revisar formalmente a política institucional.
- Riscos materiais do plano exigem vínculo com o registro central. Abaixo dos limites, a não vinculação exige justificativa. O acompanhamento permite vincular riscos que se tornaram materiais após a aprovação do plano.

### Decisões

```mermaid
flowchart LR
  classDef user fill:#e8f0fe,stroke:#1565c0

  StartD(("Registrar decisão"))
  TaskD1["Decisão, fundamentação,<br/>instância, dono e prazo"]:::user
  TaskD2["Acompanhar status e<br/>URL de evidência"]:::user
  EndD(("IMPLEMENTED<br/>ou CANCELLED"))
  StartD --> TaskD1 --> TaskD2 --> EndD
```

- A instância é referenciada; quem grava tem `GOVERNANÇA_MANAGE`. Vínculo ao OETIC é opcional. `IMPLEMENTED` encerra a edição na UI.

### Painéis

```mermaid
flowchart LR
  classDef svc fill:#fff3e0,stroke:#ef6c00

  StartP(("Abrir painel<br/>ou pendências"))
  TaskP["Calcular atrasos, níveis<br/>e itens em atenção"]:::svc
  EndP(("Visão consolidada"))
  StartP --> TaskP --> EndP
```

- O scheduler diário alerta responsáveis por revisões de risco e aceitações inválidas, e encaminha riscos no limiar de escalada à governança institucional. OETICs e decisões mantêm cálculo de pendências na leitura.

## 4. Indicadores e fiscalização contratual

Medição e fiscalização com revisor designado, devolução e registros imutáveis após `APPROVED`.

**Atores:** registrador da medição, fiscal do contrato, revisor designado, GovTIC.

### Medição

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartM(("Medição a registrar"))
  TaskM1["Registrar valor, período,<br/>fonte, evidência e glosa"]:::user
  TaskM2["Submeter e designar<br/>revisor distinto"]:::user
  TaskM3["Revisar medição"]:::user
  GwM{"Decisão"}
  TaskM4["Devolver com motivo"]:::user
  TaskM5["Aprovar medição"]:::user
  TaskM6["Congelar medição e<br/>meta, direção e periodicidade"]:::svc
  EndM(("APPROVED"))
  StoreM[("GovTIC")]:::store

  StartM --> TaskM1 --> TaskM2 --> TaskM3 --> GwM
  GwM -->|"Devolver"| TaskM4 -->|"RETURNED"| TaskM1
  GwM -->|"Aprovar"| TaskM5 --> TaskM6 --> EndM
  TaskM6 --- StoreM
```

- Resultado versus meta é propriedade calculada (`MET` / `WARNING` / `MISSED`).
- Indicador pode ser de serviço, processo, contrato ou OETIC. Só o revisor designado decide.

### Fiscalização

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartF(("Fiscalização mensal"))
  TaskF1["Consolidar medições,<br/>valor bruto e recomendação"]:::user
  TaskF2["Submeter e designar<br/>revisor distinto"]:::user
  TaskF3["Revisar e validar<br/>escopo, glosas e aceite"]:::user
  GwF{"Decisão"}
  TaskF4["Devolver com motivo"]:::user
  TaskF5["Aprovar e gerar<br/>memória imutável"]:::user
  EndF(("APPROVED"))
  StoreF[("GovTIC<br/>memória de cálculo")]:::store

  StartF --> TaskF1 --> TaskF2 --> TaskF3 --> GwF
  GwF -->|"Devolver"| TaskF4 -->|"RETURNED"| TaskF1
  GwF -->|"Aprovar"| TaskF5 --> EndF
  TaskF5 --- StoreF
```

- Na aprovação: medições `APPROVED` do mesmo contrato. Lista vazia é aceita. Inconsistência de glosa mantém `REVIEW`.

## 5. Avaliação e decisão de mudanças

Cadastro no portal com referência GLPI, snapshot de impacto, revisor designado, devolução e encerramento implementada/falhou.

**Atores:** gestor de mudanças, GovTIC, revisor designado.

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartMud(("Avaliação cadastrada<br/>no portal"))
  TaskReg["Referência GLPI, janela,<br/>probabilidade e alvos"]:::user
  TaskSol["Solicitar avaliação e<br/>designar decisor distinto"]:::user
  TaskBlast["Calcular serviços,<br/>processos, contratos<br/>e fornecedores"]:::svc
  TaskConf["Detectar janelas<br/>concorrentes e risco"]:::svc
  TaskSnap["Capturar snapshot e<br/>marcar ASSESSED"]:::svc
  TaskDec["Decidir com justificativa"]:::user
  GwMud{"Decisão"}
  TaskRetM["Devolver com motivo"]:::user
  EndRej(("REJECTED"))
  TaskExec["Registrar implementada<br/>ou falhou"]:::user
  GwRes{"Resultado"}
  EndImpl(("IMPLEMENTED"))
  EndFail(("FAILED"))
  StoreMud[("GovTIC<br/>snapshot de impacto")]:::store

  StartMud --> TaskReg --> TaskSol --> TaskBlast --> TaskConf --> TaskSnap --> TaskDec --> GwMud
  TaskSnap --- StoreMud
  GwMud -->|"Devolver"| TaskRetM -->|"RETURNED"| TaskReg
  GwMud -->|"Rejeitar"| EndRej
  GwMud -->|"Aprovar"| TaskExec --> GwRes
  GwRes -->|"Implementada"| EndImpl
  GwRes -->|"Falhou"| EndFail
```

- Webhook de Change no GLPI não cria avaliação. Escopo editável só em `DRAFT` ou `RETURNED`.
- Solicitante, avaliador e owner não decidem.

## 6. Continuidade e avaliação de fornecedores

Revisor designado e devolução; exercício independente do status do plano; alteração de `APPROVED` exige nova revisão.

**Atores:** responsável pelo plano, avaliador do fornecedor, revisor designado, GovTIC.

### Plano de continuidade

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00

  StartC(("Necessidade de<br/>continuidade"))
  TaskC1["Criar plano para um<br/>serviço ou processo"]:::user
  TaskC2["Estratégia, ativação,<br/>recuperação e comunicação"]:::user
  TaskC3["Submeter e designar<br/>revisor distinto"]:::user
  TaskC4["Revisar plano"]:::user
  GwC{"Decisão"}
  TaskC5["Devolver com motivo"]:::user
  TaskC6["Aprovar plano"]:::user
  EndC(("APPROVED"))

  StartC --> TaskC1 --> TaskC2 --> TaskC3 --> TaskC4 --> GwC
  GwC -->|"Devolver"| TaskC5 -->|"RETURNED"| TaskC1
  GwC -->|"Aprovar"| TaskC6 --> EndC

  StartAlt(("Plano APPROVED<br/>alterado"))
  TaskC7["Marcar REVIEW_REQUIRED<br/>e remover aprovação"]:::svc
  EndAlt(("Nova submissão"))
  StartAlt --> TaskC7 --> EndAlt
```

- `RETIRED` encerra o plano após exercícios planejados. ADMIN pode reatribuir o revisor.

### Exercício

```mermaid
flowchart LR
  classDef user fill:#e8f0fe,stroke:#1565c0

  StartEx(("Exercício a registrar"))
  TaskEx1["Planejar tipo, data<br/>e condutor"]:::user
  TaskEx2["Registrar RTO/RPO,<br/>achados e ações"]:::user
  EndEx(("Exercício encerrado"))
  StartEx --> TaskEx1 --> TaskEx2 --> EndEx
```

- A execução exige cobertura no planejamento. Completar o exercício não muda o status do plano. RTO/RPO descumprido impede `SUCCESS`; resultados antigos inconsistentes também exigem decisão sobre o desvio no PDCA. `CANCELLED` cancela o exercício.

### Fornecedores

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0

  StartFor(("Avaliação periódica"))
  TaskFor1["Pontuar qualidade, prazo,<br/>suporte e conformidade"]:::user
  TaskFor2["Achados e plano<br/>de ação opcional"]:::user
  TaskFor3["Submeter e designar<br/>revisor distinto"]:::user
  TaskFor4["Revisar avaliação"]:::user
  GwFor{"Decisão"}
  TaskFor5["Devolver"]:::user
  TaskFor6["Aprovar e tornar<br/>imutável"]:::user
  EndFor(("APPROVED"))

  StartFor --> TaskFor1 --> TaskFor2 --> TaskFor3 --> TaskFor4 --> GwFor
  GwFor -->|"Devolver"| TaskFor5 -->|"RETURNED"| TaskFor1
  GwFor -->|"Aprovar"| TaskFor6 --> EndFor
```

- Nota geral = média dos 4 eixos. Plano de ação pode ser concluído depois da aprovação.

## 7. Publicação editorial no portal

Whitelist pública, revisor designado, devolução, novo snapshot imutável e retirada pelo publicador.

**Atores:** editor, publicador designado, GovTIC / portal.

### Publicação

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartPub(("Recurso pronto<br/>para divulgação"))
  TaskP1["Preparar rascunho com<br/>campos públicos"]:::user
  TaskP2["Ajustar título e<br/>enviar a revisão"]:::user
  TaskP3["Revisar rascunho"]:::user
  GwP{"Decisão"}
  TaskP4["Devolver com motivo"]:::user
  TaskP5["Validar e publicar"]:::user
  GwP2{"Documento direcionador<br/>ou plano válido?"}
  TaskP7["Novo snapshot, checksum<br/>e retirar o anterior"]:::svc
  EndPub(("PUBLISHED"))
  TaskP6["Manter REVIEW<br/>e informar erro"]:::svc
  EndPerr(("Correção na origem"))
  StoreP[("GovTIC<br/>snapshot público<br/>imutável")]:::store

  StartPub --> TaskP1 --> TaskP2 --> TaskP3 --> GwP
  GwP -->|"Devolver"| TaskP4 -->|"RETURNED"| TaskP1
  GwP -->|"Aprovar"| TaskP5 --> GwP2
  GwP2 -->|"Sim"| TaskP7 --> EndPub
  TaskP7 --- StoreP
  GwP2 -->|"Não"| TaskP6 --> EndPerr
```

- Recursos: serviço, processo, fornecedor, contrato, página, documento direcionador, indicador e plano de TIC.
- Só o publicador designado decide. ADMIN pode reatribuir.

### Retirada

```mermaid
flowchart LR
  classDef user fill:#e8f0fe,stroke:#1565c0

  StartRet(("Retirar publicação"))
  TaskRetP["Retirar snapshot vigente<br/>com motivo"]:::user
  EndRet(("WITHDRAWN"))
  StartRet --> TaskRetP --> EndRet
```

- Não há fila de solicitação. A revogação do documento direcionador também retira o snapshot, com seu gestor como ator.

<a id="8-programa-e-baseline-de-conformidade"></a>

## 8. Programa e linha de base de conformidade

Herança institucional obrigatória na unidade, RASCI, ativação pelo gestor e desatualização detectada na consulta.

**Atores:** gestor do programa, GovTIC, consulta autorizada.

### Linha de base

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartB(("Catálogo SCF<br/>disponível"))
  TaskB1["Criar programa<br/>institucional ou de unidade"]:::user
  TaskB2["Criar revisão de<br/>linha de base em rascunho"]:::user
  GwB{"Programa de<br/>unidade?"}
  TaskB3["Adotar linha de base institucional<br/>ACTIVE da mesma versão SCF"]:::user
  TaskB4["Incluir normativos aprovados<br/>e controles DSR"]:::user
  TaskB5["Recalcular conjunto efetivo,<br/>origens, MCR e herança"]:::svc
  TaskB6["Modo, responsável, RASCI,<br/>maturidade, cadência e vínculos"]:::user
  GwB2{"Pré-requisitos<br/>atendidos?"}
  TaskB7["Informar pendências<br/>e manter DRAFT"]:::svc
  TaskB8["Ativar, substituir revisão<br/>e gravar hash"]:::user
  EndB(("Programa ACTIVE"))
  StoreB[("GovTIC<br/>linha de base e hash")]:::store

  StartB --> TaskB1 --> TaskB2 --> GwB
  GwB -->|"Sim"| TaskB3 --> TaskB4
  GwB -->|"Não"| TaskB4
  TaskB4 --> TaskB5 --> TaskB6 --> GwB2
  TaskB5 --- StoreB
  GwB2 -->|"Sim"| TaskB8 --> EndB
  GwB2 -->|"Não"| TaskB7 -->|"Corrigir"| TaskB6
```

- Unidade herda na criação da revisão. Pode ativar só com controles herdados.
- Leis, regulamentos e obrigações contratuais incluídos na linha de base são MCR. A ativação reconcilia os vínculos risco–controle com a nova revisão; controles removidos permanecem identificados para reavaliação do responsável.

### Acompanhamento

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00

  StartB2(("Abrir programa<br/>de unidade"))
  GwOut{"Linha de base de origem<br/>mudou?"}
  TaskOut["Sinalizar adoção<br/>pendente"]:::svc
  EndOut(("Nova revisão<br/>necessária"))
  TaskSnapB["Consultar escopo e<br/>snapshot imutável"]:::user
  EndSnap(("Dados disponíveis"))

  StartB2 --> GwOut
  GwOut -->|"Sim"| TaskOut --> EndOut
  GwOut -->|"Não"| TaskSnapB --> EndSnap
```

- Desatualização é propriedade calculada na leitura, sem timer. Auditor não opera conformidade. Só um `DRAFT` por programa.

## 9. Campanha e avaliação de controles

Gestor seleciona controles, 1ª linha executa, 2ª linha devolve ou aprova; campanha conclui quando todas estão `APPROVED`.

**Atores:** gestor do programa, GovTIC, 1ª linha / executor, 2ª linha / revisor.

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartA(("Linha de base ACTIVE<br/>e período definido"))
  TaskA1["Iniciar campanha, selecionar<br/>controles e revisor opcional"]:::user
  TaskA2["Filtrar exceção/owner/LOCAL,<br/>snapshot, testes e notificar"]:::svc
  TaskA3["Registrar resultado,<br/>maturidade e testes"]:::user
  TaskA4["Anexar evidência em<br/>arquivo ou link"]:::user
  GwA1{"Submissão completa?"}
  TaskA5["Submeter e congelar<br/>testes e evidências"]:::user
  GwA2{"Revisor diferente<br/>do executor?"}
  TaskA6["Recusar revisão;<br/>permanece SUBMETIDA"]:::svc
  EndBloq(("Outro revisor do<br/>escopo necessário"))
  GwA3{"Decisão"}
  TaskA7["Devolver com motivo"]:::user
  TaskA8["Aprovar avaliação"]:::user
  TaskA9["Imutável, próxima data e<br/>achado se PARCIAL ou NÃO CONFORME"]:::svc
  GwA4{"Todas APPROVED?"}
  EndCamp(("Campanha COMPLETED"))
  EndAval(("Avaliação concluída;<br/>campanha continua"))
  StoreA[("GovTIC<br/>snapshot do controle")]:::store

  StartA --> TaskA1 --> TaskA2 --> TaskA3 --> TaskA4 --> GwA1
  TaskA2 --- StoreA
  GwA1 -->|"Não"| TaskA3
  GwA1 -->|"Sim"| TaskA5 --> GwA2
  GwA2 -->|"Não"| TaskA6 --> EndBloq
  GwA2 -->|"Sim"| GwA3
  GwA3 -->|"Devolver"| TaskA7 -->|"RETURNED"| TaskA3
  GwA3 -->|"Aprovar"| TaskA8 --> TaskA9 --> GwA4
  GwA4 -->|"Sim"| EndCamp
  GwA4 -->|"Não"| EndAval
```

- Revisor é opcional. Sem revisor, qualquer 2ª linha do escopo (exceto o executor) decide.
- Evidência obrigatória só para `CONFORME` / `PARCIAL`. `NÃO CONFORME` submete sem evidência. `N/A` exige justificativa.
- `CONFORME` exige aprovação em todos os testes existentes, tanto na submissão quanto na aprovação.
- Há cancelamento de campanha e recorrência diária por `next_due` (`compliance.schedule`). Não há reatribuição de revisor após o start.

## 10. Auditoria externa, diligências, achados, exceções e relatórios

Diligência e relatório em paralelo; achado com triagem da coordenação e resposta formal independente das providências.

Conformidade e gestão de riscos são processos distintos e integrados, conforme as responsabilidades descritas nos [fundamentos GRC do SCF](https://securecontrolsframework.com/grc-fundamentals). Conformidade identifica obrigações, avalia controles, registra achados e verifica correções. Cada achado deve criar ou vincular ao menos um risco no registro central. O achado é uma constatação preservada da avaliação de origem e não possui ciclo de conclusão ou encerramento. Probabilidade, impacto, resposta, plano de tratamento, aceitação e acompanhamento do risco pertencem à gestão de riscos.

A criação de risco a partir do achado registra o vínculo na mesma transação, respeitando permissões e escopo. O vínculo notifica o responsável pelo risco para avaliar a exposição; não altera automaticamente sua avaliação. A conclusão pertence à avaliação do controle na campanha. Uma nova avaliação registra a situação posterior, preservando avaliações e achados anteriores. A aceitação do risco não torna o controle conforme nem dispensa MCR. Providências do achado documentam correções e evidências de conformidade; o plano de tratamento do risco é mantido no registro de riscos.

**Atores:** 2ª linha / auditoria externa, 1ª linha / responsável, 2ª linha / revisão, coordenação de achados, gestor local, gestor global distinto, GovTIC, usuário / worker.

### Auditoria e diligências

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef store fill:#ffcdd2,stroke:#b71c1c
  classDef timer fill:#f3e5f5,stroke:#6a1b9a

  StartEng(("Auditoria externa<br/>iniciada"))
  TaskEng["Registrar empresa,<br/>escopo e previsão"]:::user
  StartDil(("Diligência recebida"))
  TaskDil["Vincular pedido, dono,<br/>prazo e documentos"]:::user
  TaskDilR["Responder, anexar evidência<br/>ou pedir prorrogação"]:::user
  TaskDilV["Revisar, enviar e<br/>registrar protocolo"]:::user
  EndDil(("Diligência RESPONDED<br/>ou CLOSED"))
  StartRep(("Relatório externo<br/>recebido"))
  TaskRep["Vincular à auditoria,<br/>hash e individualizar achados"]:::user
  EndRep(("Achados registrados"))
  TimerAud{{"Prazo de diligência<br/>ou resposta"}}:::timer
  TaskEsc["Avisar dono e escalar<br/>2ª linha se vencido"]:::svc
  EndEsc(("Alerta emitido"))
  StoreAud[("GovTIC")]:::store

  StartEng --> TaskEng --> StartDil
  StartDil --> TaskDil --> TaskDilR --> TaskDilV --> EndDil
  StartRep --> TaskRep --> EndRep
  TimerAud --> TaskEsc --> EndEsc
  TaskEsc --- StoreAud
```

- Relatório e diligências avançam juntos; o relatório não espera o encerramento das diligências.
- Auditor (3ª linha) acessa trilha/jobs no GovTIC, mas não opera conformidade.

### Achados

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0

  Assessment["Concluir avaliação do controle<br/>no ciclo ou campanha"]:::user
  Finding["Preservar achado e<br/>avaliação de origem"]:::user
  RiskLink["Criar ou vincular riscos<br/>no registro central"]:::user
  RiskFlow["Gestão de riscos: avaliar exposição,<br/>definir resposta e tratamento,<br/>acompanhar risco residual"]:::user
  NextAssessment["Avaliar novamente o controle<br/>em outro ciclo ou campanha"]:::user
  Response["Revisar e enviar resposta<br/>à auditoria externa"]:::user
  Assessment --> Finding --> RiskLink --> RiskFlow --> NextAssessment
  NextAssessment -->|"Novo resultado; histórico preservado"| Assessment
  Finding -->|"Achado externo"| Response

```

- O achado não é concluído, encerrado ou reaberto. A auditoria externa pode ser encerrada após as diligências e o envio das respostas formais, sem exigir um estado de encerramento dos achados. Registros do antigo fluxo são preservados como histórico imutável.

### Exceções

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef timer fill:#f3e5f5,stroke:#6a1b9a

  StartE(("Controle DSR herdado<br/>pede exceção"))
  TaskE1["Justificativa, compensações<br/>e validade"]:::user
  GwE{"Decisor diferente<br/>do solicitante?"}
  TaskE2["Decidir exceção"]:::user
  EndEbloq(("Recusa; permanece<br/>REQUESTED"))
  GwE2{"Aprovada?"}
  EndErej(("REJECTED"))
  TaskE3["Excluir das campanhas<br/>até a validade"]:::svc
  TimerE{{"Validade expirada"}}:::timer
  TaskE4["Marcar EXPIRED e<br/>voltar a exigir avaliação"]:::svc
  EndE(("Controle reativado"))

  StartE --> TaskE1 --> GwE
  GwE -->|"Não"| EndEbloq
  GwE -->|"Sim"| TaskE2 --> GwE2
  GwE2 -->|"Não"| EndErej
  GwE2 -->|"Sim"| TaskE3 --> TimerE --> TaskE4 --> EndE
```

Exceções não suspendem MCR: implementações alternativas devem permanecer sujeitas à avaliação. Aprovações antigas de exceções MCR também não retiram controles das campanhas ou seus resultados do painel.

### Relatórios gerados

```mermaid
flowchart TB
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef err fill:#ffebee,stroke:#c62828,stroke-width:3px

  StartRel(("Relatório pedido"))
  TaskRel["Gerar PDF/CSV<br/>assíncrono"]:::svc
  GwRel{"Concluído?"}
  TaskRelOk["Arquivo, hash, READY"]:::svc
  EndRel(("Imutável"))
  EndRelF(("FAILED")):::err

  StartRel --> TaskRel --> GwRel
  GwRel -->|"Sim"| TaskRelOk --> EndRel
  GwRel -->|"Não"| EndRelF
```

## 11. Importações, exportações e fila persistente

Validação e aplicação assíncronas, lote que volta a `VALIDATED` se a aplicação falhar, e exportação com TTL de 1 dia.

**Atores:** gestor / administrador, aplicação web, worker GovTIC.

### Importação

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef job fill:#fff,stroke:#222,stroke-width:3px
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartI(("Arquivo CSV<br/>selecionado"))
  GwTipo{"Tipo"}
  TaskUpC["Enviar contratos CSV<br/>UTF-8 até 20 MiB"]:::user
  TaskUpS["Enviar catálogo SCF"]:::user
  TaskDedup["Validar extensão/tamanho<br/>e deduplicar por hash"]:::svc
  TaskEnqV["Enfileirar validação<br/>idempotente"]:::svc
  CallVal[["Reivindicar e validar"]]:::job
  GwVal{"Arquivo válido?"}
  TaskFail["Marcar FAILED<br/>e registrar erro"]:::svc
  TaskValOk["Persistir linhas ou diff<br/>e marcar VALIDATED"]:::svc
  TaskConfI["Conferir resultado<br/>e confirmar"]:::user
  TaskEnqA["Enfileirar aplicação<br/>atômica"]:::svc
  CallApp[["Aplicar importação"]]:::job
  EndI(("Contratos atualizados<br/>ou catálogo imutável"))
  StoreO[("GovTIC<br/>CSV original e<br/>linhas ou diff")]:::store

  StartI --> GwTipo
  GwTipo -->|"Contratos"| TaskUpC --> TaskDedup
  GwTipo -->|"SCF"| TaskUpS --> TaskDedup
  TaskDedup --> TaskEnqV --> CallVal --> GwVal
  GwVal -->|"Não"| TaskFail
  GwVal -->|"Sim"| TaskValOk --> TaskConfI --> TaskEnqA --> CallApp --> EndI
  CallApp --- StoreO
```

- Contratos: Recebido → Processando → Validado → Processando → Concluído / Falhou.
- SCF: Recebido → Validando → Validado → Importando → Concluído / Falhou.
- Falha na aplicação desfaz o lote para `VALIDATED`; o job vai a `RETRY` ou `DEAD`.

### Exportação

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef job fill:#fff,stroke:#222,stroke-width:3px
  classDef err fill:#ffebee,stroke:#c62828,stroke-width:3px

  StartExp(("Exportação pedida"))
  TaskEq["Criar pedido CSV, XLSX<br/>ou PDF e enfileirar"]:::user
  CallExp[["Gerar exportação"]]:::job
  GwExp{"Geração ok?"}
  TaskReady["Disponibilizar por 1 dia"]:::svc
  TaskDl["Registrar download<br/>no GET do arquivo"]:::svc
  EndExp(("Arquivo baixado<br/>ou expirado 410"))
  EndExpF(("FAILED")):::err

  StartExp --> TaskEq --> CallExp --> GwExp
  GwExp -->|"Sim"| TaskReady --> TaskDl --> EndExp
  GwExp -->|"Não"| EndExpF
```

- Worker: `PENDENTE` / `NOVA TENTATIVA` → `EXECUTANDO` → `CONCLUÍDO` (`SUCCEEDED`). Falha: backoff 30 s a 1 h; esgotado → `ERRO DEFINITIVO` (`DEAD`).

## 12. Sincronização e webhook do GLPI

HMAC e timestamp obrigatórios, duplicata aceita sem reprocessar; conflito só em fornecedor e contrato.

**Atores:** GLPI 10 / 11, aplicação web GovTIC, worker GovTIC, agendador, administrador global.

### Webhook

```mermaid
flowchart TB
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef job fill:#fff,stroke:#222,stroke-width:3px
  classDef err fill:#ffebee,stroke:#c62828,stroke-width:3px

  StartW(("Webhook recebido"))
  TaskHmac["Validar timestamp de 5 minutos<br/>e HMAC do corpo"]:::svc
  GwW1{"Assinatura válida?"}
  EndWbad(("401 / 400 / 404")):::err
  GwW2{"Entrega nova?"}
  EndWdup(("202 duplicate"))
  TaskEnq["Persistir evento e<br/>enfileirar processamento"]:::svc
  CallW[["Sincronizar item recebido"]]:::job
  EndWok(("Evento PROCESSED"))

  StartW --> TaskHmac --> GwW1
  GwW1 -->|"Não"| EndWbad
  GwW1 -->|"Sim"| GwW2
  GwW2 -->|"Não"| EndWdup
  GwW2 -->|"Sim"| TaskEnq --> CallW --> EndWok
```

### Sincronização

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef store fill:#ffcdd2,stroke:#b71c1c
  classDef timer fill:#f3e5f5,stroke:#6a1b9a

  TimerS{{"Intervalo da conexão"}}:::timer
  TaskAuth["Autenticar e obter<br/>dados externos"]:::svc
  TaskNorm["Normalizar CI, fornecedor,<br/>contrato e vínculos"]:::svc
  GwConf{"Já em CONFLICT?"}
  EndSkip(("Preservar conflito"))
  GwLocal{"Há local_id?"}
  TaskCreate["Vincular ou criar<br/>objeto local"]:::svc
  GwKind{"Tipo do item"}
  TaskCI["CI / Contract_Item:<br/>aplicar versão externa"]:::svc
  GwChg{"Onde mudou?"}
  TaskExt["Aplicar externa"]:::svc
  TaskLoc["Enviar local se<br/>bidirecional"]:::svc
  TaskBoth["Registrar conflito e<br/>preservar linhas de base"]:::svc
  TaskRec["Escolher versão local<br/>ou externa"]:::user
  TaskRes["Aplicar escolha e<br/>renovar linhas de base"]:::svc
  EndSyn(("SYNCED"))
  StoreG[("GovTIC<br/>linha de base local<br/>e externa")]:::store

  TimerS --> TaskAuth --> TaskNorm --> GwConf
  GwConf -->|"Sim"| EndSkip
  GwConf -->|"Não"| GwLocal
  GwLocal -->|"Não"| TaskCreate --> GwKind
  GwLocal -->|"Sim"| GwKind
  GwKind -->|"CI / vínculo"| TaskCI --> EndSyn
  GwKind -->|"Fornecedor / contrato"| GwChg
  GwChg -->|"Externa"| TaskExt --> EndSyn
  GwChg -->|"Local"| TaskLoc --> EndSyn
  GwChg -->|"Ambas"| TaskBoth --> TaskRec --> TaskRes --> EndSyn
  TaskRes --- StoreG
```

- Ticket/Change no webhook não criam objeto local. Bidirecional também envia ao GLPI o que só existe local (`push_unmapped`).

## 13. Planejamento PETI/PDTI

Base comum, cascata estratégica versionada, planos consolidados ou separados, três portas formais, publicação por snapshot e acompanhamento periódico.

**Atores:** gestor de planejamento, contribuidor autorizado por unidade, registrador da instância decisória, responsável pelo acompanhamento, editor e publicador.

### Elaboração e aprovação

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef job fill:#fff,stroke:#222,stroke-width:3px
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartP(("Criar ciclo<br/>consolidado ou separado"))
  TaskPrep["Selecionar planos institucionais<br/>vigentes, OEIs e elaborar<br/>o plano de trabalho"]:::user
  Gate1{"Porta 1"}
  TaskNeeds["Coletar necessidades,<br/>vincular OEIs, triar<br/>e pontuar 0–5"]:::user
  TaskRank["Consolidar inventário<br/>com pesos = 100%"]:::svc
  Gate2{"Porta 2"}
  TaskPlan["Desdobrar OEIs em OETICs,<br/>metas, ações e recursos"]:::user
  GatePETI{"Modo separado?"}
  TaskPETI["Aprovar PETI"]:::user
  TaskPDTI["Vincular metas, ações<br/>e necessidades; aprovar PDTI"]:::user
  TaskCon["Aprovar minuta<br/>consolidada"]:::user
  TaskFreeze["Congelar snapshots e<br/>SHA-256; substituir anterior"]:::svc
  JobPDF[["Gerar PDFs interno<br/>e público"]]:::job
  EndP(("Plano aprovado"))
  StoreP[("GovTIC<br/>linhagem e decisões imutáveis")]:::store

  StartP --> TaskPrep --> Gate1
  Gate1 -->|"Devolver"| TaskPrep
  Gate1 -->|"Aprovar"| TaskNeeds --> TaskRank --> Gate2
  Gate2 -->|"Devolver"| TaskNeeds
  Gate2 -->|"Aprovar"| TaskPlan --> GatePETI
  GatePETI -->|"Sim"| TaskPETI --> TaskPDTI --> TaskFreeze
  GatePETI -->|"Não"| TaskCon --> TaskFreeze
  TaskFreeze --> JobPDF --> EndP
  TaskFreeze --- StoreP
```

- Devolução, rejeição, fusão e alteração manual da classificação exigem justificativa auditada.
- O registrador da deliberação deve possuir `governance.planning.approve`, pertencer à instância indicada e ser diferente do submetente. PDF da ata e URL são alternativas exclusivas.
- O PDF público contém somente itens `PUBLIC`; a estrutura permanece visível com indicação das omissões.
- Cada OETIC deriva de um ou mais OEIs das revisões institucionais selecionadas e registra a contribuição para cada vínculo. Metas continuam ligadas a OETICs; ações, a metas e necessidades aceitas com OEI em comum.
- A cascata congelada é `documento institucional → OEI → OETIC → meta → ação → necessidade`. O desempenho é acompanhado nos OETICs, não nos OEIs.
- Nova revisão de PEI não altera planos aprovados. Ela cria pendência e bloqueia novas submissões apoiadas na revisão antiga; a revisão anual remapeia as identidades dos OEIs para a fonte vigente.

### Publicação e acompanhamento

```mermaid
flowchart LR
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef timer fill:#f3e5f5,stroke:#6a1b9a

  StartPub(("PDF público pronto")) --> Edit["Editor prepara e submete<br/>sem alterar o plano"]:::user
  Edit --> Pub["Publicador distinto aprova"]:::user --> Portal(("Portal /planejamento/"))

  Timer{{"Período mensal a anual"}}:::timer --> Update["Responsáveis atualizam<br/>ações, metas, orçamento e riscos"]:::user
  Update --> Close["Coordenação fecha<br/>snapshot do período"]:::user
  Close --> Review{"Comitê decide"}
  Review -->|"Devolver"| Update
  Review -->|"Aprovar"| Official["Painel oficial usa o<br/>último relatório aprovado"]:::svc
```

Na revisão anual, a base e o conteúdo estruturado são clonados. Mudança na preparação invalida todas as portas; mudança no diagnóstico invalida inventário e minutas; mudança no PETI invalida PETI e PDTI; mudança apenas no PDTI exige somente sua porta final. Atualizações de execução nunca criam revisão documental. Planos históricos guardam metadados, decisão e PDF seguro, podem ser publicados e usados como predecessores, mas não recebem estrutura nem acompanhamento retroativo.

## 14. Projetos e tarefas

**Atores:** gestor de projeto, executor, usuário elegível à fila de tarefas e módulos de origem.

```mermaid
flowchart TB
    Start[Demanda de trabalho] --> Origin{Origem}
    Origin -->|Manual| Create[Criar tarefa pessoal ou de projeto]
    Origin -->|Módulo ou operação| Reconcile[Reconciliar por chave de origem]
    Create --> Target{Destinação}
    Reconcile --> Target
    Target -->|Pessoa| Assigned[Responsável atribuído]
    Target -->|Papel ou permissão| Pool[Fila de tarefas para usuários elegíveis]
    Pool --> Claim[Assumir tarefa com validação de escopo]
    Claim --> Assigned
    Assigned --> Execute[Executar e registrar colaboração]
    Execute --> Managed{Gerenciada pela origem?}
    Managed -->|Não| Close[Concluir ou cancelar conforme regras]
    Managed -->|Sim| Source[Resolver no módulo de origem]
    Source --> Sync[Reconciliação atualiza a tarefa]
    Close --> History[Preservar eventos e histórico]
    Sync --> History
```

- Estados de tarefa: `TODO`, `IN_PROGRESS`, `WAITING`, `BLOCKED`, `DONE` e `CANCELLED`. Transições dependem da origem, do estado e das permissões.
- Tarefas de projeto respeitam período, equipe e unidade executora. Não é possível encerrar projeto com tarefas abertas.
- Comentários, checklist, seguidores e anexos apoiam a execução; decisões formais permanecem no domínio de origem.
- Atribuições de tarefas derivadas só alteram campos expressamente permitidos pelos adaptadores. A resolução da pendência de origem determina o encerramento da tarefa.
- Ações do planejamento podem se vincular a projetos por `PlanningActionProjectLink`, sem modificar o snapshot aprovado.

Fontes: [serviços](../work/services.py), [reconciliação](../work/reconciliation.py), [planejamento e projetos](../work/planning.py). Histórias relacionadas: HU-06 e HU-07 em [Histórias de usuário](historias-de-usuario.md).
