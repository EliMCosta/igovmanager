from __future__ import annotations

from uuid import UUID

from django import forms
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.urls import reverse

from core.models import (
    AUDITOR_INCOMPATIBLE_CAPABILITIES,
    CAPABILITY_METADATA,
    AccessRole,
    Capability,
    CapabilityCategory,
    CapabilityCode,
    OrganizationUnit,
    RoleAssignment,
    UserIdentity,
)
from governance.models import (
    ChangeAssessment,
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
    GovernanceObjective,
    GovernanceRisk,
    GovernanceSettings,
    IndicatorMeasurement,
    InstitutionalPage,
    ITProcess,
    NormativeInstrument,
    NormativeRevision,
    NormativeSourceKind,
    PerformanceIndicator,
    Publication,
    ReferenceValue,
    Service,
    Supplier,
    SupplierEvaluation,
    TopologyEdge,
    TopologyNode,
)
from governance.services.topology import process_services, set_process_services
from integrations.models import GLPIConnection


def _user_acts_in_unit(user, unit) -> bool:
    if user.is_superuser:
        return True
    scope = Q(unit__isnull=True)
    if unit is not None:
        scope |= Q(unit=unit)
    return RoleAssignment.objects.filter(scope, user=user, role__active=True).exists()


FIELD_LABELS = {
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
    "external_reference": "Referência no GLPI",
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
    "name": "Nome",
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
    "target_nodes": "Processos, serviços, CIs ou contratos afetados",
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
    "year": "Ano",
}

FIELD_DESCRIPTIONS = {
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
    "controls": "Selecione os controles SCF atendidos ou referenciados por este normativo.",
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
    "external_reference": "Informe o número ou identificador da mudança no GLPI.",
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
    "mandate": "Descreva a finalidade, a autoridade e as atribuições da instância de governança.",
    "members": "Selecione os membros ativos que compõem a instância de governança.",
    "name": "Informe o nome que identifica este registro.",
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
    "signed_at": "Informe a data em que o instrumento contratual foi assinado.",
    "slug": "Informe o trecho curto e único que fará parte do endereço da página.",
    "sort_order": "Informe a ordem de exibição; números menores aparecem primeiro.",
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
    "visibility": "Defina se o normativo é interno ou elegível à publicação editorial.",
    "warning_value": "Informe o valor que sinaliza a faixa de atenção antes do descumprimento da meta.",
    "webhook_secret": "Informe o segredo compartilhado usado para validar chamadas do webhook.",
    "weight": "Informe a participação percentual do indicador no IMR.",
    "year": "Informe o ano de celebração do contrato.",
}


class StyledModelForm(forms.ModelForm):
    field_labels: dict[str, str] = {}
    field_descriptions: dict[str, str] = {}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        labels = FIELD_LABELS | self.field_labels
        descriptions = FIELD_DESCRIPTIONS | self.field_descriptions
        for field in self.fields.values():
            if isinstance(field.widget, (forms.CheckboxInput, forms.RadioSelect)):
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


