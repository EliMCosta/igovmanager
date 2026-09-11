from __future__ import annotations

from itertools import groupby
from uuid import UUID

from django import forms
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.forms.models import ModelChoiceIterator
from django.urls import reverse

from compliance.models import ProgramControl
from core.models import (
    CONFIGURATION_CAPABILITIES,
    AccessRole,
    Capability,
    CapabilityCategory,
    OrganizationUnit,
    Role,
    RoleAssignment,
    SegregationRule,
    UserIdentity,
)
from core.permissions import missing_read_capabilities
from governance.models import (
    Application,
    ChangeAssessment,
    ConfigurationItem,
    ContinuityExercise,
    ContinuityPlan,
    Contract,
    ContractAssignment,
    ContractInstrument,
    ContractObligation,
    ContractPerformanceReview,
    ExerciseOutcome,
    FinancialEntry,
    GovernanceBody,
    GovernanceDecision,
    GovernanceRisk,
    GovernanceSettings,
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentSourceKind,
    ICTObjectiveAlignment,
    ICTPlanRevision,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    IndicatorMeasurement,
    InstitutionalIndicatorTarget,
    InstitutionalObjective,
    InstitutionalObjectiveVersion,
    InstitutionalPage,
    InstitutionalTheme,
    ITProcess,
    PerformanceIndicator,
    PlanningActionUpdate,
    PlanningArtifactKind,
    PlanningBudgetExecution,
    PlanningCycle,
    PlanningDecisionOutcome,
    PlanningFoundationRevision,
    PlanningGuidingDocument,
    PlanningIndicatorCommitment,
    PlanningNeed,
    PlanningNeedAlignment,
    PlanningNeedCampaign,
    PlanningObjectiveUpdate,
    PlanningRiskUpdate,
    PlanningTeamMember,
    Product,
    Publication,
    ReferenceValue,
    RiskPolicy,
    Service,
    Supplier,
    SupplierEvaluation,
    TopologyEdge,
    TopologyNode,
)
from governance.services.topology import process_services, set_process_services
from integrations.models import GLPIConnection


def _user_acts_in_unit(user, unit) -> bool:
    scope = Q(unit__isnull=True)
    if unit is not None:
        scope |= Q(unit=unit)
    return RoleAssignment.objects.filter(scope, user=user, role__active=True).exists()


FIELD_LABELS = {
    "theme": "Tema estratégico",
    "acceptance_criteria": "Critérios de aceite",
    "baseline_progress_percent": "Progresso inicial (%)",
    "baseline_status": "Situação inicial",
    "baseline_value": "Valor de referência",
    "competency_gap": "Necessidade de capacitação ou pessoal",
    "document_revision": "Revisão do documento institucional",
    "estimated_cost": "Custo estimado",
    "estimated_people": "Quantidade estimada de pessoas",
    "funding_source": "Fonte de recursos",
    "goal": "Meta",
    "linked_risk": "Risco corporativo relacionado",
    "need": "Necessidade",
    "planned_amount": "Valor previsto",
    "planned_response": "Resposta planejada",
    "reason": "Justificativa",
    "state": "Situação",
    "strategic_objective": "Objetivo estratégico de TIC",
    "template_section": "Seção do modelo",
    "treatment": "Tratamento do risco",
    "linked_indicators": "Indicadores relacionados",
    "indicator_commitments": "Metas dos indicadores",
    "needs": "Necessidades atendidas",
    "governance_risks": "Riscos corporativos relacionados",
    "achieved_rpo_hours": "RPO alcançado (horas)",
    "achieved_rto_hours": "RTO alcançado (horas)",
    "action_due": "Prazo das ações",
    "action_responsible": "Responsável pela conclusão",
    "action_completion_notes": "Observação da conclusão",
    "action_evidence_url": "Endereço da evidência",
    "action_plan": "Plano de melhoria",
    "activation_criteria": "Critérios de ativação",
    "active": "Ativo",
    "actual_value": "Valor apurado",
    "amount": "Valor",
    "api_version": "Versão da API",
    "app_token": "Token da aplicação",
    "audience": "Público-alvo",
    "availability_target": "Meta de disponibilidade (%)",
    "base_url": "Endereço-base do GLPI",
    "body": "Conteúdo",
    "business_capability": "Capacidade de negócio",
    "calculation_method": "Método de cálculo",
    "category": "Categoria",
    "change_type": "Tipo de mudança",
    "client_id": "Identificador do cliente OAuth",
    "client_secret": "Segredo do cliente OAuth",
    "closed_at": "Data de encerramento",
    "cnpj": "CNPJ",
    "code": "Código",
    "communication_plan": "Plano de comunicação",
    "compliance_score": "Conformidade (1–5)",
    "contract": "Contrato",
    "contracts": "Contratos",
    "corrective_actions": "Ações corretivas",
    "criticality": "Criticidade",
    "decided_on": "Data da decisão",
    "decision": "Decisão",
    "decision_body": "Instância decisória",
    "deduction_amount": "Valor da glosa",
    "deduction_rule": "Regra de glosa",
    "dependencies": "Dependências críticas",
    "description": "Descrição",
    "direction": "Direção da meta",
    "document_url": "Endereço do documento",
    "due_date": "Prazo",
    "email": "E-mail",
    "enabled": "Ativa",
    "end_date": "Data final",
    "entry_type": "Tipo de lançamento",
    "escalation_contact": "Contato de escalonamento",
    "evaluator": "Avaliador",
    "evidence_url": "Endereço da evidência",
    "exercise_type": "Tipo de exercício",
    "external_reference": "Referência da mudança",
    "file": "Arquivo CSV",
    "findings": "Achados",
    "first_name": "Nome",
    "fiscal_year": "Exercício financeiro",
    "frequency": "Periodicidade",
    "glpi_url": "Endereço no GLPI",
    "gross_amount": "Valor bruto do período",
    "identifier": "Identificador",
    "impact": "Impacto inerente (1–5)",
    "implementation_notes": "Revisão pós-implementação",
    "inputs": "Entradas",
    "instrument_type": "Tipo de instrumento",
    "is_active": "Ativo",
    "kind": "Lista",
    "label": "Rótulo",
    "last_name": "Sobrenome",
    "last_review": "Última revisão",
    "led_by": "Responsável pelo exercício",
    "legal_name": "Razão social",
    "lifecycle": "Ciclo de vida",
    "likelihood": "Probabilidade (1–5)",
    "measurements": "Medições aprovadas",
    "management_level": "Nível de gestão",
    "name": "Nome",
    "nature": "Natureza",
    "mandate": "Mandato e autoridade",
    "navigation_order": "Ordem de navegação",
    "next_review": "Próxima revisão",
    "notes": "Observações",
    "number": "Número",
    "oauth_password": "Senha OAuth",
    "oauth_username": "Usuário OAuth",
    "object": "Objeto do contrato",
    "objective": "Objetivo",
    "occurred_on": "Data de ocorrência",
    "outcome": "Resultado",
    "outputs": "Saídas",
    "owner": "Responsável",
    "approval_body": "Instância aprovadora",
    "catalog_release": "Versão do catálogo SCF",
    "effective_from": "Início da vigência",
    "effective_to": "Término da vigência",
    "issuer": "Emissor",
    "jurisdiction": "Jurisdição",
    "source_kind": "Fonte oficial",
    "visibility": "Visibilidade",
    "parent": "Unidade superior",
    "payment_process": "Processo de pagamento",
    "penalty_terms": "Penalidades",
    "period_end": "Fim do período",
    "period_start": "Início do período",
    "periodicity": "Periodicidade",
    "phase": "Fase",
    "planned_end": "Fim planejado",
    "planned_start": "Início planejado",
    "probability": "Probabilidade inerente (1–5)",
    "process": "Processo",
    "process_reference": "Referência do processo",
    "processes": "Processos",
    "procurement_process": "Processo de contratação",
    "progress_percent": "Progresso (%)",
    "purpose": "Finalidade",
    "quality_score": "Qualidade (1–5)",
    "rationale": "Justificativa",
    "recommendation": "Recomendação de aceite",
    "recovery_procedure": "Procedimento de recuperação",
    "reference": "Referência",
    "reference_month": "Mês de referência",
    "registration": "Matrícula",
    "relation": "Relação",
    "renewal_started_at": "Início da renovação",
    "request_instructions": "Instruções para solicitação",
    "request_url": "Endereço para solicitação",
    "requester": "Solicitante",
    "residual_impact": "Impacto residual (1–5)",
    "residual_probability": "Probabilidade residual (1–5)",
    "response": "Resposta ao risco",
    "role": "Papel",
    "rpo_hours": "RPO (horas)",
    "rto_hours": "RTO (horas)",
    "scheduled_for": "Data planejada",
    "sei_url": "Endereço no SEI",
    "sequence": "Sequência",
    "service": "Serviço",
    "service_contact": "Contato de atendimento",
    "service_hours": "Horário de atendimento",
    "service_type": "Tipo de serviço",
    "services": "Serviços",
    "products": "Produtos",
    "applications": "Aplicações",
    "configuration_items": "Itens de configuração",
    "product": "Produto",
    "application": "Aplicação",
    "configuration_item": "Item de configuração",
    "signed_at": "Data de assinatura",
    "slug": "Identificador da URL",
    "sort_order": "Ordem de exibição",
    "source": "Origem",
    "source_reference": "Referência da fonte",
    "start_date": "Data inicial",
    "status": "Situação",
    "strategy": "Estratégia",
    "summary": "Resumo",
    "supplier": "Fornecedor",
    "support_contact": "Contato de suporte",
    "support_score": "Suporte (1–5)",
    "sync_interval_minutes": "Intervalo de sincronização (minutos)",
    "target": "Destino",
    "target_date": "Data-alvo",
    "target_description": "Resultado esperado",
    "target_nodes": "Processos, serviços, produtos, aplicações, CIs ou contratos afetados",
    "target_value": "Valor da meta",
    "timeliness_score": "Cumprimento de prazos (1–5)",
    "title": "Título",
    "trade_name": "Nome fantasia",
    "treatment_plan": "Plano de tratamento",
    "unit": "Unidade",
    "unit_of_measure": "Unidade de medida",
    "user": "Usuário",
    "user_token": "Token do usuário",
    "username": "Nome de usuário",
    "value": "Valor",
    "verify_tls": "Validar certificado TLS",
    "version": "Versão do GLPI",
    "warning_value": "Limite de atenção",
    "webhook_secret": "Segredo do webhook",
    "weight": "Peso no IMR (%)",
    "action": "Ação do plano",
    "budget_item": "Item orçamentário",
    "committed_amount": "Valor comprometido",
    "covered_units": "Unidades abrangidas",
    "diagnosis_visibility": "Visibilidade do diagnóstico",
    "ends_on": "Fim da campanha",
    "executed_amount": "Valor executado",
    "execution_capacity": "Capacidade de execução",
    "expected_outcome": "Resultado esperado",
    "final_body": "Instância da minuta final",
    "ict_organization": "Organização e capacidade da TIC",
    "indicator": "Indicador do plano",
    "instructions": "Instruções",
    "introduction": "Introdução",
    "inventory_body": "Instância do inventário",
    "justification": "Justificativa",
    "methodology": "Metodologia",
    "mode": "Modalidade",
    "monitoring_cadence": "Periodicidade do monitoramento",
    "narrative": "Relato do período",
    "narrative_visibility": "Visibilidade do conteúdo narrativo",
    "organizational_strategies": "Estratégias institucionais",
    "preparation_body": "Instância do plano de trabalho",
    "preparation_visibility": "Visibilidade da preparação",
    "presentation": "Apresentação",
    "previous_plan_results": "Resultados do plano anterior",
    "risk": "Risco do plano",
    "scope": "Abrangência",
    "starts_on": "Início da campanha",
    "alignment_rationale": "Justificativa geral do alinhamento",
    "strategic_plan_revision": "Revisão aprovada do PETI",
    "template": "Template",
    "terms_and_abbreviations": "Termos e abreviações",
    "work_end": "Fim do plano de trabalho",
    "work_plan": "Plano de trabalho",
    "work_start": "Início do plano de trabalho",
    "year": "Ano",
}

