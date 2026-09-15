"""Measurement stages and the fixed stress-recovery deadline."""

RECOVERY_SECONDS = 300


def workload_stages(mode, users, duration=None):
    if mode == "stress":
        return [(count, duration or 300) for count in (10, 25, 50, 75, 100, 150)] + [(50, RECOVERY_SECONDS)]
    return [(users, duration or {"smoke": 60, "load": 900, "soak": 7200}[mode])]
