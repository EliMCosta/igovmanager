"""Summarize repeated qualifying runs; never infer a minimum from smoke tests."""

import html
import json
from collections import defaultdict


def compare(directory):
    groups = defaultdict(list)
    diagnostics = []
    for path in sorted(directory.glob("*/summary.json")):
        result = json.loads(path.read_text())
        for stage in result.get("stages", []):
            diagnostics.append(
                {
                    "directory": path.parent.name,
                    "mode": result["mode"],
                    "qualifying_load": result.get("qualifying", False),
                    "cpu": result["cpu"],
                    "memory_gib": result["memory_gib"],
                    "workers": result["workers"],
                    "threads": result["threads"],
                    "users": stage["users"],
                    "passed": stage["passed"],
                    "failures": stage["failures"],
                    "worst_read_p95_ms": max(
                        (r["p95_ms"] for r in stage["rows"] if r["name"].startswith("read/")), default=None
                    ),
                    "worst_write_p95_ms": max(
                        (r["p95_ms"] for r in stage["rows"] if r["name"].startswith("write/")), default=None
                    ),
                    "worst_report_p95_ms": max(
                        (r["p95_ms"] for r in stage["rows"] if r["name"].startswith("report/")), default=None
                    ),
                    "resources": stage.get("resources", {}),
                }
            )
        key = (
            result["image"],
            result["cpu"],
            result["memory_gib"],
            result["workers"],
            result["threads"],
            result.get("snapshot_sha256", ""),
            result.get("harness_sha256", ""),
            result.get("cpu_split", "default"),
        )
        if result.get("qualifying"):
            groups[key].append(result)
    rows = []
    for (image, cpu, memory, workers, threads, snapshot, harness, cpu_split), runs in groups.items():
        eligible = [
            r
            for r in runs
            if r["stages"]
            and all(s["passed"] and s.get("resources", {}).get("headroom_20_percent") for s in r["stages"])
        ]
        rows.append(
            {
                "image": image,
                "snapshot_sha256": snapshot,
                "harness_sha256": harness,
                "cpu": cpu,
                "cpu_split": cpu_split,
                "memory_gib": memory,
                "workers": workers,
                "threads": threads,
                "runs": len(runs),
                "passing_runs": len(eligible),
                "qualified": len(runs) >= 3 and len(eligible) == len(runs),
            }
        )
    passing = [row for row in rows if row["qualified"]]
    frontier = [
        row
        for row in passing
        if not any(
            other["cpu"] <= row["cpu"]
            and other["memory_gib"] <= row["memory_gib"]
            and (other["cpu"] < row["cpu"] or other["memory_gib"] < row["memory_gib"])
            for other in passing
        )
    ]
    report = {
        "configurations": rows,
        "diagnostic_runs": diagnostics,
        "smallest_passing_configurations": frontier,
        "status": "measured candidates"
        if frontier
        else "No configuration has met the repeated load and headroom requirements",
    }
    (directory / "comparison.json").write_text(json.dumps(report, indent=2))
    table_rows = "".join(
        "<tr>"
        + "".join(
            f"<td>{html.escape(str(value))}</td>"
            for value in (
                row["directory"],
                row["users"],
                row["worst_read_p95_ms"],
                row["worst_write_p95_ms"],
                row["worst_report_p95_ms"],
                "Pass" if row["passed"] else "Fail",
            )
        )
        + "</tr>"
        for row in diagnostics
    )
    (directory / "comparison.html").write_text(
        "<!doctype html><meta charset=utf-8><title>iGovManager capacity comparison</title>"
        "<style>body{font:16px system-ui;margin:2rem}table{border-collapse:collapse}"
        "th,td{padding:.6rem;border:1px solid #ccc;text-align:left}pre{white-space:pre-wrap}</style>"
        "<h1>iGovManager capacity comparison</h1><p>" + html.escape(report["status"]) + "</p>"
        "<p>Short runs are diagnostics and cannot qualify a configuration. Latencies are p95 milliseconds.</p>"
        "<table><thead><tr><th>Run</th><th>Users</th><th>Reads</th><th>Writes</th>"
        "<th>Reports</th><th>Targets</th></tr></thead><tbody>" + table_rows + "</tbody></table>"
        "<details><summary>Configuration and resource details</summary><pre>"
        + html.escape(json.dumps(report, indent=2))
        + "</pre></details>"
    )
    print(json.dumps(report, indent=2))
    return report