FIELD_DESCRIPTIONS = {
    "risk_factors": "Registre causas e condições que favorecem o evento de risco.",
    "observations": "Registre observações do acompanhamento, sem alterar a avaliação histórica.",
    "external_decision_required": "Marque quando o tratamento depender de decisão externa documentada.",
    "requested_resources": "Descreva os recursos submetidos à deliberação externa.",
    "external_decisions": "Registre decisões formalizadas externamente mediante PDF, por usuário autorizado da TI.",
    "annex": "Escolha o anexo temático que será aprovado junto com esta revisão do plano.",
    "analysis": "Analise os resultados obtidos, indicando as evidências e os desvios encontrados.",
    "has_deviation": "Marque quando os resultados se afastarem do compromisso planejado.",
    "disposition": "Registre a decisão decorrente da avaliação ou a destinação da proposta.",
    "verification": "Descreva a verificação realizada e a evidência de eficácia da melhoria.",
    "task": "Vincule a tarefa que executará a providência, preservando a rastreabilidade.",
    "acceptance_criteria": "Descreva as condições que comprovarão a entrega do marco.",
    "baseline_progress_percent": "Informe o progresso conhecido no início da revisão.",
    "baseline_status": "Registre a situação de referência que será congelada no plano.",
    "baseline_value": "Informe o valor inicial do indicador para comparar com a meta.",
    "competency_gap": "Descreva as competências ou a capacidade que precisam ser desenvolvidas.",
    "document_revision": "Selecione a revisão institucional vigente que fundamenta este planejamento.",
    "estimated_cost": "Informe a estimativa de custo da ação.",
    "estimated_people": "Informe quantas pessoas estão previstas para esta resposta.",
    "funding_source": "Identifique a origem prevista dos recursos orçamentários.",
    "goal": "Selecione a meta à qual esta ação contribuirá.",
    "linked_risk": "Vincule o risco ao registro central. Riscos acima da tolerância ou no limiar de escalada exigem este vínculo.",
    "risk_register_justification": "Para riscos abaixo dos limites institucionais, justifique por que o acompanhamento pode permanecer apenas no plano.",
    "need": "Selecione uma necessidade aceita no inventário desta revisão.",
    "planned_amount": "Informe o valor orçamentário previsto para este item e exercício.",
    "planned_response": "Descreva como a necessidade de pessoal ou capacitação será atendida.",
    "reason": "Explique os motivos da decisão para orientar sua revisão futura.",
    "state": "Selecione a situação deste registro.",
    "strategic_objective": "Selecione o OETIC que orienta esta meta.",
    "template_section": "Escolha a seção do modelo à qual este conteúdo pertence.",
    "treatment": "Descreva as medidas previstas para tratar este risco.",
    "linked_indicators": "Vincule os indicadores existentes que ajudam a acompanhar a ação.",
    "indicator_commitments": "Selecione os compromissos de indicadores associados a esta meta.",
    "needs": "Selecione as necessidades aceitas que serão atendidas por esta ação.",
    "governance_risks": "Selecione riscos existentes para manter a rastreabilidade da ação.",
    "approval_body": "Selecione a instância de governança que aprova esta revisão normativa.",
    "achieved_rpo_hours": "Informe a perda máxima de dados observada no exercício, em horas.",
    "achieved_rto_hours": "Informe o tempo necessário para restabelecer o serviço no exercício, em horas.",
    "action_due": "Informe a data-limite para concluir as ações corretivas ou de melhoria.",
    "action_responsible": "Selecione a pessoa que executou ou validou a conclusão do plano de ação.",
    "action_completion_notes": "Descreva o resultado alcançado e eventuais pendências remanescentes.",
    "action_evidence_url": "Informe o endereço da evidência que comprova a conclusão do plano de ação.",
    "action_plan": "Descreva as medidas definidas para melhorar o desempenho do fornecedor.",
    "activation_criteria": "Descreva as condições que determinam quando o plano deve ser acionado.",
    "active": "Indique se o registro deve permanecer disponível para uso.",
    "actual_value": "Informe o resultado apurado para o indicador no período.",
    "amount": "Informe o valor monetário do lançamento.",
    "api_version": "Informe a versão da API usada na comunicação com o GLPI.",
    "app_token": (
        "Informe o token da aplicação da API legada. Ele é necessário no GLPI 10 e no "
        "GLPI 11 para fornecedores, contratos e vínculos."
    ),
    "audience": "Descreva quem utiliza ou é atendido pelo serviço.",
    "availability_target": "Informe o percentual de disponibilidade divulgado para o serviço.",
    "base_url": "Informe o endereço-base da instalação do GLPI, incluindo http ou https.",
    "body": "Escreva o conteúdo completo que será exibido na página institucional.",
    "catalog_release": "Selecione a versão do SCF usada para mapear os controles desta revisão.",
    "chair": "Selecione a pessoa que preside a instância de governança.",
    "business_capability": "Selecione a capacidade de negócio apoiada pelo serviço.",
    "calculation_method": "Explique como o valor do indicador deve ser calculado.",
    "category": "Selecione a categoria que classifica este registro.",
    "change_type": "Selecione a classificação da mudança que será avaliada.",
    "client_id": "Informe o identificador do cliente OAuth configurado no GLPI 11.",
    "client_secret": "Informe o segredo do cliente OAuth configurado no GLPI 11.",
    "closed_at": "Informe a data em que o exercício e suas ações foram encerrados.",
    "cnpj": "Informe os 14 dígitos do CNPJ do fornecedor.",
    "code": "Informe um código curto e único no contexto deste cadastro.",
    "communication_plan": "Descreva como as partes interessadas serão comunicadas durante a contingência.",
    "compliance_score": "Avalie o cumprimento de normas e obrigações contratuais, de 1 a 5.",
    "contract": "Selecione o contrato relacionado a este registro.",
    "contracts": "Selecione os contratos relacionados ao risco.",
    "controls": "Selecione os controles SCF atendidos ou referenciados por este documento.",
    "corrective_actions": "Descreva as ações necessárias para corrigir os achados do exercício.",
    "criticality": "Selecione o impacto da indisponibilidade do serviço para a organização.",
    "decided_on": "Informe a data em que a decisão foi tomada.",
    "decision": "Registre de forma objetiva o que foi decidido.",
    "decision_body": "Selecione o comitê, conselho ou instância que tomou a decisão.",
    "deduction_amount": "Informe o valor da glosa aplicada no período.",
    "deduction_rule": "Descreva a regra contratual usada para calcular glosas, quando aplicável.",
    "dependencies": "Liste os recursos, fornecedores ou serviços necessários para a recuperação.",
    "description": "Descreva o registro com as informações necessárias para compreendê-lo.",
    "direction": "Indique se valores maiores ou menores representam melhor desempenho.",
    "document_url": "Informe o endereço do documento completo do plano de continuidade.",
    "due_date": "Informe a data-limite para concluir ou atender este item.",
    "effective_from": "Informe a data a partir da qual a revisão produz efeitos.",
    "effective_to": "Informe o término da vigência, quando houver.",
    "email": "Informe o endereço institucional de e-mail.",
    "enabled": "Indique se a integração deve executar sincronizações.",
    "end_date": "Informe a data final da vigência ou do período.",
    "entry_type": "Selecione se o lançamento é empenho, liquidação, pagamento ou ajuste.",
    "escalation_contact": "Informe quem deve ser acionado quando o atendimento precisar ser escalonado.",
    "evaluator": "Selecione a pessoa responsável pela avaliação do fornecedor.",
    "evidence_url": "Informe o endereço onde a evidência pode ser consultada.",
    "exercise_type": "Selecione o tipo de teste realizado para validar o plano.",
    "external_reference": "Informe a referência interna ou do GLPI. Deixe vazio para gerar uma referência local.",
    "file": "Selecione o arquivo CSV em UTF-8 que contém os contratos a importar.",
    "findings": "Registre os fatos, problemas e oportunidades identificados na avaliação.",
    "first_name": "Informe o primeiro nome da pessoa.",
    "fiscal_year": "Informe o ano do exercício orçamentário do lançamento.",
    "frequency": "Selecione com que frequência a obrigação deve ser cumprida.",
    "glpi_url": "Informe o endereço direto da mudança no GLPI.",
    "gross_amount": "Informe o valor total do período antes das glosas.",
    "identifier": "Informe o número ou código oficial do instrumento contratual.",
    "impact": "Avalie a gravidade do impacto inerente caso o risco ocorra, de 1 a 5.",
    "implementation_notes": "Registre o resultado da mudança e as conclusões da revisão pós-implementação.",
    "inputs": "Descreva as informações, eventos ou recursos necessários para iniciar o processo.",
    "instrument_type": "Selecione se o instrumento é o contrato original, um aditivo ou um apostilamento.",
    "institutional_description": "Descreva a missão e o contexto institucional da organização.",
    "is_active": "Indique se a pessoa pode ser selecionada nos demais cadastros.",
    "issuer": "Informe a organização, autoridade ou unidade que emitiu o instrumento.",
    "jurisdiction": "Informe o território, setor ou âmbito em que o instrumento se aplica.",
    "kind": "Selecione a lista configurável à qual este valor pertence.",
    "label": "Informe o texto que será apresentado nas opções de seleção.",
    "last_name": "Informe o sobrenome da pessoa.",
    "last_review": "Informe a data em que o processo foi revisado pela última vez, se houver.",
    "led_by": "Selecione a pessoa que coordenou o exercício de continuidade.",
    "legal_name": "Informe a razão social registrada do fornecedor.",
    "lifecycle": "Selecione a etapa atual do ciclo de vida do serviço.",
    "likelihood": "Avalie a probabilidade de falha ou impacto da mudança, de 1 a 5.",
    "measurements": "Selecione as medições aprovadas que fundamentam a fiscalização.",
    "management_level": "Classifique o uso do indicador como estratégico, tático ou operacional.",
    "mandate": "Descreva a finalidade, a autoridade e as atribuições da instância de governança.",
    "members": "Selecione os membros ativos que compõem a instância de governança.",
    "name": "Informe o nome que identifica este registro.",
    "nature": "Classifique o que o indicador mede na cadeia de valor público.",
    "navigation_order": "Informe a posição da página no menu; números menores aparecem primeiro.",
    "next_review": "Informe a data programada para a próxima revisão.",
    "notes": "Acrescente observações relevantes que não se encaixem nos demais campos.",
    "number": "Informe o número oficial do contrato.",
    "oauth_password": "Informe a senha do usuário técnico usado na autenticação OAuth.",
    "oauth_username": "Informe o usuário técnico usado na autenticação OAuth.",
    "object": "Descreva o objeto, a finalidade e o escopo principal do contrato.",
    "objective": "Selecione o objetivo de governança relacionado a este registro.",
    "organization_name": "Informe o nome oficial da organização.",
    "occurred_on": "Informe a data em que o evento ocorreu.",
    "outcome": "Selecione o resultado obtido no exercício de continuidade.",
    "outputs": "Descreva os resultados, entregas ou registros produzidos pelo processo.",
    "owner": "Selecione a pessoa responsável pelo acompanhamento deste registro.",
    "parent": "Selecione a unidade imediatamente superior na hierarquia, se houver.",
    "payment_process": "Informe o número do processo administrativo usado para pagamentos.",
    "penalty_terms": "Descreva as sanções previstas em caso de descumprimento.",
    "period_end": "Informe o último dia do período avaliado.",
    "period_start": "Informe o primeiro dia do período avaliado.",
    "periodicity": "Selecione a frequência com que o indicador deve ser medido.",
    "phase": "Selecione a fase atual do ciclo contratual.",
    "planned_end": "Informe a data e a hora previstas para o término da mudança.",
    "planned_start": "Informe a data e a hora previstas para o início da mudança.",
    "probability": "Avalie a chance de o risco ocorrer antes dos controles, de 1 a 5.",
    "process": "Selecione o processo de TI relacionado a este registro.",
    "process_reference": "Informe o número do processo administrativo relacionado ao lançamento.",
    "processes": "Selecione os processos de TI relacionados a este registro.",
    "procurement_process": "Informe o número do processo administrativo da contratação.",
    "published_on": "Informe a data de publicação oficial da revisão.",
    "progress_percent": "Informe o percentual já alcançado do objetivo, de 0 a 100.",
    "purpose": "Explique o resultado e o valor que o processo deve produzir.",
    "quality_score": "Avalie a qualidade das entregas do fornecedor, de 1 a 5.",
    "rationale": "Explique os motivos, dados e critérios que fundamentaram a decisão.",
    "recommendation": "Selecione a recomendação de aceite para o período fiscalizado.",
    "recovery_procedure": "Descreva, em ordem, as atividades necessárias para recuperar o serviço.",
    "reference": "Informe o número, código ou referência que identifica este registro.",
    "reference_month": "Selecione o mês e o ano a que a fiscalização se refere.",
    "registration": "Informe a matrícula funcional ou outro identificador institucional da pessoa.",
    "relation": "Selecione como o item de origem se relaciona com o item de destino.",
    "renewal_started_at": "Informe quando o processo de renovação do contrato foi iniciado.",
    "request_instructions": "Explique o procedimento e os requisitos para solicitar o serviço.",
    "request_url": "Informe o endereço eletrônico usado para solicitar o serviço.",
    "requester": "Selecione a pessoa ou área que solicitou a mudança.",
    "residual_impact": "Avalie a gravidade do impacto após os controles existentes, de 1 a 5.",
    "residual_probability": "Avalie a chance de ocorrência após os controles existentes, de 1 a 5.",
    "response": "Selecione a estratégia adotada para tratar o risco.",
    "role": "Selecione o papel ou a responsabilidade atribuída à pessoa.",
    "rpo_hours": "Informe a perda máxima de dados tolerada pelo serviço, em horas.",
    "rto_hours": "Informe o tempo máximo tolerado para restabelecer o serviço, em horas.",
    "scheduled_for": "Informe a data prevista para realizar o exercício de continuidade.",
    "sei_url": "Informe o endereço do processo ou documento correspondente no SEI.",
    "sequence": "Informe a ordem do instrumento dentro do contrato; use zero para o original.",
    "service": "Selecione o serviço relacionado a este registro.",
    "service_contact": "Informe os canais e responsáveis pelo atendimento do fornecedor.",
    "service_hours": "Informe os dias e horários em que o serviço está disponível.",
    "service_type": "Selecione a classificação do serviço no catálogo.",
    "services": "Selecione os serviços relacionados a este registro.",
    "products": "Selecione os produtos digitais relacionados a este registro.",
    "applications": "Selecione as aplicações relacionadas a este registro.",
    "configuration_items": "Selecione os itens de configuração relacionados a este registro.",
    "product": "Selecione o produto digital ao qual este registro se refere.",
    "application": "Selecione a aplicação à qual este registro se refere.",
    "configuration_item": "Selecione o item de configuração ao qual este registro se refere.",
    "expected_results": "Descreva os resultados que a evolução do produto deve alcançar.",
    "signed_at": "Informe a data em que o instrumento contratual foi assinado.",
    "slug": "Informe o trecho curto e único que fará parte do endereço da página.",
    "sort_order": "Informe a ordem de exibição; números menores aparecem primeiro.",
    "mission": "Registre a missão declarada no plano institucional.",
    "vision": "Registre a visão de futuro declarada no plano institucional.",
    "values": "Registre os valores institucionais, um por linha.",
    "theme": ("Selecione o tema ou eixo estratégico do plano institucional que agrupa este OEI."),
    "institutional_objective": ("Selecione o OEI do plano institucional ao qual o registro se vincula."),
    "source": "Selecione o item que será a origem desta relação de topologia.",
    "source_kind": "Escolha uma única fonte oficial: arquivo PDF ou endereço eletrônico.",
    "source_reference": "Informe a fonte usada para comprovar ou calcular a medição.",
    "start_date": "Informe a data inicial da vigência ou do período.",
    "status": "Selecione a situação atual deste registro.",
    "strategy": "Selecione a estratégia principal de continuidade adotada para o serviço.",
    "summary": "Resuma as informações mais importantes deste registro.",
    "supplier": "Selecione o fornecedor relacionado a este registro.",
    "support_contact": "Informe o canal ou a equipe interna responsável pelo suporte.",
    "support_score": "Avalie a qualidade e a efetividade do suporte prestado, de 1 a 5.",
    "sync_interval_minutes": "Informe, em minutos, o intervalo entre as sincronizações automáticas.",
    "target": "Selecione o item que será o destino desta relação de topologia.",
    "target_date": "Informe a data prevista para alcançar o objetivo.",
    "target_description": "Descreva o resultado mensurável que comprovará o alcance do objetivo.",
    "target_nodes": "Selecione os processos, serviços, itens de configuração ou contratos afetados pela mudança.",
    "target_value": "Informe o valor que representa o atendimento da meta.",
    "timeliness_score": "Avalie o cumprimento dos prazos pelo fornecedor, de 1 a 5.",
    "title": "Informe um título claro e objetivo para identificar o registro.",
    "trade_name": "Informe o nome fantasia pelo qual o fornecedor é conhecido.",
    "treatment_plan": "Descreva as ações, os responsáveis e os prazos para tratar o risco.",
    "unit": "Selecione a unidade organizacional responsável por este registro.",
    "unit_of_measure": "Selecione a unidade usada para expressar os valores do indicador.",
    "url": "Informe o endereço completo da fonte oficial quando a revisão utilizar um link.",
    "user": "Selecione a pessoa à qual o vínculo ou papel será atribuído.",
    "user_token": (
        "Informe o token de um usuário técnico da API legada. Ele é necessário no GLPI 10 "
        "e no GLPI 11 para fornecedores, contratos e vínculos."
    ),
    "username": "Informe o identificador institucional usado para acesso ou integração com o LDAP.",
    "value": "Informe o valor financeiro definido pelo instrumento contratual.",
    "verify_tls": "Indique se o certificado HTTPS do GLPI deve ser validado.",
    "version": "Selecione a versão instalada do GLPI.",
    "visibility": "Defina se o conteúdo é interno ou elegível à publicação editorial.",
    "warning_value": "Informe o valor que sinaliza a faixa de atenção antes do descumprimento da meta.",
    "webhook_secret": "Informe o segredo compartilhado usado para validar chamadas do webhook.",
    "weight": "Informe a participação percentual do indicador no IMR.",
    "action": "Selecione a ação do plano cuja execução será atualizada neste período.",
    "budget_item": "Selecione o item orçamentário cuja execução será informada neste período.",
    "committed_amount": "Informe o valor já comprometido para o item no período.",
    "covered_units": "Selecione todas as unidades contempladas quando o ciclo tiver abrangência parcial.",
    "diagnosis_visibility": "Defina a classificação aplicável aos textos estruturantes do diagnóstico.",
    "ends_on": "Informe o último dia em que as unidades poderão participar da campanha.",
    "executed_amount": "Informe o valor efetivamente executado para o item no período.",
    "execution_capacity": "Descreva pessoas, recursos e limitações que condicionam a execução da TIC.",
    "expected_outcome": "Descreva o benefício ou resultado verificável esperado com o atendimento.",
    "final_body": "Selecione a instância que deliberará sobre a minuta final do plano.",
    "ict_organization": "Descreva a estrutura, a governança e as capacidades atuais da área de TIC.",
    "indicator": "Selecione o indicador do plano cujo resultado será atualizado neste período.",
    "instructions": "Oriente as unidades sobre escopo, critérios e forma de registrar suas necessidades.",
    "introduction": "Apresente o contexto, a finalidade e o escopo desta revisão do plano.",
    "inventory_body": "Selecione a instância que deliberará sobre o inventário consolidado.",
    "justification": "Explique o problema, a oportunidade ou a obrigação que fundamenta a necessidade.",
    "methodology": "Descreva o método, as etapas e as técnicas adotadas na elaboração do planejamento.",
    "mode": "Escolha entre um documento PETI/PDTI consolidado ou dois planos vinculados.",
    "monitoring_cadence": "Defina a frequência dos períodos formais de acompanhamento do plano.",
    "narrative": "Registre contexto, resultados, desvios e providências relacionados à atualização.",
    "narrative_visibility": "Defina a classificação dos textos narrativos desta revisão documental.",
    "organizational_strategies": "Registre as diretrizes e estratégias institucionais às quais o plano se alinha.",
    "preparation_body": "Selecione a instância que deliberará sobre o plano de trabalho.",
    "preparation_visibility": "Defina a classificação aplicável aos textos estruturantes da preparação.",
    "presentation": "Resuma a natureza, a vigência e o propósito institucional do plano.",
    "previous_plan_results": "Avalie entregas, metas, pendências e aprendizados do planejamento precedente.",
    "risk": "Selecione o risco do plano cuja situação será atualizada neste período.",
    "scope": "Indique se o ciclo abrange toda a instituição ou apenas unidades selecionadas.",
    "starts_on": "Informe a data a partir da qual as unidades poderão registrar necessidades.",
    "alignment_rationale": (
        "Contextualize o alinhamento; os vínculos estruturados com OEIs são cadastrados separadamente."
    ),
    "strategic_plan_revision": "No PDTI separado, selecione a revisão aprovada do PETI que fundamenta o desdobramento.",
    "template": "Selecione a estrutura e os parâmetros institucionais aplicáveis ao ciclo.",
    "terms_and_abbreviations": "Registre as siglas e expressões necessárias para compreender o documento.",
    "work_end": "Informe a data prevista para concluir a elaboração e as deliberações do plano.",
    "work_plan": "Detalhe entregas, responsabilidades, marcos e abordagem de elaboração do plano.",
    "work_start": "Informe a data prevista para iniciar formalmente a elaboração do plano.",
    "year": "Informe o ano de celebração do contrato.",
}


