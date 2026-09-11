# Modelagem de dados

Visão lógica resumida dos modelos Django implementados. Os diagramas mostram relacionamentos selecionados, omitindo campos de auditoria e tabelas auxiliares para facilitar a leitura. Não substituem o esquema físico: tipos, nulabilidade, índices e restrições completos estão nos `models.py` e nas migrações de cada módulo.

## Convenções

- `TimeStampedUUIDModel` fornece `id` UUID, `created_at` e `updated_at` à maioria das entidades. Há exceções: o usuário padrão Django e alguns registros operacionais usam chave sequencial; `AccessRole` e `Capability` usam `code` como chave.
- `||` significa exatamente um; `o|`, zero ou um; `o{`, zero ou muitos. Relações N:N podem usar tabela intermediária automática do Django ou um modelo explícito.
- Nomes nos diagramas correspondem às classes Python. Ações `PROTECT`, `CASCADE` e `SET_NULL` variam por relacionamento; não existe política universal de exclusão.
- Regras de negócio combinam validação em modelos, serviços, sinais e constraints. `save()` não executa automaticamente toda validação Django; novas operações devem reutilizar os serviços do domínio.
- PostgreSQL é a referência operacional. Testes SQLite não demonstram as garantias específicas de triggers e concorrência do PostgreSQL.

## Identidade e autorização

```mermaid
erDiagram
    User ||--o{ RoleAssignment : recebe
    AccessRole ||--o{ RoleAssignment : concede
    OrganizationUnit o|--o{ RoleAssignment : delimita
    AccessRole }o--o{ Capability : agrupa
    OrganizationUnit o|--o{ OrganizationUnit : unidade_pai
    User ||--o| UserIdentity : identifica
    User ||--o| TotpCredential : protege
```

| Entidade | Dados e regras relevantes |
| --- | --- |
| `OrganizationUnit` | Código, nome e unidade superior; a hierarquia não implica herança automática de toda permissão. |
| `RoleAssignment` | Usuário, papel, unidade opcional e origem da atribuição. Sem unidade, o escopo é global; unicidades distinguem atribuições globais e locais. |
| `AccessRole` / `Capability` | Papéis ativos agrupam permissões; catálogo de permissões e papéis padrão são protegidos. |
| `UserIdentity` | Identidade local/LDAP e identificador estável do provedor. |
| `TotpCredential` / `TotpEnrollmentAuthorization` | Credencial individual e autorização de cadastro do segundo fator. |

Fonte: [modelos core](../core/models.py), [permissões](../core/permissions.py), [escopo por unidade](../core/unit_scope.py).

## Portfólio, contratos e topologia

```mermaid
erDiagram
    OrganizationUnit ||--o{ Service : responde
    OrganizationUnit ||--o{ ITProcess : responde
    ITProcess o|--o{ ITProcess : processo_pai
    Supplier ||--o{ Contract : fornece
    OrganizationUnit ||--o{ Contract : gere
    Contract ||--o{ ContractInstrument : possui
    Contract ||--o{ FinancialEntry : registra
    Contract ||--o{ ContractObligation : exige
    Contract ||--o{ ContractPerformanceReview : consolida
    Service o|--o| TopologyNode : representa
    ITProcess o|--o| TopologyNode : representa
    Contract o|--o| TopologyNode : representa
    Supplier o|--o| TopologyNode : representa
    TopologyNode ||--o{ TopologyEdge : origem
    TopologyNode ||--o{ TopologyEdge : destino
    TopologyNode ||--o{ TopologyReachability : ancestral
    TopologyNode ||--o{ TopologyReachability : descendente
```

`TopologyNode` pode representar um cadastro local ou componente externo; as referências locais são opcionais e individuais. `TopologyEdge` é canônica, única por origem, destino e relação. `TopologyReachability` é derivada, única por ancestral e descendente. Serviços, processos e contratos se relacionam pela topologia, sem presumir uma FK direta entre esses três cadastros.

Instrumentos mantêm alterações contratuais; `ContractAssignment` registra responsáveis. `ContractPerformanceReview` vincula medições por N:N e guarda a memória de fiscalização. `SupplierEvaluation`, `ChangeAssessment`, `ContinuityPlan` e `ContinuityExercise` preservam os ciclos de supervisão. Um plano de continuidade pode apontar para serviço ou processo, conforme validação do modelo.

Fonte: [modelos de governança](../governance/models.py), [topologia](../governance/services/topology.py), [contratos](../governance/services/contracts.py).

## Documentos, estratégia e planejamento

