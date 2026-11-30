from __future__ import annotations

import json
import secrets
import uuid
from datetime import timedelta
from itertools import groupby
from urllib.parse import urlencode
from uuid import UUID
from zoneinfo import available_timezones

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.db.models import Q
from django.forms.models import ModelChoiceIterator
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format, number_format
from django.utils.html import format_html
from django.utils.text import slugify
from django.utils.translation import get_language, gettext, gettext_lazy
from django.views.decorators.debug import sensitive_variables

from compliance.models import ProgramControl, SCFControl
from core.fields import MoneyFormField
from core.forms import PASSWORD_POLICY_HELP_TEXT, label_blank_choice, picker_label
from core.holder_forms import (
    VISIBILITY_FIELDS,
    VISIBILITY_SECTION,
    HolderFormMixin,
    add_visibility,
    clean_visibility,
    holderize,
)
from core.local_accounts import clean_account_username
from core.localization import (
    format_date,
    format_money,
    format_number,
    money_label,
    money_quantum,
    reference_label,
    validate_money,
)
from core.models import (
    CONFIGURATION_CAPABILITIES,
    KEY_ID_BYTES,
    AccessRole,
    Capability,
    CapabilityCategory,
    CapabilityCode,
    EmailServiceConfiguration,
    JobPosition,
    JobPositionKind,
    OrganizationUnit,
    Position,
    PositionLeadership,
    Role,
    RoleAssignment,
    SegregationRule,
    UserIdentity,
    UserIdentitySource,
)
from core.people import people
from core.permissions import authorized_queryset, missing_read_capabilities, missing_read_message
from core.semver_forms import configure_version_form
from core.widgets import PrivateFileInput
from governance.models import (
    DEFAULT_IMPACT_LABELS,
    DEFAULT_PROBABILITY_LABELS,
    Application,
    BudgetAppropriation,
    ChangeAssessment,
    ConfigurationItem,
    ContinuityExercise,
    ContinuityPlan,
    Contract,
    ContractAssignment,
    ContractInstrument,
    ContractObligation,
    ContractPerformanceReview,
    ContractPhase,
    ContractRenewalDecision,
    ContractStatus,
    Criticality,
    EvaluationState,
    ExerciseOutcome,
    FinancialEntry,
    FinancialEntryType,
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
    InstrumentType,
    ITProcess,
    Lifecycle,
    MeasurementState,
    PerformanceIndicator,
    PlanningActionUpdate,
    PlanningArtifactKind,
    PlanningBudgetItem,
    PlanningCycle,
    PlanningDecisionOutcome,
    PlanningFoundationRevision,
    PlanningGuidingDocument,
    PlanningIndicatorCommitment,
    PlanningNeed,
    PlanningNeedAlignment,
    PlanningNeedCampaign,
    PlanningObjectiveUpdate,
    PlanningPersonnelUpdate,
    PlanningRiskUpdate,
    PlanningTeamMember,
    PlanningTemplate,
    Product,
    Publication,
    ReferenceValue,
    ReferenceValueKind,
    RenewalState,
    RiskCategoryTolerance,
    RiskFactor,
    RiskPolicy,
    Service,
    Supplier,
    SupplierEvaluation,
    TopologyEdge,
    TopologyNode,
    default_level_matrix,
)
from governance.models.contracts import RECORDED_ENTRY_MESSAGE
from governance.models.indicators import (
    PERIODICITY_MONTHS,
    validate_measurement_overlap,
    validate_measurement_period,
)
from governance.models.planning import PlanningScope, planning_period_end
from governance.services.topology import (
    keep_hidden_managed_services,
    process_services,
    set_process_services,
)
from integrations.models import GLPIConnection


def _user_acts_in_unit(user, unit) -> bool:
    scope = Q(unit__isnull=True)
    if unit is not None:
        scope |= Q(unit=unit)
    return RoleAssignment.objects.filter(scope, user=user, role__active=True).exists()


FIELD_LABELS = {
    "instrument": gettext_lazy("Instrument"),
    "execution_unit": gettext_lazy("Executing unit"),
    "estimated_person_days": gettext_lazy("Estimated person-days"),
    "initiative_type": gettext_lazy("Initiative type"),
    "expense_nature": gettext_lazy("Expense nature"),
    "available_budget": gettext_lazy("Available budget"),
    "available_person_days": gettext_lazy("Available person-days"),
    "operating_person_days": gettext_lazy("Capacity reserved for ongoing operations"),
    "theme": gettext_lazy("Strategic theme"),
    "acceptance_criteria": gettext_lazy("Acceptance criteria"),
    "baseline_progress_percent": gettext_lazy("Initial progress (%)"),
    "baseline_status": gettext_lazy("Initial situation"),
    "baseline_value": gettext_lazy("Reference value"),
    "competency_gap": gettext_lazy("Need for training or personnel"),
    "document_revision": gettext_lazy("Review of the organizational document"),
    "estimated_cost": gettext_lazy("Estimated cost"),
    "estimated_people": gettext_lazy("Estimated number of people"),
    "funding_source": gettext_lazy("Source of resources"),
    "goal": gettext_lazy("Target"),
    "linked_risk": gettext_lazy("Related corporate risk"),
    "need": gettext_lazy("Need"),
    "planned_amount": gettext_lazy("Estimated value"),
    "planned_response": gettext_lazy("Planned response"),
    "reason": gettext_lazy("Reason"),
    "state": gettext_lazy("Status"),
    "strategic_objective": gettext_lazy("Strategic IT objective"),
    "template_section": gettext_lazy("Model section"),
    "treatment": gettext_lazy("Risk treatment"),
    "trigger": gettext_lazy("Risk trigger"),
    "contingency": gettext_lazy("Contingency action"),
    "linked_indicators": gettext_lazy("Monitoring indicators (KPI)"),
    "indicator_commitments": gettext_lazy("Indicator targets"),
    "needs": gettext_lazy("Needs met"),
    "governance_risks": gettext_lazy("Related corporate risks"),
    "achieved_rpo_hours": gettext_lazy("RPO achieved (hours)"),
    "achieved_rto_hours": gettext_lazy("RTO achieved (hours)"),
    "action_due": gettext_lazy("Action deadline"),
    "action_responsible": gettext_lazy("Responsible for the conclusion"),
    "action_completion_notes": gettext_lazy("Observation of conclusion"),
    "action_evidence_url": gettext_lazy("Evidence address"),
    "action_plan": gettext_lazy("Action plan"),
    "activation_criteria": gettext_lazy("Activation criteria"),
    "active": gettext_lazy("Active"),
    "actual_value": gettext_lazy("Value determined"),
    "amount": gettext_lazy("Amount"),
    "api_version": gettext_lazy("API version"),
    "app_token": gettext_lazy("Application token"),
    "audience": gettext_lazy("Target audience"),
    "availability_target": gettext_lazy("Availability target (%)"),
    "base_url": gettext_lazy("GLPI base address"),
    "body": gettext_lazy("Content"),
    "business_capability": gettext_lazy("Business capability"),
    "calculation_method": gettext_lazy("Method of calculation"),
    "category": gettext_lazy("Category"),
    "change_type": gettext_lazy("Type of change"),
    "client_id": gettext_lazy("OAuth client identifier"),
    "client_secret": gettext_lazy("OAuth customer secret"),
    "closed_at": gettext_lazy("Closing date"),
    "tax_id": gettext_lazy("Tax identifier"),
    "tax_country": gettext_lazy("Issuing country"),
    "code": gettext_lazy("Code"),
    "communication_plan": gettext_lazy("Communication plan"),
    "compliance_score": gettext_lazy("Compliance (1–5)"),
    "contract": gettext_lazy("Contract"),
    "contracts": gettext_lazy("Contracts"),
    "corrective_actions": gettext_lazy("Remedial actions"),
    "criticality": gettext_lazy("Criticality"),
    "decided_on": gettext_lazy("Date of decision"),
    "decision": gettext_lazy("Decision"),
    "decision_body": gettext_lazy("Decision-making body"),
    "deduction_amount": gettext_lazy("Deduction value"),
    "deduction_rule": gettext_lazy("Rule of deduction"),
    "dependencies": gettext_lazy("Critical dependencies"),
    "description": gettext_lazy("Description"),
    "direction": gettext_lazy("Target direction"),
    "document_url": gettext_lazy("Document address"),
    "due_date": gettext_lazy("Deadline"),
    "email": gettext_lazy("E-mail"),
    "enabled": gettext_lazy("Active"),
    "end_date": gettext_lazy("End date"),
    "entry_type": gettext_lazy("Entry type"),
    "escalation_contact": gettext_lazy("Escalation contact"),
    "evaluator": gettext_lazy("Evaluator"),
    "evidence_url": gettext_lazy("Evidence address"),
    "exercise_type": gettext_lazy("Type of exercise"),
    "external_reference": gettext_lazy("Change reference"),
    "file": gettext_lazy("CSV file"),
    "findings": gettext_lazy("Findings"),
    "first_name": gettext_lazy("Name"),
    "fiscal_year": gettext_lazy("Fiscal year"),
    "frequency": gettext_lazy("Frequency"),
    "glpi_url": gettext_lazy("Address in GLPI"),
    "gross_amount": gettext_lazy("Gross value of the period"),
    "identifier": gettext_lazy("Identifier"),
    "impact": gettext_lazy("Inherent impact (1–5)"),
    "implementation_notes": gettext_lazy("Post-implementation review"),
    "inputs": gettext_lazy("Inputs"),
    "instrument_type": gettext_lazy("Instrument type"),
    "is_active": gettext_lazy("Active"),
    "label": gettext_lazy("Label"),
    "last_name": gettext_lazy("Surname"),
    "last_review": gettext_lazy("Last revision"),
    "led_by": gettext_lazy("Exercise lead"),
    "legal_name": gettext_lazy("Legal name"),
    "lifecycle": gettext_lazy("Lifecycle"),
    "likelihood": gettext_lazy("Probability (1–5)"),
    "measurements": gettext_lazy("Measurements approved"),
    "management_level": gettext_lazy("Management level"),
    "name": gettext_lazy("Name"),
    "nature": gettext_lazy("Nature"),
    "mandate": gettext_lazy("Mandate and authority"),
    "navigation_order": gettext_lazy("Navigation order"),
    "next_review": gettext_lazy("Next revision"),
    "notes": gettext_lazy("Notes"),
    "number": gettext_lazy("Number"),
    "oauth_password": gettext_lazy("Password OAuth"),
    "oauth_username": gettext_lazy("OAuth user"),
    "object": gettext_lazy("Subject matter of the contract"),
    "objective": gettext_lazy("Objective"),
    "occurred_on": gettext_lazy("Date of occurrence"),
    "outcome": gettext_lazy("Result"),
    "outputs": gettext_lazy("Outputs"),
    "owner": gettext_lazy("Owner"),
    "approval_body": gettext_lazy("Approving body"),
    "catalog_release": gettext_lazy("SCF catalog version"),
    "effective_from": gettext_lazy("Start of validity"),
    "effective_to": gettext_lazy("End of term"),
    "issuer": gettext_lazy("Issuer"),
    "jurisdiction": gettext_lazy("Jurisdiction"),
    "source_kind": gettext_lazy("Official source"),
    "visibility": gettext_lazy("Visibility"),
    "parent": gettext_lazy("Upper unit"),
    "payment_process": gettext_lazy("Payment procedure"),
    "penalty_terms": gettext_lazy("Penalties"),
    "period_end": gettext_lazy("End of period"),
    "period_start": gettext_lazy("Start of period"),
    "periodicity": gettext_lazy("Frequency"),
    "phase": gettext_lazy("Phase"),
    "planned_end": gettext_lazy("Planned end"),
    "planned_start": gettext_lazy("Planned start"),
    "probability": gettext_lazy("Inherent probability (1–5)"),
    "process": gettext_lazy("Process"),
    "process_reference": gettext_lazy("Case reference"),
    "processes": gettext_lazy("Processes"),
    "procurement_process": gettext_lazy("Procurement reference"),
    "progress_percent": gettext_lazy("Progress (%)"),
    "purpose": gettext_lazy("Purpose"),
    "quality_score": gettext_lazy("Quality (1–5)"),
    "rationale": gettext_lazy("Reason"),
    "recommendation": gettext_lazy("Recommendation for acceptance"),
    "recovery_procedure": gettext_lazy("Recovery procedure"),
    "reference": gettext_lazy("Reference"),
    "reference_month": gettext_lazy("Reference month"),
    "registration": gettext_lazy("Registration"),
    "relation": gettext_lazy("Relationship"),
    "renewal_started_at": gettext_lazy("Start of renewal"),
    "request_instructions": gettext_lazy("Request instructions"),
    "request_url": gettext_lazy("Address to request"),
    "requester": gettext_lazy("Requester"),
    "residual_impact": gettext_lazy("Residual impact (1–5)"),
    "residual_probability": gettext_lazy("Residual probability (1–5)"),
    "response": gettext_lazy("Risk response"),
    "role": gettext_lazy("Role"),
    "rpo_hours": gettext_lazy("RPO (hours)"),
    "rto_hours": gettext_lazy("RTO (hours)"),
    "scheduled_for": gettext_lazy("Planned date"),
    "sequence": gettext_lazy("Sequence"),
    "service": gettext_lazy("Service"),
    "service_contact": gettext_lazy("Service desk contact"),
    "service_hours": gettext_lazy("Opening hours"),
    "service_type": gettext_lazy("Type of service"),
    "services": gettext_lazy("Services"),
    "products": gettext_lazy("Products"),
    "applications": gettext_lazy("Applications"),
    "configuration_items": gettext_lazy("Configuration items"),
    "product": gettext_lazy("Product"),
    "application": gettext_lazy("Application"),
    "configuration_item": gettext_lazy("Configuration item"),
    "signed_at": gettext_lazy("Date of signature"),
    "slug": gettext_lazy("URL ID"),
    "sort_order": gettext_lazy("Display order"),
    "source": gettext_lazy("Origin"),
    "source_reference": gettext_lazy("Source reference"),
    "start_date": gettext_lazy("Start date"),
    "status": gettext_lazy("Status"),
    "strategy": gettext_lazy("Strategy"),
    "summary": gettext_lazy("Summary"),
    "supplier": gettext_lazy("Supplier"),
    "support_contact": gettext_lazy("Support contact"),
    "support_score": gettext_lazy("Support (1–5)"),
    "sync_interval_minutes": gettext_lazy("Synchronization interval (minutes)"),
    "target": gettext_lazy("Destination"),
    "target_date": gettext_lazy("Target date"),
    "target_description": gettext_lazy("Expected result"),
    "target_nodes": gettext_lazy("Processes, services, products, applications, CIs or contracts affected"),
    "target_value": gettext_lazy("Target value"),
    "timeliness_score": gettext_lazy("Compliance with deadlines (1–5)"),
    "title": gettext_lazy("Title"),
    "trade_name": gettext_lazy("Trade name"),
    "treatment_plan": gettext_lazy("Treatment plan"),
    "unit": gettext_lazy("Unit"),
    "unit_of_measure": gettext_lazy("Unit of measurement"),
    "user": gettext_lazy("User"),
    "user_token": gettext_lazy("User token"),
    "username": gettext_lazy("Username"),
    "verify_tls": gettext_lazy("Validate TLS certificate"),
    "warning_value": gettext_lazy("Attention limit"),
    "webhook_secret": gettext_lazy("Webhook secret"),
    "budget_item": gettext_lazy("Budget item"),
    "committed_amount": gettext_lazy("Committed value"),
    "covered_units": gettext_lazy("Units concerned"),
    "diagnosis_visibility": gettext_lazy("Visibility of diagnosis"),
    "executed_amount": gettext_lazy("Executed value"),
    "execution_capacity": gettext_lazy("Execution capacity"),
    "expected_outcome": gettext_lazy("Expected result"),
    "final_body": gettext_lazy("Body of the final draft"),
    "ict_organization": gettext_lazy("IT organization and capacity"),
    "indicator": gettext_lazy("Plan indicator"),
    "instructions": gettext_lazy("Instructions"),
    "introduction": gettext_lazy("Introduction"),
    "inventory_body": gettext_lazy("Inventory body"),
    "justification": gettext_lazy("Reason"),
    "methodology": gettext_lazy("Methodology"),
    "mode": gettext_lazy("Modality"),
    "monitoring_cadence": gettext_lazy("Monitoring frequency"),
    "narrative": gettext_lazy("Period report"),
    "narrative_visibility": gettext_lazy("Visibility of narrative content"),
    "organizational_strategies": gettext_lazy("Organizational strategies"),
    "preparation_body": gettext_lazy("Body of the work plan"),
    "preparation_visibility": gettext_lazy("Visibility of the preparation"),
    "presentation": gettext_lazy("Presentation"),
    "previous_plan_results": gettext_lazy("Results of the previous plan"),
    "risk": gettext_lazy("Risk of the plan"),
    "alignment_rationale": gettext_lazy("General justification of alignment"),
    "strategic_plan_revision": gettext_lazy("Approved revision of the IT strategic plan"),
    "template": gettext_lazy("Template"),
    "terms_and_abbreviations": gettext_lazy("Terms and abbreviations"),
    "work_end": gettext_lazy("End of work plan"),
    "work_plan": gettext_lazy("Work plan"),
    "work_start": gettext_lazy("Start of work plan"),
    "year": gettext_lazy("Year"),
}

