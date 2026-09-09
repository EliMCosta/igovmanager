from django import forms
from django.contrib.auth import get_user_model

from core.models import OrganizationUnit
from governance.forms import StyledModelForm
from governance.models import GRCReport, GRCReportCorrespondence, GRCReportProfile, RiskTreatmentReferral
from governance.services.grc_reports import DEFAULT_COLUMNS, validate_parameters


class ReferralForm(StyledModelForm):
    field_descriptions = {
        "authority": "Informe a instância à qual o tratamento foi encaminhado.",
        "sent_on": "Informe a data da formalização externa.",
        "expected_on": "Defina o prazo para acompanhar o retorno.",
        "sent_document": "Anexe, se disponível, o PDF do tratamento enviado.",
    }

    class Meta:
        model = RiskTreatmentReferral
        fields = ["authority", "reference", "sent_on", "expected_on", "sent_document"]
        widgets = {f: forms.DateInput(attrs={"type": "date"}) for f in ["sent_on", "expected_on"]}


class ReturnForm(StyledModelForm):
    field_descriptions = {"document": "Anexe o PDF da deliberação; obrigatório para aprovação."}

    class Meta:
        model = RiskTreatmentReferral
        fields = ["outcome", "decided_on", "notes", "document"]
        widgets = {
            "decided_on": forms.DateInput(attrs={"type": "date"}),
            "notes": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["outcome"].choices = [c for c in self.fields["outcome"].choices if c[0] != "PENDING"]
        self.fields["decided_on"].required = True


class OrderedColumnsField(forms.Field):
    widget = forms.HiddenInput

    def to_python(self, value):
        if isinstance(value, list):
            return value
        return [v for v in (value or "").split(",") if v]

    def prepare_value(self, value):
        return ",".join(value) if isinstance(value, list) else value


class GRCReportForm(StyledModelForm):
    field_descriptions = {
        "cadence": "Escolha a frequência da prestação de informações.",
        "as_of": "Defina a data-limite dos dados disponíveis para consolidação.",
        "recipients": "Identifique DIGER e demais instâncias destinatárias.",
        "layout": "Escolha tabela paisagem ou fichas com continuidade dos textos.",
        "columns": "Selecione e ordene as informações dos dois formatos.",
        "filter_status": "Restrinja os riscos pela situação.",
        "filter_unit": "Restrinja os riscos pela unidade responsável.",
        "filter_owner": "Restrinja os riscos pelo dono.",
        "save_profile": "Dê um nome para reutilizar periodicidade, destinatários, filtros e colunas.",
    }

    columns = OrderedColumnsField(label="Colunas selecionadas")
    filter_status = forms.ChoiceField(
        label="Situação do risco",
        required=False,
        choices=[
            ("", "Todas"),
            ("OPEN", "Aberto"),
            ("TREATING", "Em tratamento"),
            ("MONITORING", "Em monitoramento"),
            ("CLOSED", "Encerrado"),
        ],
    )
    filter_unit = forms.ModelChoiceField(
        label="Unidade responsável pelo risco", queryset=OrganizationUnit.objects.all(), required=False
    )
    filter_owner = forms.ModelChoiceField(
        label="Dono do risco", queryset=get_user_model().objects.filter(is_active=True), required=False
    )
    save_profile = forms.CharField(label="Salvar como modelo (nome opcional)", required=False)

    class Meta:
        model = GRCReport
        fields = [
            "kind",
            "unit",
            "cadence",
            "period_start",
            "period_end",
            "as_of",
            "due_date",
            "recipients",
            "layout",
            "columns",
        ]
        labels = {
            "kind": "Tipo de relatório",
            "unit": "Unidade",
            "cadence": "Periodicidade",
            "layout": "Apresentação do PDF",
        }
        widgets = {
            f: forms.DateInput(attrs={"type": "date"})
            for f in ["period_start", "period_end", "as_of", "due_date"]
        }

    def __init__(self, *args, actor=None, **kwargs):
        super().__init__(*args, **kwargs)
        from governance.services.grc_reports import can_report

        self.fields["unit"].queryset = OrganizationUnit.objects.filter(
            pk__in=[
                u.pk
                for u in (OrganizationUnit.objects.all() if actor else OrganizationUnit.objects.none())
                if can_report(actor, kind="PERFORMANCE", unit_id=u.pk)
            ]
        )
        self.actor = actor
        if not self.initial.get("columns"):
            self.initial["columns"] = DEFAULT_COLUMNS
        for name in ("status", "unit", "owner"):
            self.initial.setdefault(f"filter_{name}", self.instance.filters.get(name, ""))

    def clean(self):
        data = super().clean()
        from governance.models import RiskManagementProgram
        from governance.services.grc_reports import can_report

        kind = data.get("kind", "RISKS")
        if not can_report(self.actor, kind=kind, unit_id=getattr(data.get("unit"), "pk", None)):
            raise forms.ValidationError("Você não possui acesso integral ao escopo selecionado.")
        if kind == "RISKS":
            self.instance.program = RiskManagementProgram.objects.get(code="RISCOS-TI")
            if data.get("unit"):
                self.add_error("unit", "Use o filtro de unidade para restringir o relatório institucional.")
        else:
            self.instance.program = None
        self.instance.filters = {
            name: str(getattr(data.get(f"filter_{name}"), "pk", data.get(f"filter_{name}")))
            for name in ("status", "unit", "owner")
            if data.get(f"filter_{name}")
        }
        return data

    def _post_clean(self):
        super()._post_clean()
        if not self.errors:
            try:
                validate_parameters(self.instance)
            except forms.ValidationError as exc:
                self.add_error(None, exc)


class CorrespondenceForm(StyledModelForm):
    field_descriptions = {
        "authority": "Identifique a instância destinatária ou remetente.",
        "document": "Anexe o PDF que comprova a comunicação externa.",
    }

    class Meta:
        model = GRCReportCorrespondence
        fields = ["direction", "authority", "reference", "occurred_on", "notes", "document", "task"]
        widgets = {"occurred_on": forms.DateInput(attrs={"type": "date"})}

    def __init__(self, *args, actor=None, **kwargs):
        super().__init__(*args, **kwargs)
        from work.models import Task
        from work.permissions import task_queryset_for_user

        self.fields["task"].queryset = task_queryset_for_user(actor) if actor else Task.objects.none()


class TreatmentTaskForm(forms.Form):
    title = forms.CharField(label="Ação de mitigação", max_length=240)
    description = forms.CharField(label="Descrição", widget=forms.Textarea(attrs={"rows": 3}), required=False)
    assignee = forms.ModelChoiceField(
        label="Responsável", queryset=get_user_model().objects.filter(is_active=True)
    )
    due_date = forms.DateField(label="Prazo", widget=forms.DateInput(attrs={"type": "date"}))


class GRCReportProfileForm(GRCReportForm):
    save_profile = None

    class Meta(GRCReportForm.Meta):
        model = GRCReportProfile
        fields = ["name", "kind", "unit", "cadence", "recipients", "active", "columns"]
        labels = {
            "name": "Nome do modelo",
            "kind": "Tipo de relatório",
            "unit": "Unidade",
            "cadence": "Periodicidade",
            "active": "Gerar pendências nos próximos períodos",
        }

    def _post_clean(self):
        StyledModelForm._post_clean(self)
        if not self.errors:
            from django.utils import timezone

            values = {
                field: getattr(self.instance, field)
                for field in ["program", "unit", "kind", "cadence", "columns", "filters"]
            }
            report = GRCReport(**values, period_start=timezone.localdate(), period_end=timezone.localdate())
            try:
                validate_parameters(report)
            except forms.ValidationError as exc:
                self.add_error(None, exc)