class StyledModelForm(forms.ModelForm):
    def _save_m2m(self):
        from governance.services.portfolio import preserve_hidden_portfolio_links
        preserve_hidden_portfolio_links(self.instance, self.cleaned_data, {name: field.queryset for name, field in self.fields.items() if name in {"products", "applications", "configuration_items"}})
        super()._save_m2m()

    field_labels: dict[str, str] = {}
    field_descriptions: dict[str, str] = {}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        labels = FIELD_LABELS | self.field_labels
        descriptions = FIELD_DESCRIPTIONS | self.field_descriptions
        for field in self.fields.values():
            if isinstance(field.widget, forms.DateInput) and field.widget.input_type == "date":
                field.widget.format = "%Y-%m-%d"
            if isinstance(field.widget, forms.Textarea) and str(field.widget.attrs.get("rows")) == "10":
                field.widget.attrs["rows"] = 4
            if isinstance(field.widget, (forms.CheckboxSelectMultiple, forms.RadioSelect)):
                pass
            elif isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs.setdefault("class", "form-check-input")
            elif isinstance(field.widget, (forms.Select, forms.SelectMultiple)):
                field.widget.attrs.setdefault("class", "form-select")
            else:
                field.widget.attrs.setdefault("class", "form-control")
        for name, field in self.fields.items():
            if name in labels:
                field.label = labels[name]
            field.description = descriptions.get(name, "")
            if not isinstance(field, (forms.ModelChoiceField, forms.ModelMultipleChoiceField)):
                continue
            model = field.queryset.model
            current_id = getattr(self.instance, f"{name}_id", None) if self.instance else None
            if model is ReferenceValue:
                field.queryset = field.queryset.filter(Q(active=True) | Q(pk=current_id))
            elif model is OrganizationUnit:
                field.queryset = field.queryset.filter(Q(active=True) | Q(pk=current_id))
            elif model is get_user_model():
                field.queryset = field.queryset.filter(Q(is_active=True) | Q(pk=current_id)).order_by(
                    "first_name", "last_name", "username"
                )
                field.label_from_instance = lambda item: item.get_full_name() or item.username


