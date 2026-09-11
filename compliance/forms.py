from __future__ import annotations

from django import forms
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.urls import reverse

from compliance.models import (
    AssessmentCampaign,
    BaselineDirectControl,
    BaselineRevision,
    ComplianceFinding,
    ComplianceProgram,
    ComplianceReport,
    ControlAssessment,
    ControlException,
    ControlResponsibility,
    ControlTest,
    DiligenceArtifactDirection,
    EvidenceArtifact,
    ExecutionMode,
    ExternalAuditDiligence,
    ExternalAuditDiligenceArtifact,
    ExternalAuditDiligenceExtension,
    ExternalAuditEngagement,
    ExternalAuditReport,
    FindingAction,
    FindingDeadlineExtension,
    FindingDeadlineKind,
    FindingResponseStatus,
    FindingSeverity,
    ProgramControl,
    ReportFormat,
    RequirementClass,
    SCFCatalogRelease,
    SCFDomain,
    SCFReferenceSource,
    TestExecution,
)
from compliance.services.evidence import MAX_EVIDENCE_SIZE
from core.models import CapabilityCode, OrganizationUnit
from core.permissions import action_capability_candidates
from governance.models import (
    GovernanceRisk,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
)


def _active_users_for_program(program):
    unit_id = program.unit_id
    return (
        get_user_model()
        .objects.filter(is_active=True)
        .filter(
            role_assignments__role__active=True,
            role_assignments__role__capabilities__code__in=action_capability_candidates(
                CapabilityCode.COMPLIANCE_VIEW, "read"
            ),
        )
        .filter(Q(role_assignments__unit__isnull=True) | Q(role_assignments__unit_id=unit_id))
        .distinct()
        .order_by("first_name", "last_name", "username")
    )


