from __future__ import annotations

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.translation import gettext
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field, extend_schema_serializer
from rest_framework import serializers

from compliance.archive_api import ProgramArchiveSerializerMixin
from compliance.journey_serializers import FindingFollowupSerializer, NextActionSerializer
from compliance.models import (
    AssessmentCampaign,
    AssessmentMethod,
    BaselineDirectControl,
    BaselineRequirementSnapshot,
    BaselineRevision,
    ComplianceFinding,
    ComplianceProgram,
    ComplianceReport,
    ControlAssessment,
    ControlException,
    ControlResponsibility,
    ControlTest,
    EvidenceArtifact,
    ExecutionMode,
    ExternalAuditDiligence,
    ExternalAuditDiligenceArtifact,
    ExternalAuditDiligenceExtension,
    ExternalAuditDiligenceResponse,
    ExternalAuditEngagement,
    ExternalAuditReport,
    FindingAction,
    FindingDeadlineExtension,
    FindingResponse,
    FindingRetest,
    ObjectiveResult,
    ProgramControl,
    SCFAssessmentObjective,
    SCFCatalogImport,
    SCFCatalogRelease,
    SCFControl,
    SCFDomain,
    SCFReferenceSource,
    TestExecution,
)
from compliance.permissions import can_export_program
from compliance.services.assessment_objectives import validate_objective_links
from compliance.services.dashboard import FindingStatus, with_finding_status
from compliance.services.scf_translations import resolve_field, resolve_lang
from core.holder_api import HolderField, HolderSerializerMixin, VisibilitySerializerMixin
from core.semver import validate as validate_semver
from core.semver_api import SemVerSerializerMixin
from governance.models import GuidingDocumentKind, GuidingDocumentRevision
from governance.portfolio_serializers import PortfolioReferencesMixin