class ReviewerAssignmentForm(forms.Form):
    reviewer = forms.ModelChoiceField(
        label="Revisor responsável",
        queryset=get_user_model().objects.none(),
        empty_label="Selecione uma pessoa",
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    def __init__(self, *args, reviewer_queryset, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["reviewer"].queryset = reviewer_queryset
        self.fields["reviewer"].label_from_instance = lambda item: item.get_full_name() or item.username


class WorkflowReasonForm(forms.Form):
    reason = forms.CharField(
        label="Justificativa",
        min_length=3,
        widget=forms.Textarea(
            attrs={
                "class": "form-control",
                "rows": 3,
                "placeholder": "Registre o motivo para manter a trilha de auditoria.",
            }
        ),
    )


class WorkflowReassignForm(ReviewerAssignmentForm):
    reason = WorkflowReasonForm.base_fields["reason"]


class ServiceForm(StyledModelForm):
    def _post_clean(self):
        super()._post_clean()
        if not self.errors:
            from governance.release_signals import protect_catalog_content

            try:
                protect_catalog_content(type(self.instance), self.instance)
            except forms.ValidationError as exc:
                self.add_error(None, exc)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["owner"].queryset = (
            get_user_model().objects.filter(is_active=True).order_by("first_name", "last_name", "username")
        )
        self.fields["unit"].label = "Unidade"
        self.fields["owner"].label = "Responsável"

    class Meta:
        model = Service
        exclude = ["slug"]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
            "request_instructions": forms.Textarea(attrs={"rows": 3}),
        }


class ProductForm(ServiceForm):
    field_descriptions = {
        "purpose": "Descreva a necessidade atendida pelo produto e o valor esperado para seu público.",
    }

    class Meta:
        model = Product
        fields = [
            "name",
            "description",
            "purpose",
            "audience",
            "unit",
            "owner",
            "criticality",
            "lifecycle",
            "expected_results",
        ]


class ApplicationForm(ServiceForm):
    class Meta(ServiceForm.Meta):
        model = Application


class ConfigurationItemForm(ServiceForm):
    class Meta(ServiceForm.Meta):
        model = ConfigurationItem


class ITProcessForm(StyledModelForm):
    services = forms.ModelMultipleChoiceField(queryset=Service.objects.none(), required=False)
    field_labels = {"parent": "Processo pai"}
    field_descriptions = {
        "category": "Selecione a categoria de governança, gestão ou operação do processo.",
        "criticality": "Selecione o impacto da interrupção do processo para a organização.",
        "document_url": "Informe o endereço da documentação oficial do processo.",
        "lifecycle": "Selecione a etapa atual do ciclo de vida do processo.",
        "parent": "Selecione o macroprocesso ao qual este subprocesso pertence, se houver.",
        "rpo_hours": "Informe a perda máxima de dados tolerada pelo processo, em horas.",
        "rto_hours": "Informe o tempo máximo tolerado para restabelecer o processo, em horas.",
        "services": "Selecione os serviços que sustentam este processo.",
    }

    def __init__(
        self,
        *args,
        services_queryset=None,
        processes_queryset=None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self._editable_services = (
            services_queryset if services_queryset is not None else Service.objects.all()
        )
        self.fields["services"].queryset = self._editable_services.order_by("name")
        parent_queryset = processes_queryset if processes_queryset is not None else ITProcess.objects.all()
        if self.instance and self.instance.pk:
            parent_queryset = parent_queryset.exclude(pk=self.instance.pk)
            if not self.is_bound:
                self.initial["services"] = process_services(
                    self.instance, self._editable_services
                ).values_list("pk", flat=True)
        self.fields["parent"].queryset = parent_queryset.order_by("code", "name")

    def save(self, commit=True):
        process = super().save(commit=commit)
        if commit:
            set_process_services(
                process,
                self.cleaned_data["services"],
                editable_services=self._editable_services,
            )
        return process

    class Meta:
        model = ITProcess
        fields = [
            "code",
            "name",
            "description",
            "purpose",
            "category",
            "unit",
            "owner",
            "parent",
            "criticality",
            "lifecycle",
            "inputs",
            "outputs",
            "document_url",
            "last_review",
            "next_review",
            "rto_hours",
            "rpo_hours",
            "services",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
            "purpose": forms.Textarea(attrs={"rows": 3}),
            "inputs": forms.Textarea(attrs={"rows": 3}),
            "outputs": forms.Textarea(attrs={"rows": 3}),
            "last_review": forms.DateInput(attrs={"type": "date"}),
            "next_review": forms.DateInput(attrs={"type": "date"}),
        }


class InstitutionalPageForm(StyledModelForm):
    field_descriptions = {
        "summary": "Escreva uma apresentação curta da página para listagens e resultados de busca."
    }

    class Meta:
        model = InstitutionalPage
        fields = ["title", "slug", "summary", "body", "navigation_order", "active"]
        widgets = {"body": forms.Textarea(attrs={"rows": 14}), "summary": forms.Textarea(attrs={"rows": 3})}


class SupplierForm(StyledModelForm):
    class Meta:
        model = Supplier
        fields = "__all__"
        widgets = {
            "service_contact": forms.Textarea(attrs={"rows": 2}),
            "escalation_contact": forms.Textarea(attrs={"rows": 2}),
            "notes": forms.Textarea(attrs={"rows": 3}),
        }


class OrganizationUnitForm(StyledModelForm):
    class Meta:
        model = OrganizationUnit
        fields = ["code", "name", "parent", "active"]


class ResponsibleForm(StyledModelForm):
    class Meta:
        model = get_user_model()
        fields = ["username", "first_name", "last_name", "email", "is_active"]
        help_texts = {
            "username": (
                "Use o identificador institucional/LDAP. O cadastro de referência não recebe senha local."
            )
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        identity = getattr(self.instance, "identity_metadata", None) if self.instance.pk else None
        if identity and identity.source == "LDAP":
            for name in ("username", "first_name", "last_name", "email"):
                self.fields[name].disabled = True

    def save(self, commit=True):
        user = super().save(commit=False)
        if not user.pk:
            user.set_unusable_password()
        if commit:
            user.save()
            UserIdentity.objects.get_or_create(user=user)
        return user


class GroupedCapabilityIterator(ModelChoiceIterator):
    def __iter__(self):
        if self.field.empty_label is not None:
            yield ("", self.field.empty_label)
        queryset = self.queryset
        if not queryset._prefetch_related_lookups:
            queryset = queryset.iterator()

        def group_key(capability):
            return capability.category, capability.resource

        for (category, resource), capabilities in groupby(queryset, key=group_key):
            category_label = CapabilityCategory(category).label
            yield (
                f"{category_label} · {resource}",
                [self.choice(capability) for capability in capabilities],
            )


class GroupedCapabilityChoiceField(forms.ModelMultipleChoiceField):
    iterator = GroupedCapabilityIterator


class AccessRoleForm(StyledModelForm):
    field_descriptions = {
        "capabilities": "Selecione somente as permissões de acesso necessárias às responsabilidades do papel."
    }
    capabilities = GroupedCapabilityChoiceField(
        queryset=Capability.objects.order_by("category", "code", "name"),
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label="Permissões",
    )

    class Meta:
        model = AccessRole
        fields = ["code", "name", "description", "active", "capabilities"]
        widgets = {"description": forms.Textarea(attrs={"rows": 4})}
        help_texts = {
            "code": "Código estável em letras, números e sublinhado; não poderá ser alterado.",
            "description": "Descreva as responsabilidades assumidas por quem receber este papel.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["code"].disabled = True

    def clean_code(self):
        code = self.cleaned_data["code"].strip().upper()
        if not code.replace("_", "").isalnum():
            raise forms.ValidationError("Use somente letras, números e sublinhado.")
        return code

    def clean(self):
        cleaned_data = super().clean()
        capabilities = cleaned_data.get("capabilities")
        if (
            self.instance.code == Role.ADMIN
            and capabilities is not None
            and any(
                capability.code not in CONFIGURATION_CAPABILITIES
                and not capability.code.startswith("settings.")
                for capability in capabilities
            )
        ):
            self.add_error(
                "capabilities",
                "O papel Administrador pode conter somente permissões de configuração.",
            )
        if capabilities is not None:
            missing = missing_read_capabilities(capability.code for capability in capabilities)
            if missing:
                self.add_error(
                    "capabilities",
                    "As permissões de escrita exigem leitura explícita: " + ", ".join(sorted(missing)) + ".",
                )
        return cleaned_data


class RoleAssignmentForm(StyledModelForm):
    field_descriptions = {
        "unit": "Selecione a unidade em que o papel será válido; deixe em branco para escopo global."
    }

    class Meta:
        model = RoleAssignment
        fields = ["user", "role", "unit"]
        help_texts = {"unit": "Deixe vazio somente para conceder escopo global."}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["role"].queryset = AccessRole.objects.filter(active=True)
        self.fields["user"].queryset = get_user_model().objects.order_by(
            "first_name", "last_name", "username"
        )


class SegregationRuleForm(StyledModelForm):
    field_descriptions = {
        "role_a": "Selecione o primeiro papel do par incompatível.",
        "role_b": "Selecione o segundo papel do par incompatível.",
        "reason": "Explique o risco mitigado pela separação destes papéis.",
        "active": "Desative a regra somente quando a combinação deixar de representar conflito.",
    }

    class Meta:
        model = SegregationRule
        fields = ["role_a", "role_b", "reason", "active"]
        widgets = {"reason": forms.Textarea(attrs={"rows": 4})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["role_a"].queryset = AccessRole.objects.all().order_by("name", "code")
        self.fields["role_b"].queryset = AccessRole.objects.all().order_by("name", "code")

    def clean(self):
        cleaned = super().clean()
        role_a = cleaned.get("role_a")
        role_b = cleaned.get("role_b")
        if role_a and role_b and role_a.pk == role_b.pk:
            self.add_error("role_b", "Um papel não pode ser incompatível consigo mesmo.")
        elif role_a and role_b and role_a.pk > role_b.pk:
            cleaned["role_a"], cleaned["role_b"] = role_b, role_a
        return cleaned


class ReferenceValueForm(StyledModelForm):
    class Meta:
        model = ReferenceValue
        fields = ["kind", "code", "label", "description", "sort_order", "active"]
        widgets = {"description": forms.Textarea(attrs={"rows": 3})}


class ContractForm(StyledModelForm):
    class Meta:
        model = Contract
        exclude = ["current_value", "current_end_date"]
        widgets = {"object": forms.Textarea(attrs={"rows": 4}), "notes": forms.Textarea(attrs={"rows": 3})}


class ContractInstrumentForm(StyledModelForm):
    field_descriptions = {
        "end_date": "A vigência é definida pelo contrato original e pelos termos aditivos. Apostilamentos não alteram esse prazo."
    }

    class Meta:
        model = ContractInstrument
        exclude = ["contract"]


class ContractAssignmentForm(StyledModelForm):
    field_descriptions = {"name": "Informe o nome completo da pessoa designada para atuar no contrato."}

    class Meta:
        model = ContractAssignment
        exclude = ["contract"]


class FinancialEntryForm(StyledModelForm):
    field_labels = {"occurred_on": "Data do lançamento"}
    field_descriptions = {"occurred_on": "Informe a data em que o lançamento financeiro ocorreu."}

    class Meta:
        model = FinancialEntry
        exclude = ["contract"]


class ContractObligationForm(StyledModelForm):
    class Meta:
        model = ContractObligation
        exclude = ["contract"]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 3}),
            "penalty_terms": forms.Textarea(attrs={"rows": 3}),
            "notes": forms.Textarea(attrs={"rows": 3}),
        }


class ContractPerformanceReviewForm(StyledModelForm):
    field_labels = {"summary": "Relatório da fiscalização"}
    field_descriptions = {
        "summary": "Registre a análise da fiscalização, os resultados apurados e as ocorrências do período.",
        "measurements": "Selecione medições que encerram no mês de referência e ainda não foram usadas em outra fiscalização submetida ou aprovada.",
    }

    reference_month = forms.DateField(
        label="Mês de referência",
        input_formats=["%Y-%m"],
        widget=forms.DateInput(format="%Y-%m", attrs={"type": "month", "class": "form-control"}),
    )

    class Meta:
        model = ContractPerformanceReview
        exclude = [
            "contract",
            "prepared_by",
            "deduction_amount",
            "state",
            "reviewer",
            "submitted_by",
            "submitted_at",
            "returned_by",
            "returned_at",
            "return_reason",
            "evidence_snapshot",
            "approved_by",
            "approved_at",
        ]
        widgets = {"summary": forms.Textarea(attrs={"rows": 6})}


class ICTStrategicObjectiveVersionForm(StyledModelForm):
    field_descriptions = {
        "existing_objective": "Reutilize a identidade de um objetivo já cadastrado no catálogo.",
        "new_code": "Informe um código único somente se estiver criando um novo objetivo.",
        "new_unit": "Selecione a unidade do novo objetivo ou deixe vazio para abrangência institucional.",
        "theme": "Selecione o tema estratégico desta definição, quando aplicável.",
    }
    existing_objective = forms.ModelChoiceField(
        label="OETIC existente",
        queryset=ICTStrategicObjective.objects.none(),
        required=False,
        help_text="Selecione um OETIC existente ou informe um novo código abaixo.",
    )
    new_code = forms.CharField(label="Novo código", max_length=60, required=False)
    new_unit = forms.ModelChoiceField(
        label="Unidade do novo objetivo",
        queryset=OrganizationUnit.objects.filter(active=True),
        required=False,
        help_text="Deixe vazio para um OETIC de abrangência institucional.",
    )

    class Meta:
        model = ICTStrategicObjectiveVersion
        fields = [
            "existing_objective",
            "new_code",
            "new_unit",
            "theme",
            "title",
            "description",
            "target_description",
            "start_date",
            "target_date",
            "owner",
            "services",
            "products",
            "applications",
            "configuration_items",
            "processes",
            "visibility",
            "sort_order",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
            "target_description": forms.Textarea(attrs={"rows": 3}),
            "start_date": forms.DateInput(attrs={"type": "date"}),
            "target_date": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and not self.instance._state.adding:
            self.fields.pop("existing_objective")
            self.fields.pop("new_code")
            self.fields.pop("new_unit")

    def clean(self):
        cleaned = super().clean()
        if self.instance and not self.instance._state.adding:
            return cleaned
        existing = cleaned.get("existing_objective")
        code = cleaned.get("new_code", "").strip().upper()
        if bool(existing) == bool(code):
            raise forms.ValidationError(
                "Selecione um objetivo do catálogo ou informe exatamente um novo código."
            )
        cleaned["new_code"] = code
        return cleaned


class GovernanceDecisionForm(StyledModelForm):
    class Meta:
        model = GovernanceDecision
        fields = "__all__"
        widgets = {
            "decided_on": forms.DateInput(attrs={"type": "date"}),
            "due_date": forms.DateInput(attrs={"type": "date"}),
            "decision": forms.Textarea(attrs={"rows": 4}),
            "rationale": forms.Textarea(attrs={"rows": 4}),
        }


class GovernanceProfileForm(StyledModelForm):
    class Meta:
        model = GovernanceSettings
        fields = ["organization_name", "institutional_description"]
        labels = {
            "organization_name": "Nome da organização",
            "institutional_description": "Descrição institucional",
        }
        widgets = {"institutional_description": forms.Textarea(attrs={"rows": 5})}


class GovernanceBodyForm(StyledModelForm):
    class Meta:
        model = GovernanceBody
        fields = ["code", "name", "unit", "mandate", "chair", "members", "active"]
        widgets = {"mandate": forms.Textarea(attrs={"rows": 5})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        users = (
            get_user_model().objects.filter(is_active=True).order_by("first_name", "last_name", "username")
        )
        self.fields["chair"].queryset = users
        self.fields["members"].queryset = users

    def clean(self):
        data = super().clean()
        unit = data.get("unit")
        people = list(data.get("members") or [])
        if data.get("chair"):
            people.append(data["chair"])
        if any(not _user_acts_in_unit(person, unit) for person in people):
            self.add_error(
                "members",
                "Presidência e membros devem possuir atuação global ou no escopo da instância.",
            )
        return data


class GuidingDocumentForm(StyledModelForm):
    class Meta:
        model = GuidingDocument
        fields = ["code", "kind", "unit", "owner", "visibility"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["owner"].queryset = (
            get_user_model().objects.filter(is_active=True).order_by("first_name", "last_name", "username")
        )

    def clean(self):
        data = super().clean()
        if data.get("kind") == GuidingDocumentKind.INSTITUTIONAL_PLAN and data.get("unit"):
            self.add_error("unit", "Planos institucionais possuem abrangência institucional.")
        if data.get("owner") and not _user_acts_in_unit(data["owner"], data.get("unit")):
            self.add_error("owner", "O responsável deve atuar no escopo do documento.")
        return data


class GuidingDocumentRevisionForm(StyledModelForm):
    field_descriptions = {
        "file": "Selecione um PDF sem conteúdo ativo, com no máximo 20 MiB.",
    }

    class Meta:
        model = GuidingDocumentRevision
        fields = [
            "title",
            "summary",
            "mission",
            "vision",
            "values",
            "issuer",
            "reference",
            "jurisdiction",
            "approval_body",
            "published_on",
            "effective_from",
            "effective_to",
            "next_review",
            "catalog_release",
            "controls",
            "source_kind",
            "url",
            "file",
        ]
        widgets = {
            "summary": forms.Textarea(attrs={"rows": 5}),
            "mission": forms.Textarea(attrs={"rows": 3}),
            "vision": forms.Textarea(attrs={"rows": 3}),
            "values": forms.Textarea(attrs={"rows": 4}),
            "published_on": forms.DateInput(attrs={"type": "date"}),
            "effective_from": forms.DateInput(attrs={"type": "date"}),
            "effective_to": forms.DateInput(attrs={"type": "date"}),
            "next_review": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.is_institutional_plan = bool(
            self.instance.document_id
            and self.instance.document.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN
        )
        if self.is_institutional_plan:
            self.fields.pop("catalog_release")
            self.fields.pop("controls")
            self.control_picker = None
            return
        self.fields.pop("mission")
        self.fields.pop("vision")
        self.fields.pop("values")
        from compliance.models import SCFControl

        release_id = (
            self.data.get(self.add_prefix("catalog_release"))
            if self.is_bound
            else self.instance.catalog_release_id or self.initial.get("catalog_release")
        )
        release_id = getattr(release_id, "pk", release_id)
        if release_id:
            try:
                release_id = UUID(str(release_id))
            except (TypeError, ValueError):
                release_id = None
        self.fields["controls"].queryset = (
            SCFControl.objects.filter(release_id=release_id, deprecated=False)
            if release_id
            else SCFControl.objects.none()
        )
        if self.is_bound:
            field_name = self.add_prefix("controls")
            if hasattr(self.data, "getlist"):
                selected_values = self.data.getlist(field_name)
            else:
                selected_values = self.data.get(field_name, [])
                if not isinstance(selected_values, (list, tuple)):
                    selected_values = [selected_values]
        elif self.instance.pk and not self.instance._state.adding:
            selected_values = self.instance.controls.all()
        else:
            selected_values = self.initial.get("controls", [])
        selected_ids = [str(getattr(item, "pk", item)) for item in selected_values]
        selected_items = (
            list(
                SCFControl.objects.filter(
                    pk__in=selected_ids,
                    release_id=release_id,
                    deprecated=False,
                )
                .select_related("domain")
                .order_by("source_order", "code")
            )
            if release_id and selected_ids
            else []
        )
        self.control_picker = {
            "field_name": "controls",
            "search_url": reverse("management:control-search"),
            "selected_items": [
                {
                    "id": str(item.pk),
                    "code": item.code,
                    "title": item.title,
                    "domain": item.domain.name,
                }
                for item in selected_items
            ],
            "release_field_id": self["catalog_release"].id_for_label,
            "multiple": True,
            "help": "Pesquise por código, título ou domínio para adicionar controles.",
        }
        self.fields["catalog_release"].widget.attrs.update(
            {
                "hx-get": reverse("management:control-search"),
                "hx-target": f"#{self['controls'].auto_id}_results",
                "hx-sync": "closest form:replace",
                "hx-trigger": "change",
                "hx-include": f"#{self['controls'].auto_id}_selected input",
                "data-control-catalog": "true",
            }
        )

    def clean(self):
        data = super().clean()
        source_kind = data.get("source_kind")
        upload = data.get("file")
        url = data.get("url")
        if source_kind == GuidingDocumentSourceKind.LINK:
            if self.files.get(self.add_prefix("file")):
                self.add_error("file", "Uma revisão em link não pode possuir arquivo.")
            data["file"] = False
        if source_kind == GuidingDocumentSourceKind.FILE and not upload and not self.instance.file:
            self.add_error("file", "Selecione o arquivo PDF.")
        if source_kind == GuidingDocumentSourceKind.LINK and not url:
            self.add_error("url", "Informe o link oficial.")
        release = data.get("catalog_release")
        controls = data.get("controls")
        if release and controls and controls.exclude(release=release).exists():
            self.add_error("controls", "Todos os controles devem pertencer ao catálogo selecionado.")
        if not self.is_institutional_plan and not controls:
            self.add_error("controls", "Selecione ao menos um controle SCF.")
        return data


class InstitutionalObjectiveVersionForm(StyledModelForm):
    field_descriptions = {
        "existing_objective": (
            "Selecione a identidade estável de um OEI já usado em outra revisão deste plano institucional."
        ),
        "new_code": (
            "Informe um código único para criar uma nova identidade de OEI neste plano institucional."
        ),
    }
    existing_objective = forms.ModelChoiceField(
        label="OEI existente",
        queryset=InstitutionalObjective.objects.none(),
        required=False,
    )
    new_code = forms.CharField(label="Código do novo OEI", max_length=60, required=False)

    class Meta:
        model = InstitutionalObjectiveVersion
        fields = [
            "existing_objective",
            "new_code",
            "title",
            "description",
            "expected_outcome",
            "theme",
            "visibility",
            "sort_order",
        ]
        labels = {
            "title": "Título",
            "description": "Descrição",
            "expected_outcome": "Resultado esperado",
            "theme": "Tema ou eixo estratégico",
            "visibility": "Visibilidade",
            "sort_order": "Ordem de exibição",
        }
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
            "expected_outcome": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields.pop("existing_objective")
            self.fields.pop("new_code")

    def clean(self):
        data = super().clean()
        if self.instance.pk:
            return data
        objective = data.get("existing_objective")
        code = data.get("new_code", "").strip().upper()
        if bool(objective) == bool(code):
            raise forms.ValidationError("Selecione um OEI existente ou informe exatamente um novo código.")
        data["new_code"] = code
        return data


class InstitutionalThemeForm(StyledModelForm):
    class Meta:
        model = InstitutionalTheme
        fields = ["code", "title", "description", "visibility", "sort_order"]
        labels = {
            "code": "Código",
            "title": "Título",
            "description": "Descrição",
            "visibility": "Visibilidade",
            "sort_order": "Ordem de exibição",
        }
        widgets = {
            "description": forms.Textarea(attrs={"rows": 3}),
        }


class InstitutionalIndicatorTargetForm(StyledModelForm):
    class Meta:
        model = InstitutionalIndicatorTarget
        fields = ["indicator", "fiscal_year", "target_value"]
        labels = {
            "indicator": "Indicador (resultado-chave)",
            "fiscal_year": "Exercício",
            "target_value": "Meta",
        }

    def __init__(self, *args, objective_version=None, **kwargs):
        super().__init__(*args, **kwargs)
        if objective_version is not None:
            self.fields["indicator"].queryset = PerformanceIndicator.objects.filter(
                institutional_objective_id=objective_version.objective_id,
                active=True,
            ).order_by("code")


class PlanningGuidingDocumentForm(StyledModelForm):
    field_descriptions = {
        "document_revision": (
            "Selecione uma revisão vigente e aprovada de plano institucional para fundamentar o ciclo."
        )
    }

    class Meta:
        model = PlanningGuidingDocument
        fields = ["document_revision", "visibility", "sort_order"]
        labels = {
            "document_revision": "Revisão vigente do plano institucional",
            "visibility": "Visibilidade no planejamento",
            "sort_order": "Ordem de exibição",
        }


class ICTObjectiveAlignmentForm(StyledModelForm):
    field_descriptions = {
        "institutional_objective_version": (
            "Selecione um OEI pertencente aos planos institucionais escolhidos para este ciclo."
        ),
        "contribution": ("Explique como o OETIC contribui concretamente para o resultado esperado do OEI."),
    }

    class Meta:
        model = ICTObjectiveAlignment
        fields = [
            "institutional_objective_version",
            "contribution",
            "visibility",
            "sort_order",
        ]
        labels = {
            "institutional_objective_version": "Objetivo Estratégico Institucional (OEI)",
            "contribution": "Contribuição do OETIC para o OEI",
            "visibility": "Visibilidade",
            "sort_order": "Ordem de exibição",
        }
        widgets = {"contribution": forms.Textarea(attrs={"rows": 4})}


class PlanningNeedAlignmentForm(StyledModelForm):
    field_descriptions = {
        "institutional_objective_version": (
            "Selecione um OEI pertencente aos planos institucionais escolhidos para este ciclo."
        )
    }

    class Meta:
        model = PlanningNeedAlignment
        fields = ["institutional_objective_version", "rationale", "visibility"]
        labels = {
            "institutional_objective_version": "Objetivo Estratégico Institucional (OEI)",
            "rationale": "Justificativa do alinhamento",
            "visibility": "Visibilidade",
        }
        widgets = {"rationale": forms.Textarea(attrs={"rows": 4})}


class GovernanceRiskForm(StyledModelForm):
    accepted_until = forms.DateField(
        label="Validade da aceitação",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    rationale = forms.CharField(
        label="Justificativa da avaliação",
        required=False,
        widget=forms.Textarea(attrs={"rows": 4}),
    )
    program_control_ids = forms.ModelMultipleChoiceField(
        label="Controles de conformidade relacionados",
        queryset=ProgramControl.objects.none(),
        required=False,
        widget=forms.SelectMultiple,
    )
    field_descriptions = {
        "accepted_until": "Informe até quando a aceitação do risco permanece válida.",
        "rationale": "Registre a justificativa da avaliação ou da aceitação do risco.",
        "program_control_ids": "Selecione os controles de conformidade que tratam este risco.",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # UUID PKs are pre-populated on unsaved instances; only load state for saved risks.
        if self.instance and self.instance.pk and not self.instance._state.adding:
            self.fields["program_control_ids"].initial = self.instance.program_controls.values_list(
                "pk", flat=True
            )
            accepted_until = (
                self.instance.assessments.filter(response="ACCEPT")
                .values_list("accepted_until", flat=True)
                .first()
            )
            if accepted_until:
                self.fields["accepted_until"].initial = accepted_until
            rationale = self.instance.assessments.values_list("rationale", flat=True).first()
            if rationale:
                self.fields["rationale"].initial = rationale

    def clean(self):
        cleaned = super().clean()
        unit = cleaned.get("unit")
        controls = cleaned.get("program_control_ids") or []
        if (
            unit
            and not self.instance.program_id
            and any(control.baseline.program.unit_id != unit.pk for control in controls)
        ):
            self.add_error(
                "program_control_ids",
                "Os controles relacionados devem pertencer à mesma unidade do risco.",
            )
        if cleaned.get("response") == "ACCEPT" and not cleaned.get("accepted_until"):
            self.add_error(
                "accepted_until",
                "A aceitação deve possuir prazo de validade.",
            )
        if cleaned.get("response") == "ACCEPT" and not cleaned.get("rationale", "").strip():
            self.add_error("rationale", "Justifique a aceitação do risco.")
        return cleaned

    class Meta:
        model = GovernanceRisk
        fields = [
            "code",
            "title",
            "description",
            "risk_factors",
            "observations",
            "external_decision_required",
            "requested_resources",
            "category",
            "unit",
            "owner",
            "probability",
            "impact",
            "residual_probability",
            "residual_impact",
            "response",
            "treatment_plan",
            "due_date",
            "next_review",
            "status",
            "services",
            "products",
            "applications",
            "configuration_items",
            "processes",
            "contracts",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
            "treatment_plan": forms.Textarea(attrs={"rows": 4}),
            "due_date": forms.DateInput(attrs={"type": "date"}),
            "next_review": forms.DateInput(attrs={"type": "date"}),
        }


class RiskPolicyForm(StyledModelForm):
    field_descriptions = {
        "version": "Informe o número sequencial da versão da política.",
        "medium_threshold": "Pontuação a partir da qual o risco é classificado como médio.",
        "high_threshold": "Pontuação a partir da qual o risco é classificado como alto.",
        "critical_threshold": "Pontuação a partir da qual o risco é classificado como crítico.",
        "appetite_limit": "Pontuação máxima que a organização aceita assumir sem tratamento.",
        "tolerance_limit": "Pontuação máxima tolerada com monitoramento da governança.",
        "escalation_threshold": "Pontuação a partir da qual o risco deve ser escalado à direção.",
    }

    class Meta:
        model = RiskPolicy
        fields = [
            "version",
            "medium_threshold",
            "high_threshold",
            "critical_threshold",
            "appetite_limit",
            "tolerance_limit",
            "escalation_threshold",
            "effective_from",
            "next_review",
            "notes",
        ]
        widgets = {
            "effective_from": forms.DateInput(attrs={"type": "date"}),
            "next_review": forms.DateInput(attrs={"type": "date"}),
            "notes": forms.Textarea(attrs={"rows": 4}),
        }


class PerformanceIndicatorForm(StyledModelForm):
    class Meta:
        model = PerformanceIndicator
        fields = [
            "code",
            "name",
            "description",
            "management_level",
            "nature",
            "unit",
            "owner",
            "service",
            "product",
            "application",
            "configuration_item",
            "process",
            "contract",
            "objective",
            "institutional_objective",
            "calculation_method",
            "unit_of_measure",
            "direction",
            "target_value",
            "warning_value",
            "periodicity",
            "deduction_rule",
            "weight",
            "active",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 3}),
            "calculation_method": forms.Textarea(attrs={"rows": 4}),
            "deduction_rule": forms.Textarea(attrs={"rows": 3}),
        }


class IndicatorMeasurementForm(StyledModelForm):
    class Meta:
        model = IndicatorMeasurement
        exclude = [
            "indicator",
            "measured_by",
            "state",
            "reviewer",
            "submitted_by",
            "submitted_at",
            "returned_by",
            "returned_at",
            "return_reason",
            "approved_by",
            "approved_at",
            "source_monitoring_period",
        ]
        widgets = {
            "period_start": forms.DateInput(attrs={"type": "date"}),
            "period_end": forms.DateInput(attrs={"type": "date"}),
            "notes": forms.Textarea(attrs={"rows": 3}),
        }


class ChangeAssessmentForm(StyledModelForm):
    class Meta:
        model = ChangeAssessment
        exclude = [
            "status",
            "impact_score",
            "impact_snapshot",
            "assessed_by",
            "assessed_at",
            "decision_reviewer",
            "returned_by",
            "returned_at",
            "return_reason",
            "decision_by",
            "decision_at",
            "decision_notes",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
            "implementation_notes": forms.Textarea(attrs={"rows": 3}),
            "planned_start": forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
            "planned_end": forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["planned_start"].input_formats = ["%Y-%m-%dT%H:%M"]
        self.fields["planned_end"].input_formats = ["%Y-%m-%dT%H:%M"]


class ContinuityPlanForm(StyledModelForm):
    def clean(self):
        cleaned = super().clean()
        targets = [
            item
            for item in [
                cleaned.get(field)
                for field in ("service", "product", "application", "configuration_item", "process")
            ]
            if item
        ]
        if len(targets) == 1:
            self.instance.unit = targets[0].unit
        return cleaned

    class Meta:
        model = ContinuityPlan
        exclude = [
            "unit",
            "status",
            "last_review",
            "reviewer",
            "submitted_by",
            "submitted_at",
            "returned_by",
            "returned_at",
            "return_reason",
            "approved_by",
            "approved_at",
            "retired_by",
            "retired_at",
            "retire_reason",
        ]
        widgets = {
            "activation_criteria": forms.Textarea(attrs={"rows": 3}),
            "recovery_procedure": forms.Textarea(attrs={"rows": 5}),
            "dependencies": forms.Textarea(attrs={"rows": 3}),
            "communication_plan": forms.Textarea(attrs={"rows": 3}),
            "next_review": forms.DateInput(attrs={"type": "date"}),
        }


class ContinuityExerciseForm(StyledModelForm):
    class Meta:
        model = ContinuityExercise
        fields = ["exercise_type", "scheduled_for", "led_by"]
        widgets = {
            "scheduled_for": forms.DateInput(attrs={"type": "date"}),
        }


class ContinuityExerciseCompletionForm(StyledModelForm):
    field_labels = {"occurred_on": "Data de execução"}
    field_descriptions = {"occurred_on": "Informe a data em que o exercício foi efetivamente realizado."}

    class Meta:
        model = ContinuityExercise
        fields = [
            "outcome",
            "occurred_on",
            "achieved_rto_hours",
            "achieved_rpo_hours",
            "findings",
            "corrective_actions",
            "action_due",
        ]
        widgets = {
            "occurred_on": forms.DateInput(attrs={"type": "date"}),
            "action_due": forms.DateInput(attrs={"type": "date"}),
            "findings": forms.Textarea(attrs={"rows": 3}),
            "corrective_actions": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["outcome"].choices = [
            choice
            for choice in ExerciseOutcome.choices
            if choice[0] not in {ExerciseOutcome.PLANNED, ExerciseOutcome.CANCELLED}
        ]


class SupplierEvaluationForm(StyledModelForm):
    class Meta:
        model = SupplierEvaluation
        exclude = [
            "state",
            "reviewer",
            "submitted_by",
            "submitted_at",
            "returned_by",
            "returned_at",
            "return_reason",
            "approved_by",
            "approved_at",
            "action_responsible",
            "action_completed_by",
            "action_completed_at",
            "action_completion_notes",
            "action_evidence_url",
        ]
        widgets = {
            "period_start": forms.DateInput(attrs={"type": "date"}),
            "period_end": forms.DateInput(attrs={"type": "date"}),
            "action_due": forms.DateInput(attrs={"type": "date"}),
            "findings": forms.Textarea(attrs={"rows": 4}),
            "action_plan": forms.Textarea(attrs={"rows": 3}),
        }


class SupplierActionCompletionForm(forms.Form):
    action_responsible = forms.ModelChoiceField(
        label="Responsável pela conclusão",
        queryset=get_user_model().objects.none(),
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    action_completion_notes = forms.CharField(
        label="Observação da conclusão",
        widget=forms.Textarea(attrs={"rows": 3, "class": "form-control"}),
    )
    action_evidence_url = forms.URLField(
        label="Endereço da evidência",
        widget=forms.URLInput(attrs={"class": "form-control"}),
    )

    def __init__(self, *args, responsible_queryset, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["action_responsible"].queryset = responsible_queryset
        self.fields["action_responsible"].label_from_instance = (
            lambda item: item.get_full_name() or item.username
        )


class TopologyEdgeForm(StyledModelForm):
    def _post_clean(self):
        super()._post_clean()
        if not self.errors:
            from governance.release_signals import protect_catalog_edges

            try:
                protect_catalog_edges(type(self.instance), self.instance)
            except forms.ValidationError as exc:
                self.add_error(None, exc)

    class Meta:
        model = TopologyEdge
        fields = ["source", "relation", "target", "notes"]


class TopologyNodeScopeForm(StyledModelForm):
    class Meta:
        model = TopologyNode
        fields = ["unit"]


class PublicationDraftForm(StyledModelForm):
    class Meta:
        model = Publication
        fields = ["title"]


class ImportUploadForm(forms.Form):
    file = forms.FileField(
        label="Arquivo CSV",
        widget=forms.ClearableFileInput(attrs={"class": "form-control", "accept": ".csv,text/csv"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["file"].description = FIELD_DESCRIPTIONS["file"]

    def clean_file(self):
        uploaded = self.cleaned_data["file"]
        if not uploaded.name.lower().endswith(".csv"):
            raise forms.ValidationError("Envie um arquivo no formato CSV.")
        if uploaded.size > 20 * 1024 * 1024:
            raise forms.ValidationError("O arquivo não pode exceder 20 MiB.")
        return uploaded


class GLPIConnectionForm(StyledModelForm):
    field_labels = {"direction": "Direção da sincronização"}
    field_descriptions = {
        "direction": "Selecione se os dados serão apenas lidos do GLPI ou sincronizados nos dois sentidos."
    }

    secret_fields = (
        "app_token",
        "user_token",
        "client_secret",
        "oauth_password",
        "webhook_secret",
    )

    def clean(self):
        cleaned = super().clean()
        if self.instance and self.instance.pk:
            from integrations.security import ENDPOINT_FIELDS, required_secret_fields

            endpoint_changed = any(cleaned.get(field) != self.initial.get(field) for field in ENDPOINT_FIELDS)
            self._endpoint_changed = endpoint_changed
            if endpoint_changed:
                required = required_secret_fields(cleaned.get("version", self.instance.version))
                if self.instance.webhook_secret:
                    required.add("webhook_secret")
                for field in required:
                    if not cleaned.get(field):
                        self.add_error(
                            field,
                            "Redigite este segredo ao alterar o destino ou a política da conexão.",
                        )
                for field in set(self.secret_fields) - required:
                    cleaned[field] = cleaned.get(field) or ""
            else:
                for field in self.secret_fields:
                    if not cleaned.get(field):
                        cleaned[field] = getattr(self.instance, field)
        return cleaned

    def save(self, commit=True):
        if getattr(self, "_endpoint_changed", False):
            self.instance.access_token = ""
            self.instance.refresh_token = ""
            self.instance.token_expires_at = None
        instance = super().save(commit=commit)
        return instance

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.secret_fields:
            if self.instance and self.instance.pk and getattr(self.instance, field):
                self.fields[field].widget.attrs["placeholder"] = (
                    "Já configurado — deixe em branco para manter"
                )
        self.fields["version"].widget.attrs["data-glpi-version"] = ""

    class Meta:
        model = GLPIConnection
        exclude = [
            "access_token",
            "refresh_token",
            "token_expires_at",
            "last_sync_at",
            "last_error",
        ]
        widgets = {
            "app_token": forms.PasswordInput(render_value=False),
            "user_token": forms.PasswordInput(render_value=False),
            "client_secret": forms.PasswordInput(render_value=False),
            "oauth_password": forms.PasswordInput(render_value=False),
            "webhook_secret": forms.PasswordInput(render_value=False),
        }


class PlanningCycleForm(StyledModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance._state.adding:
            self.initial.setdefault("external_decisions", True)

    class Meta:
        model = PlanningCycle
        fields = [
            "code",
            "title",
            "mode",
            "scope",
            "template",
            "covered_units",
            "owner",
            "preparation_body",
            "inventory_body",
            "final_body",
            "monitoring_cadence",
            "external_decisions",
            "active",
        ]
        widgets = {"covered_units": forms.CheckboxSelectMultiple()}


class PlanningTeamMemberForm(StyledModelForm):
    class Meta:
        model = PlanningTeamMember
        fields = ["user", "role", "unit", "visibility", "active"]

    def __init__(self, *args, user_queryset=None, unit_queryset=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["user"].queryset = user_queryset or get_user_model().objects.none()
        self.fields["unit"].queryset = unit_queryset or OrganizationUnit.objects.none()


class PlanningFoundationForm(StyledModelForm):
    class Meta:
        model = PlanningFoundationRevision
        fields = [
            "methodology",
            "organizational_strategies",
            "work_plan",
            "preparation_visibility",
            "work_start",
            "work_end",
            "previous_plan_results",
            "ict_organization",
            "execution_capacity",
            "diagnosis_visibility",
        ]
        widgets = {
            "methodology": forms.Textarea(attrs={"rows": 4}),
            "organizational_strategies": forms.Textarea(attrs={"rows": 4}),
            "work_plan": forms.Textarea(attrs={"rows": 5}),
            "work_start": forms.DateInput(attrs={"type": "date"}),
            "work_end": forms.DateInput(attrs={"type": "date"}),
            "previous_plan_results": forms.Textarea(attrs={"rows": 4}),
            "ict_organization": forms.Textarea(attrs={"rows": 4}),
            "execution_capacity": forms.Textarea(attrs={"rows": 4}),
        }


class PlanningNeedCampaignForm(StyledModelForm):
    class Meta:
        model = PlanningNeedCampaign
        fields = ["title", "instructions", "starts_on", "ends_on"]
        widgets = {
            "instructions": forms.Textarea(attrs={"rows": 4}),
            "starts_on": forms.DateInput(attrs={"type": "date"}),
            "ends_on": forms.DateInput(attrs={"type": "date"}),
        }


class PlanningNeedForm(StyledModelForm):
    class Meta:
        model = PlanningNeed
        fields = [
            "code",
            "unit",
            "category",
            "title",
            "description",
            "justification",
            "expected_outcome",
            "alignment_rationale",
            "visibility",
            "services",
            "products",
            "applications",
            "configuration_items",
            "processes",
            "contracts",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
            "justification": forms.Textarea(attrs={"rows": 4}),
            "expected_outcome": forms.Textarea(attrs={"rows": 3}),
            "alignment_rationale": forms.Textarea(attrs={"rows": 3}),
        }


class ICTPlanRevisionForm(StyledModelForm):
    field_descriptions = {
        "no_personnel_reason": "Justifique por que a equipe existente é suficiente, quando não houver previsão adicional de pessoal.",
        "no_budget_reason": "Justifique por que os recursos existentes são suficientes, quando não houver orçamento adicional.",
    }

    class Meta:
        model = ICTPlanRevision
        fields = [
            "strategic_plan_revision",
            "start_date",
            "end_date",
            "next_review",
            "presentation",
            "introduction",
            "terms_and_abbreviations",
            "narrative_visibility",
            "no_personnel_reason",
            "no_budget_reason",
        ]
        widgets = {
            "start_date": forms.DateInput(attrs={"type": "date"}),
            "end_date": forms.DateInput(attrs={"type": "date"}),
            "next_review": forms.DateInput(attrs={"type": "date"}),
            "presentation": forms.Textarea(attrs={"rows": 4}),
            "introduction": forms.Textarea(attrs={"rows": 5}),
            "terms_and_abbreviations": forms.Textarea(attrs={"rows": 3}),
        }


class PlanningRecorderForm(forms.Form):
    recorder = forms.ModelChoiceField(
        label="Responsável por registrar a deliberação",
        queryset=get_user_model().objects.none(),
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    def __init__(self, *args, queryset=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["recorder"].queryset = queryset or get_user_model().objects.none()


class PlanningDecisionForm(forms.Form):
    outcome = forms.ChoiceField(
        label="Deliberação",
        choices=PlanningDecisionOutcome.choices,
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    reference = forms.CharField(
        label="Referência",
        max_length=100,
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    decided_on = forms.DateField(
        label="Data da decisão",
        widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}),
    )
    opinion = forms.CharField(
        label="Parecer",
        widget=forms.Textarea(attrs={"rows": 4, "class": "form-control"}),
    )
    evidence = forms.FileField(
        label="Ata ou evidência em PDF",
        required=False,
        widget=forms.ClearableFileInput(attrs={"class": "form-control", "accept": "application/pdf,.pdf"}),
    )
    evidence_url = forms.URLField(
        label="URL da ata ou evidência",
        required=False,
        widget=forms.URLInput(attrs={"class": "form-control"}),
    )

    def clean(self):
        cleaned = super().clean()
        if bool(cleaned.get("evidence")) == bool(cleaned.get("evidence_url")):
            raise forms.ValidationError("Informe exatamente uma evidência: PDF ou URL.")
        return cleaned


class PlanningSignedArtifactForm(forms.Form):
    kind = forms.ChoiceField(
        label="Tipo",
        choices=[
            (PlanningArtifactKind.SIGNED_INTERNAL, "PDF interno assinado"),
            (PlanningArtifactKind.SIGNED_PUBLIC, "PDF público assinado"),
        ],
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    file = forms.FileField(
        label="Arquivo PDF assinado",
        widget=forms.ClearableFileInput(attrs={"class": "form-control", "accept": "application/pdf,.pdf"}),
    )


class PlanningLegacyPlanForm(forms.Form):
    recorder = forms.ModelChoiceField(
        label="Responsável por registrar a deliberação",
        queryset=get_user_model().objects.none(),
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    start_date = forms.DateField(
        label="Início da vigência",
        widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}),
    )
    end_date = forms.DateField(
        label="Fim da vigência",
        widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}),
    )
    next_review = forms.DateField(
        label="Data de revisão informada",
        widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}),
    )
    presentation = forms.CharField(
        label="Apresentação",
        widget=forms.Textarea(attrs={"rows": 4, "class": "form-control"}),
    )
    introduction = forms.CharField(
        label="Introdução",
        widget=forms.Textarea(attrs={"rows": 4, "class": "form-control"}),
    )
    strategic_plan_revision = forms.ModelChoiceField(
        label="Revisão aprovada do PETI",
        queryset=ICTPlanRevision.objects.none(),
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    reference = forms.CharField(
        label="Referência da decisão",
        max_length=100,
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    decided_on = forms.DateField(
        label="Data da decisão",
        widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}),
    )
    opinion = forms.CharField(
        label="Parecer",
        widget=forms.Textarea(attrs={"rows": 4, "class": "form-control"}),
    )
    decision_evidence = forms.FileField(
        label="Ata ou evidência da decisão em PDF",
        required=False,
        widget=forms.ClearableFileInput(attrs={"class": "form-control", "accept": "application/pdf,.pdf"}),
    )
    decision_evidence_url = forms.URLField(
        label="URL da ata ou evidência da decisão",
        required=False,
        widget=forms.URLInput(attrs={"class": "form-control"}),
    )
    signed_pdf = forms.FileField(
        label="Plano aprovado em PDF",
        widget=forms.ClearableFileInput(attrs={"class": "form-control", "accept": "application/pdf,.pdf"}),
    )
    public = forms.BooleanField(
        label="O PDF pode ser publicado",
        required=False,
        initial=True,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )

    def __init__(self, *args, recorder_queryset=None, strategic_queryset=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["recorder"].queryset = recorder_queryset or get_user_model().objects.none()
        self.fields["strategic_plan_revision"].queryset = strategic_queryset or ICTPlanRevision.objects.none()

    def clean(self):
        cleaned = super().clean()
        if bool(cleaned.get("decision_evidence")) == bool(cleaned.get("decision_evidence_url")):
            raise forms.ValidationError("Informe exatamente uma evidência da decisão: PDF ou URL.")
        return cleaned


class PlanningObjectiveUpdateForm(StyledModelForm):
    field_descriptions = {
        "objective_version": "Selecione o objetivo aplicável ao período de acompanhamento.",
    }

    class Meta:
        model = PlanningObjectiveUpdate
        fields = [
            "objective_version",
            "status",
            "progress_percent",
            "narrative",
            "evidence_url",
        ]
        widgets = {"narrative": forms.Textarea(attrs={"rows": 3})}


class PlanningActionUpdateForm(StyledModelForm):
    class Meta:
        model = PlanningActionUpdate
        fields = ["action", "status", "progress_percent", "narrative", "evidence_url"]
        widgets = {"narrative": forms.Textarea(attrs={"rows": 3})}


class PlanningIndicatorMeasurementForm(forms.Form):
    commitment = forms.ModelChoiceField(
        queryset=PlanningIndicatorCommitment.objects.none(),
        label="Compromisso do indicador",
    )
    existing_measurement = forms.ModelChoiceField(
        queryset=IndicatorMeasurement.objects.none(),
        required=False,
        label="Medição aprovada existente",
        help_text="Selecione uma medição aprovada ou informe um novo valor abaixo.",
    )
    actual_value = forms.DecimalField(
        required=False,
        max_digits=20,
        decimal_places=4,
        label="Novo valor apurado",
    )
    deduction_amount = forms.DecimalField(
        required=False,
        max_digits=18,
        decimal_places=2,
        min_value=0,
        initial=0,
        label="Glosa",
    )
    source_reference = forms.CharField(required=False, max_length=180, label="Fonte")
    evidence_url = forms.URLField(required=False, label="Endereço da evidência")
    notes = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 3}), label="Notas")
    narrative = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
        label="Narrativa do acompanhamento",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            if isinstance(field.widget, forms.Select):
                field.widget.attrs.setdefault("class", "form-select")
            else:
                field.widget.attrs.setdefault("class", "form-control")

    def clean(self):
        cleaned = super().clean()
        existing = cleaned.get("existing_measurement")
        actual = cleaned.get("actual_value")
        if existing and actual is not None:
            raise forms.ValidationError("Selecione uma medição aprovada ou informe um novo valor, não ambos.")
        if not existing and actual is None:
            raise forms.ValidationError("Selecione uma medição aprovada ou informe o novo valor apurado.")
        return cleaned


class PlanningBudgetExecutionForm(StyledModelForm):
    class Meta:
        model = PlanningBudgetExecution
        fields = [
            "budget_item",
            "committed_amount",
            "executed_amount",
            "narrative",
            "evidence_url",
        ]
        widgets = {"narrative": forms.Textarea(attrs={"rows": 3})}


class PlanningRiskUpdateForm(StyledModelForm):
    class Meta:
        model = PlanningRiskUpdate
        fields = ["risk", "status", "probability", "impact", "linked_risk", "narrative", "evidence_url"]
        widgets = {"narrative": forms.Textarea(attrs={"rows": 3})}