class ComplianceStyledForm(forms.ModelForm):
    def _save_m2m(self):
        from governance.services.portfolio import preserve_hidden_portfolio_links
        preserve_hidden_portfolio_links(self.instance, self.cleaned_data, {name: field.queryset for name, field in self.fields.items() if name in {"products", "applications", "configuration_items"}})
        super()._save_m2m()

    field_labels = {
        "active": "Ativo",
        "actual_maturity": "Maturidade atual (0–5)",
        "baseline": "Linha de base de controles",
        "state": "Situação",
        "status": "Situação",
        "cadence": "Cadência",
        "classification": "Classificação MCR/DSR",
        "compensating_controls": "Controles compensatórios",
        "control": "Controle SCF",
        "controls": "Controles SCF relacionados",
        "contracts": "Contratos relacionados",
        "code": "Código",
        "default_executor": "Executor padrão",
        "description": "Descrição",
        "due_date": "Prazo",
        "ends_on": "Fim da vigência",
        "erl_code": "Referência ERL",
        "execution_mode": "Modo de execução",
        "expected_result": "Resultado esperado",
        "implementation_guidance": "Orientação local em português",
        "local_title": "Título local",
        "maturity": "Maturidade",
        "name": "Nome",
        "notes": "Observações",
        "objective": "Objetivo do teste",
        "owner": "Responsável",
        "parent": "Programa institucional",
        "parent_revision": "Revisão institucional",
        "processes": "Processos relacionados",
        "procedure": "Procedimento",
        "rationale": "Justificativa da inclusão",
        "reference": "Referência",
        "release": "Versão do catálogo SCF",
        "result": "Resultado",
        "reviewer": "Revisor da 2ª linha",
        "services": "Serviços relacionados",
        "severity": "Severidade",
        "shared_with_descendants": "Compartilhar com unidades descendentes",
        "sort_order": "Ordem",
        "source": "Fonte externa ou perfil SCF",
        "starts_on": "Início da vigência",
        "target_maturity": "Maturidade-alvo (0–5)",
        "title": "Título",
        "unit": "Unidade",
        "url": "Endereço eletrônico",
        "valid_until": "Validade",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            field.label = self.field_labels.get(name, field.label)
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
            if isinstance(field, (forms.ModelChoiceField, forms.ModelMultipleChoiceField)):
                current_id = getattr(self.instance, f"{name}_id", None) if self.instance else None
                if field.queryset.model is get_user_model():
                    field.queryset = field.queryset.filter(Q(is_active=True) | Q(pk=current_id)).order_by(
                        "first_name", "last_name", "username"
                    )
                elif field.queryset.model is OrganizationUnit:
                    field.queryset = field.queryset.filter(Q(active=True) | Q(pk=current_id))


class CatalogUploadForm(forms.Form):
    file = forms.FileField(label="Arquivo CSV do SCF")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["file"].widget.attrs.update({"class": "form-control", "accept": ".csv,text/csv"})
        self.fields["file"].help_text = "CSV oficial em UTF-8, com até 20 MiB."

    def clean_file(self):
        upload = self.cleaned_data["file"]
        if upload.size > MAX_EVIDENCE_SIZE:
            raise ValidationError("O CSV excede o limite de 20 MiB.")
        if not upload.name.casefold().endswith(".csv"):
            raise ValidationError("Selecione um arquivo CSV.")
        return upload


class ProgramForm(ComplianceStyledForm):
    class Meta:
        model = ComplianceProgram
        fields = ["code", "name", "description", "unit", "parent"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["parent"].queryset = ComplianceProgram.objects.filter(unit=None)


class BaselineCreateForm(forms.Form):
    release = forms.ModelChoiceField(
        label="Versão do catálogo SCF", queryset=SCFCatalogRelease.objects.none()
    )
    parent_revision = forms.ModelChoiceField(
        label="Revisão institucional", queryset=BaselineRevision.objects.none(), required=False
    )
    notes = forms.CharField(label="Observações", widget=forms.Textarea, required=False)

    def __init__(self, *args, program=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.program = program
        self.fields["release"].queryset = SCFCatalogRelease.objects.all()
        self.fields["release"].widget.attrs["class"] = "form-select"
        self.fields["parent_revision"].widget.attrs["class"] = "form-select"
        self.fields["notes"].widget.attrs["class"] = "form-control"
        if program and program.parent_id:
            self.fields["parent_revision"].queryset = program.parent.baselines.filter(state="ACTIVE")
            if program.parent.current_baseline_id:
                self.fields["parent_revision"].initial = program.parent.current_baseline_id
                self.fields["release"].initial = program.parent.current_baseline.release_id
        else:
            self.fields.pop("parent_revision")

    def clean(self):
        data = super().clean()
        parent = data.get("parent_revision")
        release = data.get("release")
        if parent and release and parent.release_id != release.pk:
            self.add_error("release", "A versão deve ser a mesma da revisão institucional.")
        return data


class BaselineRequirementForm(forms.Form):
    source_revision = forms.ModelChoiceField(
        label="Normativo aprovado",
        queryset=GuidingDocumentRevision.objects.none(),
    )
    classification = forms.ChoiceField(label="Classe", choices=RequirementClass.choices)
    rationale = forms.CharField(
        label="Justificativa",
        widget=forms.Textarea(attrs={"rows": 3}),
        required=False,
    )

    def __init__(self, *args, baseline=None, **kwargs):
        super().__init__(*args, **kwargs)
        if baseline:
            self.fields["source_revision"].queryset = (
                GuidingDocumentRevision.objects.filter(
                    state=GuidingDocumentRevisionState.APPROVED,
                    catalog_release=baseline.release,
                )
                .exclude(document__kind=GuidingDocumentKind.INSTITUTIONAL_PLAN)
                .filter(Q(document__unit=None) | Q(document__unit=baseline.program.unit))
                .select_related("document")
            )
        for field in self.fields.values():
            field.widget.attrs.setdefault("class", "form-select")
        self.fields["rationale"].widget.attrs["class"] = "form-control"

    def clean(self):
        data = super().clean()
        revision = data.get("source_revision")
        if (
            revision
            and revision.document.kind
            in {GuidingDocumentKind.LAW, GuidingDocumentKind.REGULATION, GuidingDocumentKind.CONTRACTUAL}
            and data.get("classification") != RequirementClass.MCR
        ):
            self.add_error("classification", "Obrigações externas incluídas na linha de base devem ser MCR.")
        return data


class DirectControlForm(ComplianceStyledForm):
    class Meta:
        model = BaselineDirectControl
        fields = ["control", "rationale"]

    def __init__(self, *args, baseline=None, **kwargs):
        super().__init__(*args, **kwargs)
        if baseline:
            self.instance.baseline = baseline
            self.fields["control"].queryset = baseline.release.controls.filter(deprecated=False)
            selected_id = self.data.get(self.add_prefix("control")) if self.is_bound else None
            selected_items = baseline.release.controls.filter(pk=selected_id).select_related("domain")
            self.control_picker = {
                "field_name": "control",
                "search_url": (f"{reverse('management:control-search')}?release={baseline.release_id}"),
                "selected_items": [
                    {
                        "id": str(item.pk),
                        "code": item.code,
                        "title": item.title,
                        "domain": item.domain.name,
                    }
                    for item in selected_items
                ],
                "release_field_id": "",
                "multiple": False,
                "help": "Pesquise no catálogo SCF da linha de base e escolha um controle.",
            }


class ControlResponsibilityForm(ComplianceStyledForm):
    class Meta:
        model = ControlResponsibility
        fields = ["user", "responsibility"]

    def __init__(self, *args, program_control=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.program_control = program_control
        self.instance.program_control = program_control
        self.fields["user"].queryset = _active_users_for_program(program_control.baseline.program)


class ProgramControlForm(ComplianceStyledForm):
    class Meta:
        model = ProgramControl
        fields = [
            "owner",
            "target_maturity",
            "cadence",
            "execution_mode",
            "local_title",
            "implementation_guidance",
            "services",
            "products",
            "applications",
            "configuration_items",
            "processes",
            "contracts",
            "next_due",
        ]
        widgets = {"next_due": forms.DateInput(attrs={"type": "date"})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        unit_id = self.instance.baseline.program.unit_id
        self.fields["owner"].queryset = _active_users_for_program(self.instance.baseline.program)
        if unit_id:
            for field in ("products", "applications", "configuration_items"):
                self.fields[field].queryset = self.fields[field].queryset.filter(unit_id=unit_id)
            self.fields["services"].queryset = self.fields["services"].queryset.filter(unit_id=unit_id)
            self.fields["processes"].queryset = self.fields["processes"].queryset.filter(unit_id=unit_id)
            self.fields["contracts"].queryset = self.fields["contracts"].queryset.filter(unit_id=unit_id)


class BaselineDefaultsForm(forms.Form):
    owner = forms.ModelChoiceField(
        label="Responsável padrão", queryset=get_user_model().objects.filter(is_active=True)
    )
    target_maturity = forms.IntegerField(label="Maturidade-alvo padrão", min_value=0, max_value=5)
    execution_mode = forms.ChoiceField(
        label="Modo de execução", choices=ProgramControl._meta.get_field("execution_mode").choices
    )
    cadence = forms.ChoiceField(
        label="Cadência (opcional)",
        required=False,
        choices=[("", "Manter cadência importada")] + list(ProgramControl._meta.get_field("cadence").choices),
    )

    def __init__(self, *args, baseline=None, **kwargs):
        super().__init__(*args, **kwargs)
        if baseline:
            self.fields["owner"].queryset = _active_users_for_program(baseline.program)
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-select"


class ControlTestForm(ComplianceStyledForm):
    class Meta:
        model = ControlTest
        fields = [
            "name",
            "objective",
            "procedure",
            "expected_result",
            "default_executor",
            "active",
            "sort_order",
        ]


class AssessmentTestForm(forms.Form):
    test = forms.ModelChoiceField(
        queryset=ControlTest.objects.none(),
        label="Teste",
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    def __init__(self, *args, assessment, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["test"].queryset = assessment.program_control.tests.filter(active=True).exclude(
            pk__in=assessment.test_runs.filter(test__isnull=False).values("test_id")
        )
        self.fields["test"].label_from_instance = lambda test: test.name


class CampaignForm(ComplianceStyledForm):
    reviewer = forms.ModelChoiceField(
        label="Revisor da 2ª linha", queryset=get_user_model().objects.none(), required=False
    )
    domains = forms.ModelMultipleChoiceField(
        label="Domínios", queryset=SCFDomain.objects.none(), required=False
    )
    sources = forms.ModelMultipleChoiceField(
        label="Fontes", queryset=SCFReferenceSource.objects.none(), required=False
    )
    controls = forms.ModelMultipleChoiceField(
        label="Controles", queryset=ProgramControl.objects.none(), required=True
    )

    class Meta:
        model = AssessmentCampaign
        fields = ["name", "starts_on", "due_date"]
        widgets = {
            "starts_on": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "due_date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        }

    def __init__(self, *args, program=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.program = program
        reviewer_scope = Q(role_assignments__unit__isnull=True)
        if program and program.unit_id:
            reviewer_scope |= Q(role_assignments__unit_id=program.unit_id)
        self.fields["reviewer"].queryset = (
            get_user_model()
            .objects.filter(is_active=True)
            .filter(
                role_assignments__role__active=True,
                role_assignments__role__capabilities__code__in=action_capability_candidates(
                    CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "review"
                ),
            )
            .filter(reviewer_scope)
            .distinct()
            .order_by("username")
        )
        if program and program.current_baseline:
            release = program.current_baseline.release
            self.fields["domains"].queryset = release.domains.all()
            self.fields["sources"].queryset = release.reference_sources.all()
            controls = program.current_baseline.controls.select_related("control", "owner")
            if program.unit_id:
                controls = controls.filter(execution_mode=ExecutionMode.LOCAL)
            self.fields["controls"].queryset = controls
            if self.is_bound:
                field_name = self.add_prefix("controls")
                if hasattr(self.data, "getlist"):
                    selected_ids = self.data.getlist(field_name)
                else:
                    selected_ids = self.data.get(field_name, [])
                    if not isinstance(selected_ids, (list, tuple)):
                        selected_ids = [selected_ids]
            else:
                selected_ids = self.initial.get("controls", [])
            selected_items = (
                controls.filter(pk__in=selected_ids)
                .select_related("control__domain")
                .order_by("control__source_order", "control__code")
            )
            self.control_picker = {
                "field_name": "controls",
                "search_url": reverse("compliance:program-control-search", args=[program.pk]),
                "selected_items": [
                    {
                        "id": str(item.pk),
                        "code": item.control.code,
                        "title": item.control.title,
                        "domain": item.control.domain.name,
                        "owner": str(item.owner) if item.owner_id else "Não atribuído",
                    }
                    for item in selected_items
                ],
                "release_field_id": "",
                "multiple": True,
                "help": "Cadastre os testes antes de selecionar os controles. Os testes ativos serão vinculados automaticamente às avaliações ao criar a campanha.",
            }
        for name in ("reviewer", "domains", "sources", "controls"):
            self.fields[name].widget.attrs["class"] = "form-select"

    def clean(self):
        cleaned_data = super().clean()
        if not self.errors:
            missing_tests = list(
                ProgramControl.objects.filter(pk__in=[item.pk for item in self.selected_controls()])
                .exclude(tests__active=True)
                .values_list("control__code", flat=True)
            )
            if missing_tests:
                self.add_error(
                    "controls",
                    "Cadastre pelo menos um teste ativo antes de criar a campanha para: "
                    + ", ".join(missing_tests)
                    + ".",
                )
        return cleaned_data

    def selected_controls(self):
        queryset = self.program.current_baseline.controls.all()
        if self.program.unit_id:
            queryset = queryset.filter(execution_mode="LOCAL")
        domains = self.cleaned_data["domains"]
        sources = self.cleaned_data["sources"]
        controls = self.cleaned_data["controls"]
        if domains:
            queryset = queryset.filter(control__domain__in=domains)
        if sources:
            queryset = queryset.filter(control__reference_mappings__reference__source__in=sources).distinct()
        if controls:
            queryset = queryset.filter(pk__in=controls)
        return list(queryset)


class AssessmentForm(ComplianceStyledForm):
    class Meta:
        model = ControlAssessment
        fields = ["result", "actual_maturity", "justification", "risks"]

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        risk_form = RiskLinkForm(program=self.instance.campaign.program, user=user)
        self.fields["risks"].queryset = risk_form.fields["risks"].queryset
        self.fields["risks"].label = "Riscos vinculados"
        self.fields["risks"].help_text = "Se algum teste falhar, vincule um ou mais riscos antes de submeter."


class TestExecutionForm(ComplianceStyledForm):
    class Meta:
        model = TestExecution
        fields = ["result", "notes"]
        widgets = {"notes": forms.Textarea(attrs={"rows": 3})}


TestExecutionFormSet = forms.modelformset_factory(TestExecution, form=TestExecutionForm, extra=0)


class EvidenceForm(forms.Form):
    title = forms.CharField(label="Título", max_length=240)
    description = forms.CharField(label="Descrição", widget=forms.Textarea(attrs={"rows": 3}), required=False)
    file = forms.FileField(label="Arquivo privado", required=False)
    url = forms.URLField(label="Link", required=False)
    erl_code = forms.ChoiceField(label="Referência ERL", choices=(), required=False)
    supersedes = forms.ModelChoiceField(
        label="Substitui a evidência", queryset=EvidenceArtifact.objects.none(), required=False
    )
    shared_with_descendants = forms.BooleanField(
        label="Compartilhar com unidades descendentes", required=False
    )

    def __init__(self, *args, assessment=None, **kwargs):
        super().__init__(*args, **kwargs)
        choices = [("", "Sem ERL específico")]
        if assessment:
            choices.extend(
                (code, code)
                for code in assessment.program_control.control.evidence_requests.values_list(
                    "code", flat=True
                )
            )
            self.fields["supersedes"].queryset = assessment.campaign.program.evidence.filter(
                assessment__program_control__control=assessment.program_control.control
            )
        self.fields["erl_code"].choices = choices
        for field in self.fields.values():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs["class"] = "form-check-input"
            elif isinstance(field.widget, forms.Select):
                field.widget.attrs["class"] = "form-select"
            else:
                field.widget.attrs["class"] = "form-control"

    def clean(self):
        data = super().clean()
        if bool(data.get("file")) == bool(data.get("url")):
            raise ValidationError("Informe exatamente um arquivo ou um link.")
        return data


class ReviewForm(forms.Form):
    notes = forms.CharField(
        label="Observações da revisão", widget=forms.Textarea(attrs={"rows": 3}), required=False
    )

    def __init__(self, *args, required=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["notes"].required = required
        self.fields["notes"].widget.attrs["class"] = "form-control"


class AssessmentReviewForm(ReviewForm):
    severity = forms.ChoiceField(
        label="Severidade do achado",
        choices=[("", "Definir depois"), *FindingSeverity.choices],
        required=False,
    )
    remediation_due_date = forms.DateField(
        label="Prazo das providências",
        widget=forms.DateInput(attrs={"type": "date"}),
        required=False,
    )
    create_action = forms.BooleanField(label="Cadastrar a primeira providência", required=False)
    action_title = forms.CharField(label="Providência", max_length=240, required=False)
    action_description = forms.CharField(
        label="Descrição da correção", widget=forms.Textarea(attrs={"rows": 3}), required=False
    )
    action_owner = forms.ModelChoiceField(
        label="Executor da providência",
        queryset=get_user_model().objects.none(),
        required=False,
    )
    action_due_date = forms.DateField(
        label="Prazo da providência",
        widget=forms.DateInput(attrs={"type": "date"}),
        required=False,
    )

    def __init__(self, *args, program, can_coordinate=False, owner=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.can_coordinate = can_coordinate
        if can_coordinate:
            self.fields["action_owner"].queryset = _active_users_for_program(program)
            self.initial.setdefault("action_owner", owner)
        else:
            for name in list(self.fields):
                if name != "notes":
                    self.fields.pop(name)
        for field in self.fields.values():
            field.widget.attrs["class"] = (
                "form-check-input"
                if isinstance(field.widget, forms.CheckboxInput)
                else "form-select"
                if isinstance(field.widget, forms.Select)
                else "form-control"
            )

    def clean(self):
        data = super().clean()
        if not self.can_coordinate and any(
            self.data.get(self.add_prefix(name)) for name in self.base_fields if name != "notes"
        ):
            raise ValidationError(
                "O encaminhamento exige permissão para coordenar achados e uma avaliação com deficiência."
            )
        if not data.get("create_action") and any(
            data.get(name) for name in ("action_title", "action_description", "action_due_date")
        ):
            self.add_error("create_action", "Marque esta opção para salvar a providência preenchida.")
        if data.get("create_action"):
            for name in ("action_title", "action_description", "action_owner", "action_due_date"):
                if not data.get(name):
                    self.add_error(name, "Informe este campo para cadastrar a providência.")
            if (
                data.get("action_due_date")
                and data.get("remediation_due_date")
                and data["action_due_date"] > data["remediation_due_date"]
            ):
                self.add_error(
                    "action_due_date", "O prazo da providência não pode ultrapassar o prazo do achado."
                )
        return data


class ExceptionForm(ComplianceStyledForm):
    class Meta:
        model = ControlException
        fields = ["justification", "compensating_controls", "valid_until"]
        widgets = {"valid_until": forms.DateInput(attrs={"type": "date"})}


class FindingForm(ComplianceStyledForm):
    class Meta:
        model = ComplianceFinding
        fields = ["severity", "owner", "response_due_date", "remediation_due_date"]
        widgets = {
            "response_due_date": forms.DateInput(attrs={"type": "date"}),
            "remediation_due_date": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, program=None, **kwargs):
        super().__init__(*args, **kwargs)
        if program:
            self.fields["owner"].queryset = _active_users_for_program(program)
        if self.instance.assessment_id:
            self.fields.pop("response_due_date")
        else:
            self.fields["response_due_date"].label = "Prazo para resposta"
        self.fields["remediation_due_date"].label = "Prazo das providências"
        for name in ("response_due_date", "remediation_due_date"):
            if name not in self.fields:
                continue
            if getattr(self.instance, name):
                self.fields[name].disabled = True
                self.fields[name].help_text = "Use uma solicitação de prorrogação para alterar este prazo."


class ExternalAuditReportForm(ComplianceStyledForm):
    class Meta:
        model = ExternalAuditReport
        fields = [
            "reference",
            "title",
            "issued_on",
            "received_on",
            "response_due_date",
            "file",
            "notes",
        ]
        widgets = {
            "issued_on": forms.DateInput(attrs={"type": "date"}),
            "received_on": forms.DateInput(attrs={"type": "date"}),
            "response_due_date": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, engagement=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.engagement = engagement
        self.instance.program = engagement.program
        self.fields["reference"].label = "Número ou referência do relatório"
        self.fields["issued_on"].label = "Data de emissão"
        self.fields["received_on"].label = "Data de recebimento"
        self.fields["response_due_date"].label = "Prazo padrão para resposta"
        self.fields["file"].label = "Relatório original"


class ExternalAuditEngagementForm(ComplianceStyledForm):
    class Meta:
        model = ExternalAuditEngagement
        fields = [
            "reference",
            "title",
            "audit_firm",
            "scope",
            "starts_on",
            "expected_report_on",
            "notes",
        ]
        widgets = {
            "starts_on": forms.DateInput(attrs={"type": "date"}),
            "expected_report_on": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, program=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.program = program
        self.fields["reference"].label = "Referência da auditoria ou campanha"
        self.fields["audit_firm"].label = "Empresa de auditoria"
        self.fields["scope"].label = "Escopo"
        self.fields["starts_on"].label = "Data de início"
        self.fields["expected_report_on"].label = "Previsão do relatório"


class ExternalAuditDiligenceForm(ComplianceStyledForm):
    class Meta:
        model = ExternalAuditDiligence
        fields = [
            "reference",
            "title",
            "request_text",
            "received_on",
            "response_due_date",
            "owner",
        ]
        widgets = {
            "received_on": forms.DateInput(attrs={"type": "date"}),
            "response_due_date": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, engagement=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.engagement = engagement
        self.fields["reference"].label = "Referência da diligência"
        self.fields["request_text"].label = "Solicitação recebida"
        self.fields["received_on"].label = "Data de recebimento"
        self.fields["response_due_date"].label = "Prazo para resposta"
        self.fields["owner"].label = "Responsável da 1ª linha"
        self.fields["owner"].queryset = _active_users_for_program(engagement.program)


class ExternalAuditDiligenceArtifactForm(ComplianceStyledForm):
    class Meta:
        model = ExternalAuditDiligenceArtifact
        fields = ["direction", "title", "description", "file", "url"]

    def __init__(self, *args, can_manage=False, **kwargs):
        super().__init__(*args, **kwargs)
        if not can_manage:
            self.fields["direction"].choices = [
                (
                    DiligenceArtifactDirection.RESPONSE,
                    DiligenceArtifactDirection.RESPONSE.label,
                )
            ]

    def clean(self):
        data = super().clean()
        if bool(data.get("file")) == bool(data.get("url")):
            raise ValidationError("Informe exatamente um arquivo ou um link.")
        return data


class ExternalAuditDiligenceExtensionForm(ComplianceStyledForm):
    class Meta:
        model = ExternalAuditDiligenceExtension
        fields = ["requested_due_date", "justification"]
        widgets = {"requested_due_date": forms.DateInput(attrs={"type": "date"})}

    def __init__(self, *args, diligence=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.diligence = diligence
        self.fields["requested_due_date"].label = "Novo prazo solicitado"

    def clean_requested_due_date(self):
        value = self.cleaned_data["requested_due_date"]
        if self.diligence and value <= self.diligence.response_due_date:
            raise ValidationError("O novo prazo deve ser posterior ao prazo vigente.")
        return value


class ExternalFindingForm(ComplianceStyledForm):
    class Meta:
        model = ComplianceFinding
        fields = [
            "reference",
            "title",
            "description",
            "recommendation",
            "severity",
            "owner",
            "response_due_date",
            "remediation_due_date",
        ]
        widgets = {
            "response_due_date": forms.DateInput(attrs={"type": "date"}),
            "remediation_due_date": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, report=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.report = report
        self.instance.program = report.program
        self.instance.external_report = report
        self.fields["reference"].label = "Referência do achado no relatório"
        self.fields["description"].label = "Texto original do achado"
        self.fields["recommendation"].label = "Recomendação da auditoria"
        self.fields["owner"].queryset = _active_users_for_program(report.program)
        self.fields["response_due_date"].label = "Prazo para resposta"
        self.fields["response_due_date"].initial = report.response_due_date
        self.fields["remediation_due_date"].label = "Prazo inicial das providências"


class FindingActionForm(ComplianceStyledForm):
    class Meta:
        model = FindingAction
        fields = ["title", "description", "owner", "due_date"]
        widgets = {"due_date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"})}

    def __init__(self, *args, finding=None, **kwargs):
        super().__init__(*args, **kwargs)
        if finding:
            self.fields["owner"].queryset = _active_users_for_program(finding.program)
        self.fields["due_date"].label = "Prazo da providência"


class FindingDeadlineExtensionForm(ComplianceStyledForm):
    class Meta:
        model = FindingDeadlineExtension
        fields = ["kind", "requested_due_date", "justification"]
        widgets = {"requested_due_date": forms.DateInput(attrs={"type": "date"})}

    def __init__(self, *args, finding=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.finding = finding
        choices = []
        if finding and finding.remediation_due_date:
            choices.append((FindingDeadlineKind.REMEDIATION, "Prazo das providências"))
        if (
            finding
            and finding.external_report_id
            and not finding.responses.filter(status=FindingResponseStatus.SENT).exists()
        ):
            choices.insert(0, (FindingDeadlineKind.RESPONSE, "Prazo de resposta"))
        self.fields["kind"].choices = choices
        self.fields["requested_due_date"].label = "Novo prazo solicitado"
        self.fields["justification"].label = "Justificativa da prorrogação"

    def clean(self):
        data = super().clean()
        if not self.finding or not data.get("kind"):
            return data
        current = (
            self.finding.response_due_date
            if data["kind"] == FindingDeadlineKind.RESPONSE
            else self.finding.remediation_due_date
        )
        if not current:
            raise ValidationError("Defina o prazo inicial antes de solicitar prorrogação.")
        if data.get("requested_due_date") and data["requested_due_date"] <= current:
            raise ValidationError("O novo prazo deve ser posterior ao prazo vigente.")
        return data


class FindingResponseForm(forms.Form):
    response_text = forms.CharField(label="Resposta da administração", widget=forms.Textarea)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["response_text"].widget.attrs["class"] = "form-control"


class FindingResponseReviewForm(forms.Form):
    notes = forms.CharField(label="Observações da revisão", widget=forms.Textarea, required=False)

    def __init__(self, *args, required=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["notes"].required = required
        self.fields["notes"].widget.attrs["class"] = "form-control"


class FindingResponseSendForm(forms.Form):
    delivery_reference = forms.CharField(label="Protocolo, mensagem ou referência de envio", max_length=240)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["delivery_reference"].widget.attrs["class"] = "form-control"


class FindingActionCompletionForm(forms.Form):
    completion_notes = forms.CharField(label="Conclusão da providência", widget=forms.Textarea)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["completion_notes"].widget.attrs["class"] = "form-control"


class FindingActionEvidenceForm(forms.Form):
    title = forms.CharField(label="Título", max_length=240)
    description = forms.CharField(label="Descrição", widget=forms.Textarea(attrs={"rows": 3}), required=False)
    file = forms.FileField(label="Arquivo privado", required=False)
    url = forms.URLField(label="Link", required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-control"

    def clean(self):
        data = super().clean()
        if bool(data.get("file")) == bool(data.get("url")):
            raise ValidationError("Informe exatamente um arquivo ou um link.")
        return data


class RiskLinkForm(forms.Form):
    risks = forms.ModelMultipleChoiceField(
        label="Riscos existentes",
        queryset=GovernanceRisk.objects.none(),
        help_text="Vincule os riscos expostos pelo achado. Avaliação e tratamento são feitos em Gestão de riscos.",
    )

    def __init__(self, *args, program=None, finding=None, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        from core.permissions import scope_queryset

        queryset = (
            scope_queryset(GovernanceRisk.objects.all(), user) if user else GovernanceRisk.objects.none()
        )
        from governance.services.institutional_risks import central_manager

        if program and program.unit_id and not (user and central_manager(user)):
            queryset = queryset.filter(unit_id=program.unit_id)
        self.fields["risks"].queryset = queryset
        self.fields["risks"].widget.attrs["class"] = "form-select"
        if finding and not self.is_bound:
            self.fields["risks"].initial = finding.risks.all()


class ReportRequestForm(forms.Form):
    campaign = forms.ModelChoiceField(
        label="Campanha (opcional)",
        queryset=AssessmentCampaign.objects.none(),
        required=False,
    )
    format = forms.ChoiceField(
        label="Formato",
        choices=[*ReportFormat.choices, ("BOTH", "PDF e CSV")],
        initial=ReportFormat.PDF,
    )

    def __init__(self, *args, program=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.program = program
        self.fields["campaign"].queryset = program.campaigns.all()
        self.fields["campaign"].label_from_instance = lambda campaign: campaign.name
        self.fields["campaign"].widget.attrs["class"] = "form-select"
        self.fields["format"].widget.attrs["class"] = "form-select"

    def clean(self):
        data = super().clean()
        if not self.errors:
            ComplianceReport(program=self.program, campaign=data.get("campaign")).clean()
        return data