FIELD_DESCRIPTIONS = {
    "risk_factors": gettext_lazy("Register causes and conditions that favor the risk event."),
    "observations": gettext_lazy(
        "Record observations of the follow-up, without altering the historical evaluation."
    ),
    "external_decision_required": gettext_lazy(
        "Mark when treatment depends on documented external decision."
    ),
    "requested_resources": gettext_lazy("Describe the appeals submitted for external deliberation."),
    "external_decisions": gettext_lazy(
        "Register formalized decisions externally through PDF, by authorized IT user."
    ),
    "annex": gettext_lazy(
        "Choose the thematic annex that will be approved along with this revision of the plan."
    ),
    "analysis": gettext_lazy("Analyze the results obtained, indicating the evidence and deviations found."),
    "has_deviation": gettext_lazy("Mark when the results get away from the planned commitment."),
    "disposition": gettext_lazy(
        "Record the decision arising from the evaluation or destination of the proposal."
    ),
    "verification": gettext_lazy("Describe the verification and evidence of improvement effectiveness."),
    "task": gettext_lazy("Link the task that will carry out action, preserving traceability."),
    "acceptance_criteria": gettext_lazy("Describe the conditions that will prove the delivery of the mark."),
    "baseline_progress_percent": gettext_lazy("Enter the progress known at the start of the review."),
    "baseline_status": gettext_lazy("Record the reference situation that will be frozen in the plan."),
    "baseline_value": gettext_lazy(
        "Please enter the initial value of the indicator to compare with the target."
    ),
    "competency_gap": gettext_lazy("Describe the skills or capacity that need to be developed."),
    "document_revision": gettext_lazy(
        "Select the current organizational review that supports this planning."
    ),
    "estimated_cost": gettext_lazy("Report the cost estimate of the action."),
    "estimated_people": gettext_lazy("Tell us how many people are scheduled for this response."),
    "funding_source": gettext_lazy("Identify the intended origin of budget resources."),
    "goal": gettext_lazy("Select the goal to which this action will contribute."),
    "linked_risk": gettext_lazy(
        "Link the risk to the central register. Risks above tolerance or the escalation threshold require this link."
    ),
    "risk_register_justification": gettext_lazy(
        "For risks below the organizational limits, justify why monitoring can remain only in the plan."
    ),
    "need": gettext_lazy("Select an accepted need from the inventory of this review."),
    "planned_amount": gettext_lazy("Enter the estimated budget value for this item and fiscal year."),
    "planned_response": gettext_lazy("Describe how the need for staff or training will be met."),
    "reason": gettext_lazy("Explain the reasons for the decision to guide your future review."),
    "strategic_objective": gettext_lazy("Select the IT strategic goal that guides this goal."),
    "template_section": gettext_lazy("Choose the section of the template to which this content belongs."),
    "treatment": gettext_lazy("Describe the preventive measures envisaged to address this risk."),
    "trigger": gettext_lazy("Event or signal showing that the risk is occurring."),
    "contingency": gettext_lazy("What will be done if the risk occurs."),
    "linked_indicators": gettext_lazy(
        "Operational indicators that track the action. Key results are chosen separately."
    ),
    "indicator_commitments": gettext_lazy("Select the indicator commitments associated with this goal."),
    "needs": gettext_lazy("Select the accepted needs that will be met by this action."),
    "governance_risks": gettext_lazy("Select existing risks to maintain traceability of the action."),
    "approval_body": gettext_lazy("Select the governance body that approves this normative review."),
    "achieved_rpo_hours": gettext_lazy("Report the maximum loss of data observed during exercise in hours."),
    "achieved_rto_hours": gettext_lazy(
        "Enter the time, in hours, needed to restore the service in the exercise."
    ),
    "action_due": gettext_lazy(
        "Please provide the deadline for completion of corrective or improvement actions."
    ),
    "action_responsible": gettext_lazy(
        "Select the person who executed or validated the completion of the action plan."
    ),
    "action_completion_notes": gettext_lazy("Describe the result achieved and any remaining pending items."),
    "action_evidence_url": gettext_lazy(
        "Enter the address of the evidence that the action plan is complete."
    ),
    "action_plan": gettext_lazy("Describe the measures defined to improve the supplier’s performance."),
    "activation_criteria": gettext_lazy(
        "Describe the conditions that determine when the plan should be triggered."
    ),
    "actual_value": gettext_lazy("Enter the indicator's result for the period."),
    "amount": gettext_lazy("Enter the amount of this financial entry."),
    "api_version": gettext_lazy("Enter the API version used to communicate with GLPI."),
    "app_token": (
        gettext_lazy(
            "Enter the legacy API application token. GLPI 10 and GLPI 11 require it for suppliers, contracts and links."
        )
    ),
    "audience": gettext_lazy("Describe who uses or is attended by the service."),
    "availability_target": gettext_lazy("Report the percentage of availability released to the service."),
    "base_url": gettext_lazy(
        "Please enter the base address of the GLPI installation, including http or https."
    ),
    "body": gettext_lazy("Write the full content that will be displayed on the organizational page."),
    "catalog_release": gettext_lazy(
        "Select the version of the SCF used to map the controls of this revision."
    ),
    "chair": gettext_lazy("Select the person who chairs the governance body."),
    "business_capability": gettext_lazy("Select the business capability the service supports."),
    "calculation_method": gettext_lazy("Explain how the indicator value should be calculated."),
    "change_type": gettext_lazy("Select the classification of the change to assess."),
    "client_id": gettext_lazy("Enter the OAuth client identifier configured in GLPI 11."),
    "client_secret": gettext_lazy("Enter the OAuth client secret configured in GLPI 11."),
    "closed_at": gettext_lazy(
        "Please state the date on which the exercise and its actions have been terminated."
    ),
    "tax_country": gettext_lazy("Country that issued the supplier’s tax identifier."),
    "supplier_tax_country": gettext_lazy(
        "Issuing country to use when importing a new tax identifier from GLPI."
    ),
    "default_language": gettext_lazy("Language used when no account or browser preference is available."),
    "time_zone": gettext_lazy("Time zone used to display dates and times for this organization."),
    "currency": gettext_lazy(
        "Currency used throughout the installation. It cannot change after financial values are recorded."
    ),
    "payment_term_days": gettext_lazy(
        "Days between a recognized obligation and its expected payment; drives the projected cash flow."
    ),
    "require_tax_id": gettext_lazy("Mark contracts incomplete when the supplier has no tax identifier."),
    "require_procurement_reference": gettext_lazy(
        "Mark contracts incomplete when no procurement reference is recorded."
    ),
    "require_technical_reviewer": gettext_lazy(
        "Mark contracts incomplete when no technical reviewer is assigned."
    ),
    "require_administrative_reviewer": gettext_lazy(
        "Mark contracts incomplete when no administrative reviewer is assigned."
    ),
    "require_procurement_documents": gettext_lazy(
        "Require the demand request for every procurement, and the business case and terms of reference "
        "before supplier selection."
    ),
    "tax_id": gettext_lazy("Enter the supplier’s tax identifier, if available."),
    "communication_plan": gettext_lazy("Describe how stakeholders will be reported during the contingency."),
    "compliance_score": gettext_lazy(
        "Rate compliance with contractual standards and obligations from 1 to 5."
    ),
    "contract": gettext_lazy("Select the contract related to this record."),
    "contracts": gettext_lazy("Select the related contracts."),
    "controls": gettext_lazy("Select the SCF controls served or referenced by this document."),
    "corrective_actions": gettext_lazy("Describe the actions needed to correct the exercise findings."),
    "criticality": gettext_lazy(
        "Select the impact of the unavailability of the service for the organization."
    ),
    "deduction_amount": gettext_lazy("Please state the value of the deduction applied during the period."),
    "deduction_rule": gettext_lazy(
        "Describe the contractual rule used to calculate deductions, where applicable."
    ),
    "dependencies": gettext_lazy("List the resources, suppliers or services needed for recovery."),
    "direction": gettext_lazy("Please indicate whether higher or lower values represent better performance."),
    "document_url": gettext_lazy("Enter the address of the related document."),
    "effective_from": gettext_lazy("Enter the date from which the revision takes effect."),
    "effective_to": gettext_lazy("Tell the end of the term when it is."),
    "enabled": gettext_lazy("Specify whether the integration should perform synchronizations."),
    "escalation_contact": gettext_lazy("Enter who to contact when support needs to be escalated."),
    "evaluator": gettext_lazy("Select the person responsible for the supplier evaluation."),
    "exercise_type": gettext_lazy("Select the type of test that will validate the plan."),
    "external_reference": gettext_lazy(
        "Enter the internal or GLPI reference. Leave empty to generate a local reference."
    ),
    "file": gettext_lazy("Select the CSV file in UTF-8 that contains the contracts to import."),
    "findings": gettext_lazy("Register the facts, problems and opportunities identified in the evaluation."),
    "frequency": gettext_lazy("Select how often the obligation must be fulfilled."),
    "glpi_url": gettext_lazy("Please enter the direct address of the change in GLPI."),
    "gross_amount": gettext_lazy("Enter the period total before deductions."),
    "impact": gettext_lazy("Rate the inherent impact if the risk occurs, from 1 to 5."),
    "implementation_notes": gettext_lazy(
        "Record the result of the change and the conclusions of the post-implementation review."
    ),
    "inputs": gettext_lazy("Describe the information, events or resources needed to start the process."),
    "instrument_type": gettext_lazy(
        "Select whether the instrument is the original contract, an addendum or an administrative change."
    ),
    "institutional_description": gettext_lazy(
        "Describe the mission and organizational context of the organization."
    ),
    "is_active": gettext_lazy("Please indicate if the person can be selected from the other entries."),
    "issuer": gettext_lazy("Enter the organization, authority or unit that issued the instrument."),
    "jurisdiction": gettext_lazy("Enter the territory, sector or scope where the instrument applies."),
    "label": gettext_lazy("Enter the text shown in the selection options."),
    "led_by": gettext_lazy("Select the person who will coordinate the continuity exercise."),
    "lifecycle": gettext_lazy("Select the current stage of the service life cycle."),
    "likelihood": gettext_lazy("Rate the probability of failure or the impact of the change from 1 to 5."),
    "measurements": gettext_lazy("Select the approved measurements that support the monitoring record."),
    "management_level": gettext_lazy("Rate the use of the indicator as strategic, tactical or operational."),
    "mandate": gettext_lazy("Describe the purpose, authority and duties of the governance body."),
    "members": gettext_lazy("Select the active members of the governance body."),
    "navigation_order": gettext_lazy("Enter the page position in the menu; smaller numbers appear first."),
    "oauth_password": gettext_lazy("Enter the technical user password used in OAuth authentication."),
    "oauth_username": gettext_lazy("Enter the technical user for OAuth authentication."),
    "object": gettext_lazy("Describe the object, purpose and main scope of the contract."),
    "organization_name": gettext_lazy("Please state the official name of the organization."),
    "outcome": gettext_lazy("Select the result obtained in the continuity exercise."),
    "outputs": gettext_lazy("Describe the results, deliveries or records produced by the process."),
    "parent": gettext_lazy("Select the unit immediately above in the hierarchy, if any."),
    "payment_process": gettext_lazy(
        "Please enter the number of the administrative process used for payments."
    ),
    "penalty_terms": gettext_lazy("Describe the penalties provided for in the event of non-compliance."),
    "period_end": gettext_lazy("Enter the last day of the evaluated period."),
    "period_start": gettext_lazy("Enter the first day of the evaluated period."),
    "periodicity": gettext_lazy("Select how often the indicator should be measured."),
    "phase": gettext_lazy("Select the current stage of the contractual cycle."),
    "probability": gettext_lazy("Rate the chance of the risk occurring before controls, from 1 to 5."),
    "process_reference": gettext_lazy("Enter the administrative process number for this financial entry."),
    "processes": gettext_lazy("Select the IT processes related to this record."),
    "procurement_process": gettext_lazy(
        "Please provide the number of the administrative procurement process."
    ),
    "progress_percent": gettext_lazy("Report the percentage already reached of the goal, from 0 to 100."),
    "purpose": gettext_lazy("Explain the result and the value that the process should produce."),
    "quality_score": gettext_lazy("Rate the supplier's delivery quality from 1 to 5."),
    "rationale": gettext_lazy("Explain the reasons, data and criteria underlying the decision."),
    "recommendation": gettext_lazy("Select the acceptance recommendation for the supervised period."),
    "recovery_procedure": gettext_lazy(
        "Describe, in order, the activities necessary to recover the service."
    ),
    "reference_month": gettext_lazy("Select the month and year to which the monitoring record refers."),
    "registration": gettext_lazy("Enter the person's employee number or another organizational identifier."),
    "relation": gettext_lazy("Select how the source item relates to the destination item."),
    "renewal_started_at": gettext_lazy("Enter when the contract renewal process started."),
    "request_instructions": gettext_lazy(
        "Explain the procedure and requirements for requesting the service."
    ),
    "request_url": gettext_lazy("Enter the web address (URL) where the service is requested."),
    "requester": gettext_lazy("Select the person or area that requested the change."),
    "residual_impact": gettext_lazy("Rate the impact after existing controls, from 1 to 5."),
    "residual_probability": gettext_lazy(
        "Rate the chance of occurrence after existing controls, from 1 to 5."
    ),
    "response": gettext_lazy("Select the strategy adopted to treat the risk."),
    "role": gettext_lazy("Select the role or responsibility assigned to the person."),
    "rpo_hours": gettext_lazy("Enter the maximum data loss, in hours, the service tolerates."),
    "rto_hours": gettext_lazy("Enter the maximum time, in hours, to restore the service."),
    "sequence": gettext_lazy(
        "Enter the order of the instrument within the contract; use zero for the original."
    ),
    "service_contact": gettext_lazy("Enter the supplier's support channels and contacts."),
    "service_hours": gettext_lazy("Enter the days and times when the service is available."),
    "service_type": gettext_lazy("Select the service classification from the catalog."),
    "services": gettext_lazy("Select services related to this record."),
    "products": gettext_lazy("Select the digital products related to this record."),
    "applications": gettext_lazy("Select the applications related to this record."),
    "configuration_items": gettext_lazy("Select the configuration items related to this record."),
    "product": gettext_lazy("Select the digital product to which this record refers."),
    "application": gettext_lazy("Select the application to which this record refers."),
    "configuration_item": gettext_lazy("Select the configuration item to which this record refers."),
    "expected_results": gettext_lazy("Describe the results that product evolution should achieve."),
    "slug": gettext_lazy("Enter the short, unique text that becomes part of the page address."),
    "sort_order": gettext_lazy("Enter the display order; smaller numbers appear first."),
    "mission": gettext_lazy("Register the mission declared at the organizational level."),
    "vision": gettext_lazy("Register the vision of the future declared in the organizational plan."),
    "values": gettext_lazy("Register organizational values, one per line."),
    "theme": (
        gettext_lazy(
            "Select the theme or strategic axis of the organizational plan that groups this organizational goal."
        )
    ),
    "institutional_objective": (
        gettext_lazy(
            "Select the organizational objective of the organizational plan to which the registration is linked."
        )
    ),
    "source_kind": gettext_lazy("Choose a single official source: PDF file or email address."),
    "source_reference": gettext_lazy("Enter the source used to verify or calculate the measurement."),
    "strategy": gettext_lazy("Select the main continuity strategy adopted for the service."),
    "support_contact": gettext_lazy("Enter the internal support channel or team."),
    "support_score": gettext_lazy("Rate the quality and effectiveness of the support provided, from 1 to 5."),
    "sync_interval_minutes": gettext_lazy(
        "Enter the interval, in minutes, between automatic synchronizations."
    ),
    "target_description": gettext_lazy(
        "Describe the measurable result that will prove the achievement of the objective."
    ),
    "target_nodes": gettext_lazy(
        "Select processes, services, configuration items or contracts affected by change."
    ),
    "target_value": gettext_lazy("Enter the value at which the target is met."),
    "timeliness_score": gettext_lazy("Rate the supplier's compliance with deadlines from 1 to 5."),
    "treatment_plan": gettext_lazy(
        "Describe the actions, responsible persons and deadlines for dealing with the risk."
    ),
    "unit_of_measure": gettext_lazy("Select the unit used to express the values of the indicator."),
    "url": gettext_lazy("Please enter the full address of the official source when the review uses a link."),
    "user": gettext_lazy("Select the person to whom the link or role will be assigned."),
    "user_token": (
        gettext_lazy(
            "Enter the token of a legacy API technical user. GLPI 10 and GLPI 11 require it for suppliers, contracts and links."
        )
    ),
    "verify_tls": gettext_lazy("Specify whether the GLPI HTTPS certificate should be validated."),
    "visibility": gettext_lazy("Set whether the content is internal or eligible for editorial publication."),
    "warning_value": gettext_lazy(
        "Enter the value where the warning range starts, before the target is missed."
    ),
    "webhook_secret": gettext_lazy("Enter the shared secret used to validate webhook calls."),
    "budget_item": gettext_lazy("Select the budget item whose execution you record in this period."),
    "committed_amount": gettext_lazy("Report the already committed value for the item in the period."),
    "covered_units": gettext_lazy("Select all units contemplated when the cycle has partial coverage."),
    "diagnosis_visibility": gettext_lazy(
        "Define the classification applicable to the structuring texts of the diagnosis."
    ),
    "executed_amount": gettext_lazy("Report the actual executed value for the item in the period."),
    "execution_capacity": gettext_lazy(
        "Describe people, resources and limitations that condition the implementation of ICT."
    ),
    "expected_outcome": gettext_lazy("Describe the benefit or verifiable result expected with the care."),
    "final_body": gettext_lazy("Select the body that decides on the final draft of the plan."),
    "ict_organization": gettext_lazy("Describe the current IT structure, governance and capabilities."),
    "indicator": gettext_lazy("Select the plan indicator whose result will be updated in this period."),
    "instructions": gettext_lazy("It orients the units on scope, criteria and how to register their needs."),
    "introduction": gettext_lazy("Present the context, purpose and scope of this review of the plan."),
    "inventory_body": gettext_lazy("Select the body that will decide on the consolidated inventory."),
    "justification": gettext_lazy("Explain the problem, opportunity or obligation that justifies the need."),
    "methodology": gettext_lazy(
        "Describe the method, steps and techniques adopted in the preparation of the planning."
    ),
    "mode": gettext_lazy(
        "Choose between a consolidated strategic/tactic IT plan document or two linked plans."
    ),
    "monitoring_cadence": gettext_lazy("Set the frequency of formal follow-up periods of the plan."),
    "narrative": gettext_lazy("Register context, results, deviations and actions related to the update."),
    "narrative_visibility": gettext_lazy(
        "Define the classification of the narrative texts of this documental review."
    ),
    "organizational_strategies": gettext_lazy(
        "Register the organizational guidelines and strategies to which the plan aligns."
    ),
    "preparation_body": gettext_lazy("Select the body that decides on the work plan."),
    "preparation_visibility": gettext_lazy(
        "Define the classification applicable to the structuring texts of the preparation."
    ),
    "presentation": gettext_lazy("Summarize the nature, validity and organizational purpose of the plan."),
    "previous_plan_results": gettext_lazy(
        "Evaluate deliveries, goals, pending items and learning from previous planning."
    ),
    "risk": gettext_lazy("Select the plan risk whose status you update in this period."),
    "alignment_rationale": (
        gettext_lazy(
            "Contextualize alignment; structured links with organizational objectives are registered separately."
        )
    ),
    "strategic_plan_revision": gettext_lazy(
        "In the separate IT tactical plan, select the approved revision of the IT strategic plan that supports the deployment."
    ),
    "template": gettext_lazy("Select the structure and organizational parameters applicable to the cycle."),
    "terms_and_abbreviations": gettext_lazy(
        "Register the acronyms and expressions necessary to understand the document."
    ),
    "work_plan": gettext_lazy(
        "Detail deliveries, responsibilities, milestones and approach to plan development."
    ),
}


def _limit_people(form, capability, units=None, **actions):
    """Offer only people who can act on the record (not readers or auditors), plus its current ones.

    ponytail: ``units`` None means any unit, for a unit picked in the same form; the services still check it.
    """
    from work.permissions import eligible_users

    for name, action in actions.items():
        form.fields[name].queryset = eligible_users(
            units, capability=capability, action=action, include=[getattr(form.instance, f"{name}_id", None)]
        )


class FieldlessErrorsMixin:
    """Show an error keyed to a field this form lacks as a form-level error.

    Model rules and services name the model's field; a form that does not offer it would
    otherwise make Django's add_error raise and the page answer 500.
    """

    def add_error(self, field, error):
        if field is None and hasattr(error, "error_dict"):
            keyed = {}
            for name, errors in error.error_dict.items():
                keyed.setdefault(name if name in self.fields else NON_FIELD_ERRORS, []).extend(errors)
            error = forms.ValidationError(keyed)
        super().add_error(field, error)


class StyledModelForm(FieldlessErrorsMixin, HolderFormMixin, forms.ModelForm):
    def _save_m2m(self):
        from governance.services.portfolio import preserve_hidden_portfolio_links

        preserve_hidden_portfolio_links(
            self.instance,
            self.cleaned_data,
            {
                name: field.queryset
                for name, field in self.fields.items()
                if name in {"products", "applications", "configuration_items"}
            },
        )
        super()._save_m2m()

    def _update_errors(self, errors):
        # Model.clean() restating a field the form already rejected ("This field is required.")
        # would show the same gap twice under it.
        if hasattr(errors, "error_dict"):
            errors.error_dict = {
                name: messages
                for name, messages in errors.error_dict.items()
                if name == NON_FIELD_ERRORS or name not in self._errors
            }
        super()._update_errors(errors)

    field_labels: dict[str, str] = {}
    field_descriptions: dict[str, str] = {}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        configure_version_form(self)
        labels = FIELD_LABELS | self.field_labels
        descriptions = FIELD_DESCRIPTIONS | self.field_descriptions
        for field in self.fields.values():
            label_blank_choice(field)
            # Model dates default to a text box; use the native picker (month pickers stay as they are).
            if isinstance(field.widget, forms.DateInput) and field.widget.input_type in {"text", "date"}:
                field.widget.input_type = "date"
                field.widget.format = "%Y-%m-%d"
                # The native picker follows the control's language, not the browser's UI locale.
                field.widget.attrs.setdefault("lang", get_language())
            if isinstance(field.widget, forms.Textarea) and str(field.widget.attrs.get("rows")) == "10":
                field.widget.attrs["rows"] = 4
            if isinstance(field.widget, (forms.CheckboxSelectMultiple, forms.RadioSelect)):
                pass
            elif isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs.setdefault("class", "ui-choice")
            elif isinstance(field.widget, (forms.Select, forms.SelectMultiple)):
                field.widget.attrs.setdefault("class", "ui-select")
            else:
                field.widget.attrs.setdefault("class", "ui-input")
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
                # The record's current people (FK value or M2M members) stay offered, or an edit drops them.
                current = [current_id]
                if isinstance(field, forms.ModelMultipleChoiceField):
                    current += [getattr(user, "pk", user) for user in self.initial.get(name) or ()]
                field.queryset = people(
                    field.queryset.filter(Q(is_active=True, is_superuser=False) | Q(pk__in=current)),
                    current,
                ).order_by("first_name", "last_name", "username")
                field.label_from_instance = picker_label
            if model in (OrganizationUnit, get_user_model()) and not isinstance(
                field.widget, (forms.CheckboxSelectMultiple, forms.RadioSelect)
            ):
                field.widget.attrs["data-searchable"] = "true"