class AccessRoleForm(StyledModelForm):
    field_descriptions = {
        "capabilities": "Selecione somente as capacidades de negócio necessárias às responsabilidades do papel."
    }
    capabilities = forms.ModelMultipleChoiceField(
        queryset=Capability.objects.all(),
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label="Capacidades",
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
        capability_queryset = Capability.objects.order_by("category", "name")
        self.fields["capabilities"].queryset = capability_queryset
        grouped_choices = {}
        category_labels = dict(CapabilityCategory.choices)
        for capability in CapabilityCode:
            category = CAPABILITY_METADATA[capability][0]
            grouped_choices.setdefault(category_labels[category], []).append(
                (capability.value, capability.label)
            )
        self.fields["capabilities"].choices = list(grouped_choices.items())
        if self.instance.pk:
            self.fields["code"].disabled = True
        if self.instance.pk and self.instance.protected:
            for field in self.fields.values():
                field.disabled = True

    def clean_code(self):
        code = self.cleaned_data["code"].strip().upper()
        if not code.replace("_", "").isalnum():
            raise forms.ValidationError("Use somente letras, números e sublinhado.")
        return code

    def clean(self):
        cleaned_data = super().clean()
        capabilities = cleaned_data.get("capabilities")
        if (
            cleaned_data.get("active")
            and capabilities is not None
            and self.instance.has_assigned_auditors()
            and AUDITOR_INCOMPATIBLE_CAPABILITIES.intersection(
                capabilities.values_list("code", flat=True)
            )
        ):
            self.add_error(
                "capabilities",
                "Papéis de gestão de conformidade não podem ser atribuídos a um Auditor.",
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
        self.fields["user"].queryset = (
            get_user_model().objects.order_by("first_name", "last_name", "username")
        )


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
        "summary": "Registre a análise da fiscalização, os resultados apurados e as ocorrências do período."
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


class GovernanceObjectiveForm(StyledModelForm):
    class Meta:
        model = GovernanceObjective
        fields = "__all__"
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
            "target_description": forms.Textarea(attrs={"rows": 3}),
            "start_date": forms.DateInput(attrs={"type": "date"}),
            "target_date": forms.DateInput(attrs={"type": "date"}),
        }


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


class NormativeInstrumentForm(StyledModelForm):
    class Meta:
        model = NormativeInstrument
        fields = ["code", "kind", "unit", "owner", "visibility"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["owner"].queryset = (
            get_user_model().objects.filter(is_active=True).order_by("first_name", "last_name", "username")
        )

    def clean(self):
        data = super().clean()
        if data.get("owner") and not _user_acts_in_unit(data["owner"], data.get("unit")):
            self.add_error("owner", "O responsável deve atuar no escopo do normativo.")
        return data


class NormativeRevisionForm(StyledModelForm):
    field_descriptions = {
        "file": "Selecione um PDF sem conteúdo ativo, com no máximo 20 MiB.",
    }

    class Meta:
        model = NormativeRevision
        fields = [
            "title",
            "summary",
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
            "published_on": forms.DateInput(attrs={"type": "date"}),
            "effective_from": forms.DateInput(attrs={"type": "date"}),
            "effective_to": forms.DateInput(attrs={"type": "date"}),
            "next_review": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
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
                "hx-target": "#control-picker-results",
                "hx-trigger": "change",
                "hx-include": "#control-picker-selected input",
                "data-control-catalog": "true",
            }
        )

    def clean(self):
        data = super().clean()
        source_kind = data.get("source_kind")
        upload = data.get("file")
        url = data.get("url")
        if source_kind == NormativeSourceKind.LINK:
            if self.files.get(self.add_prefix("file")):
                self.add_error("file", "Uma revisão em link não pode possuir arquivo.")
            data["file"] = False
        if source_kind == NormativeSourceKind.FILE and not upload and not self.instance.file:
            self.add_error("file", "Selecione o arquivo PDF.")
        if source_kind == NormativeSourceKind.LINK and not url:
            self.add_error("url", "Informe o link oficial.")
        release = data.get("catalog_release")
        controls = data.get("controls")
        if release and controls and controls.exclude(release=release).exists():
            self.add_error("controls", "Todos os controles devem pertencer ao catálogo selecionado.")
        if not controls:
            self.add_error("controls", "Selecione ao menos um controle SCF.")
        return data


class GovernanceRiskForm(StyledModelForm):
    class Meta:
        model = GovernanceRisk
        fields = "__all__"
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
            "treatment_plan": forms.Textarea(attrs={"rows": 4}),
            "due_date": forms.DateInput(attrs={"type": "date"}),
            "next_review": forms.DateInput(attrs={"type": "date"}),
        }


class PerformanceIndicatorForm(StyledModelForm):
    class Meta:
        model = PerformanceIndicator
        fields = "__all__"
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
        targets = [item for item in [cleaned.get("service"), cleaned.get("process")] if item]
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
            for field in self.secret_fields:
                if not cleaned.get(field):
                    cleaned[field] = getattr(self.instance, field)
        return cleaned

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
