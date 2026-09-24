"""Guard test isolation and the module dependency boundaries recorded in ADR 0001."""

import ast
from importlib.util import resolve_name

from tests.support.paths import REPO_ROOT

PRODUCTION = ("config", "core", "work", "governance", "compliance", "integrations", "deploy")


def imports(path):
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            package = ".".join(path.relative_to(REPO_ROOT).parts[:-1])
            module = (
                resolve_name("." * node.level + (node.module or ""), package) if node.level else node.module
            )
            yield module
            yield from (f"{module}.{alias.name}" for alias in node.names)


def test_production_does_not_import_test_support():
    violations = [
        f"{path.relative_to(REPO_ROOT)}: {module}"
        for folder in PRODUCTION
        for path in (REPO_ROOT / folder).rglob("*.py")
        for module in imports(path)
        if module == "tests" or module.startswith("tests.")
    ]
    assert not violations, violations


def test_test_modules_are_not_imported_as_helpers():
    violations = [
        f"{path.relative_to(REPO_ROOT)}: {module}"
        for path in (REPO_ROOT / "tests").rglob("*.py")
        for module in imports(path)
        if module.startswith("tests.") and any(part.startswith("test_") for part in module.split(".")[1:])
    ]
    assert not violations, violations


def test_test_sources_live_under_tests():
    violations = [
        str(path.relative_to(REPO_ROOT))
        for folder in PRODUCTION
        for path in (REPO_ROOT / folder).rglob("test_*.py")
    ]
    assert not violations, violations


def test_test_imports_resolve_to_existing_modules():
    violations = []
    for path in (REPO_ROOT / "tests").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            modules = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level:
                modules = [node.module or ""]
                if node.module == "tests":
                    modules.extend(f"tests.{alias.name}" for alias in node.names)
            for module in modules:
                if not module.startswith("tests."):
                    continue
                target = REPO_ROOT.joinpath(*module.split("."))
                if not target.with_suffix(".py").is_file() and not (target / "__init__.py").is_file():
                    violations.append(f"{path.relative_to(REPO_ROOT)}: {module}")
    assert not violations, violations


APPS = ("core", "work", "governance", "compliance", "integrations")
# core is the base layer; only these app-shell modules may reach into the domain apps.
CORE_SHELL = {"core/context_processors.py", "core/navigation.py", "core/scheduler.py"}
# Existing domain-to-domain dependencies. Adding a pair is an architecture decision, not a drive-by.
DOMAIN_EDGES = {
    ("governance", "work"),
    ("governance", "compliance"),
    ("governance", "integrations"),
    ("work", "governance"),
    ("work", "compliance"),
    ("work", "integrations"),
    ("compliance", "governance"),
    ("compliance", "work"),
    ("integrations", "governance"),
}


def test_app_imports_follow_module_boundaries():
    violations = set()
    for source in APPS:
        for path in (REPO_ROOT / source).rglob("*.py"):
            relative = path.relative_to(REPO_ROOT)
            if "migrations" in relative.parts:
                continue
            for module in imports(path):
                target = module.split(".")[0]
                if target not in APPS or target in {source, "core"}:
                    continue
                allowed = (
                    str(relative) in CORE_SHELL if source == "core" else (source, target) in DOMAIN_EDGES
                )
                if not allowed:
                    violations.add(f"{relative}: {module}")
    assert not violations, sorted(violations)