class ReviewerAssignmentForm(forms.Form):
    reviewer = forms.ModelChoiceField(
        label=gettext_lazy("Responsible reviewer"),
        queryset=get_user_model().objects.none(),
        empty_label=gettext_lazy("Select a person"),
        widget=forms.Select(attrs={"class": "ui-select"}),
    )

    def __init__(self, *args, reviewer_queryset, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["reviewer"].queryset = reviewer_queryset
        self.fields["reviewer"].label_from_instance = picker_label


class WorkflowReasonForm(forms.Form):
    reason = forms.CharField(
        label=gettext_lazy("Reason"),
        min_length=3,
        widget=forms.Textarea(
            attrs={
                "class": "ui-input",
                "rows": 3,
                "placeholder": gettext_lazy("Register the reason for maintaining the audit trail."),
            }
        ),
    )


class WorkflowReassignForm(ReviewerAssignmentForm):
    reason = WorkflowReasonForm.base_fields["reason"]


class WorkflowPreparerReassignForm(forms.Form):
    preparer = forms.ModelChoiceField(
        label=gettext_lazy("New preparer"),
        queryset=get_user_model().objects.none(),
        empty_label=gettext_lazy("Select a person"),
        widget=forms.Select(attrs={"class": "ui-select"}),
    )
    reason = WorkflowReasonForm.base_fields["reason"]

    def __init__(self, *args, preparer_queryset, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["preparer"].queryset = preparer_queryset
        self.fields["preparer"].label_from_instance = picker_label


class ServiceForm(StyledModelForm):
    field_descriptions = {
        "description": gettext_lazy(
            "This description appears in the service record and can be used in its public version after editorial approval."
        ),
    }

    layout_sections = (
        {"title": gettext_lazy("Identification"), "fields": ("name", "service_type", "description")},
        {
            "title": gettext_lazy("Scope and responsibility"),
            "fields": ("unit", "owner", "category", "business_capability", "criticality", "lifecycle"),
        },
        {
            "title": gettext_lazy("Access and support"),
            "fields": ("audience", "request_instructions", "request_url", "service_hours", "support_contact"),
        },
        {"title": gettext_lazy("Continuity"), "fields": ("availability_target", "rto_hours", "rpo_hours")},
    )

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
        self.fields["unit"].label = gettext("Unit")
        self.fields["owner"].label = gettext("Owner")
        if not self.instance._state.adding:
            # Stage changes go through transition_lifecycle, which checks reasons and dependents.
            del self.fields["lifecycle"]
        else:
            self.fields["lifecycle"].choices = [
                choice
                for choice in self.fields["lifecycle"].choices
                if choice[0] in {Lifecycle.PLANNED, Lifecycle.ACTIVE}
            ]

    def clean_owner(self):
        owner = self.cleaned_data.get("owner")
        if owner and not owner.is_active:
            raise forms.ValidationError(gettext("The current owner is inactive; select an active owner."))
        return owner

    class Meta:
        model = Service
        exclude = ["slug"]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
            "request_instructions": forms.Textarea(attrs={"rows": 3}),
        }


class ProductForm(ServiceForm):
    layout_sections = (
        {
            "title": gettext_lazy("Identification"),
            "fields": ("name", "description", "purpose", "audience", "expected_results"),
        },
        {
            "title": gettext_lazy("Scope and responsibility"),
            "fields": ("unit", "owner", "criticality", "lifecycle"),
        },
        {"title": gettext_lazy("Continuity"), "fields": ("rto_hours", "rpo_hours")},
    )

    field_descriptions = {
        "purpose": gettext_lazy(
            "Describe the need met by the product and the expected value for your audience."
        ),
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
            "rto_hours",
            "rpo_hours",
        ]


class ApplicationForm(ServiceForm):
    layout_sections = (
        {"title": gettext_lazy("Identification"), "fields": ("name", "description")},
        *ServiceForm.layout_sections[1:],
    )
    field_descriptions = {
        "description": gettext_lazy(
            "Describe the application purpose, main integrations, and operational scope."
        ),
    }

    class Meta(ServiceForm.Meta):
        model = Application


class ConfigurationItemForm(ServiceForm):
    layout_sections = (
        {"title": gettext_lazy("Identification"), "fields": ("name", "description")},
        *ServiceForm.layout_sections[1:],
    )
    field_descriptions = {
        "description": gettext_lazy(
            "Describe the technical role, hosted components, and operational dependencies of this item."
        ),
    }

    class Meta(ServiceForm.Meta):
        model = ConfigurationItem


class ITProcessForm(StyledModelForm):
    layout_sections = (
        {
            "title": gettext_lazy("Identification"),
            "fields": ("code", "name", "description", "purpose", "category", "parent"),
        },
        {
            "title": gettext_lazy("Process classification hierarchy"),
            "fields": ("classification_level", "apqc_edition", "apqc_version", "apqc_element_id"),
        },
        {
            "title": gettext_lazy("Scope and responsibility"),
            "fields": ("unit", "owner", "criticality", "lifecycle"),
        },
        {
            "title": gettext_lazy("Process operation"),
            "fields": ("inputs", "outputs", "workflow_keys", "services", "managed_services"),
        },
        {
            "title": gettext_lazy("Continuity and review"),
            "fields": ("rto_hours", "rpo_hours", "last_review", "next_review", "document_url"),
        },
        {"title": gettext_lazy("Execution"), "fields": ("flow_type", "default_for_flow_type")},
        VISIBILITY_SECTION,
    )
    field_presentation = {"code": {"size": "medium"}, "name": {"size": "wide"}}

    services = forms.ModelMultipleChoiceField(
        queryset=Service.objects.none(), required=False, label=gettext_lazy("Services used")
    )
    workflow_keys = forms.MultipleChoiceField(
        required=False,
        label=gettext_lazy("Supporting iGovManager workflows (association)"),
        widget=forms.CheckboxSelectMultiple,
        help_text=gettext_lazy(
            "Select the workflows that support this organizational process. Leave blank for processes performed outside iGovManager."
        ),
    )
    field_labels = {
        "parent": gettext_lazy("Parent process"),
        "category": gettext_lazy("Operational category"),
    }
    field_descriptions = {
        "category": gettext_lazy(
            "Select the operational category. This is separate from the process classification hierarchy."
        ),
        "criticality": gettext_lazy("Select the impact of the process interruption for the organization."),
        "document_url": gettext_lazy("Please provide the address of the official process documentation."),
        "lifecycle": gettext_lazy("Select the current stage of the process life cycle."),
        "parent": gettext_lazy(
            "Select the parent process, if any. Classified children must follow the next level."
        ),
        "classification_level": gettext_lazy(
            "Category → Process group → Process → Activity → Task. Leave blank until classified. A root may start at any level."
        ),
        "apqc_edition": gettext_lazy(
            "Enter the PCF edition, such as Cross-Industry or the industry-specific edition. Mapping is optional."
        ),
        "apqc_version": gettext_lazy("Enter the version of the selected PCF edition."),
        "apqc_element_id": gettext_lazy(
            "Enter the five-digit reference ID, not the dotted hierarchy number. Verify the mapping against the selected PCF; iGovManager does not verify taxonomy membership."
        ),
        "rpo_hours": gettext_lazy("Enter the maximum data loss, in hours, the process tolerates."),
        "rto_hours": gettext_lazy("Enter the maximum time, in hours, to restore the process."),
        "services": gettext_lazy(
            "Select the services this process depends on. Their outages appear in its impact analysis."
        ),
        "managed_services": gettext_lazy(
            "Select the services this process governs or operates, such as change or incident management. This does not create a dependency."
        ),
    }

    def __init__(
        self,
        *args,
        services_queryset=None,
        processes_queryset=None,
        user=None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        from governance.services.bpms_engine import can_set_default_process

        self._user = user
        self._can_set_default = can_set_default_process(user)
        from governance import process_reference
        from governance.process_links import workflow_entries

        groups = {}
        for row in workflow_entries():
            category = process_reference.localized(process_reference.ancestors(row["key"])[0])
            groups.setdefault(f"{category['code']} · {category['name']}", []).append(
                (row["key"], f"{row['code']} · {process_reference.localized(row)['name']}")
            )
        self.fields["workflow_keys"].choices = list(groups.items())
        self._editable_services = (
            services_queryset if services_queryset is not None else Service.objects.all()
        )
        self.fields["services"].queryset = self._editable_services.order_by("name")
        self.fields["managed_services"].queryset = self._editable_services.order_by("name")
        parent_queryset = processes_queryset if processes_queryset is not None else ITProcess.objects.all()
        if not self.instance._state.adding:
            # Stage changes go through transition_lifecycle and version adoption.
            del self.fields["lifecycle"]
        else:
            # Planned, or active to register a process that already operates.
            self.fields["lifecycle"].choices = [
                choice
                for choice in self.fields["lifecycle"].choices
                if choice[0] in {Lifecycle.PLANNED, Lifecycle.ACTIVE}
            ]
            self.fields["lifecycle"].initial = Lifecycle.PLANNED
        if not self.instance._state.adding:
            descendants, frontier = set(), {self.instance.pk}
            while frontier:
                frontier = (
                    set(ITProcess.objects.filter(parent_id__in=frontier).values_list("pk", flat=True))
                    - descendants
                )
                descendants |= frontier
            parent_queryset = parent_queryset.exclude(pk__in=descendants | {self.instance.pk})
            self.initial["services"] = list(
                process_services(self.instance, self._editable_services).values_list("pk", flat=True)
            )
        self.fields["parent"].queryset = parent_queryset.order_by("code", "name")
        self._runs_for()
        # The engine acts as the process owner (consent, service steps): a person or a position, not a role.
        self.fields["owner"].required = True
        holderize(self, "owner", roles=False)
        add_visibility(self)

    def _runs_for(self):
        """A process whose version in force is a list of steps may run for a kind of record (a contract renewal);
        otherwise the choice is offered only to clear one already made."""
        from governance.services.bpms_compile import profile
        from governance.services.bpms_engine import live_deployment
        from work.flow_types import flow_type_choices

        live = None if self.instance._state.adding else live_deployment(self.instance)
        if not self.instance.flow_type and (live is None or profile(live.graph)):
            del self.fields["flow_type"], self.fields["default_for_flow_type"]
            return
        self.fields["flow_type"] = forms.ChoiceField(
            label=gettext_lazy("Runs for"),
            choices=[("", gettext_lazy("No kind of record"))] + flow_type_choices(),
            required=False,
            help_text=gettext_lazy(
                "Who operates flows for a record of this kind starts the process for it from the record, which "
                "follows it."
            ),
        )
        if self.instance.builtin:
            self.fields["flow_type"].disabled = True
            self.fields["flow_type"].help_text = gettext_lazy(
                "A built-in process always runs for its kind of record."
            )
        # Which process a kind of record runs by default is set by who manages record flows.
        if not self._can_set_default:
            self.fields["default_for_flow_type"].disabled = True
            self.fields["default_for_flow_type"].help_text = gettext_lazy(
                "Whoever manages record flows sets the default process of a kind of record."
            )

    def clean(self):
        cleaned = super().clean()
        clean_visibility(self, cleaned)
        if "flow_type" in self.fields and not cleaned.get("flow_type"):
            cleaned["default_for_flow_type"] = False  # a default of no kind of record means nothing
        from governance.services.bpms_engine import default_change_problem

        keys = [
            key for key in ("flow_type", "default_for_flow_type") if key in self.fields and key in cleaned
        ]
        current = None if self.instance._state.adding else self.instance
        if keys and (
            problem := default_change_problem(self._user, current, {key: cleaned[key] for key in keys})
        ):
            self.add_error(keys[0], problem)
        return cleaned

    def save(self, commit=True):
        before = [] if self.instance._state.adding else list(self.instance.managed_services.all())
        process = super().save(commit=commit)
        if commit:
            set_process_services(
                process,
                self.cleaned_data["services"],
                editable_services=self._editable_services,
            )
            keep_hidden_managed_services(process, before, self._editable_services)
        return process

    class Meta:
        model = ITProcess
        fields = [
            *VISIBILITY_FIELDS,
            "code",
            "name",
            "description",
            "purpose",
            "category",
            "unit",
            "owner",
            "parent",
            "classification_level",
            "apqc_edition",
            "apqc_version",
            "apqc_element_id",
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
            "managed_services",
            "workflow_keys",
            "flow_type",
            "default_for_flow_type",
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
    layout_sections = (
        {"title": gettext_lazy("Content"), "fields": ("title", "slug", "summary", "body")},
        {"title": gettext_lazy("Publication"), "fields": ("navigation_order", "active")},
    )

    field_descriptions = {
        "summary": gettext_lazy("Write a short page presentation for listings and search results."),
        "slug": gettext_lazy(
            "Enter the short, unique text that becomes part of the page address. Leave it blank to generate it from the title."
        ),
    }

    class Meta:
        model = InstitutionalPage
        fields = ["title", "slug", "summary", "body", "navigation_order", "active"]
        widgets = {"body": forms.Textarea(attrs={"rows": 14}), "summary": forms.Textarea(attrs={"rows": 3})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["slug"].required = False

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("title") and not cleaned.get("slug"):
            base = slugify(cleaned["title"])[:200].rstrip("-") or "page"
            taken = set(
                InstitutionalPage.objects.exclude(pk=self.instance.pk)
                .filter(slug__startswith=base)
                .values_list("slug", flat=True)
            )
            cleaned["slug"] = next(
                slug
                for slug in (base, *(f"{base}-{n}" for n in range(2, len(taken) + 3)))
                if slug not in taken
            )
        return cleaned


class SupplierForm(StyledModelForm):
    layout_sections = (
        {
            "title": gettext_lazy("Identification"),
            "fields": ("legal_name", "trade_name", "tax_id", "tax_country", "category", "status"),
        },
        {"title": gettext_lazy("Contact"), "fields": ("service_contact", "escalation_contact")},
        {
            "title": gettext_lazy("Sanction"),
            "fields": ("sanction", "sanction_reference", "blocked_until", "sanction_reason"),
            "secondary": True,
        },
        {"title": gettext_lazy("Additional information"), "fields": ("notes",), "secondary": True},
    )
    field_presentation = {
        "legal_name": {"size": "full"},
        "trade_name": {"size": "full"},
        "tax_id": {"size": "medium"},
        "tax_country": {"size": "medium"},
        "status": {"size": "compact"},
    }

    def __init__(self, *args, **kwargs):
        from babel import Locale

        super().__init__(*args, **kwargs)
        countries = Locale.parse(get_language() or "en", sep="-").territories
        self.fields["tax_country"] = forms.ChoiceField(
            label=gettext("Issuing country"),
            required=False,
            choices=[("", "—")]
            + sorted(
                [
                    (code, name)
                    for code, name in countries.items()
                    if len(code) == 2 and code not in {"EU", "UN", "ZZ", "QO", "XA", "XB"}
                ],
                key=lambda row: row[1],
            ),
            widget=forms.Select(attrs={"class": "ui-select"}),
        )

        self.fields["tax_country"].description = FIELD_DESCRIPTIONS["tax_country"]
        self.fields["blocked_until"].help_text = gettext("Leave empty for a block without an end date.")
        categories = ReferenceValue.objects.filter(kind=ReferenceValueKind.SUPPLIER_CATEGORY, active=True)
        if self.instance and not self.instance._state.adding and self.instance.category_id:
            categories = categories | ReferenceValue.objects.filter(pk=self.instance.category_id)
        self.fields["category"].queryset = categories.distinct()

    class Meta:
        model = Supplier
        fields = "__all__"
        widgets = {
            "blocked_until": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "sanction_reason": forms.Textarea(attrs={"rows": 3}),
            "service_contact": forms.Textarea(attrs={"rows": 2}),
            "escalation_contact": forms.Textarea(attrs={"rows": 2}),
            "notes": forms.Textarea(attrs={"rows": 3}),
        }


class OrganizationUnitForm(StyledModelForm):
    class Meta:
        model = OrganizationUnit
        fields = ["code", "name", "parent", "active"]


class ResponsibleForm(StyledModelForm):
    ACCOUNT_TYPE_CHOICES = (
        (
            UserIdentitySource.REFERENCE,
            gettext_lazy("Local reference (directory or reference only)"),
        ),
        (
            UserIdentitySource.LOCAL,
            gettext_lazy("Local account (signs in with local password)"),
        ),
    )

    field_presentation = {
        "password": {"required_when": "account_type=LOCAL"},
        "password_confirm": {"required_when": "account_type=LOCAL"},
    }
    field_order = [
        "account_type",
        "username",
        "first_name",
        "last_name",
        "email",
        "password",
        "password_confirm",
        "is_active",
        "registration",
        "technical_account",
    ]

    class Media:
        js = ("js/user-form.js",)

    class Meta:
        model = get_user_model()
        fields = ["username", "first_name", "last_name", "email", "is_active"]
        help_texts = {
            "username": (
                gettext_lazy(
                    "Organizational/LDAP identifier for directory or reference records, or the login name for a local account."
                )
            )
        }

    account_type = forms.ChoiceField(
        label=gettext_lazy("Account type"),
        choices=ACCOUNT_TYPE_CHOICES,
        initial=UserIdentitySource.REFERENCE,
        required=False,
        help_text=gettext_lazy(
            "Local references identify people without a local password. Local accounts can sign in directly and must change their initial password at first sign-in."
        ),
        widget=forms.Select(attrs={"class": "ui-select", "data-account-type": ""}),
    )
    password = forms.CharField(
        label=gettext_lazy("Initial password"),
        required=False,
        strip=False,
        help_text=PASSWORD_POLICY_HELP_TEXT,
        widget=forms.PasswordInput(
            render_value=False,
            attrs={"class": "ui-input", "autocomplete": "new-password"},
        ),
    )
    password_confirm = forms.CharField(
        label=gettext_lazy("Confirm initial password"),
        required=False,
        strip=False,
        help_text=gettext_lazy(
            "Re-enter the initial password. The user will be asked to choose a new password on first sign-in."
        ),
        widget=forms.PasswordInput(
            render_value=False,
            attrs={"class": "ui-input", "autocomplete": "new-password"},
        ),
    )
    registration = forms.CharField(
        label=gettext_lazy("Registration number"),
        max_length=32,
        required=False,
        widget=forms.TextInput(attrs={"class": "ui-input"}),
    )
    technical_account = forms.BooleanField(
        label=UserIdentity._meta.get_field("technical_account").verbose_name,
        help_text=UserIdentity._meta.get_field("technical_account").help_text,
        required=False,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            for name in ("account_type", "password", "password_confirm"):
                self.fields.pop(name, None)
        identity = getattr(self.instance, "identity_metadata", None) if self.instance.pk else None
        if identity:
            self.fields["registration"].initial = identity.registration
            self.fields["technical_account"].initial = identity.technical_account
        if identity and identity.source == UserIdentitySource.LDAP:
            for name in ("username", "first_name", "last_name", "email"):
                self.fields[name].disabled = True

    def clean_account_type(self):
        value = self.cleaned_data.get("account_type") or UserIdentitySource.REFERENCE
        if value not in {UserIdentitySource.REFERENCE, UserIdentitySource.LOCAL}:
            raise forms.ValidationError(gettext("Select a valid account type."))
        return value

    def clean_username(self):
        return clean_account_username(self.cleaned_data["username"], instance=self.instance)

    def clean_registration(self):
        registration = self.cleaned_data["registration"].strip()
        taken = UserIdentity.objects.filter(registration=registration).exclude(user_id=self.instance.pk)
        if registration and taken.exists():
            raise forms.ValidationError(gettext("Another user already has this registration number."))
        return registration

    @sensitive_variables()
    def clean(self):
        cleaned_data = super().clean()
        if self.instance.pk:
            return cleaned_data
        account_type = cleaned_data.get("account_type") or UserIdentitySource.REFERENCE
        password = cleaned_data.get("password") or ""
        password_confirm = cleaned_data.get("password_confirm") or ""
        if account_type == UserIdentitySource.LOCAL:
            if not password:
                self.add_error("password", gettext("Enter an initial password for the local account."))
            if not password_confirm:
                self.add_error("password_confirm", gettext("Confirm the initial password."))
            if password and password_confirm:
                if password != password_confirm:
                    self.add_error("password_confirm", gettext("The two password fields didn’t match."))
                else:
                    candidate = get_user_model()(
                        username=cleaned_data.get("username", ""),
                        first_name=cleaned_data.get("first_name", ""),
                        last_name=cleaned_data.get("last_name", ""),
                        email=cleaned_data.get("email", ""),
                    )
                    try:
                        validate_password(password, user=candidate)
                    except ValidationError as exc:
                        self.add_error("password", exc)
        elif password or password_confirm:
            self.add_error(
                "password",
                gettext("Select Local account to set a local password."),
            )
        return cleaned_data

    def save(self, commit=True):
        creating = not self.instance.pk
        account_type = (
            self.cleaned_data.get("account_type") or UserIdentitySource.REFERENCE if creating else None
        )
        user = super().save(commit=False)
        if creating:
            if account_type == UserIdentitySource.LOCAL:
                user.set_password(self.cleaned_data["password"])
            else:
                user.set_unusable_password()
        if commit:
            user.save(update_fields=None if creating else self.Meta.fields)
            identity, _created = UserIdentity.objects.get_or_create(user=user)
            updates = {
                "registration": self.cleaned_data["registration"],
                "technical_account": self.cleaned_data["technical_account"],
            }
            if creating and account_type == UserIdentitySource.LOCAL:
                updates["source"] = UserIdentitySource.LOCAL
                updates["must_change_password"] = True
            changed = [name for name, value in updates.items() if getattr(identity, name) != value]
            for name in changed:
                setattr(identity, name, updates[name])
            if changed:
                identity.save(update_fields=[*changed, "updated_at"])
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
    layout_sections = (
        {"title": gettext_lazy("Identification"), "fields": ("code", "name", "description", "active")},
        {"title": gettext_lazy("Permissions"), "fields": ("capabilities",)},
    )
    field_presentation = {"code": {"size": "medium"}, "name": {"size": "wide"}}

    field_descriptions = {
        "capabilities": gettext_lazy("Select only the access permissions required for role responsibilities.")
    }
    capabilities = GroupedCapabilityChoiceField(
        queryset=Capability.objects.order_by("category", "code", "name"),
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label=gettext_lazy("Permissions"),
    )

    class Meta:
        model = AccessRole
        fields = ["code", "name", "description", "active", "capabilities"]
        widgets = {"description": forms.Textarea(attrs={"rows": 4})}
        help_texts = {
            "code": gettext_lazy("Stable code in letters, numbers and underlined; cannot be changed."),
            "description": gettext_lazy(
                "Describe the responsibilities assumed by those who receive this role."
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["code"].disabled = True
        # Standard roles stay active; a legacy inactive one can still be reactivated.
        if self.instance.protected and self.instance.active:
            self.fields["active"].disabled = True

    def clean_code(self):
        code = self.cleaned_data["code"].strip().upper()
        if not code.replace("_", "").isalnum():
            raise forms.ValidationError(gettext("Use only letters, numbers and underlined."))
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
                gettext("The administrator role can only contain configuration permissions."),
            )
        if capabilities is not None:
            missing = missing_read_capabilities(capability.code for capability in capabilities)
            if missing:
                self.add_error("capabilities", missing_read_message(missing))
        return cleaned_data


class AssignmentRoleSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        if hasattr(value, "instance"):
            option["attrs"]["data-role-description"] = value.instance.display_description
        return option


class RoleAssignmentForm(StyledModelForm):
    scope = forms.ChoiceField(
        label=gettext_lazy("Assignment scope"),
        choices=[
            ("", gettext_lazy("Choose the scope")),
            ("UNIT", gettext_lazy("Specific unit")),
            ("GLOBAL", gettext_lazy("Global scope (all units)")),
        ],
        widget=forms.Select(attrs={"data-hides-fields": "unit", "data-hides-when": "GLOBAL"}),
    )
    field_presentation = {"unit": {"required_when": "scope=UNIT"}}
    layout_sections = (
        {
            "title": gettext_lazy("Role assignment"),
            "fields": ("user", "role", "scope", "unit"),
            "include": "management/_role_assignment_preview.html",
        },
    )

    class Meta:
        model = RoleAssignment
        fields = ["user", "role", "scope", "unit"]
        widgets = {"role": AssignmentRoleSelect}
        help_texts = {
            "unit": gettext_lazy("This role also grants read access to the units below the selected unit.")
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["role"].queryset = AccessRole.objects.filter(active=True)
        if not self.instance._state.adding:
            self.initial["scope"] = "UNIT" if self.instance.unit_id else "GLOBAL"
        self.fields["user"].queryset = get_user_model().objects.order_by(
            "first_name", "last_name", "username"
        )

    def clean(self):
        cleaned = super().clean()
        if "unit" in cleaned:
            if cleaned.get("scope") == "UNIT" and cleaned["unit"] is None:
                self.add_error("unit", gettext("Select the unit for this assignment."))
            elif cleaned.get("scope") == "GLOBAL" and cleaned["unit"] is not None:
                self.add_error("scope", gettext("Clear the unit before assigning a global role."))
        return cleaned

    class Media:
        js = ("js/role-assignment-preview.js",)


class JobPositionForm(StyledModelForm):
    class Meta:
        model = JobPosition
        fields = ["kind", "code", "name", "active"]


class PositionForm(StyledModelForm):
    quantity = forms.IntegerField(
        label=gettext_lazy("Quantity"),
        min_value=1,
        max_value=100,
        initial=1,
        help_text=gettext_lazy("Creates this many identical vacant positions."),
    )

    class Meta:
        model = Position
        fields = [
            "career_position",
            "function",
            "leadership",
            "occupant",
            "temporarily_absent",
            "default_roles",
            "active",
        ]

    def __init__(self, *args, unit, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.unit = unit
        instance = self.instance
        for name, kind in (
            ("career_position", JobPositionKind.CAREER),
            ("function", JobPositionKind.FUNCTION),
        ):
            current_id = getattr(instance, f"{name}_id", None)
            self.fields[name].queryset = JobPosition.objects.filter(kind=kind).filter(
                Q(active=True) | Q(pk=current_id)
            )
        self.fields["occupant"].queryset = self.fields["occupant"].queryset.filter(
            Q(position__isnull=True) | Q(pk=instance.occupant_id)
        )
        self.fields["default_roles"].queryset = AccessRole.objects.filter(active=True).exclude(
            code=Role.ADMIN
        )
        if not instance._state.adding:
            del self.fields["quantity"]

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("quantity", 1) > 1 and (
            cleaned.get("occupant") or cleaned.get("leadership") != PositionLeadership.NONE
        ):
            raise forms.ValidationError(
                gettext("Several positions at once must be vacant and without leadership.")
            )
        return cleaned


class SegregationRuleForm(StyledModelForm):
    field_descriptions = {
        "role_a": gettext_lazy("Select the first role of the incompatible pair."),
        "role_b": gettext_lazy("Select the second role of the incompatible pair."),
        "reason": gettext_lazy("Explain the risk mitigated by the separation of these roles."),
        "active": gettext_lazy("Disable the rule only when the combination ceases to represent conflict."),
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
            self.add_error("role_b", gettext("A role cannot be incompatible with itself."))
        elif role_a and role_b and role_a.pk > role_b.pk:
            cleaned["role_a"], cleaned["role_b"] = role_b, role_a
        return cleaned


class ReferenceValueForm(StyledModelForm):
    field_labels = {"kind": gettext_lazy("List")}
    field_descriptions = {"kind": gettext_lazy("Select the configurable list to which this value belongs.")}

    class Meta:
        model = ReferenceValue
        fields = ["kind", "code", "label", "description", "sort_order", "match_prefix", "active"]
        widgets = {"description": forms.Textarea(attrs={"rows": 3})}


class ContractForm(StyledModelForm):
    field_descriptions = {
        "number": gettext_lazy("Enter the official contract number."),
        "renewal_decision": gettext_lazy(
            "Recorded in the renewal window. Choosing “Renew” requires an approved performance evaluation "
            "of this contract from the last 12 months; decisions not to renew may optionally cite one."
        ),
    }
    layout_sections = (
        {"title": gettext_lazy("Identification"), "fields": ("number", "year", "unit", "supplier", "object")},
        {"title": gettext_lazy("Status"), "fields": ("status", "phase")},
        {
            "title": gettext_lazy("Procurement and renewal"),
            "fields": (
                "renewal_decision",
                "renewal_evaluation",
                "renewal_started_at",
                "procurement_process",
                "payment_process",
                "document_url",
            ),
        },
        {"title": gettext_lazy("Additional information"), "fields": ("notes",), "secondary": True},
    )
    field_presentation = {
        "number": {"size": "medium"},
        "year": {"size": "compact"},
        "supplier": {"size": "full"},
        "status": {"size": "compact"},
        "phase": {"size": "standard"},
        "renewal_decision": {"size": "standard"},
        "renewal_evaluation": {"size": "full"},
    }

    def clean_renewal_decision(self):
        return self.cleaned_data.get("renewal_decision") or ContractRenewalDecision.UNDECIDED

    def clean_supplier(self):
        supplier = self.cleaned_data.get("supplier")
        # Existing contracts keep their supplier; only a new contract or a new supplier is refused.
        if supplier and (self.instance._state.adding or self.instance.supplier_id != supplier.pk):
            supplier.ensure_can_contract()
        return supplier

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        # Status is the source of truth (Contract.save derives active and a closed phase from
        # it); closing and reopening are explicit actions with a reason, not plain field edits.
        self.fields["status"].choices = [
            choice for choice in self.fields["status"].choices if choice[0] != ContractStatus.CLOSED
        ]
        # "New procurement" is a kind of not renewing, not a decision of its own.
        self.fields["renewal_decision"].required = False
        evaluation = self.fields["renewal_evaluation"]
        evaluation.queryset = (
            SupplierEvaluation.objects.none()
            if self.instance._state.adding
            else SupplierEvaluation.objects.filter(
                # As Contract.clean: only a period that has ended backs a decision (the stored one stays).
                Q(period_end__lte=timezone.localdate()) | Q(pk=self.instance.renewal_evaluation_id),
                contract=self.instance,
                state=EvaluationState.APPROVED,
            ).order_by("-period_end")
        )
        # The evaluation page shows the same average, to two decimals, to the evaluations' readers only.
        readable = []

        def evaluation_label(item):
            if not readable:
                readable.append(
                    set(authorized_queryset(evaluation.queryset, user).values_list("pk", flat=True))
                    if user
                    else set()
                )
            start = date_format(item.period_start, "SHORT_DATE_FORMAT")
            end = date_format(item.period_end, "SHORT_DATE_FORMAT")
            if item.pk not in readable[0]:
                return gettext("%(start)s to %(end)s") % {"start": start, "end": end}
            return gettext("{value0} to {value1} · average {value2}").format(
                value0=start, value1=end, value2=number_format(item.overall_score, 2)
            )

        evaluation.label_from_instance = evaluation_label
        from core.module_access import current_availability

        availability = current_availability()
        if not availability.enabled("supplier-performance") and not self.instance.renewal_evaluation_id:
            self.fields.pop("renewal_evaluation", None)
        elif not self.instance._state.adding and availability.route_enabled(
            "management:supplier-evaluation-create"
        ):
            # The decision rests on an approved evaluation: offer the way to start one.
            evaluation.help_text = format_html(
                '<a href="{}?{}">{}</a>',
                reverse("management:supplier-evaluation-create"),
                urlencode(
                    {
                        "contract": self.instance.pk,
                        "supplier": self.instance.supplier_id,
                        "unit": self.instance.unit_id,
                    }
                ),
                gettext("Create an evaluation of this contract"),
            )
        self.fields["renewal_decision"].choices = [
            (ContractRenewalDecision.UNDECIDED, ContractRenewalDecision.UNDECIDED.label),
            (ContractRenewalDecision.RENEW, ContractRenewalDecision.RENEW.label),
            (ContractRenewalDecision.NEW_PROCUREMENT, gettext("Do not renew – new procurement")),
            (ContractRenewalDecision.WILL_NOT_RENEW, gettext("Do not renew – no new procurement")),
        ]
        if not self.instance._state.adding and self.instance.procurement_lots.exists():
            signed = self.instance.instruments.filter(
                instrument_type=InstrumentType.ORIGINAL, signed_at__isnull=False
            ).exists()
            derived_phase = ContractPhase.EXECUTION if signed else ContractPhase.PROCUREMENT
            self.fields["phase"].choices = [(derived_phase, dict(ContractPhase.choices)[derived_phase])]
            self.initial["phase"] = derived_phase
        else:
            self.fields["phase"].choices = [
                choice for choice in self.fields["phase"].choices if choice[0] != ContractPhase.CLOSED
            ]

    class Meta:
        model = Contract
        exclude = ["current_value", "current_end_date", "active"]
        widgets = {"object": forms.Textarea(attrs={"rows": 4}), "notes": forms.Textarea(attrs={"rows": 3})}


class ContractInstrumentForm(StyledModelForm):
    layout_sections = (
        {
            "title": gettext_lazy("Instrument"),
            "fields": (
                "instrument_type",
                "sequence",
                "identifier",
                "start_date",
                "end_date",
                "value",
                "signed_at",
            ),
        },
        {
            "title": gettext_lazy("Related information"),
            "fields": ("document_url", "notes"),
            "secondary": True,
        },
    )
    # The original instrument fixes the term and the value every later instrument builds on.
    field_presentation = {
        name: {"required_when": "instrument_type=ORIGINAL"} for name in ("start_date", "end_date", "value")
    }

    field_labels = {"value": gettext_lazy("Global contract value after this instrument")}
    field_descriptions = {
        "end_date": gettext_lazy(
            "The term of validity is defined by the original contract and its addenda. Administrative changes do not change it."
        ),
        "value": gettext_lazy(
            "The total contract value once this instrument applies, not the increase or decrease it brings."
        ),
    }

    class Meta:
        model = ContractInstrument
        exclude = ["contract"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # A contract being renewed is extended by an addendum: it must say up to when.
        self.renewing = bool(
            self.instance._state.adding
            and self.instance.contract_id
            and self.instance.contract.renewal_state == RenewalState.RENEWING
        )
        if self.renewing:
            self.field_presentation = {
                **self.field_presentation,
                "end_date": {"required_when": "instrument_type=ORIGINAL instrument_type=ADDENDUM"},
            }

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("instrument_type") == InstrumentType.ORIGINAL:
            for name in ("start_date", "end_date", "value"):
                if cleaned.get(name) is None and name not in self.errors:
                    self.add_error(name, gettext("Required for the original instrument."))
        elif (
            self.renewing
            and cleaned.get("instrument_type") == InstrumentType.ADDENDUM
            and cleaned.get("end_date") is None
            and "end_date" not in self.errors
        ):
            self.add_error(
                "end_date", gettext("The contract is being renewed: enter the new end of the term.")
            )
        return cleaned


class ContractAssignmentForm(StyledModelForm):
    field_descriptions = {
        "name": gettext_lazy(
            "Required for a person without a system user. Filled in automatically when a user is selected."
        )
    }

    class Meta:
        model = ContractAssignment
        exclude = ["contract"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["name"].required = False
        # Designated people record the inspection, which needs inspection create in the contract unit.
        if self.instance.contract_id:
            _limit_people(
                self, CapabilityCode.CONTRACTS_INSPECT, {self.instance.contract.unit_id}, user="create"
            )

    def clean(self):
        cleaned_data = super().clean()
        user = cleaned_data.get("user")
        if user:
            cleaned_data["name"] = user.get_full_name() or user.username
        elif not (cleaned_data.get("name") or "").strip():
            self.add_error("name", gettext("Enter the name of a person without a user account."))
        return cleaned_data


def month_field(label, help_text="", required=True):
    """A native month picker for fields storing the first day of a month."""
    return forms.DateField(
        required=required,
        input_formats=["%Y-%m", "%Y-%m-%d"],
        widget=forms.DateInput(attrs={"type": "month"}, format="%Y-%m"),
        label=label,
        help_text=help_text,
    )


class FinancialEntryForm(StyledModelForm):
    layout_sections = (
        {
            "title": gettext_lazy("Financial entry"),
            "fields": (
                "entry_type",
                "reversal_of",
                "budget_item",
                "appropriation",
                "budget_exception_reason",
                "reference",
                "amount",
                "fiscal_year",
                "occurred_on",
            ),
        },
        {
            "title": gettext_lazy("Accrual"),
            "fields": ("performance_review", "accrual_period"),
        },
        {
            "title": gettext_lazy("Related information"),
            "fields": ("process_reference", "notes"),
            "secondary": True,
        },
    )

    field_labels = {
        # As the model, the ledger list and the contract page name it.
        "budget_item": gettext_lazy("Plan budget item"),
        "occurred_on": gettext_lazy("Entry date"),
        # The contract page and the ledger warnings call the monitoring record by this name.
        "performance_review": gettext_lazy("Contract execution monitoring"),
    }
    field_descriptions = {
        "budget_item": "",  # the model help text explains it; the shared one speaks of monitoring periods
        "occurred_on": gettext_lazy("Please state the date on which the financial entry occurred."),
        "fiscal_year": gettext_lazy(
            "Leave blank to use the year of the entry date or, for a recognized obligation or payment, the year of the commitment it executes."
        ),
    }

    accrual_period = month_field(
        gettext_lazy("Accrual month"),
        FinancialEntry._meta.get_field("accrual_period").help_text,
        required=False,
    )

    class Meta:
        model = FinancialEntry
        exclude = ["contract", "supplier", "description"]

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

        self.fields["fiscal_year"].required = False
        contract = self.instance.contract if self.instance.contract_id else None
        if self.instance._state.adding and contract is not None and contract.is_closed:
            # Refused on submit anyway (FinancialEntry.clean): do not offer what a closed contract cannot take.
            self.fields["entry_type"].choices = [
                choice
                for choice in self.fields["entry_type"].choices
                if choice[0] not in {FinancialEntryType.COMMITMENT, FinancialEntryType.ADJUSTMENT}
            ]
        if self.initial.get("entry_type") == FinancialEntryType.SETTLEMENT:
            # A prefilled settlement leaves the reference to the document that recognizes it.
            self.fields["reference"].widget.attrs["placeholder"] = gettext("Recognized obligation number")
        self.fields["reversal_of"].queryset = FinancialEntry.objects.filter(
            contract_id=self.instance.contract_id,
            entry_type__in=["COMMITMENT", "SETTLEMENT", "PAYMENT"],
        ).exclude(pk=self.instance.pk)
        from governance.services.financial_access import permitted_types

        if self.user is not None:
            unit_id = contract.unit_id if contract else None
            allowed = permitted_types(
                self.user, "update" if not self.instance._state.adding else "create", unit_id
            )
            self.fields["entry_type"].choices = [
                c for c in self.fields["entry_type"].choices if not c[0] or c[0] in allowed
            ]
        self._describe_entry_types()
        if self.instance.contract_id:
            contract = self.instance.contract
            self.fields["amount"].help_text = gettext(
                "Contract balances: committed {value0} · recognized {value1} · paid {value2} · "
                "recognized and unpaid {value3}."
            ).format(
                value0=format_money(contract.committed_amount),
                value1=format_money(contract.settled_amount),
                value2=format_money(contract.paid_amount),
                value3=format_money(contract.settled_amount - contract.paid_amount),
            )
        from governance.services.contracts import contract_execution_items

        items = (
            contract_execution_items(self.instance.contract).select_related("action")
            if self.instance.contract_id
            else self.fields["budget_item"].queryset.none()
        )
        if self.instance.budget_item_id:
            items = items | type(self.instance.budget_item).objects.filter(pk=self.instance.budget_item_id)
        self._limit_budget_items(items)
        from core.module_access import current_availability

        if self.instance.contract_id and not current_availability().enabled("finance"):
            # Without budget and finance, the entry charges the plan budget item only.
            del self.fields["appropriation"]
        else:
            # ponytail: contract entries choose among the appropriations of the contract's unit.
            unit_id = self.instance.contract.unit_id if self.instance.contract_id else None
            self._limit_appropriations(BudgetAppropriation.objects.filter(unit_id=unit_id))
            if self.instance.contract_id:
                self.fields["appropriation"].help_text = gettext(
                    "Without an appropriation, the entry is shown apart, under Without appropriation, "
                    "in Budget and finance."
                )
        if "performance_review" in self.fields:
            reviews_qs = ContractPerformanceReview.objects.filter(
                contract_id=self.instance.contract_id, state=MeasurementState.APPROVED
            )
            if self.user is not None and self.instance.contract_id:
                from governance.services.oversight import visible_contract_reviews

                reviews_qs = visible_contract_reviews(
                    reviews_qs, self.user, {str(self.instance.contract.unit_id)}
                )
            if self.instance.performance_review_id:
                reviews_qs = reviews_qs | ContractPerformanceReview.objects.filter(
                    pk=self.instance.performance_review_id
                )
            self.fields["performance_review"].queryset = (
                reviews_qs.distinct().select_related("contract").order_by("-period_end", "pk")
            )
            self.fields["performance_review"].label_from_instance = lambda review: gettext(
                "%(record)s · ref. %(id)s · gross %(gross)s · deduction %(deduction)s · net %(net)s"
            ) % {
                "record": str(review),
                "id": str(review.pk),
                "gross": format_money(review.gross_amount),
                "deduction": format_money(review.deduction_amount),
                "net": format_money(review.accepted_amount),
            }
        if self.instance._state.adding:
            self.fields["entry_type"].widget.attrs["data-hides-fields"] = " ".join(
                [
                    f"{kind}:{name}"
                    for kind in FinancialEntryType.values
                    if kind != FinancialEntryType.SETTLEMENT
                    for name in ("performance_review", "accrual_period")
                ]
                + [
                    f"{kind}:reversal_of"
                    for kind in ("", *FinancialEntryType.values)
                    if kind != FinancialEntryType.REVERSAL
                ]
            )
        if not self.instance._state.adding:
            # A recorded entry keeps its ledger fields; only its references and notes are edited.
            for name in FinancialEntry.LEDGER_FIELDS:
                if name in self.fields:
                    self.fields[name].disabled = True
            self.fields["entry_type"].help_text = gettext(RECORDED_ENTRY_MESSAGE)

    def _describe_entry_types(self) -> None:
        """One hint, naming only what the type list offers (a closed contract or a direct expense takes no adjustment)."""
        if FinancialEntryType.ADJUSTMENT in {value for value, _label in self.fields["entry_type"].choices}:
            hint = gettext(
                "Use Reversal to undo an identified entry. Adjustments change the available balance only."
            )
        else:
            hint = gettext("Use Reversal to undo an identified entry.")
        self.fields["entry_type"].help_text = hint

    def _commitment_chosen(self) -> bool:
        """The credit left is for commitments: payments and reversals do not draw on it."""
        chosen = (
            self.data.get(self.add_prefix("entry_type"))
            if self.is_bound
            else self.initial.get("entry_type") or self.instance.entry_type
        )
        return chosen in (None, "", FinancialEntryType.COMMITMENT)

    def _limit_budget_items(self, items) -> None:
        from governance.services.contracts import committed_by_item
        from governance.services.planning_access import hidden_action_ids

        field = self.fields["budget_item"]
        field.queryset = items.distinct().order_by("fiscal_year", "action__code", "category")
        # Totals and restricted actions load once, on the first label rendered.
        committed, hidden = {}, []

        def label(item):
            if not committed:
                committed.update(committed_by_item(field.queryset))
                hidden.append(hidden_action_ids(self.user))
            code = (
                (gettext("Restricted") if item.action_id in hidden[0] else item.action.code)
                if item.action_id
                else "—"
            )
            text = f"{code} · {item.category} · {item.fiscal_year}"
            if not self._commitment_chosen():
                return text
            return gettext("{value0} · available for commitment {value1}").format(
                value0=text, value1=format_money(item.planned_amount - committed[item.pk])
            )

        field.label_from_instance = label

    def _limit_appropriations(self, appropriations) -> None:
        from governance.services.finance import appropriation_rows, appropriations_for

        if self.instance.appropriation_id:
            appropriations = appropriations | BudgetAppropriation.objects.filter(
                pk=self.instance.appropriation_id
            )
        field = self.fields["appropriation"]
        field.queryset = appropriations.distinct().order_by("-fiscal_year", "code")
        # Available credit loads once, on the first label rendered.
        available = {}

        def balance_for(appropriation):
            if not available:
                available.update(
                    (row["appropriation"].pk, row["available"]) for row in appropriation_rows(field.queryset)
                )
            return format_money(available[appropriation.pk])

        def label(appropriation):
            if not self._commitment_chosen():
                return str(appropriation)
            return gettext("{value0} · available for commitment {value1}").format(
                value0=appropriation, value1=balance_for(appropriation)
            )

        field.label_from_instance = label
        if isinstance(field.widget, AppropriationBalanceSelect):
            readable = (
                set(appropriations_for(self.user).filter(pk__in=field.queryset).values_list("pk", flat=True))
                if self.user
                else set()
            )
            field.widget.balance_for = (
                lambda appropriation: balance_for(appropriation) if appropriation.pk in readable else ""
            )

    def clean(self):
        from governance.services.finance import blank_fiscal_year

        cleaned_data = super().clean()
        from governance.services.financial_access import has_entry_target, require_entry_permission

        if self.user is not None and cleaned_data.get("entry_type"):
            entry = FinancialEntry(
                **{
                    k: v
                    for k, v in cleaned_data.items()
                    if k in {f.name for f in FinancialEntry._meta.fields}
                }
            )
            entry.contract_id = self.instance.contract_id
            if has_entry_target(entry):
                require_entry_permission(
                    self.user, entry, "create" if self.instance._state.adding else "update"
                )
        if not cleaned_data.get("fiscal_year") and cleaned_data.get("occurred_on"):
            cleaned_data["fiscal_year"] = blank_fiscal_year(cleaned_data, self.instance.contract)
        return cleaned_data


class AppropriationBalanceSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        if hasattr(value, "instance"):
            option["attrs"]["data-available-credit"] = self.balance_for(value.instance)
        return option


class DirectFinancialEntryForm(FinancialEntryForm):
    """An expense without a contract: the supplier and the appropriation identify it."""

    layout_sections = (
        {
            "title": gettext_lazy("Expense identification"),
            "fields": (
                "entry_type",
                "reversal_of",
                "supplier",
                "description",
                "reference",
                "process_reference",
            ),
        },
        {
            "title": gettext_lazy("Budget classification"),
            "fields": ("appropriation", "budget_item", "fiscal_year"),
        },
        {
            "title": gettext_lazy("Amount and dates"),
            "fields": ("amount", "occurred_on", "accrual_period"),
        },
        {
            "title": gettext_lazy("Related information"),
            "fields": ("notes",),
            "secondary": True,
        },
    )

    class Meta:
        model = FinancialEntry
        exclude = ["contract", "performance_review"]
        widgets = {"appropriation": AppropriationBalanceSelect}

    def __init__(self, *args, appropriations, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields["entry_type"].choices = [
            choice for choice in self.fields["entry_type"].choices if choice[0] != "ADJUSTMENT"
        ]
        if self.instance._state.adding:
            field = self.fields["entry_type"]
            types = ", ".join(str(label) for value, label in field.choices if value)
            permissions_hint = gettext("Types available with your current permissions: %(types)s.") % {
                "types": types
            }
            self._describe_entry_types()
            field.help_text = f"{permissions_hint} {field.help_text}"
        from core.unit_scope import _current_request
        from governance.services.finance import suppliers_for

        suppliers = suppliers_for(
            self.user or getattr(_current_request.get(), "user", None),
            include=None if self.instance._state.adding else self.instance.supplier_id,
        )
        self.fields["supplier"].queryset = suppliers.order_by("legal_name")
        self.fields["description"].required = True
        self._limit_appropriations(appropriations)
        reversals = FinancialEntry.objects.filter(
            contract__isnull=True,
            appropriation__in=appropriations,
            entry_type__in=["COMMITMENT", "SETTLEMENT", "PAYMENT"],
        ).exclude(pk=self.instance.pk)
        if not self.instance._state.adding and self.instance.reversal_of_id:
            reversals = (
                reversals | FinancialEntry.objects.filter(pk=self.instance.reversal_of_id)
            ).distinct()
        self.fields["reversal_of"].queryset = reversals
        from governance.services.finance import items_within

        items = items_within(
            PlanningBudgetItem.objects.filter(
                plan_revision__state="APPROVED",
                fiscal_year__in=appropriations.values("fiscal_year"),
                action__isnull=False,
            ),
            appropriations,
        ).exclude(plan_revision__plan__kind="STRATEGIC")
        if self.instance.pk and self.instance.budget_item_id:
            items = items | PlanningBudgetItem.objects.filter(pk=self.instance.budget_item_id)
        self._limit_budget_items(items.select_related("action"))


class ContractObligationForm(StyledModelForm):
    layout_sections = (
        {"title": gettext_lazy("Obligation"), "fields": ("title", "description", "penalty_terms")},
        {
            "title": gettext_lazy("Follow-up"),
            "fields": ("owner", "frequency", "due_date", "status", "evidence_url", "notes"),
        },
    )

    class Meta:
        model = ContractObligation
        exclude = ["contract"]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 3}),
            "penalty_terms": forms.Textarea(attrs={"rows": 3}),
            "notes": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # The owner updates the obligation's compliance, which needs inspection update in the contract unit.
        if self.instance.contract_id:
            _limit_people(
                self, CapabilityCode.CONTRACTS_INSPECT, {self.instance.contract.unit_id}, owner="update"
            )


class ContractPerformanceReviewForm(StyledModelForm):
    layout_sections = (
        {
            "title": gettext_lazy("Monitoring period"),
            "fields": ("kind", "period_start", "period_end"),
            "include": "management/_contract_monitoring_period_fields.html",
        },
        {
            "title": gettext_lazy("Measurements and analysis"),
            "fields": ("measurements", "summary", "evidence_url"),
        },
        {
            "title": gettext_lazy("Values and recommendation"),
            "fields": (
                "gross_amount",
                "recommendation",
                "deduction_override_amount",
                "deduction_override_reason",
            ),
        },
    )

    class Media:
        js = ("js/contract-review.js",)

    field_labels = {"summary": gettext_lazy("Monitoring analysis")}
    field_descriptions = {
        "summary": gettext_lazy(
            "Record the monitoring analysis, the results obtained and the occurrences of the period."
        ),
        "measurements": gettext_lazy(
            "Select measurements ending within the period that were not used in another submitted or approved monitoring record."
        ),
        "kind": gettext_lazy(
            "Periodic records (for example monthly) cover each period of the term once; "
            "one-off and on-demand deliveries may share dates."
        ),
        "deduction_override_reason": gettext_lazy(
            "Required when a measurement's deduction differs from the amount its indicator's band computes."
        ),
    }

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
        widgets = {
            "period_start": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "period_end": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "summary": forms.Textarea(attrs={"rows": 6}),
            "deduction_override_reason": forms.Textarea(attrs={"rows": 3}),
        }

    def clean(self):
        from governance.services.oversight import review_measurement_errors

        cleaned_data = super().clean()
        start, end = cleaned_data.get("period_start"), cleaned_data.get("period_end")
        measurements = cleaned_data.get("measurements")
        if start and end and start <= end and measurements:
            for error in review_measurement_errors(self.instance, start, end, measurements):
                self.add_error("measurements", error)
        return cleaned_data


class ICTStrategicObjectiveVersionForm(StyledModelForm):
    layout_sections = (
        {
            "title": gettext_lazy("Identification"),
            "fields": (
                "existing_objective",
                "new_code",
                "new_unit",
                "theme",
                "title",
                "description",
                "target_description",
            ),
        },
        {
            "title": gettext_lazy("Responsibility and schedule"),
            "fields": ("owner", "start_date", "target_date"),
        },
        {
            "title": gettext_lazy("Related information"),
            "fields": (
                "services",
                "products",
                "applications",
                "configuration_items",
                "processes",
                "visibility",
                "sort_order",
            ),
        },
    )

    field_descriptions = {
        "existing_objective": gettext_lazy("Reuse the identity of a goal already registered in the catalog."),
        "new_code": gettext_lazy("Please enter a unique code only if you are creating a new goal."),
        # One help each (R4-PLAN-07): the unit's is its help text below.
        "theme": gettext_lazy("Select the strategic theme of this definition when applicable."),
    }
    existing_objective = forms.ModelChoiceField(
        label=gettext_lazy("existing IT strategic objective"),
        queryset=ICTStrategicObjective.objects.none(),
        required=False,
        help_text=gettext_lazy("Select an existing IT strategic goal or report a new code below."),
    )
    new_code = forms.CharField(label=gettext_lazy("New code"), max_length=60, required=False)
    new_unit = forms.ModelChoiceField(
        label=gettext_lazy("Unit of the new objective"),
        queryset=OrganizationUnit.objects.filter(active=True),
        required=False,
        help_text=gettext_lazy("Leave empty for a strategic IT objective of organizational coverage."),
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
        # One help (R4-PLAN-07): the description already says what the expected result is.
        self.fields["target_description"].help_text = ""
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
                gettext("Select a purpose from the catalog or report exactly a new code.")
            )
        cleaned["new_code"] = code
        return cleaned


class GovernanceDecisionForm(StyledModelForm):
    layout_sections = (
        {
            "title": gettext_lazy("Identification"),
            "fields": ("reference", "title", "unit", "decision_body", "decided_on"),
        },
        {"title": gettext_lazy("Decision"), "fields": ("decision", "rationale")},
        {"title": gettext_lazy("Follow-up"), "fields": ("owner", "due_date")},
        {
            "title": gettext_lazy("Related information"),
            "fields": ("objective", "evidence_url"),
            "secondary": True,
        },
    )
    field_presentation = {
        "reference": {"size": "medium"},
        "title": {"size": "wide"},
        "owner": {"size": "standard"},
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from core.module_access import current_availability

        if (
            not current_availability().enabled("planning-objectives")
            and not getattr(self.instance, "objective_id", None)
        ):
            self.fields.pop("objective", None)

    class Meta:
        model = GovernanceDecision
        exclude = ["status", "status_note"]
        widgets = {
            "decided_on": forms.DateInput(attrs={"type": "date"}),
            "due_date": forms.DateInput(attrs={"type": "date"}),
            "decision": forms.Textarea(attrs={"rows": 4}),
            "rationale": forms.Textarea(attrs={"rows": 4}),
        }


class GovernanceProfileForm(StyledModelForm):
    layout_sections = (
        {
            "title": gettext_lazy("Organization"),
            "fields": (
                "organization_name",
                "logo",
                "institutional_description",
                "access_to_information_url",
                "ombudsman_url",
            ),
        },
        {
            "title": gettext_lazy("Language and regional settings"),
            "fields": ("default_language", "time_zone", "currency"),
        },
        {"title": gettext_lazy("Budget and finance"), "fields": ("payment_term_days",)},
        {
            "title": gettext_lazy("Governance requirements"),
            "fields": (
                "require_tax_id",
                "require_procurement_reference",
                "require_technical_reviewer",
                "require_administrative_reviewer",
                "require_procurement_documents",
            ),
        },
    )

    def __init__(self, *args, **kwargs):
        from babel.core import get_global
        from babel.numbers import get_currency_name

        super().__init__(*args, **kwargs)
        self.fields["time_zone"] = forms.ChoiceField(
            label=gettext("Time zone"), choices=[(zone, zone) for zone in sorted(available_timezones())]
        )
        locale = (get_language() or "en").replace("-", "_")
        self.fields["currency"] = forms.ChoiceField(
            label=gettext("Currency"),
            choices=[("", gettext("Select…"))]
            + [
                (code, f"{code} — {get_currency_name(code, locale=locale)}")
                for code in sorted(get_global("all_currencies"))
            ],
        )
        labels = {
            "default_language": gettext("Default language"),
            "require_tax_id": gettext("Require a supplier tax identifier"),
            "require_procurement_reference": gettext("Require a procurement reference"),
            "require_technical_reviewer": gettext("Require a technical reviewer"),
            "require_administrative_reviewer": gettext("Require an administrative reviewer"),
            "require_procurement_documents": gettext("Require procurement planning documents"),
        }
        for name, label in labels.items():
            self.fields[name].label = label
        for name in ("time_zone", "currency"):
            self.fields[name].description = FIELD_DESCRIPTIONS[name]
            self.fields[name].widget.attrs["class"] = "ui-select"
        if self.instance.logo:
            self.fields["logo"].widget.download_url = reverse("organization-logo")

    class Meta:
        model = GovernanceSettings
        fields = [
            "organization_name",
            "logo",
            "institutional_description",
            "access_to_information_url",
            "ombudsman_url",
            "default_language",
            "time_zone",
            "currency",
            "payment_term_days",
            "require_tax_id",
            "require_procurement_reference",
            "require_technical_reviewer",
            "require_administrative_reviewer",
            "require_procurement_documents",
        ]
        labels = {
            "organization_name": gettext_lazy("Organization name"),
            "institutional_description": gettext_lazy("Organizational description"),
        }
        widgets = {
            "logo": PrivateFileInput(attrs={"accept": "image/png,image/jpeg,image/webp"}),
            "institutional_description": forms.Textarea(attrs={"rows": 5}),
        }

    def clean_logo(self):
        logo = self.cleaned_data["logo"]
        # Only a new upload carries the image the field just verified with Pillow; SVG never gets this far.
        image = getattr(logo, "image", None)
        if image is None:
            return logo
        extension = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}.get(image.format)
        if extension is None:
            raise forms.ValidationError(gettext("Upload the logo as PNG, JPEG or WebP."))
        if logo.size > 512 * 1024 or max(image.size) > 2048:
            raise forms.ValidationError(gettext("The logo must not exceed 512 KiB or 2048 pixels on a side."))
        # The stored name follows the verified format, so the logo is served with the right type.
        logo.name = f"logo.{extension}"
        return logo


class GovernanceBodyForm(StyledModelForm):
    layout_sections = (
        {"title": gettext_lazy("Identification"), "fields": ("code", "name", "unit", "mandate")},
        {"title": gettext_lazy("Members"), "fields": ("chair", "members", "active", "change_authority")},
    )
    field_presentation = {"code": {"size": "medium"}, "name": {"size": "wide"}}

    class Meta:
        model = GovernanceBody
        fields = ["code", "name", "unit", "mandate", "chair", "members", "active", "change_authority"]
        widgets = {"mandate": forms.Textarea(attrs={"rows": 5})}

    def clean(self):
        data = super().clean()
        unit = data.get("unit")
        people = list(data.get("members") or [])
        if data.get("chair"):
            people.append(data["chair"])
        if any(not _user_acts_in_unit(person, unit) for person in people):
            self.add_error(
                "members",
                gettext("Presidency and members must have overall or in the scope of the body."),
            )
        return data


class GuidingDocumentForm(StyledModelForm):
    field_labels = {"kind": gettext_lazy("Document type")}

    class Meta:
        model = GuidingDocument
        fields = ["code", "kind", "unit", "owner", "visibility"]
        # An organizational plan covers the whole organization (clean below): no unit to choose.
        widgets = {
            "kind": forms.Select(
                attrs={"data-hides-fields": "unit", "data-hides-when": GuidingDocumentKind.INSTITUTIONAL_PLAN}
            )
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["owner"].queryset = people(
            get_user_model().objects.filter(is_active=True), [self.instance.owner_id]
        ).order_by("first_name", "last_name", "username")

    def clean(self):
        data = super().clean()
        if data.get("kind") == GuidingDocumentKind.INSTITUTIONAL_PLAN and data.get("unit"):
            self.add_error("unit", gettext("Organizational plans have organizational scope."))
        if data.get("owner") and not _user_acts_in_unit(data["owner"], data.get("unit")):
            self.add_error(
                "owner", gettext("The person responsible shall act within the scope of the document.")
            )
        return data


class GuidingDocumentRevisionForm(StyledModelForm):
    layout_sections = (
        {
            "title": gettext_lazy("Identification"),
            "fields": ("reference", "title", "summary", "issuer", "jurisdiction"),
        },
        {"title": gettext_lazy("Organizational direction"), "fields": ("mission", "vision", "values")},
        {
            "title": gettext_lazy("Approval and validity"),
            "fields": ("approval_body", "published_on", "effective_from", "effective_to", "next_review"),
        },
        {
            "title": gettext_lazy("Controls and sources"),
            "fields": ("catalog_release", "controls", "source_kind", "url", "file"),
        },
    )

    field_labels = {
        "file": gettext_lazy("PDF file"),
        "published_on": gettext_lazy("Source publication date"),
    }
    field_descriptions = {
        "file": gettext_lazy("Select a PDF without active content, with a maximum of 20 MiB."),
    }

    class Meta:
        model = GuidingDocumentRevision
        fields = [
            "semver",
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
            "file": PrivateFileInput(),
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
        if self.instance.file and not self.instance._state.adding:
            self.fields["file"].widget.download_url = reverse(
                "management:guiding-document-revision-download", kwargs={"pk": self.instance.pk}
            )
        self.is_institutional_plan = bool(
            self.instance.document_id
            and self.instance.document.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN
        )
        if self.is_institutional_plan:
            for name in ("effective_from", "effective_to"):
                self.fields[name].required = True
            self.fields["effective_to"].description = gettext(
                "Enter the end of the organizational plan's validity period."
            )
            self.fields["approval_body"].required = True
            self.fields["approval_body"].help_text = gettext(
                "Before submitting, define the approving body and register at least one organizational objective in this revision."
            )
            for name in ("mission", "vision", "values"):
                self.fields[name].help_text = ""  # One help each (R5-PLAN-05): the guidance above.
            self.fields.pop("catalog_release")
            self.fields.pop("controls")
            self.control_picker = None
            return
        self.fields.pop("mission")
        self.fields.pop("vision")
        self.fields.pop("values")
        # Normative documents map controls of one catalog; required here so every gap shows at once.
        for name, message in (
            ("catalog_release", gettext_lazy("Select the SCF catalog applicable to the document.")),
            ("controls", gettext_lazy("Select at least one SCF control.")),
        ):
            self.fields[name].required = True
            self.fields[name].error_messages["required"] = message

        from compliance.services.scf_loader import active_scf_release

        active_release = active_scf_release()
        if (
            not self.is_bound
            and not self.instance.catalog_release_id
            and not self.initial.get("catalog_release")
            and active_release is not None
        ):
            self.initial["catalog_release"] = active_release.pk
        if active_release is not None:
            active_id = active_release.pk

            def _release_label(obj, active_id=active_id):
                base = str(obj)
                if not obj.is_builtin:
                    return base
                if obj.pk == active_id:
                    return f"{base} ({gettext('Current')})"
                return f"{base} ({gettext('Historical')})"

            self.fields["catalog_release"].label_from_instance = _release_label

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
        selected_ids = []
        for item in selected_values:
            raw_id = getattr(item, "pk", item)
            try:
                selected_ids.append(str(UUID(str(raw_id))))
            except (TypeError, ValueError):
                continue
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
            "help": gettext("Search by code, title, or domain to add controls."),
        }
        self.fields["catalog_release"].widget.attrs.update(
            {
                "hx-get": reverse("management:control-search"),
                "hx-target": f"#{self['controls'].auto_id}_results",
                "hx-sync": "closest form:replace",
                "hx-trigger": "change",
                "hx-include": "#{value0}_selected input".format(value0=f"{self['controls'].auto_id}"),
                "data-control-catalog": "true",
            }
        )

    def clean(self):
        data = super().clean()
        # Switching to a link drops the stored PDF before the model checks the source; the
        # services re-check these source rules, here they join the other field errors.
        if data.get("source_kind") == GuidingDocumentSourceKind.LINK:
            data["file"] = False
            if not data.get("url") and "url" not in self.errors:
                self.add_error("url", gettext("Report the official link."))
        elif data.get("source_kind") == GuidingDocumentSourceKind.FILE and not data.get("file"):
            if "file" not in self.errors:
                self.add_error("file", gettext("Select the PDF file."))
        return data


class InstitutionalObjectiveVersionForm(StyledModelForm):
    field_descriptions = {
        "existing_objective": (
            gettext_lazy(
                "Select the stable identity of an organizational goal already used in another review of this organizational plan."
            )
        ),
        "new_code": (
            gettext_lazy("Enter a unique code to create a new organizational objective in this plan.")
        ),
    }
    existing_objective = forms.ModelChoiceField(
        label=gettext_lazy("Existing organizational objective"),
        queryset=InstitutionalObjective.objects.none(),
        required=False,
    )
    new_code = forms.CharField(
        label=gettext_lazy("Code of the new organizational objective"), max_length=60, required=False
    )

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
            "title": gettext_lazy("Title"),
            "description": gettext_lazy("Description"),
            "expected_outcome": gettext_lazy("Expected result"),
            "theme": gettext_lazy("Strategic theme or axis"),
            "visibility": gettext_lazy("Visibility"),
            "sort_order": gettext_lazy("Display order"),
        }
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
            "expected_outcome": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance._state.adding:
            self.fields.pop("existing_objective")
            self.fields.pop("new_code")

    def clean(self):
        data = super().clean()
        if self.instance.pk:
            return data
        objective = data.get("existing_objective")
        code = data.get("new_code", "").strip().upper()
        if bool(objective) == bool(code):
            raise forms.ValidationError(
                gettext("Select an existing organizational goal or report exactly a new code.")
            )
        data["new_code"] = code
        return data


class InstitutionalThemeForm(StyledModelForm):
    class Meta:
        model = InstitutionalTheme
        fields = ["code", "title", "description", "visibility", "sort_order"]
        labels = {
            "code": gettext_lazy("Code"),
            "title": gettext_lazy("Title"),
            "description": gettext_lazy("Description"),
            "visibility": gettext_lazy("Visibility"),
            "sort_order": gettext_lazy("Display order"),
        }
        widgets = {
            "description": forms.Textarea(attrs={"rows": 3}),
        }


class InstitutionalIndicatorTargetForm(StyledModelForm):
    class Meta:
        model = InstitutionalIndicatorTarget
        fields = ["indicator", "fiscal_year", "baseline_value", "target_value"]
        labels = {
            "indicator": gettext_lazy("Indicator (key result)"),
            "fiscal_year": gettext_lazy("Fiscal year"),
            "baseline_value": gettext_lazy("Reference value"),
            "target_value": gettext_lazy("Target"),
        }

    def __init__(self, *args, objective_version=None, user=None, **kwargs):
        from core.unit_scope import _current_request

        super().__init__(*args, **kwargs)
        effective_user = user or getattr(_current_request.get(), "user", None)
        indicators = PerformanceIndicator.objects.all()
        if objective_version is not None:
            indicators = indicators.filter(
                institutional_objective_id=objective_version.objective_id,
                active=True,
            )
        if effective_user is not None and effective_user.is_authenticated:
            indicators = authorized_queryset(indicators, effective_user)
            if self.instance.indicator_id:
                indicators = indicators | authorized_queryset(
                    PerformanceIndicator.objects.filter(pk=self.instance.indicator_id),
                    effective_user,
                )
        elif self.instance.indicator_id:
            indicators = indicators | PerformanceIndicator.objects.filter(pk=self.instance.indicator_id)
        if objective_version is not None or (effective_user is not None and effective_user.is_authenticated):
            self.fields["indicator"].queryset = indicators.distinct().order_by("code")


class PlanningGuidingDocumentForm(StyledModelForm):
    field_descriptions = {
        "document_revision": (
            gettext_lazy(
                "Approved organizational plans in force or starting later; expired plans are not offered."
            )
        )
    }

    class Meta:
        model = PlanningGuidingDocument
        fields = ["document_revision", "visibility", "sort_order"]
        labels = {
            "document_revision": gettext_lazy("Existing revision of the organizational plan"),
            "visibility": gettext_lazy("Visibility in planning"),
            "sort_order": gettext_lazy("Display order"),
        }


class ICTObjectiveAlignmentForm(StyledModelForm):
    field_descriptions = {
        "institutional_objective_version": (
            gettext_lazy(
                "Select an organizational goal belonging to the organizational plans chosen for this cycle."
            )
        ),
        "contribution": (
            gettext_lazy(
                "Explain how the strategic IT objective contributes concretely to the expected outcome of the organizational objective."
            )
        ),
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
            "institutional_objective_version": gettext_lazy("Organizational strategic objective"),
            "contribution": gettext_lazy(
                "Contribution of the IT strategic objective to the organizational objective"
            ),
            "visibility": gettext_lazy("Visibility"),
            "sort_order": gettext_lazy("Display order"),
        }
        widgets = {"contribution": forms.Textarea(attrs={"rows": 4})}


class PlanningNeedAlignmentForm(StyledModelForm):
    field_descriptions = {
        "institutional_objective_version": (
            gettext_lazy(
                "Select an organizational goal belonging to the organizational plans chosen for this cycle."
            )
        )
    }

    class Meta:
        model = PlanningNeedAlignment
        fields = ["institutional_objective_version", "rationale", "visibility"]
        labels = {
            "institutional_objective_version": gettext_lazy("Organizational strategic objective"),
            "rationale": gettext_lazy("Justification of alignment"),
            "visibility": gettext_lazy("Visibility"),
        }
        widgets = {"rationale": forms.Textarea(attrs={"rows": 4})}


def objective_choices():
    """Organizational objectives, each with the title of its latest version."""
    from django.db.models import OuterRef, Subquery

    return InstitutionalObjective.objects.annotate(
        latest_title=Subquery(
            InstitutionalObjectiveVersion.objects.filter(objective=OuterRef("pk"))
            .order_by("-created_at")
            .values("title")[:1]
        )
    ).order_by("code")


def objective_label(objective) -> str:
    title = getattr(objective, "latest_title", "")
    return f"{objective.code} — {title}" if title else objective.code


class GovernanceRiskForm(StyledModelForm):
    field_labels = {
        "next_review": gettext_lazy("Reassess risk by"),
        "description": gettext_lazy("Risk event"),
        "risk_factors": gettext_lazy("Causes and risk factors"),
    }
    layout_sections = (
        {
            "title": gettext_lazy("Identification"),
            "fields": (
                "code",
                "title",
                "description",
                "context",
                "risk_factors",
                "potential_consequences",
                "category",
            ),
            "include": "management/_risk_factors_formset.html",
        },
        {"title": gettext_lazy("Scope and responsibility"), "fields": ("unit", "owner", "objectives")},
        {
            "title": gettext_lazy("Prioritization"),
            "fields": ("priority_weight", "priority_rationale"),
            "secondary": True,
        },
        {
            "title": gettext_lazy("SCF catalog references"),
            "fields": ("scf_risks", "scf_threats"),
            "secondary": True,
            "include": "management/_scf_reference_help.html",
        },
        {
            "title": gettext_lazy("Risk assessment"),
            "fields": ("probability", "impact", "residual_probability", "residual_impact"),
            "include": "management/_risk_score_summary.html",
        },
        {
            "title": gettext_lazy("Treatment"),
            "fields": (
                "response",
                "treatment_plan",
                "due_date",
                "next_review",
                "accepted_until",
                # A status change is justified: the justification sits right under the status.
                "status",
                "rationale",
                "external_decision_required",
                "requested_resources",
            ),
            "include": "management/_risk_acceptance_rules.html",
        },
        {
            "title": gettext_lazy("Related information"),
            "fields": (
                "services",
                "products",
                "applications",
                "configuration_items",
                "processes",
                "contracts",
                "observations",
            ),
            "secondary": True,
        },
        VISIBILITY_SECTION,
    )
    field_presentation = {
        "code": {"size": "medium"},
        "title": {"size": "wide"},
        "status": {"size": "compact"},
    }

    accepted_until = forms.DateField(
        label=gettext_lazy("Validity of acceptance"),
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    rationale = forms.CharField(
        label=gettext_lazy("Justification of the assessment"),
        required=False,
        widget=forms.Textarea(attrs={"rows": 4}),
    )
    program_control_ids = forms.ModelMultipleChoiceField(
        label=gettext_lazy("Related compliance controls"),
        queryset=ProgramControl.objects.none(),
        required=False,
        widget=forms.SelectMultiple,
    )
    field_descriptions = {
        "description": gettext_lazy("Describe the event that may occur and the affected process or assets."),
        "risk_factors": gettext_lazy(
            "Describe causes and conditions that favor the event, including threats and vulnerabilities when applicable."
        ),
        "potential_consequences": gettext_lazy(
            "Describe the possible effects of the event on institutional objectives, services or assets."
        ),
        "accepted_until": gettext_lazy("Enter the date until which the risk acceptance remains valid."),
        "rationale": gettext_lazy(
            "Saving an assessment adds it to the history automatically. If the rating stays the same, explain why here."
        ),
        "program_control_ids": gettext_lazy("Select the compliance controls that treat this risk."),
        "contracts": gettext_lazy("Select the risk-related contracts."),
        "objectives": gettext_lazy("Select the objectives of the organizational plan this risk may affect."),
        "priority_weight": gettext_lazy(
            "Odd weight from 1 to 9 set by the risk governance body; priority = inherent severity × weight."
        ),
        "priority_rationale": gettext_lazy("Record why the governance body chose this weight."),
    }

    def __init__(self, *args, actor=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.actor = actor
        from governance.services.institutional_risks import central_manager

        # Metodologia 6.3.2: the risk governance body weighs priorities, not the owner.
        if actor is not None and not central_manager(actor):
            for name in ("priority_weight", "priority_rationale"):
                self.fields.pop(name, None)
        self.fields["objectives"].queryset = objective_choices()
        self.fields["objectives"].label_from_instance = objective_label
        self.fields["objectives"].widget.attrs["data-searchable"] = "true"
        for name in ("scf_risks", "scf_threats"):
            self.fields[name].queryset = self.fields[name].queryset.select_related("edition")
            self.fields[name].widget.attrs["data-searchable"] = "true"
            self.fields[name].help_text = gettext_lazy(
                "Optional source references; they do not change the institutional assessment."
            )
        self.fields["response"].help_text = gettext_lazy(
            "Only the risk owner can record acceptance or treatment."
        )
        self.fields["rationale"].help_text = gettext_lazy(
            "Required when changing status or reassessing. Justify probability and impact separately against the risk matrix, cite evidence and explain the next review date. A completed action does not automatically reduce risk."
        )
        self.fields["treatment_plan"].help_text = gettext_lazy(
            "Record the response and monitoring plan: data source, indicator, target, frequency, owner and threshold for escalation or reassessment. Address the causes and required resources."
        )
        from governance.services.risks import RISK_ASSESSMENT_FIELDS

        # Mirrors missing_justification: a new risk is justified to accept or close it, an edit once it reassesses.
        reassessed = " ".join(f"{name}~" for name in sorted({*RISK_ASSESSMENT_FIELDS, "accepted_until"}))
        self.field_presentation = {
            **type(self).field_presentation,
            "accepted_until": {"required_when": "response=ACCEPT"},
            "rationale": {
                "required_when": reassessed
                if not self.instance._state.adding
                else "response=ACCEPT status=CLOSED"
            },
        }
        # What the page shows while the form is filled; without a policy the fallback scale applies.
        policy = RiskPolicy.current()
        self.risk_scale = {
            "policy": policy,
            "matrix": json.dumps(policy.level_matrix if policy else default_level_matrix()),
            "levels": {level.value.lower(): level.label for level in Criticality},
        }
        if policy and self.instance._state.adding and "next_review" not in self.initial:
            from governance.models import _add_months

            # Metodologia 7.2: risks are reassessed at the interval the policy sets.
            self.initial["next_review"] = _add_months(timezone.localdate(), policy.review_interval_months)
        # Each value reads as the policy names it (ISO 31000 6.3.4), e.g. "4 — Likely".
        for name, kind in (
            ("probability", "probability"),
            ("impact", "impact"),
            ("residual_probability", "probability"),
            ("residual_impact", "impact"),
        ):
            if name in self.fields:
                rows = (policy or RiskPolicy()).scale_rows(kind)
                self.fields[name].widget = forms.Select(
                    choices=[("", "—")]
                    + [
                        (
                            row["value"],
                            f"{row['value']} — {row['label']}"
                            + (f" ({row['percent']}%)" if row["percent"] not in (None, "") else ""),
                        )
                        for row in rows
                    ],
                    attrs={
                        **{
                            k: v for k, v in self.fields[name].widget.attrs.items() if k not in {"min", "max"}
                        },
                        "class": "ui-select",
                    },
                )
                described = [f"{row['value']}: {row['description']}" for row in rows if row["description"]]
                if described:
                    self.fields[name].help_text = " · ".join(described)

        from governance.services.risks import eligible_risk_owners

        selected = self.data.get("unit") if self.is_bound else self.initial.get("unit")
        try:
            selected = uuid.UUID(str(selected)) if selected else None
        except ValueError:
            selected = None
        # Before a unit is chosen, include eligible unit-scoped owners so a new
        # local risk can be entered. Bound forms validate the selected unit.
        self.fields["owner"].queryset = people(
            eligible_risk_owners(selected, any_unit=not self.is_bound and not selected),
            [self.instance.owner_id],
        )
        self.fields["owner"].required = True
        holderize(
            self,
            "owner",
            grant=(CapabilityCode.GOVERNANCE_MANAGE, "update", str(selected)) if selected else None,
        )
        add_visibility(self)

        from core.module_access import current_availability

        availability = current_availability()
        existing_risk = bool(self.instance and self.instance.pk and not self.instance._state.adding)
        for field_name, module_key in (
            ("services", "services"),
            ("products", "products"),
            ("applications", "applications"),
            ("configuration_items", "configuration-items"),
            ("processes", "processes"),
            ("contracts", "contracts-register"),
        ):
            if field_name in self.fields and not availability.enabled(module_key):
                if not existing_risk or not getattr(self.instance, field_name).exists():
                    self.fields.pop(field_name, None)

        # UUID PKs are pre-populated on unsaved instances; only load state for saved risks.
        if existing_risk:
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

        # An acceptance bounds the next review (GovernanceRiskAssessment.clean): shown before saving,
        # and risk-score.js follows the response and validity as they change.
        review = self.fields["next_review"]
        review.widget.attrs["data-review-limit"] = gettext(
            "Review on or before the acceptance validity ({date})"
        )
        review.widget.attrs["data-review-hint"] = review.help_text = gettext(
            "Use current control results and evidence. Reassess by this date or earlier if the context changes. Request targeted tests when needed; a complete new campaign is not mandatory. For accepted risks, respect the acceptance validity."
        )
        try:
            limit = self["response"].value() == "ACCEPT" and self.fields["accepted_until"].to_python(
                self["accepted_until"].value()
            )
        except forms.ValidationError:
            limit = None
        if limit:
            review.widget.attrs["max"] = limit.isoformat()
            review.help_text = review.widget.attrs["data-review-limit"].format(date=format_date(limit))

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
                gettext("The related controls must belong to the same risk unit."),
            )
        if cleaned.get("response") == "ACCEPT" and not cleaned.get("accepted_until"):
            self.add_error(
                "accepted_until",
                gettext("Acceptance shall be valid."),
            )
        from governance.services.risks import (
            RISK_ASSESSMENT_FIELDS,
            RISK_TREATMENT_FIELDS,
            missing_justification,
        )

        # A new risk always gets its initial assessment; an edit only when it reassesses the risk.
        editing = not self.instance._state.adding
        changed = set(self.changed_data)
        assessment_changes = {*RISK_ASSESSMENT_FIELDS, "accepted_until"} & changed
        rationale = cleaned.get("rationale", "")
        self.records_assessment = not editing or bool(assessment_changes or rationale)
        if editing and rationale and not assessment_changes and self.actor:
            from core.holders import holds

            if not holds(self.actor, self.instance, "owner"):
                self.add_error(
                    "rationale",
                    gettext("Only the person responsible for the risk can register treatment or acceptance."),
                )
        # The instance still holds the stored row: _post_clean applies the form after clean().
        message = self.records_assessment and missing_justification(
            response=cleaned.get("response"),
            status=cleaned.get("status"),
            previous_status=self.instance.status if editing else None,
            rationale=rationale,
            changed=assessment_changes,
        )
        if message:
            self.add_error("rationale", message)
        # The services' owner rule, on the fields that settle it: an edit by someone else may not
        # touch the treatment (ensure_risk_treatment_owner), and only the owner grants acceptance.
        accepting = cleaned.get("response") == "ACCEPT" and (
            not editing or bool({"response", "accepted_until"} & changed)
        )
        if self.actor is not None:
            from core.holders import holds, resolved_user_id
            from core.models import Holder, RoleAssignment

            owner = cleaned.get("owner")
            treating_for_owner = (
                editing and not holds(self.actor, self.instance, "owner") and RISK_TREATMENT_FIELDS & changed
            )
            if isinstance(owner, Holder):
                if owner.position_id:
                    actor_is_owner = resolved_user_id(owner) == self.actor.pk
                elif owner.role_id:
                    actor_is_owner = RoleAssignment.objects.filter(
                        user_id=self.actor.pk,
                        role_id=owner.role_id,
                        unit_id=owner.unit_id,
                        role__active=True,
                    ).exists()
                else:
                    actor_is_owner = False
            else:
                actor_is_owner = owner == self.actor
            accepting_for_owner = accepting and owner and not actor_is_owner
            message = gettext(
                "Only the person responsible for the risk can register treatment or acceptance."
            )
            if treating_for_owner or accepting_for_owner:
                self.add_error("response", message)
            # Choosing oneself as owner clears it only when the acceptance is the issue.
            if accepting_for_owner and not treating_for_owner:
                self.add_error("owner", message)
        clean_visibility(self, cleaned)
        return cleaned

    class Meta:
        model = GovernanceRisk
        fields = [
            *VISIBILITY_FIELDS,
            "code",
            "title",
            "description",
            "risk_factors",
            "potential_consequences",
            "context",
            "objectives",
            "priority_weight",
            "priority_rationale",
            "scf_risks",
            "scf_threats",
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


class LevelMatrixWidget(forms.Widget):
    """The probability × impact matrix as a 5 × 5 grid of level selects (highest impact on top)."""

    template_name = "widgets/risk_level_matrix.html"

    def format_value(self, value):
        if isinstance(value, str):
            value = json.loads(value or "{}")
        return value or default_level_matrix()

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        matrix = context["widget"]["value"]
        context["widget"]["rows"] = [
            {
                "impact": impact,
                "cells": [
                    {
                        "probability": probability,
                        "name": f"{name}_{probability}_{impact}",
                        "value": matrix.get(f"{probability},{impact}", ""),
                    }
                    for probability in range(1, 6)
                ],
            }
            for impact in range(5, 0, -1)
        ]
        context["widget"]["levels"] = Criticality.choices
        context["widget"]["probabilities"] = range(1, 6)
        return context

    def value_from_datadict(self, data, files, name):
        cells = {f"{p},{i}": data.get(f"{name}_{p}_{i}") for p in range(1, 6) for i in range(1, 6)}
        return None if all(value is None for value in cells.values()) else cells

    def value_omitted_from_data(self, data, files, name):
        return f"{name}_1_1" not in data


class RiskScaleWidget(forms.Widget):
    """Five rows naming the probability or impact values: label, description and, optionally, a percent."""

    template_name = "widgets/risk_scale.html"

    def __init__(self, defaults=(), attrs=None):
        super().__init__(attrs)
        self.defaults = defaults

    def format_value(self, value):
        if isinstance(value, str):
            value = json.loads(value or "[]")
        return value or []

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        entries = context["widget"]["value"]
        context["widget"]["rows"] = [
            {
                "value": number,
                "prefix": f"{name}_{number}",
                "placeholder": self.defaults[number - 1] if self.defaults else "",
                **(entries[number - 1] if len(entries) >= number else {}),
            }
            for number in range(1, 6)
        ]
        return context

    def value_from_datadict(self, data, files, name):
        if f"{name}_1_label" not in data:
            return None
        rows = []
        for number in range(1, 6):
            percent = (data.get(f"{name}_{number}_percent") or "").strip()
            try:
                percent = float(percent) if "." in percent or "," in percent else int(percent)
            except ValueError:
                percent = None if not percent else percent
            rows.append(
                {
                    "label": (data.get(f"{name}_{number}_label") or "").strip(),
                    "description": (data.get(f"{name}_{number}_description") or "").strip(),
                    "percent": percent,
                }
            )
        # Nothing typed keeps the default names.
        return (
            []
            if not any(row["label"] or row["description"] or row["percent"] is not None for row in rows)
            else rows
        )

    def value_omitted_from_data(self, data, files, name):
        return f"{name}_1_label" not in data


class PassThroughField(forms.Field):
    """Hands the widget's structured value to the model, whose clean() validates it."""

    def has_changed(self, initial, data):
        return initial != data


class RiskPolicyForm(StyledModelForm):
    level_matrix = PassThroughField(
        label=gettext_lazy("Probability × impact matrix"),
        widget=LevelMatrixWidget,
        help_text=gettext_lazy(
            "Choose the level of each cell. Levels need not follow probability × impact, but they cannot fall as probability or impact rises."
        ),
    )
    probability_scale = PassThroughField(
        label=gettext_lazy("Probability scale"),
        required=False,
        widget=RiskScaleWidget(defaults=DEFAULT_PROBABILITY_LABELS),
        help_text=gettext_lazy("Name and describe each probability value; the percentage is optional."),
    )
    impact_scale = PassThroughField(
        label=gettext_lazy("Impact scale"),
        required=False,
        widget=RiskScaleWidget(defaults=DEFAULT_IMPACT_LABELS),
        help_text=gettext_lazy("Name and describe each impact value."),
    )

    layout_sections = (
        {
            "title": gettext_lazy("Risk criteria"),
            "fields": ("level_matrix", "probability_scale", "impact_scale"),
        },
        {
            "title": gettext_lazy("Appetite, capacity and tolerance"),
            "fields": ("appetite_level", "capacity_level", "escalation_level"),
            "include": "management/_risk_category_tolerances.html",
        },
        {
            "title": gettext_lazy("Validity and review"),
            "fields": ("review_interval_months", "effective_from", "next_review", "notes"),
        },
    )

    field_descriptions = {
        "appetite_level": gettext_lazy(
            "Highest level the organization accepts without another risk manager's approval."
        ),
        "capacity_level": gettext_lazy(
            "Highest level the organization can absorb: above it, the risk cannot be accepted and must be treated."
        ),
        "escalation_level": gettext_lazy(
            "Level from which the risk requires a decision of the organizational governance body."
        ),
        "review_interval_months": gettext_lazy("Suggests when each risk is reassessed."),
    }

    class Meta:
        model = RiskPolicy
        fields = [
            "semver",
            "version",
            "level_matrix",
            "probability_scale",
            "impact_scale",
            "appetite_level",
            "capacity_level",
            "escalation_level",
            "review_interval_months",
            "effective_from",
            "next_review",
            "notes",
        ]
        widgets = {
            "effective_from": forms.DateInput(attrs={"type": "date"}),
            "next_review": forms.DateInput(attrs={"type": "date"}),
            "notes": forms.Textarea(attrs={"rows": 4}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["version"].widget = forms.HiddenInput()
        self.fields["version"].disabled = True
        self.initial["version"] = (
            self.instance.version
            or (RiskPolicy.objects.order_by("-version").values_list("version", flat=True).first() or 0) + 1
        )
        self.instance._automatic_policy_number = self.instance._state.adding
        # A new version starts from the criteria in force.
        current = RiskPolicy.current() if self.instance._state.adding else None
        if current is not None:
            for name in (
                "level_matrix",
                "probability_scale",
                "impact_scale",
                "appetite_level",
                "capacity_level",
                "escalation_level",
                "review_interval_months",
            ):
                self.initial.setdefault(name, getattr(current, name))

    def _get_validation_exclusions(self):
        excluded = super()._get_validation_exclusions()
        if self.instance._state.adding:
            excluded.add("version")
        return excluded


class RiskCategoryToleranceForm(StyledModelForm):
    class Meta:
        model = RiskCategoryTolerance
        fields = ["category", "unit", "max_level", "rationale"]
        widgets = {"rationale": forms.TextInput()}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].queryset = ReferenceValue.objects.filter(
            kind=ReferenceValueKind.RISK_CATEGORY, active=True
        ).order_by("sort_order", "label")
        self.fields["unit"].queryset = OrganizationUnit.objects.order_by("name")

    def validate_unique(self):
        # The policy is set by the formset after the policy form; the model checks on save.
        pass


class RiskFactorForm(StyledModelForm):
    class Meta:
        model = RiskFactor
        fields = ["role", "source", "factor_type", "description"]
        widgets = {"description": forms.Textarea(attrs={"rows": 2})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["factor_type"].queryset = ReferenceValue.objects.filter(
            kind=ReferenceValueKind.RISK_FACTOR_TYPE, active=True
        ).order_by("sort_order", "label")
        self.fields["factor_type"].label_from_instance = lambda value: reference_label(value)


RiskFactorFormSet = forms.inlineformset_factory(
    GovernanceRisk, RiskFactor, form=RiskFactorForm, extra=2, can_delete=True
)


RiskCategoryToleranceFormSet = forms.inlineformset_factory(
    RiskPolicy,
    RiskCategoryTolerance,
    form=RiskCategoryToleranceForm,
    extra=2,
    can_delete=True,
)


class IndicatorTargetSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        if hasattr(value, "instance"):
            option["attrs"]["data-unit-id"] = str(getattr(value.instance, "unit_id", None) or "")
        return option


class PerformanceIndicatorForm(StyledModelForm):
    target_kind = forms.ChoiceField(label=gettext_lazy("What does this indicator monitor?"))

    class Media:
        js = ["js/indicator-scope.js"]

    TARGET_FIELDS = (
        "objective",
        "institutional_objective",
        "process",
        "service",
        "product",
        "application",
        "configuration_item",
        "contract",
    )
    field_labels = {"weight": gettext_lazy("Weight in the SLA (%)")}
    field_descriptions = {
        "nature": gettext_lazy("Select what the indicator measures in the public value chain."),
        "weight": gettext_lazy("Enter the indicator's percentage weight in the SLA."),
        # The model help already explains the objective; the generic description would repeat it.
        "institutional_objective": "",
    }

    layout_sections = (
        {
            "title": gettext_lazy("Identification and classification"),
            "fields": ("code", "name", "description", "management_level", "nature", "active"),
        },
        {
            "title": gettext_lazy("Scope and responsibility"),
            "fields": (
                "unit",
                "owner",
                "target_kind",
                "objective",
                "institutional_objective",
                "process",
                "service",
                "product",
                "application",
                "configuration_item",
                "contract",
            ),
        },
        {
            "title": gettext_lazy("Calculation"),
            "fields": (
                "calculation_method",
                "system_source",
                "unit_of_measure",
                "periodicity",
                "deduction_rule",
                "warning_deduction_percent",
                "missed_deduction_percent",
            ),
        },
        {
            "title": gettext_lazy("Operational target"),
            "fields": ("direction", "target_value", "warning_value", "weight"),
        },
    )
    field_presentation = {
        "code": {"size": "medium"},
        "name": {"size": "wide"},
        **{name: {"required_when": f"target_kind={name}"} for name in TARGET_FIELDS},
        "unit": {
            "required_when": " ".join(
                f"target_kind={name}"
                for name in TARGET_FIELDS
                if name not in {"objective", "institutional_objective"}
            )
        },
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _limit_people(self, CapabilityCode.INDICATORS_MANAGE, owner="update")
        self.fields["target_kind"].choices = [("", gettext("Select one target"))] + [
            (name, self.fields[name].label) for name in self.TARGET_FIELDS
        ]
        self.fields["target_kind"].help_text = gettext(
            "Choose exactly one target. Institutional objectives require the strategic level and organizational scope, without a unit."
        )
        self.fields["target_kind"].widget.attrs.update(
            {
                "data-level-message": gettext(
                    "Organizational objectives require the strategic level. Choose another target or change the level."
                ),
                "data-unit-message": gettext(
                    "Unit of the selected target: %(unit)s. The indicator must use this unit."
                ),
            }
        )
        for name in self.TARGET_FIELDS:
            field = self.fields[name]
            field.widget = IndicatorTargetSelect(attrs=field.widget.attrs)
            field.widget.choices = field.choices
        if not self.is_bound:
            selected = [
                name
                for name in self.TARGET_FIELDS
                if self.initial.get(name) or getattr(self.instance, f"{name}_id", None)
            ]
            if len(selected) == 1:
                self.initial["target_kind"] = selected[0]
        self.fields["target_kind"].widget.attrs["data-hides-fields"] = (
            " ".join(
                f"{kind}:{name}"
                for kind in ("", *self.TARGET_FIELDS)
                for name in self.TARGET_FIELDS
                if kind != name
            )
            + " institutional_objective:unit"
        )

    def _update_errors(self, errors):
        # Keep model/API validation unchanged, but point form errors at the visible controls.
        mappings = {
            gettext("Indicator and linked objects shall belong to the same unit."): "unit",
            gettext("Organizational indicators should be linked to a global objective."): "unit",
            gettext(
                "Organizational target indicators should have a strategic management level."
            ): "management_level",
        }
        if hasattr(errors, "error_dict"):
            remaining = []
            for error in errors.error_dict.get(NON_FIELD_ERRORS, []):
                name = mappings.get(str(error.message))
                if name:
                    errors.error_dict.setdefault(name, []).append(error)
                else:
                    remaining.append(error)
            if remaining:
                errors.error_dict[NON_FIELD_ERRORS] = remaining
            else:
                errors.error_dict.pop(NON_FIELD_ERRORS, None)
            if "target_kind" in self.errors:
                errors.error_dict.pop("objective", None)
        super()._update_errors(errors)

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
            "system_source",
            "unit_of_measure",
            "direction",
            "target_value",
            "warning_value",
            "periodicity",
            "deduction_rule",
            "warning_deduction_percent",
            "missed_deduction_percent",
            "weight",
            "active",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 3}),
            "calculation_method": forms.Textarea(attrs={"rows": 4}),
            "deduction_rule": forms.Textarea(attrs={"rows": 3}),
        }


class IndicatorMeasurementForm(StyledModelForm):
    def __init__(self, *args, indicator=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.indicator = indicator
        if indicator is None:
            return  # Unbound to an indicator: no deduction pruning, prefill or period check.
        # Deductions apply to contract indicators only.
        if not indicator.contract_id:
            del self.fields["deduction_amount"]
        if "deduction_amount" in self.fields:
            self.fields["deduction_amount"].label = gettext(
                "Exceptional deduction amount (zero uses the indicator band)"
            )
            self.fields["deduction_amount"].help_text = gettext(
                "Keep zero for automatic calculation in the execution monitoring. A different nonzero amount replaces the band calculation and requires justification in that monitoring; it is not added to it."
            )
        months = PERIODICITY_MONTHS.get(indicator.periodicity)
        self.fields["initial_partial"].help_text = gettext(
            "Use only for the first, shorter closed period. Explain its dates below; the indicator periodicity stays unchanged."
        )
        self.order_fields(["initial_partial", "partial_reason", "period_start", "period_end"])
        if months:
            self.fields["period_start"].widget.attrs["data-measurement-months"] = months
            self.fields["period_start"].help_text = gettext(
                "Choose the start of a complete closed period. The expected end is calculated below; changing the indicator cadence affects future measurements too."
            )
        if "period_end" in self.fields:
            # The rules validate_measurement_period applies on save, stated before anyone types.
            rules = [gettext("Measure closed periods only: the period cannot end after today.")]
            if months:
                rules.append(
                    gettext("It covers one %(periodicity)s period from its start date.")
                    % {"periodicity": indicator.get_periodicity_display().lower()}
                )
            self.fields["period_end"].help_text = " ".join(rules)
            self.fields["period_end"].widget.attrs["max"] = timezone.localdate().isoformat()
        last = (
            indicator.measurements.exclude(state=MeasurementState.CANCELLED).order_by("-period_end").first()
            if months and self.instance._state.adding
            else None
        )
        if last:
            # Suggest the period after the last one measured, once it has closed.
            start = last.period_end + timedelta(days=1)
            end = planning_period_end(start, months)
            if end <= timezone.localdate():
                self.initial.setdefault("period_start", start)
                self.initial.setdefault("period_end", end)

    def clean(self):
        cleaned = super().clean()
        # Only a typed period is checked: prepared, observation-backed and older drafts keep theirs on edit.
        if self.indicator and (
            self.instance._state.adding
            or {"period_start", "period_end", "initial_partial", "partial_reason"} & set(self.changed_data)
        ):
            try:
                validate_measurement_period(
                    self.indicator,
                    cleaned.get("period_start"),
                    cleaned.get("period_end"),
                    initial_partial=cleaned.get("initial_partial", False),
                    partial_reason=cleaned.get("partial_reason", ""),
                    exclude_pk=self.instance.pk,
                )
            except forms.ValidationError as exc:
                self.add_error(None, exc)
        if self.indicator:
            try:
                validate_measurement_overlap(
                    self.indicator, cleaned.get("period_start"), cleaned.get("period_end"), self.instance.pk
                )
            except forms.ValidationError as exc:
                self.add_error(None, exc)
        return cleaned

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
    layout_sections = (
        {
            "title": gettext_lazy("Identification"),
            "fields": ("external_reference", "title", "description", "glpi_url"),
        },
        {
            "title": gettext_lazy("Authorization policy"),
            "fields": (
                "operational_class",
                "policy",
                "precondition_evidence",
                "test_evidence",
                "emergency_reason",
                "review_due",
            ),
        },
        {
            "title": gettext_lazy("Scope and responsibility"),
            "fields": ("unit", "owner", "requester", "change_type", "target_nodes"),
        },
        {
            "title": gettext_lazy("Implementation"),
            "fields": ("planned_start", "planned_end", "likelihood"),
        },
    )
    field_presentation = {
        "external_reference": {"size": "medium", "guidance": "none"},
        "title": {"size": "wide"},
        "change_type": {"guidance": "none"},
        "policy": {"required_when": "operational_class=STANDARD"},
        "emergency_reason": {"required_when": "operational_class=EMERGENCY"},
        "review_due": {"required_when": "operational_class=EMERGENCY"},
    }
    field_descriptions = {
        "planned_end": gettext_lazy("Please provide the date and time for the completion of the change."),
        "planned_start": gettext_lazy("Please provide the date and time for the start of the change."),
    }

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
            # Recorded when the change is closed, never at creation.
            "implementation_notes",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
            "planned_start": forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
            "planned_end": forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
        }
        help_texts = {
            "emergency_reason": gettext_lazy("Required for emergency changes."),
            "review_due": gettext_lazy("Required for emergency changes."),
            "change_type": gettext_lazy("Leave blank to use the operational classification."),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["change_type"].required = False
        # The built-in types mirror the operational classes: only the organization's own types are a choice.
        classes = {code for code, _label in ChangeAssessment._meta.get_field("operational_class").choices}
        custom = self.fields["change_type"].queryset.exclude(code__in=classes)
        if custom.exists():
            self.fields["change_type"].queryset = custom
        else:
            del self.fields["change_type"]
        self.fields["planned_start"].input_formats = ["%Y-%m-%dT%H:%M"]
        self.fields["planned_end"].input_formats = ["%Y-%m-%dT%H:%M"]
        _limit_people(self, CapabilityCode.CHANGES_MANAGE, owner="update", requester="create")

    def clean(self):
        cleaned = super().clean()
        if (
            "change_type" not in self.fields
            and cleaned.get("operational_class") != self.instance.operational_class
        ):
            # The stored class-mirror type must not veto a new classification: the model derives it again.
            # Kept while the class stays, even if its built-in type has been deactivated since.
            self.instance.change_type = None
        return cleaned

    def _update_errors(self, errors):
        # Without the type field, a type the classification cannot derive is the classification's problem.
        if "change_type" not in self.fields and "change_type" in getattr(errors, "error_dict", {}):
            errors.error_dict.setdefault("operational_class", []).extend(errors.error_dict.pop("change_type"))
        super()._update_errors(errors)


class ContinuityPlanForm(StyledModelForm):
    layout_sections = (
        {"title": gettext_lazy("Identification"), "fields": ("code", "title", "owner")},
        {
            "title": gettext_lazy("Scope"),
            "fields": ("service", "process", "product", "application", "configuration_item"),
        },
        {
            "title": gettext_lazy("Recovery"),
            "fields": (
                "strategy",
                "activation_criteria",
                "recovery_procedure",
                "dependencies",
                "communication_plan",
            ),
        },
        {"title": gettext_lazy("Review"), "fields": ("document_url", "next_review")},
    )
    field_presentation = {"code": {"size": "medium"}, "title": {"size": "wide"}}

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
        else:
            # An error on the field keeps full_clean from reaching the raw "continuity_exactly_one_target" constraint.
            self.add_error(
                "service",
                gettext("Link the plan to exactly one service, product, application, CI or process."),
            )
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

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _limit_people(self, CapabilityCode.CONTINUITY_MANAGE, owner="update")


class ContinuityExerciseForm(StyledModelForm):
    plan_approval = forms.CharField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, plan=None, **kwargs):
        super().__init__(*args, **kwargs)
        # The lead records the result, which takes execution in the plan's unit.
        _limit_people(
            self, CapabilityCode.CONTINUITY_MANAGE, {plan.unit_id} if plan else None, led_by="execute"
        )

    class Meta:
        model = ContinuityExercise
        fields = ["exercise_type", "scheduled_for", "led_by"]
        widgets = {
            "scheduled_for": forms.DateInput(attrs={"type": "date"}),
        }


class ContinuityExerciseCompletionForm(StyledModelForm):
    field_labels = {"occurred_on": gettext_lazy("Date of implementation")}
    field_descriptions = {
        "occurred_on": gettext_lazy("Please state the date on which the exercise was actually carried out.")
    }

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
        # No preselected result: the lead states it.
        self.fields["outcome"].choices = [
            ("", gettext_lazy("Select…")),
            *(
                choice
                for choice in ExerciseOutcome.choices
                if choice[0] not in {ExerciseOutcome.PLANNED, ExerciseOutcome.CANCELLED}
            ),
        ]
        self.initial["outcome"] = ""
        if self.instance.plan_id:
            # The plan's targets beside the achieved values; hide unconfigured objectives.
            target = self.instance.plan.target
            for name, hours in (
                ("achieved_rto_hours", target.rto_hours),
                ("achieved_rpo_hours", target.rpo_hours),
            ):
                if hours is not None:
                    self.fields[name].description = gettext("Target: %(hours)s h") % {
                        "hours": format_number(hours)
                    }
                else:
                    del self.fields[name]


class SupplierEvaluationForm(StyledModelForm):
    field_labels = {"action_due": gettext_lazy("Action plan deadline")}
    # The deadline only becomes mandatory while an action plan is written (app.js marks it live).
    field_presentation = {"action_due": {"required_when": "action_plan"}}
    field_descriptions = {
        "action_plan": gettext_lazy(
            "Fill this only when the findings require a corrective action plan; "
            "recommendations without a corrective action belong in the findings."
        ),
        # The contract's model help already says it is optional; the generic description repeats it.
        "contract": "",
    }
    layout_sections = (
        {
            "title": gettext_lazy("Evaluation"),
            "fields": ("supplier", "contract", "unit", "evaluator", "period_start", "period_end"),
            "include": "management/_supplier_evaluation_form_evidence.html",
        },
        {
            "title": gettext_lazy("Performance"),
            "fields": ("quality_score", "timeliness_score", "support_score", "compliance_score"),
        },
        {"title": gettext_lazy("Findings and actions"), "fields": ("findings", "action_plan", "action_due")},
    )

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
        help_texts = {
            "quality_score": gettext_lazy("You can revise the scores until you submit the evaluation."),
            "unit": gettext_lazy("Filled in from the contract when one is chosen."),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # A contract names its supplier and unit; clean() asks for them when there is no contract.
        self.fields["supplier"].required = self.fields["unit"].required = False

    def clean(self):
        cleaned = super().clean()
        # Whitespace is not an action plan: it must not trigger its deadline either.
        for name in ("findings", "action_plan"):
            if isinstance(cleaned.get(name), str):
                cleaned[name] = cleaned[name].strip()
        if cleaned.get("action_due") and not cleaned.get("action_plan"):
            self.add_error(
                "action_due",
                gettext("Describe the action plan, or clear its deadline."),
            )
        is_existing = bool(self.instance and not self.instance._state.adding)
        if (
            is_existing
            and cleaned.get("evaluator") is not None
            and cleaned["evaluator"].pk != self.instance.evaluator_id
        ):
            self.add_error(
                "evaluator",
                gettext("Use the change-evaluator action to change the evaluator."),
            )
        contract = cleaned.get("contract")
        contract_changed = not is_existing or getattr(contract, "pk", None) != self.instance.contract_id
        if contract is not None:
            cleaned["supplier"] = cleaned.get("supplier") or contract.supplier
            if contract_changed:
                cleaned["unit"] = contract.unit
                if not self.fields["unit"].queryset.filter(pk=contract.unit_id).exists():
                    self.add_error(
                        "contract",
                        gettext(
                            "You cannot manage evaluations in the unit of this contract ({value0})."
                        ).format(value0=contract.unit),
                    )
            elif (
                is_existing
                and cleaned.get("unit") is not None
                and cleaned["unit"].pk != self.instance.unit_id
            ):
                self.add_error(
                    "unit",
                    gettext("The unit of a contract evaluation cannot be changed."),
                )
        for name in ("supplier", "unit"):
            if not cleaned.get(name) and name not in self.errors:
                self.add_error(name, self.fields[name].error_messages["required"])
        return cleaned


class SupplierActionCompletionForm(forms.Form):
    action_responsible = forms.ModelChoiceField(
        label=gettext_lazy("Responsible for the conclusion"),
        queryset=get_user_model().objects.none(),
        empty_label=gettext_lazy("Select…"),
        widget=forms.Select(attrs={"class": "ui-select"}),
    )
    action_completion_notes = forms.CharField(
        label=gettext_lazy("Observation of conclusion"),
        widget=forms.Textarea(attrs={"rows": 3, "class": "ui-input"}),
    )
    action_evidence_url = forms.URLField(
        label=gettext_lazy("Evidence address"),
        widget=forms.URLInput(attrs={"class": "ui-input"}),
    )

    def __init__(self, *args, responsible_queryset, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["action_responsible"].queryset = responsible_queryset
        self.fields["action_responsible"].label_from_instance = picker_label


class TopologyEdgeForm(StyledModelForm):
    field_descriptions = {
        "source": gettext_lazy("Select the starting item of this topology relation."),
        "target": gettext_lazy("Select the destination item of this topology relation."),
    }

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
    max_upload_bytes = 20 * 1024 * 1024
    file = forms.FileField(
        label=gettext_lazy("CSV file"),
        widget=forms.ClearableFileInput(attrs={"class": "ui-input", "accept": ".csv,text/csv"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["file"].description = FIELD_DESCRIPTIONS["file"]

    def clean_file(self):
        uploaded = self.cleaned_data["file"]
        if not uploaded.name.lower().endswith(".csv"):
            raise forms.ValidationError(gettext("Send a file in CSV format."))
        if uploaded.size > self.max_upload_bytes:
            raise forms.ValidationError(gettext("The file must not exceed 20 MiB."))
        return uploaded


class GLPIConnectionForm(StyledModelForm):
    layout_sections = (
        {
            "title": gettext_lazy("Operational governance"),
            "fields": ("operational_unit", "operational_owner"),
        },
        {
            "title": gettext_lazy("Connection"),
            "fields": (
                "name",
                "base_url",
                "supplier_tax_country",
                "version",
                "api_version",
                "direction",
                "enabled",
            ),
        },
        {
            "title": gettext_lazy("Security and synchronization"),
            "fields": ("sync_interval_minutes",),
        },
        {
            "title": gettext_lazy("Credentials"),
            "fields": (
                "app_token",
                "user_token",
                "client_id",
                "client_secret",
                "oauth_username",
                "oauth_password",
                "webhook_secret",
            ),
        },
    )
    field_presentation = {
        "app_token": {"size": "full", "guidance": "disclosure"},
        "user_token": {"size": "full", "guidance": "disclosure"},
        "client_secret": {"size": "full", "guidance": "disclosure"},
        "webhook_secret": {"size": "full", "guidance": "disclosure"},
    }

    field_labels = {
        "direction": gettext_lazy("Synchronization direction"),
        "version": gettext_lazy("GLPI version"),
    }
    field_descriptions = {
        "direction": gettext_lazy(
            "Select whether the data will only be read from GLPI or synchronized in both directions."
        ),
        "version": gettext_lazy("Select the installed GLPI version."),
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
            from integrations.security import (
                ENDPOINT_FIELDS,
                endpoint_identity_changed,
                required_secret_fields,
                source_access_changed,
            )

            present_endpoint = {
                field: cleaned[field]
                for field in ENDPOINT_FIELDS
                if field in self.fields and field in cleaned
            }
            endpoint_changed = endpoint_identity_changed(self.instance, present_endpoint)
            if endpoint_changed:
                required = required_secret_fields(cleaned.get("version", self.instance.version))
                if self.instance.webhook_secret:
                    required.add("webhook_secret")
                for field in required:
                    if not cleaned.get(field):
                        self.add_error(
                            field,
                            gettext("Retype this secret by changing the destination or connection policy."),
                        )
                for field in set(self.secret_fields) - required:
                    cleaned[field] = cleaned.get(field) or ""
            else:
                for field in self.secret_fields:
                    if not cleaned.get(field):
                        cleaned[field] = getattr(self.instance, field)
            # ModelForm updates the instance during _post_clean; compare before that happens.
            self._source_access_changed = source_access_changed(self.instance, cleaned)
        return cleaned

    def save(self, commit=True):
        if getattr(self, "_source_access_changed", False):
            self.instance.access_token = ""
            self.instance.refresh_token = ""
            self.instance.token_expires_at = None
            self.instance.operational_synced_at = None
        instance = super().save(commit=commit)
        return instance

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.secret_fields:
            if self.instance and self.instance.pk and getattr(self.instance, field):
                self.fields[field].widget.attrs["placeholder"] = gettext(
                    "Already set up — Leave blank to keep"
                )
        self.fields["version"].widget.attrs["data-glpi-version"] = ""

    class Meta:
        model = GLPIConnection
        exclude = [
            "verify_tls",
            "access_token",
            "refresh_token",
            "token_expires_at",
            "last_sync_at",
            "last_error",
        ]
        widgets = {
            "app_token": forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password"}),
            "user_token": forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password"}),
            "client_secret": forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password"}),
            "oauth_password": forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password"}),
            "webhook_secret": forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password"}),
        }


class EmailServiceConfigurationForm(StyledModelForm):
    clear_smtp_password = forms.BooleanField(
        required=False,
        label=gettext_lazy("Clear stored SMTP password"),
        help_text=gettext_lazy("Check this if the SMTP server does not require authentication."),
    )
    api_extra_headers = forms.CharField(
        required=False,
        label=gettext_lazy("Extra HTTP headers (JSON)"),
        help_text=gettext_lazy(
            'Optional JSON object of extra non-secret headers for generic APIs, e.g. {"X-Tenant": "gov"}.'
        ),
        widget=forms.Textarea(attrs={"rows": 3, "placeholder": '{"X-Source": "igovmanager"}'}),
    )

    class Meta:
        model = EmailServiceConfiguration
        fields = [
            "transport",
            "from_email",
            "from_name",
            "reply_to_email",
            "timeout_seconds",
            "smtp_host",
            "smtp_port",
            "smtp_security",
            "smtp_username",
            "smtp_password",
            "api_provider",
            "api_endpoint",
            "api_domain",
            "api_auth_type",
            "api_auth_header",
            "api_username",
            "api_secret",
            "api_extra_headers",
        ]
        widgets = {
            "smtp_password": forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password"}),
            "api_secret": forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password"}),
            "api_endpoint": forms.URLInput(attrs={"placeholder": "https://api.resend.com/emails"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        persisted = self.instance is not None and not self.instance._state.adding
        if persisted and self.instance.smtp_password:
            self.fields["smtp_password"].widget.attrs["placeholder"] = gettext(
                "Already set up — Leave blank to keep"
            )
        if persisted and self.instance.api_secret:
            self.fields["api_secret"].widget.attrs["placeholder"] = gettext(
                "Already set up — Leave blank to keep"
            )
        if not self.is_bound:
            headers = getattr(self.instance, "api_extra_headers", None) or {}
            self.initial["api_extra_headers"] = json.dumps(headers, indent=2) if headers else ""
        self.fields["transport"].widget.attrs["data-email-transport"] = ""
        self.fields["api_provider"].widget.attrs["data-email-provider"] = ""
        self.fields["api_auth_type"].widget.attrs["data-email-auth-type"] = ""
        self.fields["api_endpoint"].widget.attrs["data-email-endpoint"] = ""
        self.fields["api_domain"].widget.attrs["data-email-domain"] = ""

    def clean_api_extra_headers(self):
        raw = (self.cleaned_data.get("api_extra_headers") or "").strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise forms.ValidationError(gettext("Enter a valid JSON object.")) from exc
        if not isinstance(parsed, dict):
            raise forms.ValidationError(gettext("Extra headers must be a JSON object."))
        return parsed

    def clean(self):
        cleaned = super().clean()
        if "configuration_revision" in self.data:
            current = self.instance.updated_at.isoformat() if self.instance.updated_at else ""
            if self.data["configuration_revision"] != current:
                raise forms.ValidationError(
                    gettext("The e-mail configuration changed. Reload the page and try again.")
                )
        self.instance.prepare_update(cleaned)
        return cleaned


class EmailServiceTestForm(forms.Form):
    recipient_email = forms.EmailField(
        label=gettext_lazy("Recipient e-mail address"),
        help_text=gettext_lazy("Send a test e-mail using the currently saved configuration."),
        widget=forms.EmailInput(attrs={"class": "ui-input", "placeholder": "name@example.org"}),
    )


class PlanningCycleForm(StyledModelForm):
    # Other models also have a "scope" (a charter, an authorization); this text is the cycle's.
    field_descriptions = {
        "scope": gettext_lazy(
            "Indicate whether the cycle covers the entire institution or only selected units."
        )
    }
    plan_organization = forms.ChoiceField(
        label=gettext_lazy("Plan organization"),
        choices=[
            ("CONSOLIDATED", gettext_lazy("Integrated document")),
            ("SEPARATE", gettext_lazy("Separate IT strategic and tactical plans")),
        ],
        required=False,
        help_text=gettext_lazy(
            "Choose one integrated document or separate strategic and tactical plans. "
            "This can only change before plan revisions or portfolio links exist."
        ),
    )

    layout_sections = (
        {
            "title": gettext_lazy("Identification"),
            "fields": ("code", "title", "scope", "template", "covered_units"),
        },
        {
            "title": gettext_lazy("Scope and responsibility"),
            "fields": ("owner", "preparation_body", "inventory_body", "appraisal_body", "final_body"),
        },
        {
            "title": gettext_lazy("Deadlines and decisions"),
            "fields": (
                "monitoring_cadence",
                "monitoring_due_days",
                "deliberation_due_days",
                "external_decisions",
                "active",
            ),
        },
    )
    field_presentation = {"code": {"size": "medium"}, "title": {"size": "wide"}}

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        template_field = self.fields["template"]
        template_queryset = PlanningTemplate.objects.filter(active=True)
        if self.instance.template_id:
            template_queryset |= PlanningTemplate.objects.filter(pk=self.instance.template_id)
        template_field.queryset = template_queryset.order_by("name")
        # Plan submission sends the draft to this committee (planning_assurance asks for it): ask for it
        # when the cycle is created; an older cycle without one is told so at submission.
        self.fields["appraisal_body"].required = self.instance._state.adding
        self.fields["appraisal_body"].help_text = gettext_lazy(
            "Submitting the plan sends the draft to this committee for appraisal."
        )
        from governance.services.planning_access import cycle_unit_ids

        # initialize_cycle() requires the owner to update planning throughout the scope.
        _limit_people(
            self,
            CapabilityCode.PLANNING_MANAGE,
            None if self.instance._state.adding else cycle_unit_ids(self.instance),
            owner="update",
        )
        if self.instance._state.adding:
            self.initial.setdefault("external_decisions", False)
            default_template_id = (
                PlanningTemplate.objects.filter(is_default=True).values_list("pk", flat=True).first()
            )
            if default_template_id:
                self.initial.setdefault("template", default_template_id)
            self.fields.pop("plan_organization")
        else:
            self.initial["plan_organization"] = self.instance.mode
            self.layout_sections = (
                *self.layout_sections,
                {
                    "title": gettext_lazy("Plan settings"),
                    "fields": ("plan_organization",),
                },
            )
            self.fields["plan_organization"].disabled = (
                self.instance.plans.filter(revisions__isnull=False).exists()
                or self.instance.plans.filter(management_portfolio__isnull=False).exists()
            )
        if user is not None:
            self._mark_unstaffed_bodies(user)

    def _mark_unstaffed_bodies(self, user):
        """Say before saving which bodies no one could decide in, for the units and owner on screen (R4-PLAN-01)."""
        from types import SimpleNamespace

        from django.core.exceptions import ValidationError

        from core.permissions import action_capability_candidates, globally_scoped, permitted_unit_ids
        from governance.services.planning import CYCLE_BODY_FIELDS, staffed_bodies

        if self["external_decisions"].value():
            return
        scope, unit_ids = self["scope"].value(), self["covered_units"].value() or []
        if not scope:
            # A new cycle before its scope is chosen: the creator's own planning scope.
            roles = action_capability_candidates(CapabilityCode.PLANNING_MANAGE, "update")
            scope = (
                PlanningScope.INSTITUTIONAL if globally_scoped(user, roles) else PlanningScope.SELECTED_UNITS
            )
            unit_ids = permitted_unit_ids(user, roles)
        try:
            owner_id = self["owner"].value()
            cycle = SimpleNamespace(
                owner=get_user_model().objects.filter(pk=owner_id).first() if owner_id else user,
                scope=scope,
                covered_units=OrganizationUnit.objects.filter(pk__in=list(unit_ids)),
                external_decisions=False,
            )
            bodies = set(self.fields["final_body"].queryset)
            staffed = {body.pk for body in staffed_bodies(cycle, bodies)} if cycle.owner else None
        except (ValueError, ValidationError):
            return  # A tampered post: the field validation answers it.
        if staffed is None:
            return

        def label(body):
            if body.pk in staffed:
                return str(body)
            return gettext("%(body)s (no eligible recorder)") % {"body": body}

        for name in CYCLE_BODY_FIELDS:
            self.fields[name].label_from_instance = label

    class Meta:
        model = PlanningCycle
        fields = [
            "code",
            "title",
            "scope",
            "template",
            "covered_units",
            "owner",
            "preparation_body",
            "inventory_body",
            "appraisal_body",
            "final_body",
            "monitoring_cadence",
            "monitoring_due_days",
            "deliberation_due_days",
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
    layout_sections = (
        {
            "title": gettext_lazy("IT strategic direction"),
            "fields": ("ict_mission", "ict_vision", "value_chain"),
        },
        {
            "title": gettext_lazy("Preparation"),
            "fields": (
                "methodology",
                "organizational_strategies",
                "work_plan",
                "preparation_visibility",
                "work_start",
                "work_end",
            ),
        },
        {
            "title": gettext_lazy("Diagnosis"),
            "fields": (
                "previous_plan_results",
                "ict_organization",
                "execution_capacity",
                "diagnosis_visibility",
            ),
        },
    )

    class Meta:
        model = PlanningFoundationRevision
        fields = [
            "semver",
            "ict_mission",
            "ict_vision",
            "value_chain",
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
            "ict_mission": forms.Textarea(attrs={"rows": 3}),
            "ict_vision": forms.Textarea(attrs={"rows": 3}),
            "value_chain": forms.Textarea(attrs={"rows": 4}),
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
    field_labels = {
        "starts_on": gettext_lazy("Start of campaign"),
        "ends_on": gettext_lazy("End of campaign"),
    }

    class Meta:
        model = PlanningNeedCampaign
        fields = ["title", "instructions", "starts_on", "ends_on"]
        widgets = {
            "instructions": forms.Textarea(attrs={"rows": 4}),
            "starts_on": forms.DateInput(attrs={"type": "date"}),
            "ends_on": forms.DateInput(attrs={"type": "date"}),
        }


class PlanningNeedForm(StyledModelForm):
    layout_sections = (
        {"title": gettext_lazy("Identification"), "fields": ("code", "title", "unit", "category")},
        {
            "title": gettext_lazy("Need and expected outcome"),
            "fields": (
                "description",
                "justification",
                "expected_outcome",
                "alignment_rationale",
                "visibility",
            ),
        },
        {
            "title": gettext_lazy("Related information"),
            "fields": (
                "services",
                "products",
                "applications",
                "configuration_items",
                "processes",
                "contracts",
            ),
            "secondary": True,
        },
    )
    field_presentation = {"code": {"size": "medium"}, "title": {"size": "wide"}}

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
    layout_sections = (
        {
            "title": gettext_lazy("Plan and period"),
            "fields": ("strategic_plan_revision", "start_date", "end_date", "next_review"),
        },
        {
            "title": gettext_lazy("Content"),
            "fields": ("presentation", "introduction", "terms_and_abbreviations", "narrative_visibility"),
        },
        {"title": gettext_lazy("Resources"), "fields": ("no_personnel_reason", "no_budget_reason")},
    )

    field_descriptions = {
        "no_personnel_reason": gettext_lazy(
            "Justify why the existing team is sufficient when there is no additional staff forecast."
        ),
        "no_budget_reason": gettext_lazy(
            "Justify why the existing resources are sufficient when there is no additional budget."
        ),
    }

    class Meta:
        model = ICTPlanRevision
        fields = [
            "semver",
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
        label=gettext_lazy("Responsible for registering the deliberation"),
        queryset=get_user_model().objects.none(),
        widget=forms.Select(attrs={"class": "ui-select"}),
    )

    def __init__(self, *args, queryset=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["recorder"].queryset = queryset or get_user_model().objects.none()


EVIDENCE_PAIR_HELP = gettext_lazy("Required: the minutes' PDF or URL (one of the two).")


class PlanningDecisionForm(FieldlessErrorsMixin, forms.Form):
    outcome = forms.ChoiceField(
        label=gettext_lazy("Deliberation"),
        choices=PlanningDecisionOutcome.choices,
        widget=forms.Select(attrs={"class": "ui-select"}),
    )
    reference = forms.CharField(
        label=gettext_lazy("Reference"),
        max_length=100,
        widget=forms.TextInput(attrs={"class": "ui-input"}),
    )
    decided_on = forms.DateField(
        label=gettext_lazy("Date of decision"),
        widget=forms.DateInput(attrs={"type": "date", "class": "ui-input"}),
    )
    opinion = forms.CharField(
        label=gettext_lazy("Opinion"),
        widget=forms.Textarea(attrs={"rows": 4, "class": "ui-input"}),
    )
    evidence = forms.FileField(
        label=gettext_lazy("Act or evidence in PDF"),
        required=False,
        widget=forms.ClearableFileInput(attrs={"class": "ui-input", "accept": "application/pdf,.pdf"}),
    )
    evidence_url = forms.URLField(
        label=gettext_lazy("URL of the minutes or evidence"),
        required=False,
        widget=forms.URLInput(attrs={"class": "ui-input"}),
    )

    def __init__(self, *args, external=False, **kwargs):
        super().__init__(*args, **kwargs)
        # External deliberations are only accepted with the PDF of the act.
        if external:
            del self.fields["evidence_url"]
            self.fields["evidence"].required = True
        else:
            # Neither field is required alone: one help for the pair, ahead of the clean() refusal (R4-PLAN-03).
            self.fields["evidence"].help_text = EVIDENCE_PAIR_HELP

    def clean(self):
        cleaned = super().clean()
        if bool(cleaned.get("evidence")) == bool(cleaned.get("evidence_url")):
            raise forms.ValidationError(gettext("Please provide exactly one piece of evidence: PDF or URL."))
        return cleaned


class PlanningSignedArtifactForm(forms.Form):
    kind = forms.ChoiceField(
        label=gettext_lazy("Type"),
        choices=[
            (PlanningArtifactKind.SIGNED_INTERNAL, gettext_lazy("Signed internal PDF")),
            (PlanningArtifactKind.SIGNED_PUBLIC, gettext_lazy("Public PDF signed")),
        ],
        widget=forms.Select(attrs={"class": "ui-select"}),
    )
    file = forms.FileField(
        label=gettext_lazy("Signed PDF file"),
        widget=forms.ClearableFileInput(attrs={"class": "ui-input", "accept": "application/pdf,.pdf"}),
    )


class PlanningLegacyPlanForm(forms.Form):
    layout_sections = (
        {
            "title": gettext_lazy("Plan and period"),
            "fields": ("recorder", "start_date", "end_date", "next_review", "strategic_plan_revision"),
        },
        {"title": gettext_lazy("Content"), "fields": ("presentation", "introduction")},
        {
            "title": gettext_lazy("Decision and publication"),
            "fields": (
                "reference",
                "decided_on",
                "opinion",
                "decision_evidence",
                "decision_evidence_url",
                "signed_pdf",
                "public",
            ),
        },
    )

    recorder = forms.ModelChoiceField(
        label=gettext_lazy("Responsible for registering the deliberation"),
        queryset=get_user_model().objects.none(),
        widget=forms.Select(attrs={"class": "ui-select"}),
    )
    start_date = forms.DateField(
        label=gettext_lazy("Start of validity"),
        widget=forms.DateInput(attrs={"type": "date", "class": "ui-input"}),
    )
    end_date = forms.DateField(
        label=gettext_lazy("End of validity"),
        widget=forms.DateInput(attrs={"type": "date", "class": "ui-input"}),
    )
    next_review = forms.DateField(
        label=gettext_lazy("Review date"),
        widget=forms.DateInput(attrs={"type": "date", "class": "ui-input"}),
    )
    presentation = forms.CharField(
        label=gettext_lazy("Presentation"),
        widget=forms.Textarea(attrs={"rows": 4, "class": "ui-input"}),
    )
    introduction = forms.CharField(
        label=gettext_lazy("Introduction"),
        widget=forms.Textarea(attrs={"rows": 4, "class": "ui-input"}),
    )
    strategic_plan_revision = forms.ModelChoiceField(
        label=gettext_lazy("Approved revision of the IT strategic plan"),
        queryset=ICTPlanRevision.objects.none(),
        required=False,
        widget=forms.Select(attrs={"class": "ui-select"}),
    )
    reference = forms.CharField(
        label=gettext_lazy("Decision reference"),
        max_length=100,
        widget=forms.TextInput(attrs={"class": "ui-input"}),
    )
    decided_on = forms.DateField(
        label=gettext_lazy("Date of decision"),
        widget=forms.DateInput(attrs={"type": "date", "class": "ui-input"}),
    )
    opinion = forms.CharField(
        label=gettext_lazy("Opinion"),
        widget=forms.Textarea(attrs={"rows": 4, "class": "ui-input"}),
    )
    decision_evidence = forms.FileField(
        label=gettext_lazy("Act or evidence of the decision in PDF"),
        required=False,
        widget=forms.ClearableFileInput(attrs={"class": "ui-input", "accept": "application/pdf,.pdf"}),
    )
    decision_evidence_url = forms.URLField(
        label=gettext_lazy("URL of the minutes or evidence of decision"),
        required=False,
        widget=forms.URLInput(attrs={"class": "ui-input"}),
    )
    signed_pdf = forms.FileField(
        label=gettext_lazy("Plan approved in PDF"),
        widget=forms.ClearableFileInput(attrs={"class": "ui-input", "accept": "application/pdf,.pdf"}),
    )
    public = forms.BooleanField(
        label=gettext_lazy("PDF can be published"),
        required=False,
        initial=True,
        widget=forms.CheckboxInput(attrs={"class": "ui-choice"}),
    )

    def __init__(self, *args, recorder_queryset=None, strategic_queryset=None, external=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["recorder"].queryset = recorder_queryset or get_user_model().objects.none()
        self.fields["strategic_plan_revision"].queryset = strategic_queryset or ICTPlanRevision.objects.none()
        if external:
            del self.fields["decision_evidence_url"]
            self.fields["decision_evidence"].required = True
        else:
            self.fields["decision_evidence"].help_text = EVIDENCE_PAIR_HELP

    def clean(self):
        cleaned = super().clean()
        if bool(cleaned.get("decision_evidence")) == bool(cleaned.get("decision_evidence_url")):
            raise forms.ValidationError(gettext("Report exactly one evidence of the decision: PDF or URL."))
        return cleaned


class PlanningObjectiveUpdateForm(StyledModelForm):
    field_presentation = {"progress_percent": {"size": "full"}}
    field_descriptions = {
        "objective_version": gettext_lazy("Select the target for the follow-up period."),
    }

    class Media:
        js = ("js/planning-objective-progress.js",)

    def configure_progress(self, period):
        # The view has already limited choices to objectives this actor can update.
        values = {
            str(objective.pk): objective.key_result_progress(period)
            for objective in self.fields["objective_version"].queryset
        }
        selected = str(self["objective_version"].value() or "")
        computed = values.get(selected)
        if not self.is_bound and self.instance._state.adding and computed is not None:
            self.initial["progress_percent"] = computed
        progress = self.fields["progress_percent"]
        raw_progress = (
            progress.widget.value_from_datadict(self.data, self.files, self.add_prefix("progress_percent"))
            if self.is_bound
            else self.get_initial_for_field(progress, "progress_percent")
        )
        try:
            reported = progress.clean(raw_progress)
        except forms.ValidationError:
            reported = None
        difference = abs(reported - computed) if reported is not None and computed is not None else None
        self.fields["progress_percent"].help_text = render_to_string(
            "management/_planning_objective_progress.html",
            {
                "values": values,
                "selected": selected in values,
                "computed": computed,
                "difference": difference,
                "requires_reason": difference is not None and difference > 5,
            },
        )
        self.fields["deviation_reason"].help_text = gettext(
            "Required only when the reported progress differs from the calculated progress by more than "
            "5 percentage points. If no calculation is available, no deviation justification is required."
        )
        self.fields["deviation_reason"].widget.attrs["aria-describedby"] = (
            "id_deviation_reason_helptext id_progress_percent_helptext"
        )

    class Meta:
        model = PlanningObjectiveUpdate
        fields = [
            "objective_version",
            "status",
            "progress_percent",
            "deviation_reason",
            "narrative",
            "evidence_url",
        ]
        widgets = {
            "narrative": forms.Textarea(attrs={"rows": 3}),
            "deviation_reason": forms.Textarea(attrs={"rows": 2}),
        }


class PlanningActionUpdateForm(StyledModelForm):
    field_labels = {"action": gettext_lazy("Plan action")}
    field_descriptions = {
        "action": gettext_lazy(
            "Select the action of the plan whose execution will be updated in this period."
        )
    }

    class Meta:
        model = PlanningActionUpdate
        fields = ["action", "status", "progress_percent", "narrative", "evidence_url"]
        widgets = {"narrative": forms.Textarea(attrs={"rows": 3})}


class PlanningPersonnelUpdateForm(StyledModelForm):
    class Meta:
        model = PlanningPersonnelUpdate
        fields = [
            "personnel_action",
            "status",
            "progress_percent",
            "people_reached",
            "narrative",
            "evidence_url",
        ]
        widgets = {"narrative": forms.Textarea(attrs={"rows": 3})}


class PlanningIndicatorMeasurementForm(forms.Form):
    commitment = forms.ModelChoiceField(
        queryset=PlanningIndicatorCommitment.objects.none(),
        label=gettext_lazy("Indicative commitment"),
    )
    existing_measurement = forms.ModelChoiceField(
        queryset=IndicatorMeasurement.objects.none(),
        required=False,
        label=gettext_lazy("Existing approved measurement"),
        help_text=gettext_lazy("Select an approved measurement or report a new value below."),
    )
    actual_value = forms.DecimalField(
        required=False,
        max_digits=20,
        decimal_places=4,
        label=gettext_lazy("New value found"),
    )
    deduction_amount = MoneyFormField(
        required=False,
        max_digits=20,
        decimal_places=4,
        localize=True,
        validators=[validate_money],
        min_value=0,
        initial=0,
        label=gettext_lazy("Deduction"),
    )
    source_reference = forms.CharField(required=False, max_length=180, label=gettext_lazy("Source"))
    evidence_url = forms.URLField(required=False, label=gettext_lazy("Evidence address"))
    notes = forms.CharField(
        required=False, widget=forms.Textarea(attrs={"rows": 3}), label=gettext_lazy("Notes")
    )
    narrative = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
        label=gettext_lazy("Narrative of follow-up"),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            if isinstance(field.widget, forms.Select):
                field.widget.attrs.setdefault("class", "ui-select")
            else:
                field.widget.attrs.setdefault("class", "ui-input")

    def clean(self):
        cleaned = super().clean()
        existing = cleaned.get("existing_measurement")
        actual = cleaned.get("actual_value")
        if existing and actual is not None:
            raise forms.ValidationError(
                gettext("Select an approved measurement or report a new value, not both.")
            )
        if not existing and actual is None:
            raise forms.ValidationError(gettext("Select an approved measurement or report the new value."))
        return cleaned


class PlanningRiskUpdateForm(StyledModelForm):
    class Meta:
        model = PlanningRiskUpdate
        fields = ["risk", "status", "probability", "impact", "linked_risk", "narrative", "evidence_url"]
        widgets = {"narrative": forms.Textarea(attrs={"rows": 3})}


class BudgetAppropriationForm(StyledModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["initial_amount"].help_text = gettext(
            "Amount in the configured currency, for example %(example)s."
        ) % {
            "example": format_money(1250),
        }
        self.fields["initial_amount"].label = money_label(self.fields["initial_amount"].label)
        self.fields["initial_amount"].widget.attrs.update(
            inputmode="decimal",
            placeholder=number_format(
                1250, decimal_pos=-money_quantum().as_tuple().exponent, use_l10n=True, force_grouping=True
            ),
        )

    layout_sections = (
        {
            "title": gettext_lazy("Appropriation"),
            "fields": ("fiscal_year", "unit", "code", "name", "initial_amount"),
        },
        {
            "title": gettext_lazy("Classification"),
            "fields": ("funding_source", "expense_nature", "notes"),
            "secondary": True,
            "summary_fields": ("funding_source", "expense_nature"),
        },
    )

    class Meta:
        from governance.models import BudgetAppropriation

        model = BudgetAppropriation
        fields = [
            "fiscal_year",
            "unit",
            "code",
            "name",
            "initial_amount",
            "funding_source",
            "expense_nature",
            "notes",
        ]


class BudgetMovementForm(StyledModelForm):
    field_presentation = {"target": {"required_when": "kind=TRANSFER"}}
    layout_sections = (
        {
            "title": gettext_lazy("Budget movement"),
            "fields": ("kind", "target", "amount", "occurred_on", "reference", "reason"),
            "include": "management/_budget_movement_preview.html",
        },
    )
    field_descriptions = {
        "amount": gettext_lazy("Enter the amount of credit moved."),
        "reference": gettext_lazy("Enter the reference number or a web address for the supporting document."),
        "reason": gettext_lazy("Explain why the credit is moved."),
    }

    class Meta:
        from governance.models import BudgetMovement

        model = BudgetMovement
        fields = ["kind", "target", "amount", "occurred_on", "reference", "reason"]
        widgets = {
            "kind": forms.Select(attrs={"data-hides-fields": ":target SUPPLEMENT:target REDUCTION:target"}),
            "occurred_on": forms.DateInput(attrs={"type": "date"}),
            "reason": forms.Textarea(attrs={"rows": 3}),
        }

    class Media:
        js = ("js/budget-movement-preview.js",)


class FinancialForecastForm(StyledModelForm):
    """A contract's adjusted month, or spending expected without a contract."""

    field_descriptions = {"amount": gettext_lazy("Enter the amount expected for this month.")}

    period = month_field(
        gettext_lazy("Accrual month"),
        gettext_lazy("Month in which the service or goods are expected to be delivered."),
    )

    class Meta:
        from governance.models import FinancialForecast

        model = FinancialForecast
        fields = ["period", "amount", "appropriation", "supplier", "description"]

    def __init__(self, *args, appropriations=None, user=None, **kwargs):
        super().__init__(*args, **kwargs)

        if self.instance.contract_id:
            for name in ("appropriation", "supplier", "description"):
                del self.fields[name]
            self.fields["amount"].help_text = gettext(
                "Replaces the amount generated for this month until a recognized obligation records the actual one."
            )
            return
        self.fields["appropriation"].required = True
        self.fields["appropriation"].queryset = appropriations
        self.fields["supplier"].required = True
        from core.unit_scope import _current_request
        from governance.services.finance import suppliers_for

        suppliers = suppliers_for(
            user or getattr(_current_request.get(), "user", None),
            include=None if self.instance._state.adding else self.instance.supplier_id,
        )
        self.fields["supplier"].queryset = suppliers.order_by("legal_name")
        self.fields["description"].required = True


class FinancialImportForm(forms.Form):
    file = forms.FileField(label=gettext_lazy("CSV file"))

    def clean_file(self):
        from governance.services.finance_imports import MAX_BYTES

        upload = self.cleaned_data["file"]
        if upload.size > MAX_BYTES:
            raise forms.ValidationError(
                gettext("The CSV file exceeds the maximum allowed size ({limit} MB).").format(
                    limit=MAX_BYTES // (1024 * 1024)
                )
            )
        return upload


class ServiceAccountForm(forms.Form):
    username = forms.SlugField(
        max_length=60,
        label=gettext_lazy("Identifier"),
        help_text=gettext_lazy("Saved as svc-<identifier>. Use lowercase letters, digits and hyphens."),
    )
    display_name = forms.CharField(max_length=150, label=gettext_lazy("Name"))
    purpose = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 3}),
        label=gettext_lazy("Purpose"),
        help_text=gettext_lazy(
            "Which system uses the account and for what. You will be its responsible owner."
        ),
    )

    def clean_username(self) -> str:
        username = "svc-" + self.cleaned_data["username"].lower().removeprefix("svc-")
        if get_user_model().objects.filter(username__iexact=username).exists():
            raise forms.ValidationError(gettext("This identifier is already in use."))
        return username


class AccessTokenForm(forms.Form):
    name = forms.CharField(
        max_length=80,
        label=gettext_lazy("Name"),
        help_text=gettext_lazy("Where the key will be used, so you can recognize it later."),
    )
    days = forms.TypedChoiceField(coerce=int, label=gettext_lazy("Expires in"))
    allow_write = forms.BooleanField(
        required=False,
        label=gettext_lazy("Allow changes"),
        help_text=gettext_lazy(
            "Without it the key can only read. With it, whoever holds the key can create and change "
            "records with these permissions."
        ),
    )

    # Chosen when the form is shown, so resubmitting the same form cannot issue a second secret.
    key_id = forms.RegexField(r"^[0-9a-f]{12}$", required=False, widget=forms.HiddenInput)

    def __init__(self, *args, days: tuple[int, ...], title: str, **kwargs):
        super().__init__(*args, **kwargs)
        self.layout_sections = ({"title": title, "fields": ("name", "days", "allow_write")},)
        self.fields["key_id"].initial = secrets.token_hex(KEY_ID_BYTES)
        self.fields["days"].choices = [(value, gettext("{days} days").format(days=value)) for value in days]
        self.fields["days"].initial = days[1]