```mermaid
erDiagram
    GuidingDocument ||--o{ GuidingDocumentRevision : versiona
    GuidingDocument ||--o{ InstitutionalObjective : identifica_OEI
    GuidingDocumentRevision ||--o{ InstitutionalObjectiveVersion : descreve_OEI
    InstitutionalObjective ||--o{ InstitutionalObjectiveVersion : versiona
    PlanningCycle ||--o{ PlanningFoundationRevision : versiona_base
    PlanningFoundationRevision ||--o{ PlanningGuidingDocument : seleciona
    GuidingDocumentRevision ||--o{ PlanningGuidingDocument : fundamenta
    PlanningCycle ||--o{ ICTPlan : organiza
    ICTPlan ||--o{ ICTPlanRevision : versiona
    PlanningFoundationRevision ||--o{ ICTPlanRevision : fundamenta
    ICTPlanRevision ||--o{ ICTStrategicObjectiveVersion : descreve_OETIC
    ICTStrategicObjective ||--o{ ICTStrategicObjectiveVersion : versiona
    ICTStrategicObjectiveVersion ||--o{ ICTObjectiveAlignment : deriva
    InstitutionalObjectiveVersion ||--o{ ICTObjectiveAlignment : orienta
    ICTStrategicObjectiveVersion ||--o{ PlanningGoal : desdobra
    PlanningGoal ||--o{ PlanningAction : executa
    PlanningAction }o--o{ PlanningNeed : atende
    ICTPlanRevision ||--o{ PlanningMonitoringPeriod : acompanha
    ICTPlanRevision ||--o{ PlanningArtifact : documenta
```

O diagrama mostra cardinalidades estruturais; regras de submissão impõem mínimos adicionais, como alinhamentos e necessidades aceitas. `PlanningGuidingDocument` herda a FK `foundation` de `PlanningFoundationContent`; metas e ações herdam a FK `plan_revision` de `ICTPlanRevisionContent`.

| Grupo | Papel no domínio |
| --- | --- |
| `InstitutionalTheme`, `InstitutionalObjectiveVersion`, `InstitutionalIndicatorTarget` | Temas, descrição versionada do OEI e metas anuais dos indicadores no PEI. |
| `PlanningNeedCampaign`, `PlanningNeed`, `PlanningNeedAlignment`, `PlanningNeedScore` | Coleta, vínculo com versões de OEI e priorização das necessidades na base comum. |
| `ICTStrategicObjective` / `ICTStrategicObjectiveVersion` | Identidade estável e conteúdo do OETIC em uma revisão de plano. |
| `PlanningIndicatorCommitment`, `PlanningGoal`, `PlanningAction` | Compromissos de indicador, metas e execução; ações agregam marcos, orçamento e riscos. |
| `PlanningDecision` | Deliberação sobre base, revisão de plano ou período, com instância, registrador, parecer e evidência. |
| `PlanningMonitoringPeriod` e modelos de atualização | Avanços de objetivos, ações, medições, orçamento e riscos separados do documento aprovado. |
| `PlanningArtifact` | PDFs gerados e contrapartes assinadas, com tipo, estado e retirada controlada. |

Identidade, revisão e acompanhamento têm ciclos distintos. Referências `current_revision`/`current_foundation` indicam a versão corrente; não eliminam versões históricas. A aprovação congela snapshots e hashes. `PlanningActionProjectLink` vincula execução a projetos sem alterar o conteúdo aprovado.

Fonte: [modelos de governança](../governance/models.py), [planejamento](../governance/services/planning.py), [documentos](../governance/services/guiding_documents.py).

## Indicadores, riscos e conformidade

```mermaid
erDiagram
    PerformanceIndicator ||--o{ IndicatorMeasurement : mede
    GovernanceRisk ||--o{ GovernanceRiskAssessment : avalia
    RiskPolicy ||--o{ GovernanceRiskAssessment : parametriza
    GovernanceRisk ||--o{ GovernanceRiskControl : relaciona
    ProgramControl ||--o{ GovernanceRiskControl : mitiga
    SCFCatalogRelease ||--o{ SCFControl : versiona
    ComplianceProgram ||--o{ BaselineRevision : versiona
    SCFCatalogRelease ||--o{ BaselineRevision : referencia
    BaselineRevision ||--o{ ProgramControl : compoe
    SCFControl ||--o{ ProgramControl : instancia
    ComplianceProgram ||--o{ AssessmentCampaign : promove
    BaselineRevision ||--o{ AssessmentCampaign : fundamenta
    AssessmentCampaign ||--o{ ControlAssessment : agrupa
    ProgramControl ||--o{ ControlAssessment : verifica
    ControlAssessment ||--o{ TestExecution : registra
    ControlAssessment o|--o{ EvidenceArtifact : evidencia
    ControlAssessment o|--o{ ComplianceFinding : origina
    ExternalAuditReport o|--o{ ComplianceFinding : origina
    ComplianceFinding ||--o{ FindingAction : trata
    ExternalAuditEngagement ||--o{ ExternalAuditDiligence : recebe
    ExternalAuditDiligence ||--o{ ExternalAuditDiligenceResponse : responde
```