class CatalogReleaseSerializer(ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    class Meta:
        model = SCFCatalogRelease
        fields = [
            "id",
            "version",
            "source_hash",
            "source_name",
            "is_builtin",
            "source_columns",
            "summary",
            "created_at",
        ]


class DomainSerializer(ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    name = serializers.SerializerMethodField()
    translation_language = serializers.SerializerMethodField()

    def get_name(self, instance) -> str:
        return resolve_field(instance, "name")

    def get_translation_language(self, instance) -> str:
        return resolve_lang(instance)

    class Meta:
        model = SCFDomain
        fields = ["id", "release", "code", "name", "sort_order", "translation_language"]


class ReferenceSourceSerializer(ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    class Meta:
        model = SCFReferenceSource
        fields = [
            "id",
            "release",
            "key",
            "name",
            "raw_header",
            "kind",
            "header_lines",
            "mapping_count",
        ]


class SCFAssessmentObjectiveSerializer(serializers.ModelSerializer):
    statement = serializers.SerializerMethodField()
    translation_language = serializers.SerializerMethodField()

    def get_statement(self, instance) -> str:
        return resolve_field(instance, "statement")

    def get_translation_language(self, instance) -> str:
        return resolve_lang(instance)

    class Meta:
        model = SCFAssessmentObjective
        fields = ["code", "statement", "source_row", "source_metadata", "translation_language"]


class ControlSerializer(ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    domain_code = serializers.CharField(source="domain.code", read_only=True)
    parent_code = serializers.CharField(source="parent.code", read_only=True, allow_null=True)
    title = serializers.SerializerMethodField()
    description = serializers.SerializerMethodField()
    question = serializers.SerializerMethodField()
    solutions = serializers.SerializerMethodField()
    maturity_criteria = serializers.SerializerMethodField()
    translation_language = serializers.SerializerMethodField()
    citations = serializers.SerializerMethodField()
    assessment_objectives = SCFAssessmentObjectiveSerializer(many=True, read_only=True)
    erl_codes = serializers.SlugRelatedField(
        source="evidence_requests", slug_field="code", many=True, read_only=True
    )
    risk_codes = serializers.SlugRelatedField(
        source="risk_references", slug_field="code", many=True, read_only=True
    )
    threat_codes = serializers.SlugRelatedField(
        source="threat_references", slug_field="code", many=True, read_only=True
    )

    def get_title(self, instance) -> str:
        return resolve_field(instance, "title")

    def get_description(self, instance) -> str:
        return resolve_field(instance, "description")

    def get_question(self, instance) -> str:
        return resolve_field(instance, "question")

    def get_solutions(self, instance) -> dict:
        return resolve_field(instance, "solutions")

    def get_maturity_criteria(self, instance) -> dict:
        return resolve_field(instance, "maturity_criteria")

    def get_translation_language(self, instance) -> str:
        return resolve_lang(instance)

    def get_citations(self, instance) -> list[dict[str, str]]:
        return [
            {
                "source_id": str(mapping.reference.source_id),
                "source": mapping.reference.source.name,
                "source_kind": mapping.reference.source.kind,
                "reference": mapping.reference.reference,
            }
            for mapping in instance.reference_mappings.all()
        ]

    class Meta:
        model = SCFControl
        fields = [
            "id",
            "release",
            "domain_code",
            "source_domain_name",
            "parent_code",
            "code",
            "title",
            "description",
            "cadence",
            "source_cadence",
            "question",
            "weight",
            "pptdf",
            "nist_function",
            "scrm_tiers",
            "solutions",
            "maturity_criteria",
            "community_reference",
            "errata",
            "deprecated",
            "content_hash",
            "source_values",
            "citations",
            "assessment_objectives",
            "erl_codes",
            "risk_codes",
            "threat_codes",
            "translation_language",
        ]


class ProgramSerializer(ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    baseline_outdated = serializers.BooleanField(read_only=True)

    class Meta:
        model = ComplianceProgram
        fields = [
            "id",
            "code",
            "name",
            "description",
            "unit",
            "parent",
            "status",
            "current_baseline",
            "baseline_outdated",
            "archived_by",
            "archived_at",
            "archive_reason",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "status",
            "current_baseline",
            "archived_by",
            "archived_at",
            "archive_reason",
        ]


class BaselineSerializer(SemVerSerializerMixin, ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    class Meta:
        model = BaselineRevision
        fields = [
            "semver",
            "id",
            "program",
            "release",
            "parent_revision",
            "revision",
            "state",
            "notes",
            "created_by",
            "activated_by",
            "activated_at",
            "snapshot_hash",
            "created_at",
        ]
        read_only_fields = [
            "revision",
            "state",
            "created_by",
            "activated_by",
            "activated_at",
            "snapshot_hash",
        ]


class DirectControlSerializer(ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    class Meta:
        model = BaselineDirectControl
        fields = ["id", "baseline", "control", "rationale"]


class BaselineRequirementSerializer(ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    source_revision = serializers.PrimaryKeyRelatedField(
        queryset=GuidingDocumentRevision.objects.exclude(
            document__kind=GuidingDocumentKind.INSTITUTIONAL_PLAN
        ),
        required=True,
        allow_null=False,
    )
    source_title = serializers.CharField(source="source_revision.title", read_only=True)

    class Meta:
        model = BaselineRequirementSnapshot
        fields = [
            "id",
            "baseline",
            "source_revision",
            "source_title",
            "source_type",
            "classification",
            "rationale",
            "title",
            "reference",
            "description",
            "url",
            "starts_on",
            "ends_on",
            "content_hash",
            "controls",
        ]
        read_only_fields = [
            "source_type",
            "title",
            "reference",
            "description",
            "url",
            "starts_on",
            "ends_on",
            "content_hash",
            "controls",
        ]


class ControlResponsibilitySerializer(ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    user_display = serializers.SerializerMethodField()

    class Meta:
        model = ControlResponsibility
        fields = [
            "id",
            "program_control",
            "user",
            "user_display",
            "responsibility",
            "created_at",
        ]
        read_only_fields = ["id", "user_display", "created_at"]

    def get_user_display(self, obj) -> str:
        return obj.user.get_full_name() or obj.user.username


class ProgramControlSerializer(
    HolderSerializerMixin,
    PortfolioReferencesMixin,
    ProgramArchiveSerializerMixin,
    serializers.ModelSerializer,
):
    holder_fields = (
        "owner",
        "default_reviewer",
    )
    portfolio_fields = (
        "products",
        "applications",
        "configuration_items",
        "services",
        "processes",
        "contracts",
    )
    control_code = serializers.CharField(source="control.code", read_only=True)
    control_title = serializers.CharField(source="control.title", read_only=True)
    rasci = ControlResponsibilitySerializer(source="responsibilities", many=True, read_only=True)

    def _scope_portfolio_field(self, name, queryset, user):
        if name in {"services", "processes", "contracts"}:
            from core.models import CapabilityCode
            from core.permissions import DEFAULT_SCOPE_CAPABILITIES, authorized_queryset

            default_roles = DEFAULT_SCOPE_CAPABILITIES.get(queryset.model._meta.label_lower, ())
            return authorized_queryset(
                queryset,
                user,
                roles=(
                    *default_roles,
                    CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
                    CapabilityCode.COMPLIANCE_VIEW,
                ),
            )
        return super()._scope_portfolio_field(name, queryset, user)

    class Meta:
        model = ProgramControl
        fields = [
            "id",
            "baseline",
            "control",
            "control_code",
            "control_title",
            "classification",
            "origins",
            "inherited",
            "execution_mode",
            "owner",
            "default_reviewer",
            "rasci",
            "target_maturity",
            "cadence",
            "next_due",
            "local_title",
            "implementation_guidance",
            "services",
            "products",
            "applications",
            "configuration_items",
            "processes",
            "contracts",
        ]
        read_only_fields = ["baseline", "control", "classification", "origins", "inherited"]


class ProcedureReuseSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True)
    source_revision = serializers.UUIDField(source="source_revision_id", read_only=True)
    adopted_by = serializers.IntegerField(source="adopted_by_id", read_only=True)
    created_at = serializers.DateTimeField(read_only=True)


class ControlTestSerializer(
    HolderSerializerMixin, ProgramArchiveSerializerMixin, serializers.ModelSerializer
):
    holder_fields = ("default_executor",)
    reuses = ProcedureReuseSerializer(many=True, read_only=True)
    procedure_compatible = serializers.SerializerMethodField()

    def get_fields(self):
        fields = super().get_fields()
        if isinstance(self.parent, serializers.ListSerializer):
            return fields
        request = self.context.get("request")
        if request is not None:
            if not request.user.is_authenticated:
                fields["program_control"].queryset = ProgramControl.objects.none()
                fields["default_executor"].queryset = get_user_model().objects.none()
                return fields
            from collections.abc import Mapping

            from compliance.permissions import can_execute_program, scoped_programs
            from core.models import CapabilityCode
            from work.permissions import eligible_users

            programs = scoped_programs(request.user)
            visible_controls = ProgramControl.objects.filter(baseline__program__in=programs).select_related(
                "baseline__program"
            )
            fields["program_control"].queryset = visible_controls

            target_program = None
            record = self.instance if isinstance(self.instance, ControlTest) else None
            if record is not None and record.program_control_id:
                target_program = record.program_control.baseline.program
            elif isinstance(getattr(self, "initial_data", None), Mapping) and self.initial_data.get(
                "program_control"
            ):
                try:
                    control = visible_controls.filter(pk=self.initial_data["program_control"]).first()
                except (DjangoValidationError, TypeError, ValueError):
                    control = None
                if control is not None:
                    target_program = control.baseline.program

            if request.method in ("GET", "HEAD", "OPTIONS"):
                # Reads never validate the executor: skip the per-user permission checks.
                fields["default_executor"].queryset = get_user_model().objects.none()
                return fields
            if target_program is not None:
                candidates = eligible_users(
                    {target_program.unit_id},
                    capability=CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
                    action="execute",
                ).filter(is_superuser=False)
                fields["default_executor"].queryset = candidates.filter(
                    pk__in=[user.pk for user in candidates if can_execute_program(user, target_program)]
                )
            else:
                program_list = list(programs)
                if not program_list:
                    fields["default_executor"].queryset = get_user_model().objects.none()
                else:
                    candidates = eligible_users(
                        {program.unit_id for program in program_list},
                        capability=CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
                        action="execute",
                    ).filter(is_superuser=False)
                    # No program yet: ControlTest.clean() checks the chosen executor against it.
                    fields["default_executor"].queryset = candidates
        return fields

    @extend_schema_field(serializers.BooleanField())
    def get_procedure_compatible(self, instance):
        from compliance.services.procedures import approved_procedure

        return bool(approved_procedure(instance))

    class Meta:
        model = ControlTest
        fields = [
            "id",
            "approved_revision",
            "reuses",
            "procedure_compatible",
            "program_control",
            "name",
            "objective",
            "procedure",
            "expected_result",
            "default_executor",
            "active",
            "sort_order",
        ]

        read_only_fields = ["approved_revision"]


class CampaignControlAssignmentSerializer(serializers.Serializer):
    control = serializers.PrimaryKeyRelatedField(queryset=ProgramControl.objects.all())
    executor = serializers.PrimaryKeyRelatedField(
        queryset=get_user_model().objects.all(), required=False, allow_null=True
    )
    reviewer = serializers.PrimaryKeyRelatedField(
        queryset=get_user_model().objects.all(), required=False, allow_null=True
    )

    def get_fields(self):
        from compliance.permissions import scoped_programs
        from core.people import people

        fields = super().get_fields()
        request = self.context.get("request")
        active_users = people(get_user_model().objects.filter(is_active=True))
        fields["executor"].queryset = active_users
        fields["reviewer"].queryset = active_users
        if request and request.user.is_authenticated:
            fields["control"].queryset = ProgramControl.objects.filter(
                baseline__program__in=scoped_programs(request.user)
            )
        return fields


class CampaignSerializer(
    VisibilitySerializerMixin, ProgramArchiveSerializerMixin, serializers.ModelSerializer
):
    controls = serializers.PrimaryKeyRelatedField(
        queryset=ProgramControl.objects.all(), many=True, required=True, write_only=True
    )
    reviewer = serializers.PrimaryKeyRelatedField(
        queryset=get_user_model().objects.all(), required=False, allow_null=True, write_only=True
    )
    control_assignments = CampaignControlAssignmentSerializer(many=True, required=False, write_only=True)
    finding = serializers.PrimaryKeyRelatedField(
        queryset=ComplianceFinding.objects.none(), required=False, write_only=True
    )

    def get_fields(self):
        from compliance.permissions import scoped_findings, scoped_programs
        from core.people import people

        fields = super().get_fields()
        request = self.context.get("request")
        if "reviewer" in fields:
            fields["reviewer"].queryset = people(get_user_model().objects.filter(is_active=True))
        if request and request.user.is_authenticated and "controls" in fields:
            fields["controls"].queryset = ProgramControl.objects.filter(
                baseline__program__in=scoped_programs(request.user)
            )
            if "finding" in fields:
                fields["finding"].queryset = scoped_findings(request.user)
        return fields

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if self.instance is None:
            controls = attrs.get("controls") or []
            if not controls:
                raise serializers.ValidationError(
                    {"controls": gettext("Select at least one control for the campaign.")}
                )
            program = attrs.get("program")
            if program and any(item.baseline_id != program.current_baseline_id for item in controls):
                raise serializers.ValidationError(
                    {"controls": gettext("All controls must belong to the active baseline of the program.")}
                )
            if (
                program
                and program.unit_id
                and any(item.execution_mode != ExecutionMode.LOCAL for item in controls)
            ):
                raise serializers.ValidationError(
                    {"controls": gettext("Unit programs only accept local execution controls.")}
                )
            selected_ids = {item.pk for item in controls}
            for row in attrs.get("control_assignments") or []:
                if row["control"].pk not in selected_ids:
                    raise serializers.ValidationError(
                        {
                            "control_assignments": gettext(
                                "Control assignments must reference controls selected for the campaign."
                            )
                        }
                    )
        return attrs

    class Meta:
        model = AssessmentCampaign
        fields = [
            "visibility",
            "visible_units",
            "team_users",
            "team_holders",
            "id",
            "program",
            "baseline",
            "name",
            "starts_on",
            "due_date",
            "status",
            "created_by",
            "completed_at",
            "cancelled_by",
            "cancelled_at",
            "cancellation_reason",
            "controls",
            "reviewer",
            "control_assignments",
            "finding",
            "created_at",
        ]
        read_only_fields = [
            "baseline",
            "status",
            "created_by",
            "completed_at",
            "cancelled_by",
            "cancelled_at",
            "cancellation_reason",
        ]


class CampaignVisibilitySerializer(VisibilitySerializerMixin, serializers.ModelSerializer):
    class Meta:
        model = AssessmentCampaign
        fields = ["visibility", "visible_units", "team_users", "team_holders"]


class AssessmentTestSerializer(serializers.Serializer):
    test = serializers.UUIDField()


class TestExecutionSerializer(ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    class Meta:
        model = TestExecution
        fields = ["id", "assessment", "test", "test_snapshot", "result", "notes", "skip_reason"]
        read_only_fields = ["assessment", "test", "test_snapshot"]


class AssessmentObjectiveResultSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=64)
    result = serializers.ChoiceField(choices=ObjectiveResult.choices, allow_blank=True, required=False)
    notes = serializers.CharField(allow_blank=True, required=False)
    methods = serializers.ListField(
        child=serializers.ChoiceField(choices=AssessmentMethod.choices), required=False
    )
    test_executions = serializers.ListField(child=serializers.UUIDField(), required=False)

    def validate(self, attrs):
        if "code" not in attrs:
            raise serializers.ValidationError({"code": gettext("This field is required.")})
        return {
            "code": attrs["code"],
            "result": attrs.get("result", ""),
            "notes": attrs.get("notes", ""),
            "methods": list(dict.fromkeys(attrs.get("methods", []))),
            "test_executions": list(dict.fromkeys(str(value) for value in attrs.get("test_executions", []))),
        }


class FindingRetestSerializer(serializers.ModelSerializer):
    class Meta:
        model = FindingRetest
        fields = ["finding", "corrected_at", "tested_at", "result", "notes", "evidence"]
        read_only_fields = ["finding"]
        extra_kwargs = {"evidence": {"queryset": EvidenceArtifact.objects.none()}}


class AssessmentSerializer(ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    next_action = serializers.SerializerMethodField()
    executor_holder = HolderField(read_only=True)
    reviewer_holder = HolderField(read_only=True)

    @extend_schema_field(NextActionSerializer)
    def get_next_action(self, instance):
        from compliance.services.journey import action_payload, assessment_guidance

        request = self.context.get("request")
        return action_payload(assessment_guidance(instance, request.user)) if request else {}

    tests = TestExecutionSerializer(source="test_runs", many=True, read_only=True)
    objective_results = AssessmentObjectiveResultSerializer(many=True, required=False)
    finding_retest = FindingRetestSerializer(required=False)

    def get_fields(self):
        from compliance.services.finding_retests import retest_evidence

        fields = super().get_fields()
        if isinstance(self.instance, ControlAssessment) and "finding_retest" in fields:
            fields["finding_retest"].fields["evidence"].queryset = retest_evidence(self.instance)
        return fields

    def update(self, instance, validated_data):
        retest_data = validated_data.pop("finding_retest", None)
        retest = getattr(instance, "finding_retest", None)
        if retest_data is not None and retest is None:
            raise serializers.ValidationError(
                {
                    "finding_retest": gettext(
                        "Start this reassessment from a finding before recording its retest."
                    )
                }
            )
        instance = super().update(instance, validated_data)
        if retest_data is not None:
            self.fields["finding_retest"].update(retest, retest_data)
        return instance

    def validate_objective_results(self, rows):
        try:
            validate_objective_links(self.instance, rows)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return rows

    def validate_risks(self, risks):
        from governance.services.institutional_risks import central_manager, readable_risks

        visible = readable_risks(self.context["request"].user)

        if self.instance.campaign.program.unit_id and not central_manager(self.context["request"].user):
            visible = visible.filter(unit_id=self.instance.campaign.program.unit_id)
        if len(risks) != visible.filter(pk__in=[risk.pk for risk in risks]).count():
            raise serializers.ValidationError(
                gettext("Risks must be accessible and be within the scope of the program.")
            )
        return risks

    class Meta:
        model = ControlAssessment
        fields = [
            "id",
            "next_action",
            "campaign",
            "program_control",
            "executor",
            "executor_holder",
            "reviewer",
            "reviewer_holder",
            "due_date",
            "state",
            "result",
            "actual_maturity",
            "justification",
            "examination_notes",
            "interview_notes",
            "objective_results",
            "finding_retest",
            "snapshot",
            "submitted_by",
            "submitted_at",
            "approved_by",
            "approved_at",
            "review_notes",
            "tests",
            "risks",
            "risk_triage_reason",
            "risk_triage_due_date",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "campaign",
            "program_control",
            "executor",
            "executor_holder",
            "reviewer",
            "reviewer_holder",
            "due_date",
            "state",
            "snapshot",
            "submitted_by",
            "submitted_at",
            "approved_by",
            "approved_at",
            "review_notes",
        ]


@extend_schema_field(OpenApiTypes.BINARY)
class EvidenceUploadField(serializers.FileField):
    """A write-only multipart file in the shared request and response schema."""


class EvidenceSerializer(ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    access_url = serializers.CharField(read_only=True)
    assessment = serializers.PrimaryKeyRelatedField(
        queryset=ControlAssessment.objects.all(), required=False, allow_null=True
    )
    finding_action = serializers.PrimaryKeyRelatedField(
        queryset=FindingAction.objects.all(), required=False, allow_null=True
    )
    file = EvidenceUploadField(write_only=True)

    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get("request")
        if "supersedes" in fields:
            from compliance.permissions import scoped_evidence

            fields["supersedes"].queryset = (
                scoped_evidence(request.user)
                if request and request.user.is_authenticated
                else EvidenceArtifact.objects.none()
            )
        return fields

    class Meta:
        model = EvidenceArtifact
        fields = [
            "id",
            "program",
            "assessment",
            "finding_action",
            "test_execution",
            "kind",
            "title",
            "description",
            "url",
            "access_url",
            "file",
            "original_name",
            "mime_type",
            "size",
            "sha256",
            "erl_code",
            "shared_with_descendants",
            "uploaded_by",
            "supersedes",
            "valid_until",
            "reused_from",
            "created_at",
        ]
        # Evidence is always an attached file; url only shows legacy link evidence.
        read_only_fields = [
            "program",
            "kind",
            "url",
            "original_name",
            "mime_type",
            "size",
            "sha256",
            "uploaded_by",
            "reused_from",
        ]


class FindingSerializer(HolderSerializerMixin, ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    holder_fields = ("owner",)
    next_action = serializers.SerializerMethodField()

    @extend_schema_field(NextActionSerializer)
    def get_next_action(self, instance):
        from compliance.services.journey import action_payload, finding_guidance

        request = self.context.get("request")
        return action_payload(finding_guidance(instance, request.user)) if request else {}

    followup = serializers.SerializerMethodField()

    @extend_schema_field(FindingFollowupSerializer)
    def get_followup(self, instance):
        from compliance.services.followup import finding_followup

        return finding_followup(instance)

    # Derived by the tracking rules (with_finding_status), never written.
    status = serializers.SerializerMethodField()
    status_label = serializers.SerializerMethodField()

    @staticmethod
    def _status(instance) -> str:
        if not hasattr(instance, "finding_status"):
            # Read without the list's annotation: the finding just saved.
            instance.finding_status = (
                with_finding_status(ComplianceFinding.objects.filter(pk=instance.pk))
                .values_list("finding_status", flat=True)
                .get()
            )
        return instance.finding_status

    @extend_schema_field(serializers.ChoiceField(choices=FindingStatus.choices))
    def get_status(self, instance):
        return self._status(instance)

    def get_status_label(self, instance) -> str:
        return str(FindingStatus(self._status(instance)).label)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        removed_fields = {
            "status",
            "remediation_summary",
            "completion_notes",
            "completed_by",
            "completed_at",
            "external_closure_notes",
            "externally_closed_by",
            "externally_closed_at",
            "legacy_workflow",
        }
        sent = removed_fields.intersection(self.initial_data)
        # The derived status sent back unchanged (read, edited, saved) is no closure attempt.
        if self.instance is not None and self.initial_data.get("status") == self._status(self.instance):
            sent.discard("status")
        if sent:
            raise serializers.ValidationError(gettext("Findings do not have a completion or closure cycle."))
        return attrs

    class Meta:
        model = ComplianceFinding
        fields = [
            "id",
            "followup",
            "next_action",
            "program",
            "assessment",
            "external_report",
            "reference",
            "title",
            "description",
            "recommendation",
            "severity",
            "owner",
            "response_due_date",
            "remediation_due_date",
            "risk_disposition",
            "risk_justification",
            "risks",
            "status",
            "status_label",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "program",
            "assessment",
            "external_report",
            "reference",
            "title",
            "description",
            "recommendation",
        ]


class ExternalAuditReportSerializer(ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    file = serializers.FileField(write_only=True)

    class Meta:
        model = ExternalAuditReport
        fields = [
            "id",
            "engagement",
            "program",
            "reference",
            "title",
            "issuer",
            "issued_on",
            "received_on",
            "response_due_date",
            "file",
            "original_name",
            "mime_type",
            "size",
            "sha256",
            "notes",
            "registered_by",
            "created_at",
        ]
        read_only_fields = [
            "program",
            "issuer",
            "original_name",
            "mime_type",
            "size",
            "sha256",
            "registered_by",
            "created_at",
        ]


class ExternalAuditEngagementSerializer(ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    class Meta:
        model = ExternalAuditEngagement
        fields = [
            "id",
            "program",
            "reference",
            "title",
            "audit_firm",
            "scope",
            "starts_on",
            "expected_report_on",
            "status",
            "notes",
            "registered_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["status", "registered_by", "created_at", "updated_at"]


class ExternalAuditDiligenceSerializer(
    HolderSerializerMixin, ProgramArchiveSerializerMixin, serializers.ModelSerializer
):
    holder_fields = ("owner",)
    holder_required = ("owner",)

    class Meta:
        model = ExternalAuditDiligence
        fields = [
            "id",
            "engagement",
            "reference",
            "title",
            "request_text",
            "received_on",
            "response_due_date",
            "owner",
            "status",
            "closure_notes",
            "closed_by",
            "closed_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "status",
            "closure_notes",
            "closed_by",
            "closed_at",
            "created_at",
            "updated_at",
        ]


class ExternalAuditDiligenceArtifactSerializer(ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    file = serializers.FileField(write_only=True, required=False)

    class Meta:
        model = ExternalAuditDiligenceArtifact
        fields = [
            "id",
            "diligence",
            "direction",
            "title",
            "description",
            "file",
            "url",
            "original_name",
            "mime_type",
            "size",
            "sha256",
            "uploaded_by",
            "created_at",
        ]
        read_only_fields = [
            "original_name",
            "mime_type",
            "size",
            "sha256",
            "uploaded_by",
            "created_at",
        ]


class ExternalAuditDiligenceResponseSerializer(
    SemVerSerializerMixin, ProgramArchiveSerializerMixin, serializers.ModelSerializer
):
    class Meta:
        model = ExternalAuditDiligenceResponse
        fields = [
            "semver",
            "id",
            "diligence",
            "revision",
            "response_text",
            "status",
            "prepared_by",
            "review_notes",
            "reviewed_by",
            "reviewed_at",
            "sent_by",
            "sent_at",
            "delivery_reference",
            "created_at",
        ]
        read_only_fields = fields


class ExternalAuditDiligenceExtensionSerializer(ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    class Meta:
        model = ExternalAuditDiligenceExtension
        fields = [
            "id",
            "diligence",
            "previous_due_date",
            "requested_due_date",
            "justification",
            "status",
            "requested_by",
            "decided_by",
            "decided_at",
            "decision_notes",
            "created_at",
        ]
        read_only_fields = [
            "previous_due_date",
            "status",
            "requested_by",
            "decided_by",
            "decided_at",
            "decision_notes",
            "created_at",
        ]


class ExternalFindingInputSerializer(HolderSerializerMixin, serializers.Serializer):
    holder_fields = ("owner",)
    reference = serializers.CharField(max_length=120)
    title = serializers.CharField(max_length=240)
    description = serializers.CharField()
    recommendation = serializers.CharField(required=False, allow_blank=True)
    severity = serializers.ChoiceField(choices=ComplianceFinding._meta.get_field("severity").choices)
    owner = serializers.PrimaryKeyRelatedField(
        queryset=get_user_model().objects.filter(is_active=True), required=False, allow_null=True
    )
    response_due_date = serializers.DateField(required=False, allow_null=True)
    remediation_due_date = serializers.DateField(required=False, allow_null=True)


class FindingActionSerializer(
    HolderSerializerMixin, ProgramArchiveSerializerMixin, serializers.ModelSerializer
):
    holder_fields = ("owner",)
    holder_required = ("owner",)

    class Meta:
        model = FindingAction
        fields = [
            "id",
            "finding",
            "title",
            "description",
            "owner",
            "due_date",
            "status",
            "completion_notes",
            "completed_by",
            "completed_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "status",
            "completion_notes",
            "completed_by",
            "completed_at",
            "created_at",
            "updated_at",
        ]


class FindingResponseSerializer(
    SemVerSerializerMixin, ProgramArchiveSerializerMixin, serializers.ModelSerializer
):
    class Meta:
        model = FindingResponse
        fields = [
            "semver",
            "id",
            "finding",
            "revision",
            "response_text",
            "status",
            "prepared_by",
            "review_notes",
            "reviewed_by",
            "reviewed_at",
            "sent_by",
            "sent_at",
            "delivery_reference",
            "created_at",
        ]
        read_only_fields = fields


class FindingDeadlineExtensionSerializer(ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    class Meta:
        model = FindingDeadlineExtension
        fields = [
            "id",
            "finding",
            "kind",
            "previous_due_date",
            "requested_due_date",
            "justification",
            "status",
            "requested_by",
            "decided_by",
            "decided_at",
            "decision_notes",
            "created_at",
        ]
        read_only_fields = [
            "previous_due_date",
            "status",
            "requested_by",
            "decided_by",
            "decided_at",
            "decision_notes",
            "created_at",
        ]


class ExceptionSerializer(ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    class Meta:
        model = ControlException
        fields = [
            "id",
            "program_control",
            "justification",
            "compensating_controls",
            "valid_until",
            "status",
            "requested_by",
            "requested_at",
            "decided_by",
            "decided_at",
            "decision_notes",
            "created_at",
        ]
        read_only_fields = [
            "status",
            "requested_by",
            "requested_at",
            "decided_by",
            "decided_at",
            "decision_notes",
        ]


class ReportSerializer(ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        # The snapshot is the export itself: only users who may download it see it.
        if request is None or not can_export_program(request.user, instance.program):
            for name in ("snapshot", "filename", "sha256"):
                data.pop(name, None)
        return data

    class Meta:
        model = ComplianceReport
        fields = [
            "id",
            "program",
            "campaign",
            "format",
            "status",
            "requested_by",
            "snapshot",
            "filename",
            "sha256",
            "generated_at",
            "error",
            "created_at",
        ]
        read_only_fields = [
            "status",
            "requested_by",
            "snapshot",
            "filename",
            "sha256",
            "generated_at",
            "error",
        ]


class CatalogImportSerializer(ProgramArchiveSerializerMixin, serializers.ModelSerializer):
    class Meta:
        model = SCFCatalogImport
        fields = [
            "id",
            "original_name",
            "source_hash",
            "uploaded_by",
            "status",
            "detected_version",
            "summary",
            "diff",
            "warnings",
            "error",
            "confirmed_at",
            "completed_at",
            "created_at",
        ]
        read_only_fields = fields


@extend_schema_serializer(component_name="ComplianceReviewInput")
class ReviewSerializer(serializers.Serializer):
    notes = serializers.CharField(required=False, allow_blank=True)


class FindingResponseInputSerializer(serializers.Serializer):
    semver = serializers.CharField(max_length=80, trim_whitespace=False, validators=[validate_semver])
    response_text = serializers.CharField()


class FindingResponseSendSerializer(serializers.Serializer):
    delivery_reference = serializers.CharField(max_length=240)


class FindingActionTransitionSerializer(serializers.Serializer):
    completion_notes = serializers.CharField(required=False, allow_blank=True)
