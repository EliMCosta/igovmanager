"""Guard test isolation without prescribing additional domain architecture."""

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
