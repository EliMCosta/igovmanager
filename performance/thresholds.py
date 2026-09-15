LIMITS = {"read": 500, "write": 1000, "report": 5000}


REQUIRED_OPERATIONS = {
    "read/dashboard",
    "read/tasks",
    "read/projects",
    "read/gantt",
    "read/kanban",
    "read/services",
    "read/processes",
    "read/public/",
    "read/public/services/",
    "read/public/processes/",
    "write/comment",
    "report/contracts-csv",
}


def evaluate(rows, *, required=(), minimum_samples=1):
    failures = []
    observed = {row["name"]: row["requests"] for row in rows}
    for name in sorted(required):
        if observed.get(name, 0) < minimum_samples:
            failures.append(
                f"Insufficient observations for {name}: {observed.get(name, 0)}/{minimum_samples}"
            )
    for category, limit in LIMITS.items():
        entries = [r for r in rows if r["name"].startswith(category + "/")]
        if not entries:
            failures.append(f"No {category} observations")
        for row in entries:
            if row["failures"] / row["requests"] >= 0.001:
                failures.append(f"{row['name']} failure rate exceeds target")
            if row["p95_ms"] > limit:
                failures.append(f"{row['name']} p95 {row['p95_ms']} > {limit} ms")
    total = sum(r["requests"] for r in rows)
    errors = sum(r["failures"] for r in rows)
    if total == 0 or errors / total >= 0.001:
        failures.append(f"Unexpected failures: {errors}/{total}")
    return failures
