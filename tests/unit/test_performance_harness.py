"""Deterministic guardrail checks; timed load tests remain explicitly opt-in."""

import importlib

import pytest
from django.core.exceptions import ImproperlyConfigured

from tests.performance.run import budgets
from tests.performance.thresholds import evaluate


def test_performance_settings_require_explicit_disposable_database(monkeypatch):
    monkeypatch.setenv("GOVTIC_PERFORMANCE", "disposable")
    monkeypatch.setenv("POSTGRES_DB", "govtic")
    with pytest.raises(ImproperlyConfigured, match="disposable"):
        importlib.import_module("tests.settings.performance")


def test_seed_refuses_normal_database_before_writing(monkeypatch):
    from tests.performance.seed import seed

    monkeypatch.delenv("GOVTIC_PERFORMANCE", raising=False)
    with pytest.raises(RuntimeError, match="isolated"):
        seed()


@pytest.mark.parametrize("cpu", [1, 2, 4])
@pytest.mark.parametrize("memory", [2, 4, 8])
def test_resource_budget_includes_every_application_service(cpu, memory):
    values = budgets(cpu, memory)
    assert sum(float(v) for k, v in values.items() if k.endswith("CPU")) == pytest.approx(cpu)
    assert sum(int(v[:-1]) for k, v in values.items() if k.endswith("MEMORY")) == memory * 1024


def test_missing_workload_and_failed_writes_cannot_pass():
    assert evaluate([])
    rows = [
        {"name": name, "requests": 1000, "failures": 0, "p95_ms": latency}
        for name, latency in (("read/tasks", 500), ("write/comment", 1000), ("report/contracts-csv", 5000))
    ]
    assert not evaluate(rows)
    rows[1]["failures"] = 3
    assert evaluate(rows)
    rows[1]["failures"] = 0
    rows[0]["p95_ms"] = 501
    assert evaluate(rows)


def test_comparison_never_qualifies_short_or_inconsistent_runs(tmp_path):
    import json

    from tests.performance.compare import compare

    row = {
        "mode": "load",
        "image": "sha256:test",
        "cpu": 2,
        "memory_gib": 4,
        "workers": 2,
        "threads": 2,
        "qualifying": False,
        "stages": [
            {
                "users": 50,
                "rows": [],
                "failures": [],
                "passed": True,
                "resources": {"headroom_20_percent": True},
            }
        ],
    }
    for i in range(3):
        folder = tmp_path / str(i)
        folder.mkdir()
        (folder / "summary.json").write_text(json.dumps(row))
    assert not compare(tmp_path)["smallest_passing_configurations"]
    for path in tmp_path.glob("*/summary.json"):
        row["qualifying"] = True
        path.write_text(json.dumps(row))
    assert compare(tmp_path)["smallest_passing_configurations"]
    row["stages"][0]["passed"] = False
    (tmp_path / "0" / "summary.json").write_text(json.dumps(row))
    assert not compare(tmp_path)["smallest_passing_configurations"]


def test_bounded_stress_preserves_the_full_recovery_deadline():
    from tests.performance.profiles import workload_stages

    stages = workload_stages("stress", users=50, duration=30)
    assert stages[:-1] == [(users, 30) for users in (10, 25, 50, 75, 100, 150)]
    assert stages[-1] == (50, 300)
    assert workload_stages("soak", users=50) == [(50, 7200)]
