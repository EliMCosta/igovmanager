"""Shared synthetic SCF Excel workbook builders for integration tests."""

from __future__ import annotations

from pathlib import Path

from openpyxl import Workbook


def build_scf_workbook(
    path: Path,
    *,
    version: str,
    controls: list[dict],
    risks: list[tuple[str, str, str, str]] = (
        ("Access Control", "R-AC-1", "Unauthorized access", "Access without authorization."),
    ),
    threats: list[tuple[str, str, str, str]] = (
        ("Natural Threat", "NT-1", "Extreme weather", "Severe weather disruption."),
    ),
) -> Path:
    """Create a minimal structurally valid official SCF Excel workbook."""
    wb = Workbook()
    ws_risks = wb.active
    ws_risks.title = "Risk Catalog"
    ws_risks.append(
        [
            "Risk Grouping",
            "Risk #",
            "Old Risk #",
            "Risk",
            "Risk Description",
            "NIST CSF Function",
            "Pre-Tax Income",
            "Total Assets",
            "Total Equity",
            "Total Revenue",
        ]
    )
    for group, code, title, desc in risks:
        ws_risks.append(
            [group, code, "", title, desc, "Protect", "Unknown", "Unknown", "Unknown", "Unknown"]
        )

    ws_threats = wb.create_sheet("Threat Catalog")
    ws_threats.append(
        [
            "Threat Grouping",
            "Threat #",
            "Threat",
            "Threat Description",
            "Pre-Tax Income",
            "Total Assets",
            "Total Equity",
            "Total Revenue",
        ]
    )
    for group, code, title, desc in threats:
        ws_threats.append([group, code, title, desc, "Unknown", "Unknown", "Unknown", "Unknown"])

    ws_scf = wb.create_sheet(f"SCF {version}")
    headers = [
        "SCF Domain",
        "SCF Control",
        "SCF #",
        "Secure Controls Framework (SCF) Control Description",
        "Conformity Validation Cadence",
        "Evidence Request List (ERL) #",
        "SCF Control Question",
        "Relative Control Weighting",
        "PPTDF Applicability",
        "NIST CSF Function Grouping",
        "Possible Solutions & Considerations - Micro-Small Business",
        "Possible Solutions & Considerations - Small Business",
        "Possible Solutions & Considerations - Medium Business",
        "Possible Solutions & Considerations - Large Business",
        "Possible Solutions & Considerations - Enterprise",
        "SCRM Focus - Tier 1 Strategic",
        "SCRM Focus - Tier 2 Operational",
        "SCRM Focus - Tier 3 Tactical",
        "SCR-CMM Level 0",
        "SCR-CMM Level 1",
        "SCR-CMM Level 2",
        "SCR-CMM Level 3",
        "SCR-CMM Level 4",
        "SCR-CMM Level 5",
        "SCF Community Derived",
        "SCF Profile Example",
        "ISO 27001\nInternational standard",
        "Minimum Security Requirements",
        "Risk Threat Summary",
        "Control Threat Summary",
        *(f"Risk\n{r[1]}" for r in risks),
        *(f"Threat\n{t[1]}" for t in threats),
        f"Errata {version}",
    ]
    ws_scf.append(headers)

    ws_ao = wb.create_sheet(f"Assessment Objectives {version}")
    ws_ao.append(
        [
            "SCF #",
            "SCF AO #",
            "SCF Assessment Objective",
            "Reciprocal Objectives",
            "Parameters",
            "Applicability",
            "Rigor",
            "Origins",
            "Notes",
            "Legacy Control",
            "CMMC L1",
            "NIST 800-53A",
            "NIST 800-171A",
            "NIST 800-171A R3",
            "NIST 800-172A",
        ]
    )

    for ctrl in controls:
        row = [
            ctrl.get("domain", "Governance"),
            ctrl["title"],
            ctrl["code"],
            ctrl["description"],
            ctrl.get("cadence", "Annual"),
            ctrl.get("erl", "ERL-01"),
            ctrl.get("question", "Is the control implemented?"),
            str(ctrl.get("weight", 5)),
            "People",
            "Govern",
            "Micro",
            "Small",
            "Medium",
            "Large",
            "Enterprise",
            "x",
            "",
            "",
            "L0",
            "L1",
            "L2",
            "L3",
            "L4",
            "L5",
            "SCF-C",
            "P-01",
            ctrl.get("iso_mapping", "A.5.1"),
            "",
            "\n".join(r[1] for r in risks),
            "\n".join(t[1] for t in threats),
            *(ctrl.get("risk_rating", "Likely") for _ in risks),
            *(ctrl.get("threat_rating", "Possible") for _ in threats),
            ctrl.get("errata", ""),
        ]
        ws_scf.append(row)
        for ao_code, ao_statement in ctrl.get(
            "objectives", [(f"{ctrl['code']}_A01", f"Verify {ctrl['code']}.")]
        ):
            ws_ao.append([ctrl["code"], ao_code, ao_statement] + [None] * 12)

    wb.save(path)
    wb.close()
    return path
