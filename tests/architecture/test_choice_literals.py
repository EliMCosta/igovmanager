"""Status literals compared in templates and code must still be values of a choices field or enum.

Renaming a TextChoices value otherwise leaves `x.status == "OLD"` silently false.
"""

import ast
import importlib
import inspect
import re
from collections import defaultdict

import pytest
from django.apps import apps
from django.db import models

from tests.support.paths import REPO_ROOT

APPS = ("core", "work", "governance", "compliance", "integrations")
ENUMISH = re.compile(r"^[A-Z][A-Z0-9_]*$")
TEMPLATE_COMPARISON = re.compile(r"""\.(\w+)\s*(?:==|!=)\s*['"]([^'"]+)['"]""")
# Vocabularies that are computed rather than stored in a choices field.
NOT_CHOICES = {
    ("status", "INSTRUMENTED"),  # process execution coverage rows
    ("status", "VOLUME"),
    ("source", "WORKER"),  # AuditEvent sources set by core.telemetry
    ("outcome", "REMOVED"),  # Scrum sprint result snapshots
    ("health", "OVERDUE"),  # computed project health
    ("state", "AUTHORIZED"),  # computed risk planning coverage
    ("result", "EXCEPTION"),  # computed risk control posture result
    ("action", "CREATE"),  # AuditEvent actions
    ("action", "DELETE"),
    ("action", "UPDATE"),
}


def _known_values():
    values = defaultdict(set)
    for model in apps.get_models():
        for field in model._meta.get_fields():
            if isinstance(field, models.CharField) and field.choices:
                values[field.name] |= {str(value) for value, _ in field.flatchoices}
    enum_values = set()
    for app in APPS:
        for path in (REPO_ROOT / app).rglob("*.py"):
            if "migrations" in path.parts:
                continue
            module = importlib.import_module(".".join(path.relative_to(REPO_ROOT).with_suffix("").parts))
            for obj in vars(module).values():
                if (
                    inspect.isclass(obj)
                    and issubclass(obj, models.Choices)
                    and obj.__module__.startswith(app)
                ):
                    enum_values |= {str(member.value) for member in obj}
    return values, enum_values


def _template_literals():
    for root in (REPO_ROOT / "templates", REPO_ROOT / "core" / "templates"):
        for path in root.rglob("*.html"):
            for number, line in enumerate(path.read_text().splitlines(), 1):
                for tag in re.findall(r"\{%-?\s*(?:if|elif)\b.*?%\}", line):
                    for field, value in TEMPLATE_COMPARISON.findall(tag):
                        yield f"{path.relative_to(REPO_ROOT)}:{number}", field, value


def _code_literals():
    for app in APPS:
        for path in (REPO_ROOT / app).rglob("*.py"):
            if "migrations" in path.parts:
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                if not (isinstance(node, ast.Compare) and isinstance(node.left, ast.Attribute)):
                    continue
                for comparator in node.comparators:
                    items = (
                        [comparator]
                        if isinstance(comparator, ast.Constant)
                        else getattr(comparator, "elts", [])
                    )
                    for item in items:
                        if isinstance(item, ast.Constant) and isinstance(item.value, str):
                            yield f"{path.relative_to(REPO_ROOT)}:{node.lineno}", node.left.attr, item.value


@pytest.mark.django_db
def test_compared_status_literals_are_known_choice_values():
    from work.project_services import EXECUTION_EVENT_TYPES

    values, enum_values = _known_values()
    stale = sorted(
        f"{where} {field} == {value!r}"
        for where, field, value in (*_template_literals(), *_code_literals())
        if field in values
        and ENUMISH.match(value)
        and value not in values[field]
        and value not in enum_values
        # The Gantt and work views compare TaskActivity's separate event vocabulary.
        and not (
            field == "event_type"
            and where.startswith(("work/project_services.py:", "work/views.py:"))
            and value in EXECUTION_EVENT_TYPES
        )
        and (field, value) not in NOT_CHOICES
        and not (field == "action" and value.startswith("WORKFLOW_"))  # AuditEvent workflow actions
    )
    assert not stale, stale
