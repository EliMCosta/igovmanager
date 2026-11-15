# Avaliação de Aderência e Melhorias — Gestão de Conformidade de TI (`igovmanager`)

- **Data:** 2026-11-13
- **Referência analisada:** [Avaliar-Controle-de-TI-apresentacao.html](file:///home/eli/Documentos/Terracap/MetasGD2026/01-Apresentacao/Avaliar-Controle-de-TI-apresentacao.html) (*Avaliar Controle de TI · COTIN · Metas 2026*)
- **Escopo técnico:** módulos `compliance`, `governance` e `core` de `/home/eli/Documentos/igovmanager`

---

## 1. Resumo Executivo

**Sim — o processo apresentado pode ser executado hoje com o apoio do `igovmanager`.** A modelagem do módulo de conformidade cobre nativamente o catálogo SCF `2026.3`, programas e baselines revisáveis, matriz RASCI, procedimentos de teste revisados por segunda pessoa, campanhas de avaliação, os quatro métodos de coleta, avaliação por objetivo SCF, revisão independente de 2ª linha, geração automática de achados, disposição (`Corrigir`, `Replanejar`, `Manter`), planos de ação, verificação por reavaliação e trilha de auditoria.

Para operar a **1ª campanha de 2026 da COTIN** com segurança, contudo, é necessário observar:
1. **Parametrizações operacionais imediatas (sem alterar código)** relacionadas ao escopo organizacional do programa, à alocação de revisores entre divisões e ao vínculo prévio com o Planejamento (PDCA).
2. **Lacunas pontuais de código** caso se deseje aderência estrita a regras específicas citadas na apresentação (como prorrogação formal de prazo de avaliações em andamento, conversão automática e irrestrita de todo achado em risco corporativo `RISCOS-TI` e definição de revisores distintos por controle já na abertura da campanha).

---

## 2. O que o Sistema Já Atende Nativamente

### 2.1. Catálogo SCF `2026.3` e Baseline de 10 Controles
Todos os 10 controles previstos na apresentação constam na carga embutida do SCF `2026.3` ([0008_seed_builtin_scf_2026_3.py](file:///home/eli/Documentos/igovmanager/compliance/migrations/0008_seed_builtin_scf_2026_3.py)):

| Código | Cadência padrão SCF | Entregáveis ERL no catálogo | Nº de Objetivos SCF |
| :--- | :--- | :--- | :---: |
| `IAC-10` | `QUARTERLY` | `E-IAC-03` | 2 |
| `IAC-30` | `ANNUAL` | `E-IAC-02` | 8 |
| `IAC-25` | `ANNUAL` | *(sem ERL vinculada no catálogo)* | 11 |
| `IAC-23` | `ANNUAL` | `E-HRS-22` | 1 |
| `VPM-02` | `ANNUAL` | `E-VPM-01` | 21 |
| `VPM-12` | `SEMIANNUAL` | `E-VPM-11` | 24 |
| `TDA-05` | `ANNUAL` | `E-TDA-01` | 16 |
| `TPM-14` | `ANNUAL` | `E-TPM-01`, `E-TPM-06`, `E-TPM-07` | 5 |
| `TPM-15` | `SEMIANNUAL` | `E-TPM-03` | 5 |
| `PES-22` | `ANNUAL` | `E-PES-13` | 3 |
| **Total** | — | — | **96** |

### 2.2. Cobertura ponta a ponta das etapas do processo
- **Programa, Baseline e RASCI:** estrutura `ComplianceProgram` → `BaselineRevision` → `ProgramControl` ([compliance/models.py](file:///home/eli/Documentos/igovmanager/compliance/models.py)). A ativação da baseline valida responsável (`owner`), papéis RASCI (`R` e exatamente um `A`), maturidade-alvo (`0–5`) e periodicidade definida ([programs.py](file:///home/eli/Documentos/igovmanager/compliance/services/programs.py#L655-L711)).
- **Procedimentos de teste com segregação:** rascunho e aprovação de `ControlTestRevision` exigindo revisor distinto do autor ([review_models.py](file:///home/eli/Documentos/igovmanager/compliance/review_models.py#L12-L27), [procedures.py](file:///home/eli/Documentos/igovmanager/compliance/services/procedures.py)).
- **Execução da avaliação (1ª linha):** abertura de campanha (`start_campaign`) gerando uma `ControlAssessment` por controle aplicável ([workflow.py](file:///home/eli/Documentos/igovmanager/compliance/services/workflow.py)), com suporte aos 4 métodos:
  - exame documental (`examination_notes`);
  - entrevista (`interview_notes`);
  - execução de testes planejados (`TestExecution`: aprovado, reprovado ou pulado com justificativa);
  - evidências (`EvidenceArtifact`: arquivos até 20 MB em `.pdf`, `.png`, `.jpg`, `.jpeg`, `.txt`, `.csv`, `.xlsx`, `.docx` ou links externos, hash SHA-256, validade e vínculo opcional com `erl_code`) ([evidence.py](file:///home/eli/Documentos/igovmanager/compliance/services/evidence.py)).
- **Julgamento por objetivo SCF e conclusão:** avaliação individual dos objetivos (`MET`, `NOT_MET`, `NOT_APPLICABLE`), maturidade atingida (`0–5`) e resultado geral (`CONFORMS`, `PARTIAL`, `NONCONFORMING`, `NOT_APPLICABLE`). O sistema impede marcar `CONFORMS` se houver objetivo `NOT_MET` ou teste reprovado, dispensa objetivos/testes quando o controle inteiro é `NOT_APPLICABLE` e exige `NOT_APPLICABLE` quando nenhum objetivo se aplica ([assessment_objectives.py](file:///home/eli/Documentos/igovmanager/compliance/services/assessment_objectives.py#L31-L89), [workflow.py](file:///home/eli/Documentos/igovmanager/compliance/services/workflow.py#L606-L683)).
- **Revisão independente (2ª linha) e gestão da campanha:** aprovação, devolução apontando seção e motivo (`return_assessment`), retirada pelo executor com motivo (`withdraw_assessment`), reatribuição e remoção de avaliação da campanha com motivo (`remove_assessment`) ([workflow.py](file:///home/eli/Documentos/igovmanager/compliance/services/workflow.py)).
- **Achados, disposição, plano de ação e verificação:** criação automática de `ComplianceFinding` na aprovação de avaliações com deficiência ([workflow.py](file:///home/eli/Documentos/igovmanager/compliance/services/workflow.py#L1033-L1089)), decisão formal de disposição (`CORRECT`, `REPLAN`, `KEEP`) ([dispositions.py](file:///home/eli/Documentos/igovmanager/compliance/services/dispositions.py)), ações corretivas com evidência (`FindingAction`), prorrogação formal do prazo do achado (`FindingDeadlineExtension`) ([findings.py](file:///home/eli/Documentos/igovmanager/compliance/services/findings.py)) e encerramento condicionado a nova avaliação aprovada como `CONFORMS` ([followup.py](file:///home/eli/Documentos/igovmanager/compliance/services/followup.py)).
- **Auditoria interna, painel e relatórios:** perfil de leitura independente via `COMPLIANCE_ASSURANCE_READ` ([core/models.py](file:///home/eli/Documentos/igovmanager/core/models.py#L234)), painel de cobertura e postura de conformidade ([dashboard.py](file:///home/eli/Documentos/igovmanager/compliance/services/dashboard.py#L351-L437)) e relatórios consolidados em PDF/CSV com manifesto de evidências ([reports.py](file:///home/eli/Documentos/igovmanager/compliance/services/reports.py#L42-L190)).

---

## 3. Ajustes Operacionais / de Configuração (Sem Alterar Código)

1. **Hierarquia de programa e permissões entre `COTIN` e divisões (`DIRAU`, `DISID`, `DISEG`, `DIGTI`):**
   - Um programa vinculado a uma unidade (`unit != None`) exige obrigatoriamente um programa pai institucional (`unit=None`) ([compliance/models.py](file:///home/eli/Documentos/igovmanager/compliance/models.py#L461-L471)).
   - Permissões de escrita, execução e revisão **não herdam** da unidade superior para unidades subordinadas — apenas leitura (`read`) desce na árvore organizacional ([core/permissions.py](file:///home/eli/Documentos/igovmanager/core/permissions.py#L417-L435); [compliance/forms.py](file:///home/eli/Documentos/igovmanager/compliance/forms.py#L66-L70)).
   - **Configuração recomendada hoje:** operar em um programa institucional (`unit=None`) — ou em um programa na `COTIN` subordinado a um programa institucional — concedendo aos executores e revisores das quatro divisões as permissões granulares correspondentes (`compliance.programs.execute`, `compliance.programs.review`, etc., conforme [core/access_control.py](file:///home/eli/Documentos/igovmanager/core/access_control.py#L26-L39)) diretamente no escopo do programa.
2. **Alocação de revisores entre `DISEG` e `DIGTI`:**
   - Na abertura da campanha (`start_campaign`), só é possível indicar **um único revisor** para toda a campanha ou deixar em fila aberta (`reviewer=None`) ([workflow.py](file:///home/eli/Documentos/igovmanager/compliance/services/workflow.py#L228-L252)).
   - Caso um usuário seja revisor nomeado em qualquer avaliação da campanha, `_reassign_assessment` impede que ele seja executor de qualquer outro controle na mesma campanha ([workflow.py](file:///home/eli/Documentos/igovmanager/compliance/services/workflow.py#L369-L383)).
   - **Configuração recomendada hoje:** designar pessoas distintas para executar e revisar controles dentro de `DISEG`/`DIGTI`, ou abrir a campanha com `reviewer=None` (fila aberta de 2ª linha, na qual o impedimento vale apenas para o executor/submissor daquela própria avaliação, conforme [permissions.py](file:///home/eli/Documentos/igovmanager/compliance/permissions.py#L277-L287) e [workflow.py](file:///home/eli/Documentos/igovmanager/compliance/services/workflow.py#L904)).
3. **Vínculo prévio com o Planejamento (PDCA):**
   - Quando o módulo de planejamento está ativo, `activate_baseline` e `start_campaign` exigem cobertura em ação de planejamento aprovada (`require_baseline`) ([pdca.py](file:///home/eli/Documentos/igovmanager/governance/services/pdca.py); [programs.py](file:///home/eli/Documentos/igovmanager/compliance/services/programs.py#L711); [workflow.py](file:///home/eli/Documentos/igovmanager/compliance/services/workflow.py#L184)). É preciso registrar esse vínculo antes de ativar a baseline.
4. **Descrição de amostra nos testes:**
   - Como `ControlTest` possui os campos `name`, `objective`, `procedure` e `expected_result` ([compliance/models.py](file:///home/eli/Documentos/igovmanager/compliance/models.py#L1169-L1197)), o critério de amostragem deve ser documentado no corpo de `procedure`.
5. **Controles sem código ERL no catálogo (`IAC-25`):**
   - Anexar a evidência normalmente deixando `erl_code` sem seleção específica, pois o campo é opcional.

---

## 4. Entendendo o Fluxo entre Testes, Conclusão, Achados e Riscos

### 4.1. Como um controle pode ser `Parcial` ou `Não conforme` sem nenhum teste reprovado?
Na metodologia SCF implementada no sistema, **teste é apenas um dos quatro instrumentos de verificação** (ao lado de exame documental, entrevista e evidências). Mesmo sem nenhum teste reprovado, o controle pode — e em certos casos deve — ser concluído como `Parcialmente conforme` ou `Não conforme` quando:

1. **Exame documental ou entrevista revela falha:** o teste prático em uma amostra passou, mas a norma está desatualizada, falta formalização do processo ou a entrevista mostra que a rotina não cobre todos os ambientes.
2. **Algum Objetivo SCF não foi atendido (`NOT_MET`):** cada controle possui múltiplos objetivos específicos. Se qualquer objetivo for avaliado como `NOT_MET` (sustentado por exame ou entrevista), o sistema **bloqueia** a conclusão `CONFORMS` ([assessment_objectives.py](file:///home/eli/Documentos/igovmanager/compliance/services/assessment_objectives.py#L53-L56)).
3. **Avaliação executada sem testes (ou com testes pulados):** o sistema aceita submissão sustentada por exame ou entrevista quando não há testes executados ([workflow.py](file:///home/eli/Documentos/igovmanager/compliance/services/workflow.py#L611-L622), [L654-L660](file:///home/eli/Documentos/igovmanager/compliance/services/workflow.py#L654-L660)).
4. **Julgamento técnico do avaliador:** o sistema impede marcar `Conforme` se houver teste reprovado, mas permite concluir `Parcial` ou `Não conforme` mediante justificativa da deficiência observada ([workflow.py](file:///home/eli/Documentos/igovmanager/compliance/services/workflow.py#L643-L668)).

### 4.2. Por que isso afeta a regra *"Todo achado vira risco de TI e vai para a gestão de riscos"*?
Hoje existem duas diferenças entre essa diretriz da apresentação e o comportamento automático do código:

1. **Obrigatoriedade de risco na submissão:** o sistema só obriga o executor a vincular um risco antes de enviar a avaliação quando há **teste reprovado (`FAIL`)** ([workflow.py](file:///home/eli/Documentos/igovmanager/compliance/services/workflow.py#L674-L682)). Se a conclusão for `PARTIAL` ou `NONCONFORMING` sem teste reprovado, a avaliação é aprovada e gera o `ComplianceFinding`, porém **sem risco vinculado inicialmente** (`risk_disposition = PENDING`).
2. **Entrada automática na carteira corporativa `RISCOS-TI`:** ao vincular um risco departamental a um achado, a função `institutionalize()` só o promove automaticamente ao programa `RISCOS-TI` quando o controle avaliado tem classificação **`MCR`** (requisito mínimo obrigatório oriundo de normativo/lei/contrato aprovado) ([institutional_risks.py](file:///home/eli/Documentos/igovmanager/governance/services/institutional_risks.py#L178-L205)). Controles incluídos diretamente na baseline entram como `DSR` ([programs.py](file:///home/eli/Documentos/igovmanager/compliance/services/programs.py#L185)), de modo que seus riscos não sobem sozinhos para `RISCOS-TI` sem promoção manual por gestor com `GOVERNANCE_MANAGE` ([risks.py](file:///home/eli/Documentos/igovmanager/governance/services/risks.py#L47-L70)) ou vínculo normativo `MCR`.

---

## 5. Sugestões de Melhoria para a Gestão de Conformidade

### 5.1. Evoluções recomendadas no sistema (`igovmanager`)

| Prioridade | Melhoria proposta | Problema que resolve / Referência no código |
| :---: | :--- | :--- |
| **Alta** | **Fechar a integração Achado ↔ Risco** | Exigir vínculo (ou triagem obrigatória) de risco em qualquer resultado `PARTIAL`/`NONCONFORMING` ([workflow.py](file:///home/eli/Documentos/igovmanager/compliance/services/workflow.py#L674-L682)) e permitir configurar no programa a promoção automática de achados `DSR` para `RISCOS-TI` ([institutional_risks.py](file:///home/eli/Documentos/igovmanager/governance/services/institutional_risks.py#L189-L205)). |
| **Alta** | **Revisor padrão por controle e segregação por controle** | Permitir definir o revisor no `ProgramControl` e restringir o impedimento de revisão ao próprio controle avaliado (e não à campanha inteira em [workflow.py](file:///home/eli/Documentos/igovmanager/compliance/services/workflow.py#L228-L252), [L369-L383](file:///home/eli/Documentos/igovmanager/compliance/services/workflow.py#L369-L383)), viabilizando revisão cruzada nativa entre `DISEG` e `DIGTI`. |
| **Média** | **Delegação de controles para unidades filhas** | Permitir associar uma unidade organizacional executora ao `ProgramControl`, aceitando servidores com `compliance.programs.execute` em sua própria divisão sem exigir permissão no nível da coordenação ([core/permissions.py](file:///home/eli/Documentos/igovmanager/core/permissions.py#L424-L435), [compliance/forms.py](file:///home/eli/Documentos/igovmanager/compliance/forms.py#L66-L70)). |
| **Média** | **Produtividade em controles SCF extensos (*carry-forward* e lote)** | Adicionar opção de importar como rascunho o preenchimento da última avaliação aprovada, vincular métodos/testes a múltiplos objetivos SCF em lote ([compliance/forms.py](file:///home/eli/Documentos/igovmanager/compliance/forms.py#L718-L765)) e pesquisar/filtrar na biblioteca de evidências reutilizáveis além do limite fixo de 20 itens ([evidence.py](file:///home/eli/Documentos/igovmanager/compliance/services/evidence.py#L291-L324)). |
| **Média** | **Prorrogação de prazo de avaliação e alertas preventivos** | Criar fluxo auditado para prorrogar prazo de `ControlAssessment`/`AssessmentCampaign` (como já existe em `FindingDeadlineExtension`) e ampliar `schedule_compliance_work` ([workflow.py](file:///home/eli/Documentos/igovmanager/compliance/services/workflow.py#L1742-L1805)) com avisos prévios (`7/3/1` dias), cobrança de fila parada em revisão (`SUBMITTED`) e alerta de evidências próximas de `valid_until`. |
| **Baixa** | **Amostragem estruturada nos testes** | Adicionar campos específicos de população/critério de amostra em `ControlTest` ([compliance/models.py](file:///home/eli/Documentos/igovmanager/compliance/models.py#L1169-L1197)) e amostra inspecionada em `TestExecution`. |

### 5.2. Recomendações de processo e governança (independentes de código)

1. **Escalonar a campanha pelo volume real de objetivos SCF (e não só pelo número de controles):**
   - Os 10 controles da meta somam **96 objetivos SCF**, mas apenas 3 controles (`VPM-12` com 24, `VPM-02` com 21 e `TDA-05` com 16) concentram **61 objetivos (~63,5% do esforço analítico)**. Conceder o mesmo prazo linear para todos tende a gerar gargalo na reta final.
2. **Executar um piloto curto com 2 controles antes da abertura completa:**
   - Rodar primeiro um controle enxuto (`IAC-23`, 1 objetivo, ou `IAC-10`, 2 objetivos) e um intermediário (`TPM-14`, 5 objetivos) para calibrar o padrão de evidência e de justificativa entre 1ª linha e 2ª linha antes de iniciar `VPM-02` e `VPM-12`.
3. **Publicar uma régua prática de 1 página para executores e revisores:**
   - Alinhar previamente exemplos concretos do que caracteriza `Conforme`, `Parcialmente conforme` e `Não conforme`, bem como os níveis de maturidade `0–5` e quando usar `Não se aplica ao objetivo`, reduzindo retrabalho e devoluções na 2ª linha.
4. **Definir alçada formal para a disposição `Manter` (aceite de risco):**
   - Estabelecer quem pode aprovar a manutenção de um controle deficiente sem plano de ação corretiva, garantindo alinhamento entre o dono do controle, a `DISEG` e a `DIGER`.
