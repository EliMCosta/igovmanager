import json
from io import StringIO

from django.core.management import call_command


def test_schema_has_distinct_domain_components_and_complete_project_review_types():
    output = StringIO()
    call_command("spectacular", format="openapi-json", validate=True, fail_on_warn=True, stdout=output)
    schema = json.loads(output.getvalue())
    components = schema["components"]["schemas"]
    assert "/api/v1/management/strategy/ict-objectives/" in schema["paths"]
    assert "/api/v1/management/planning/cycles/" in schema["paths"]
    assert not any(
        path.startswith(("/api/v1/governance/strategy/", "/api/v1/governance/planning/"))
        for path in schema["paths"]
    )
    for resource in ("elements", "relations", "snapshots", "scenarios", "transitions"):
        assert f"/api/v1/governance/architecture/{resource}/" in schema["paths"]
    assert not any(path.startswith("/api/v1/management/architecture/") for path in schema["paths"])

    assert set(components["RiskProgram"]["properties"]) == {"id", "code", "name"}
    policy = components["RiskPolicy"]["properties"]
    assert policy["category_tolerances"] == {
        "type": "array",
        "items": {"$ref": "#/components/schemas/RiskCategoryTolerance"},
        "readOnly": True,
    }
    level_schema = [{"$ref": "#/components/schemas/CriticalityEnum"}]
    for field in ("appetite_level", "capacity_level", "escalation_level"):
        assert policy[field].get("allOf", [policy[field]]) == level_schema
    assert components["CriticalityEnum"]["enum"] == ["LOW", "MEDIUM", "HIGH", "CRITICAL"]
    assert components["RiskCategoryTolerance"]["properties"]["unit"]["nullable"] is True
    assert "current_baseline" in components["Program"]["properties"]
    assert "period_start" in components["GRCReport"]["properties"]
    assert components["FindingFollowup"]["properties"]["response"] == {
        "$ref": "#/components/schemas/FindingFollowupResponseEnum"
    }
    assert components["FindingFollowupResponseEnum"]["enum"] == ["not_required", "sent", "pending"]
    assert "campaign" in components["Report"]["properties"]
    assert components["ScheduleBaseline"]["properties"]["snapshot"]["type"] == "object"

    path = "/api/v1/management/compliance/finding-dispositions/{id}/"
    read = schema["paths"][path]["get"]
    assert read["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/FindingDisposition"
    }
    assert next(parameter for parameter in read["parameters"] if parameter["name"] == "id")["schema"] == {
        "type": "string",
        "format": "uuid",
    }
    decide = schema["paths"][path + "decide/"]["post"]
    assert decide["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/FindingDispositionInput"
    }
    assert decide["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/FindingDispositionResult"
    }
    assert set(components["FindingDispositionInput"]["required"]) == {"decision", "rationale"}
    for field in ("action", "baseline"):
        assert components["FindingDispositionResult"]["properties"][field] == {
            "type": "string",
            "format": "uuid",
            "nullable": True,
        }


def test_action_request_bodies_describe_their_input_serializers():
    output = StringIO()
    call_command("spectacular", format="openapi-json", validate=True, fail_on_warn=True, stdout=output)
    schema = json.loads(output.getvalue())
    components = schema["components"]["schemas"]

    def body(path):
        content = schema["paths"][path]["post"]["requestBody"]["content"]
        reference = (content.get("application/json") or content["multipart/form-data"])["schema"]["$ref"]
        return set(components[reference.rsplit("/", 1)[1]]["properties"])

    assert body("/api/v1/tasks/{id}/comments/") == {"body"}
    assert body("/api/v1/tasks/{id}/checklist/") == {"title"}
    assert body("/api/v1/tasks/{id}/checklist/{item_pk}/not-applicable/") >= {"not_applicable", "reason"}
    assert body("/api/v1/management/compliance/findings/{id}/respond/") == {"semver", "response_text"}
    assert body("/api/v1/management/compliance/diligences/{id}/respond/") == {"semver", "response_text"}
    assert {"release", "semver"} <= body("/api/v1/management/compliance/programs/{id}/adopt/")
