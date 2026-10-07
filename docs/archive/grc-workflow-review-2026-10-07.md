# Revisão dos workflows GRC — 7 de outubro de 2026

Escopo: workflows de conformidade (programas, baselines, exceções, campanhas, avaliações, evidências, auditorias externas, diligências, achados, relatórios — [compliance.md](../workflows/compliance.md) §8–10) e GRC do lado da governança (registro de riscos, política de risco, encaminhamentos de tratamento, relatórios GRC, documentos orientadores, decisões — [governance.md](../workflows/governance.md) §2–3).

Estado atual: achados corrigidos após o pedido "corrija" — ver [Correções](#correções). A revisão original permanece abaixo como histórico.

Método: leitura de código comparada às regras documentadas e aos testes de integração. Durante a revisão, nenhum teste foi executado e nenhum arquivo de produto foi alterado; o índice preparado foi preservado. Itens marcados **[confirmado]** foram reverificados linha a linha após a revisão inicial; os demais vieram da leitura do código e não foram reproduzidos.

Severidade: **P1** bloqueio sem saída ou quebra de controle; **P2** regra documentada violada ou alerta perdido; **P3** robustez, consistência ou UX.

## Resumo

| ID | Sev. | Área | Achado |
|----|------|------|--------|
| G01 | P1 | Avaliações | Reatribuir o executor após o envio permite autoaprovação (segregação de funções) |
| G02 | P1 | Baselines | Rascunho de unidade fica preso para sempre se a revisão institucional adotada for substituída |
| G03 | P1 | Riscos | Política de risco com vigência futura deixa a instituição sem política vigente |
| G04 | P2 | Baselines | API de adoção aceita revisão institucional não ATIVA |
| G05 | P2 | Achados | Achado externo sem responsável nunca recebe alerta de prazo nem escalonamento |
| G06 | P2 | Achados | Risco vinculado na aprovação da avaliação não notifica o dono nem audita |
| G07 | P2 | Riscos | Gestor não-dono não consegue editar risco aceito (403, edição perdida) |
| G08 | P2 | Relatórios GRC | Relatório em REVIEW sem saída se o revisor perder acesso |
| G09 | P2 | Documentos | Revisor ≠ autor contornável por um terceiro editor |
| G10 | P2 | Campanhas | Alerta de avaliação atrasada depende de `next_due` |
| G11 | P2 | Campanhas | Remoção e ativação de nova revisão não sincronizam `next_due` |
| G12 | P2 | Exceções | Aprovar exceção não retira avaliações abertas de revisões anteriores |
| G13 | P2 | Exceções | Exceções podem ser pedidas/aprovadas em baseline substituída ou programa arquivado |
| G14–G33 | P3 | Diversos | Ver seção P3 |

## P1

### G01 — Autoaprovação via reatribuição do executor [confirmado]

- Local: `compliance/services/workflow.py:306-329` (reatribuição), `:617` (devolução), `:707` (aprovação).
- Problema: `_reassign_assessment` aceita avaliações SUBMITTED. Aprovar e devolver só comparam `actor.pk == assessment.executor_id`, nunca `submitted_by`.
- Cenário: A (executa e revisa no escopo) envia CONFORME numa campanha sem revisor designado; um gestor (ou o próprio A, se também gerir) reatribui o executor para B com justificativa; A aprova o próprio trabalho.
- Correção: rejeitar `actor.pk == assessment.submitted_by_id` em aprovar/devolver e impedir trocar o executor com a avaliação SUBMITTED.

### G02 — Rascunho de baseline de unidade sem saída [confirmado]

- Local: `compliance/services/programs.py:809-817` (`create_next_baseline`), `:624` (`activate_baseline`), `compliance/services/dispositions.py:85-94`.
- Problema: não existe descarte de rascunho (nem view, API ou serviço), `parent_revision` não pode ser alterado, a ativação exige pai ATIVO e só pode haver um DRAFT por programa.
- Cenário A: a unidade cria U2 adotando R1; o programa institucional ativa R2 (R1 → SUPERSEDED); U2 nunca ativa e nenhuma revisão nova pode ser criada.
- Cenário B: disposição REPLAN num programa de unidade desatualizado chama `create_next_baseline(..., parent_revision=current.parent_revision)` — já SUPERSEDED — e cria o rascunho preso.
- Correção: serviço "descartar rascunho" ou permitir reapontar `parent_revision` para `program.parent.current_baseline`; em REPLAN usar a revisão ativa do pai.

### G03 — Política de risco com vigência futura [confirmado]

- Local: `governance/services/risks.py:96-99`, `governance/models/risk.py:197-205`.
- Problema: aprovar uma política marca todas as outras APPROVED como SUPERSEDED imediatamente, mas `RiskPolicy.current()` só retorna políticas com `effective_from <= hoje`. O formulário aceita data futura.
- Cenário: v2 aprovada com início no mês seguinte. Até lá: criação/edição/reavaliação de riscos falha ("no approved and effective risk policy"); `acceptance_valid` fica falso para todo risco aceito e o job diário avisa todos os donos de que a aceitação perdeu validade; escalonamentos param.
- Correção: substituir a política anterior só quando a nova entrar em vigor (ou `current()` cair para a última aprovada já vigente), ou rejeitar `effective_from > hoje` na aprovação.

## P2

### G04 — Adoção via API aceita revisão pai não ATIVA [confirmado]

- Local: `compliance/api.py:268-290`, `compliance/services/programs.py:811-815`.
- Problema: o formulário só oferece revisões ATIVAS (`forms.py:206`), mas o serviço só checa programa e release. `POST /programs/{id}/adopt` com revisão DRAFT/SUPERSEDED leva direto a G02.
- Correção: em `create_next_baseline`, exigir `parent_revision == program.parent.current_baseline`.

### G05 — Achado externo sem responsável não gera alertas [confirmado]

- Local: `compliance/services/workflow.py:1162-1172` (filtro `owner__isnull=False`); escalonamento em `:1202-1216`.
- Problema: o responsável é opcional (modelo, formulário e serializer), mas a consulta de prazos exclui achados sem dono — e com eles o escalonamento à segunda linha.
- Cenário: achado externo registrado sem responsável vence o prazo de resposta sem que ninguém seja avisado.
- Correção: remover o filtro; pular só a notificação ao dono quando nulo e sempre escalonar.

### G06 — Vínculo de risco na aprovação sem notificação nem auditoria [confirmado]

- Local: `compliance/services/workflow.py:758-765`.
- Problema: `finding.risks.set(assessment.risks.all())` contorna `set_finding_risks` (`compliance/services/findings.py:88-98`), que notifica o dono do risco e grava `COMPLIANCE_FINDING_RISKS_LINKED`. Viola "linking notifies the risk owner".
- Correção: usar o mesmo helper nos dois caminhos.

### G07 — Risco aceito não editável por gestor não-dono [confirmado]

- Local: `governance/services/risks.py:180-183`; chamado de `governance/management_views/risks.py:445` e `governance/api.py:2638`.
- Problema: `record_risk_snapshot` levanta `PermissionDenied` sempre que `risk.response == ACCEPT` e o ator não é o dono, mesmo sem mudança na aceitação — contrariando `ensure_risk_treatment_owner` e o teste `test_risk_edit_by_non_owner_cannot_change_treatment`. A view só captura `ValidationError`; o usuário recebe 403 cru.
- Correção: aplicar a regra só quando a decisão derivada for ACCEPTANCE ou os termos da aceitação mudarem.

### G08 — Relatório GRC preso em REVIEW

- Local: `governance/services/grc_reports.py:431-511` (revisor atribuído só em `:440`).
- Problema: não há reatribuição, recolhimento ou devolução por administrador; `review_report` exige o revisor designado com acesso válido.
- Cenário: revisor desativado ou sem escopo central → relatório e tarefa ficam abertos para sempre; a v1 do período não pode ser refeita.
- Correção: `reassign_report` espelhando `reassign_revision` dos documentos orientadores, e/ou recolhimento REVIEW → DRAFT pelo redator.

### G09 — Segregação revisor ≠ autor contornável em documentos orientadores

- Local: `governance/services/guiding_documents.py:238-258`, `:368-373`.
- Problema: qualquer detentor de `GUIDING_DOCUMENTS_MANAGE` edita o rascunho de outro sem registro do editor; envio/aprovação só excluem `created_by` e quem enviou.
- Cenário: A cria; B (gerencia e revisa) reescreve; A envia nomeando B; B aprova conteúdo próprio.
- Correção: registrar editores (ou `updated_by`) na revisão e incluí-los em `exclude_user_ids`.

### G10 — Alerta de avaliação atrasada depende do agendamento

- Local: `compliance/services/workflow.py:1253-1306`.
- Problema: o aviso "Late evaluation" só roda dentro do laço de controles com `next_due <= hoje`. Campanha manual sobre controle sem `next_due` (padrão após a primeira ativação) nunca alerta o executor. O teste existente passa porque agenda antes.
- Correção: consulta própria de avaliações abertas vencidas em campanhas ativas.

### G11 — `next_due` dessincronizado entre revisões

- Local: `compliance/services/workflow.py:392-395` (`_remove`), `compliance/services/programs.py:892`, `activate_baseline`.
- Problema: (a) remover avaliação só move `next_due` na linha da revisão da campanha, não na revisão ativa (a aprovação sincroniza, `workflow.py:793-800`); o agendador recria a avaliação no dia seguinte. (b) O rascunho copia `next_due` na criação; aprovações durante o rascunho não chegam a ele, e a ativação reabre avaliação de controle recém-aprovado.
- Correção: helper único de sincronização usado por aprovação e remoção; recopiar `next_due` da linha ativa na ativação.

### G12 — Aprovar exceção ignora avaliações de revisões anteriores

- Local: `compliance/services/workflow.py:997-1004`.
- Problema: filtra por `program_control` (linha de uma revisão); o resto do código casa "aberto em campanha" por `control_id`.
- Correção: filtrar por programa + `program_control__control_id`.

### G13 — Exceção em baseline substituída ou programa arquivado

- Local: `compliance/services/workflow.py:850-873`, `:962-1000`; `compliance/views.py:1204`.
- Problema: pedir/decidir exceção não verifica estado da baseline nem do programa; a exceção entra na fila global e o job de expiração continua avisando.
- Correção: exigir baseline DRAFT/ACTIVE e programa não ARCHIVED.

## P3

Conformidade — programas e exceções:

- **G14** Job de expiração lê exceções sem `select_for_update` e pode sobrescrever uma revogação concorrente com EXPIRED (`workflow.py:1031-1041`). Usar `.filter(status=APPROVED).update(...)`.
- **G15** Pedidos de exceção duplicados para o mesmo controle permitidos (`workflow.py:865-873`).
- **G16** Vínculos risco↔controle removido são reprocessados a cada nova ativação: nova notificação, `next_review` zerado e novo evento de auditoria (`governance/services/risks.py:339-386`).
- **G17** Erros de validação viram HTTP 500: `DraftRelatedViewSet.perform_update` sem `full_clean` (`api.py:375-384`), `baseline_add_direct` com controle duplicado (`views.py:963-968`), `ProtectedError` ao excluir programa com baselines (`api.py:255`).
- **G18** Rotas `<str:decision>` tratam qualquer valor diferente de `approve` como rejeição/devolução [confirmado] (`urls.py:282, 457, 588, 622, 925, 965`). Os serviços ainda exigem motivo, mas a rota deveria aceitar só `approve|reject|return`.

Conformidade — campanhas e evidências:

- **G19** Corrida entre agendador diário e início manual de campanha: travam linhas diferentes, permitindo o mesmo controle aberto em duas campanhas (`workflow.py:129-166` vs `:1253-1345`).
- **G20** `withdraw` não verifica campanha ativa nem escopo do executor (`workflow.py:652-684`); executor retira avaliação de campanha cancelada.
- **G21** Cancelar campanha não reconcilia tarefas de executor/revisor (até 1 dia visíveis) (`workflow.py:252-291`).
- **G22** `next_due` calculado com a data UTC de `approved_at` (`workflow.py:791, 799`); remoção usa `localdate()`. Usar `timezone.localdate(approved_at)`.
- **G23** Evidência "substitui" pode apontar para rascunho e esconder a original aprovada do reuso permanentemente (`forms.py:687`, `services/evidence.py:306, 352`).
- **G24** Formset de testes sem `edit_only=True` aceita formulários extras forjados → IntegrityError/500 (`forms.py:642`).

Conformidade — auditorias e achados:

- **G25** Troca de responsável do achado via edição (web/API) não notifica nem registra reatribuição (`views.py:3159`, `api.py:1270-1277`).
- **G26** Chaves de deduplicação de alertas de prazo sem o destinatário: novo responsável não recebe o alerta já enviado ao anterior (`workflow.py:1104, 1187, 1237`).
- **G27** Achado pode ser criado durante o encerramento do engajamento (travas em linhas diferentes) (`findings.py:167-175` vs `diligences.py:102-111`).
- **G28** API não encerra engajamento sem relatório: não repassa `justification` [confirmado] (`api.py:908`).
- **G29** Com todas as ações canceladas, a página indica "Verificar a remediação" (`findings.py:805-821`).

Governança:

- **G30** Edição de risco sem `select_for_update`; edições concorrentes podem rotular snapshots contra estado nunca persistido (`management_views/risks.py:443-450`, `api.py:2621-2643`).
- **G31** Ações de mitigação podem ser adicionadas a risco CLOSED (`institutional_risks.py:249-271`).
- **G32** Cancelar ação já concluída grava auditoria de cancelamento falsa (`institutional_risks.py:275-284`).
- **G33** Django admin edita `GovernanceRisk` e `GovernanceDecision` sem os serviços (sem snapshot, sem regras de aceitação, decisão IMPLEMENTED editável) (`governance/admin.py:246-247`). Restrito a `is_staff`; tornar somente leitura.

## Divergências documentação × código

- **Todo achado cria ou vincula risco** (§10): achados nascem com `risk_disposition=PENDING`; o vínculo só é exigido na triagem. `RiskDisposition.NOT_APPLICABLE` existe no modelo e no texto da UI ("justify that none applies"), mas a API o rejeita (`api.py:1260`) e nenhum caminho web o define.
- **Encerramento do engajamento** (§10): o diagrama termina a diligência em "RESPONDED or CLOSED"; o código exige todas CLOSED (`diligences.py:84`).
- **Coordenadores e ações de achado**: `can_handle_finding_action` (`permissions.py:203-208`) exige ser dono da ação ou do achado além de coordenador; a mensagem de erro fala em "responsável ou coordenação".
- **Regras de envio** (§9): o código também exige justificativa para PARCIAL/NÃO CONFORME, evidência não expirada e risco vinculado quando algum teste falha (`workflow.py:517-553`); achado é criado também para qualquer teste falho, inclusive N/A (`:724-727`).
- **Lembrete semanal de procedimento** (§9): só para controles vencidos, sem exceção, sem avaliação aberta e com cobertura de planejamento (`workflow.py:1325-1335`).
- **"Activation leaves next_due unset"** (§9): vale só para a primeira revisão; as seguintes herdam `next_due` (`programs.py:892`).
- **Retirada pelo executor** (SUBMITTED → RETURNED) e a escolha do executor (executor padrão do teste na campanha manual × dono do controle na recorrência) não estão documentadas.
- **Paridade API × web**: a API não tem withdraw, remove, close-with-open-items, reassign nem reuso de evidência; sua aprovação não cria achado com severidade/ação.
- **Herança de baseline** (§8): "inherit an ACTIVE institutional baseline" só é verificado na ativação (G02/G04). Exceções aprovadas não passam para a próxima revisão da unidade e o controle volta às campanhas — não documentado. Arquivar programa institucional não substitui sua revisão ativa nem afeta unidades.
- **Documentos orientadores** (§2): "reviewer must differ from author" só exclui criador e quem enviou (G09). "New revisions preserve objective identities" falha após revogação: sem `current_revision`, o novo rascunho começa vazio (`guiding_documents.py:232`).
- **Relatórios GRC e encaminhamentos de tratamento**: ciclo DRAFT/REVIEW/RETURNED/VALIDATED, correspondência e gate de encaminhamento externo não aparecem em §2–3.

## Verificado sem defeito

- Exceções nunca suspendem MCR (modelo, decisão, campanhas, painel, relatórios); solicitante ≠ decisor.
- Um DRAFT por programa (com trava de linha, sem constraint no banco); mesma release SCF para baselines de unidade; baselines ativadas imutáveis; ativação atômica com revalidação de pré-requisitos.
- Auditores (terceira linha) só leem/exportam; toda mutação exige `COMPLIANCE_PROGRAMS_MANAGE` ou capacidade equivalente.
- Submit/return/approve/remove/close/reassign travam avaliação e campanha; testes, evidências e riscos congelados após envio.
- Reuso de evidência mantém arquivo e hash, restrito ao programa; validação de upload (assinatura, tamanho, PDF/Office sem conteúdo ativo; PDFs ≤ 20 MiB).
- Estado de verificação do achado segue o documentado; relatórios assíncronos, imutáveis quando READY, FAILED em erro.
- Prorrogações de prazo: uma pendente por achado/tipo e por diligência (constraint); resposta não é aprovada por quem a preparou.
- Regras de aceitação de risco em `GovernanceRiskAssessment.clean`; histórico de avaliação, encaminhamentos, relatórios e correspondência imutáveis em `save()`.
- Documentos orientadores: conteúdo congelado e conferido por hash na aprovação; só o revisor designado decide; revogação retira snapshots públicos.
- Jobs diários deduplicados por situação; escalonamento de riscos só para revisores globais.

## Fora do escopo desta rodada

- "Riscos materiais do planejamento devem vincular ao registro central" (serviços de planejamento).
- Nenhuma reprodução automatizada; as correções devem vir acompanhadas de teste focado por achado.

## Correções

Todas as correções ficaram fora do índice (não preparadas). Nenhuma migration.

| ID | Resultado | Onde | Teste |
|----|-----------|------|-------|
| G01 | Aprovar/devolver rejeitam também `submitted_by`; revisor não pode ser reatribuído a quem enviou; botão de revisão segue a mesma regra | `compliance/services/workflow.py`, `compliance/views.py` | `test_submitter_cannot_review_after_the_executor_is_reassigned` |
| G02 | Novo `discard_baseline` (DRAFT → SUPERSEDED sem ativação, auditado; recusa com exceções pendentes), com botão "Discard draft", rota web e `POST /baselines/{id}/discard/`; REPLAN adota a revisão institucional vigente | `compliance/services/programs.py`, `dispositions.py`, views/urls/api, `baseline_detail.html` | `test_unit_draft_stranded_by_a_replaced_parent_can_be_discarded` |
| G03 | Política com vigência futura não substitui a vigente até entrar em vigor | `governance/services/risks.py` | `test_future_risk_policy_keeps_the_one_in_effect_until_it_starts` |
| G04 | `create_next_baseline` exige a revisão atual do programa pai | `compliance/services/programs.py` | mesmo teste de G02 |
| G05 | Prazo de resposta sem filtro de responsável; escalonamento sempre ocorre | `compliance/services/workflow.py` | `test_overdue_response_of_a_finding_without_owner_escalates_to_the_second_line` |
| G06 | `link_finding_risks` compartilhado por triagem e aprovação (auditoria + notificação) | `compliance/services/findings.py`, `workflow.py` | asserção em `test_mcr_admission_is_atomic_and_idempotent` |
| G07 | Regra de dono só para concessão/alteração de aceitação; erro de formulário em vez de 403 | `governance/services/risks.py` | `test_non_owner_edits_an_accepted_risk_without_touching_the_acceptance` |
| G08 | `reassign_report` (redator ou capacidade `reassign`), ação web e formulário | `governance/services/grc_reports.py`, `grc_views.py`, `grc_models.py`, `report_detail.html` | `test_report_in_review_is_reassigned_when_the_reviewer_leaves` |
| G09 | Edições registram `WORKFLOW_EDIT`; editores excluídos de revisar | `governance/services/guiding_documents.py` | `test_who_edited_a_draft_cannot_review_it` |
| G10 | Alerta de atraso em consulta própria, independente de `next_due` | `compliance/services/workflow.py` | `test_manual_campaign_overdue_alert_does_not_depend_on_the_schedule` |
| G11 | `_advance_next_due` move a linha avaliada e as linhas ativa/rascunho do mesmo controle (aprovação e remoção) | `compliance/services/workflow.py` | coberto pelos módulos existentes |
| G12 | Aprovação de exceção remove avaliações abertas do controle em qualquer revisão do programa | `compliance/services/workflow.py` | — |
| G13 | Pedido e aprovação exigem baseline DRAFT/ACTIVE e programa não arquivado | `compliance/services/workflow.py` | mesmo teste de G02 |
| G14 | Expiração por update condicional | `compliance/services/workflow.py` | — |
| G15 | Um pedido pendente ou exceção vigente por controle | `compliance/services/workflow.py` | `test_exception_requests_are_not_duplicated_and_cancel_closes_tasks` |
| G16 | Vínculo com controle removido sinalizado uma única vez | `governance/services/risks.py` | — |
| G17 | Parcial: o update de controle direto via API agora valida (400 em vez de IntegrityError). Os outros dois casos eram falsos positivos — `ValidationErrorMiddleware` e o handler da API já convertem em mensagem/409 | `compliance/api.py` | testes existentes |
| G18 | Conversores `review_decision` (approve\|return) e `verdict` (approve\|reject) nas seis rotas | `compliance/urls.py` | — |
| G19 | Agendador trava os programas antes da checagem "já aberto" | `compliance/services/workflow.py` | — |
| G20 | `withdraw` exige campanha ativa e escopo de execução | `compliance/services/workflow.py` | — |
| G21 | Cancelar campanha reconcilia tarefas | `compliance/services/workflow.py` | teste de G15 |
| G22 | `next_due` a partir de `localdate(approved_at)` | `compliance/services/workflow.py` | — |
| G23 | "Substitui" só aceita evidência aprovada; só sucessor aprovado retira a original do reuso | `compliance/forms.py`, `services/evidence.py` | módulo de reuso existente |
| G24 | Formset `edit_only=True` | `compliance/forms.py` | — |
| G25 | Troca de responsável por edição (web/API) notifica e registra `REASSIGN` | `compliance/services/findings.py`, views, api | — |
| G26 | Chaves de alerta de prazo incluem o destinatário | `compliance/services/workflow.py` | teste existente ajustado |
| G27 | Criação de achado externo trava o engajamento | `compliance/services/findings.py` | — |
| G28 | API de encerramento repassa `justification` | `compliance/api.py` | — |
| G29 | Ações canceladas não contam para "verificar remediação" | `compliance/services/findings.py` | — |
| G30 | Edição de risco (web/API) com `select_for_update` | `governance/management_views/risks.py`, `governance/api.py` | — |
| G31/G32 | Mitigação rejeitada em risco CLOSED; cancelar ação terminada é recusado | `governance/services/institutional_risks.py` | `test_risk_closure_ignores_cancelled_treatment_tasks` |
| G33 | Admin de `GovernanceRisk`/`GovernanceDecision` somente leitura | `governance/admin.py` | `test_admin_only_inspects_service_managed_governance_records` |

Documentação: [compliance.md](../workflows/compliance.md) atualizado (descarte de rascunho, segregação com quem enviou, regras de envio, `next_due`, lembrete semanal, encerramento do engajamento, exceções). O texto "Link the exposed risks or justify that none applies" passou a "Link the exposed risks in the central risk register". Novas mensagens traduzidas em pt_BR e es; catálogos recompilados.

Pendências conhecidas:

- G08: sem endpoint REST para reatribuir relatório GRC.
- G09: edições de temas/objetivos/metas de planos institucionais (formulários próprios) ainda não contam como edição da revisão; os seletores de revisor ainda listam editores (o serviço os recusa).
- G03: a política anterior fica APPROVED (não SUPERSEDED) depois que a futura entra em vigor, até a próxima aprovação; `current()` não é afetado.
- Divergências não tratadas: mensagem de `can_handle_finding_action` (coordenador sem ser dono), ciclo de relatórios GRC/encaminhamentos ausente de [governance.md](../workflows/governance.md), paridade da API de campanhas.

Verificação: 326 testes dos módulos de conformidade, GRC, riscos, documentos orientadores, permissões, catálogos de idioma e arquitetura passaram. Referências de processo regravadas: compliance-baseline, control-assessment, control-exception, finding-response, finding-dispositions, risk-assessment, risk-treatment, guiding-documents, compliance-reports. O teste de deriva ainda acusa `contract-renewal`, vindo do commit 42c6a755 (fora deste escopo).