`PerformanceIndicator` centraliza indicadores e referências de escopo (serviço, processo, contrato, OETIC ou OEI), com combinações validadas no modelo. `IndicatorMeasurement` registra valor, período, evidência e revisão; uma medição pode ser vinculada ao acompanhamento de planejamento.

`BaselineRequirementSnapshot` preserva a origem normativa, incluindo a revisão do documento, e `BaselineDirectControl` registra seleção direta. `ProgramControl` materializa o controle naquela linha de base, com vínculos ao portfólio; responsabilidades, testes e exceções usam modelos próprios. Catálogo e composição de linha de base ativada não são cadastros livremente editáveis.

`EvidenceArtifact` admite vínculo com avaliação, execução de teste ou ação de achado, conforme validações. Guarda metadados e referência ao arquivo privado; o binário fica fora do banco. Achados têm ações, respostas, prorrogações e vínculos N:N com riscos. Diligências possuem artefatos, respostas e prorrogações próprios. `ComplianceReport` registra a geração assíncrona do relatório.

Fonte: [modelos de conformidade](../compliance/models.py), [programas](../compliance/services/programs.py), [workflow](../compliance/services/workflow.py), [riscos](../governance/services/risks.py).

## Projetos e tarefas

```mermaid
erDiagram
    Project ||--o{ ProjectMember : possui
    User ||--o{ ProjectMember : participa
    Project o|--o{ Task : organiza
    User o|--o{ Task : executa
    Task ||--o{ TaskChecklistItem : detalha
    Task ||--o{ TaskComment : discute
    Task ||--o{ TaskAttachment : anexa
    Task ||--o{ TaskActivity : registra
    PlanningAction ||--o{ PlanningActionProjectLink : vincula
    Project ||--o{ PlanningActionProjectLink : executa
```

`Project` registra unidade líder opcional, gestor, período, prioridade, situação e OEI preponderante opcional. Seu código é único no escopo, e o par projeto/usuário é único na equipe. `Task` pode existir sem projeto; exige pessoa responsável ou papel ou permissão requerida. `TaskPoolPolicy` define política de fila de tarefas por escopo e requisito.

Tarefas derivadas usam `source_type`, `source_object_id`, `source_key` única e `source_snapshot`. Essa referência é lógica, não uma FK polimórfica garantida pelo banco. Adaptadores e reconciliação mantêm a correspondência com a origem. `TaskFollower`, eventos e anexos complementam colaboração e histórico.

Fonte: [modelos de trabalho](../work/models.py), [reconciliação](../work/reconciliation.py), [vínculos de planejamento](../work/planning.py).

## Publicação, integração e operação

```mermaid
erDiagram
    Publication ||--o{ PublishedSnapshot : publica
    GLPIConnection ||--o{ ExternalMapping : sincroniza
    GLPIConnection ||--o{ WebhookEvent : recebe
    ImportBatch ||--o{ ImportRow : valida
```

| Entidade | Dados e garantias relevantes |
| --- | --- |
| `Publication` | Recurso e identificador de origem, slug, rascunho e estado editorial. O vínculo com a origem é lógico. |
| `PublishedSnapshot` | Revisão única por publicação, slug, título, payload JSON, checksum, aprovador e datas. Somente retirada é mutável; não há exclusão normal. |
| `ExternalMapping` | Conexão, tipo/ID externo, identificação local, hashes/linhas de base e conflito. Constraints impedem mapeamentos duplicados e múltiplos donos externos do mesmo objeto local nos escopos definidos. |
| `WebhookEvent` | Corpo recebido e estado; entrega única por conexão e `delivery_id`. |
| `BackgroundJob` | Tipo, payload JSON, prioridade, estado, tentativas, trava e chave de idempotência. A chave evita duplicação de enfileiramento; handlers ainda precisam tolerar reexecução. |
| `ImportBatch` / `ImportRow` | Arquivo recebido, validação, linhas normalizadas e resultado; número de linha único por lote. |
| `ExportRequest` | Solicitante, formato, filtros, arquivo gerado, estado e expiração. |
| `AuditEvent` | Ator, ação, objeto, metadados e hashes encadeados; proteção adicional no PostgreSQL. |
| `Notification` | Destinatário, conteúdo, leitura e estado de entrega por e-mail. |

Fontes: [modelos de governança](../governance/models.py), [integrações](../integrations/models.py), [core](../core/models.py). Para trajetórias de leitura e escrita, consulte [Fluxo de dados](fluxo-de-dados.md).
