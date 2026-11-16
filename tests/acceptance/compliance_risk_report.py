"""Build the illustrated evidence index without changing the source report."""

import hashlib
import html
import json
from pathlib import Path


def build(output: Path):
    results = json.loads((output / "results.json").read_text())

    def escape(value):
        return html.escape(str(value))

    lines = [
        "# Compliance and risk — improvement verification",
        "",
        "Isolated PostgreSQL run per browser. Simulated external integrations; real login, separate sessions per person. The original report remains preserved.",
        "",
    ]
    blocks = [
        '<!doctype html><html lang="en"><meta charset="utf-8"><title>Compliance and risk — evidence</title><style>body{font:16px system-ui;color:#17212e;max-width:1100px;margin:32px auto;padding:0 20px}figure{margin:20px 0}img{max-width:100%;border:1px solid #bbb}summary{cursor:pointer;font-weight:600}details{padding:14px;border:1px solid #ccc;margin:12px 0}pre{white-space:pre-wrap;overflow-wrap:anywhere}td,th{padding:8px;text-align:left;border:1px solid #ccc}table{border-collapse:collapse;width:100%}a{color:#1456ac}</style><h1>Compliance and risk — improvement verification</h1><p>Real login and separate sessions. Disposable PostgreSQL and Mailpit per browser. Decisions, samples and filing references are fictitious. The source report was preserved. Times ending in Z are UTC; business dates use America/Sao_Paulo.</p>'
    ]
    blocks.append(
        "<p>The risk guidance uses the same effective authorization rule as the gate. A rejected transition preserves the form; regularization requires explicit links in an editable revision and a deliberation where applicable. Portuguese and Spanish translations were verified in the regression tests.</p>"
    )
    for filename in [
        "regressions-postgresql.log",
        "regressions-sqlite.log",
        "verification-summary.json",
        "stack-verification.log",
        "deployment-health.json",
        "original-preservation.json",
        "deployment.log",
        "stack-browser.png",
        "code-hashes.json",
        "attempts.json",
        "webkit-download-probe.json",
        "additional-observation.json",
    ]:
        if (output / filename).exists():
            blocks.append(f'<p><a href="{filename}">{filename}</a></p>')
            lines.append(f"[{filename}]({filename})")
    if (output / "additional-observation.json").exists():
        note = "Additional observation: an earlier attempt received HTTP 500 / OperationalError when submitting a procedure. Its cause and an independent reproduction were not confirmed; no product fix was made for it. additional-observation.json points to the original screenshot, request ID, log and trace."
        blocks.append(f"<p>{escape(note)}</p>")
        lines.extend([note, ""])
        observation = json.loads((output / "additional-observation.json").read_text())
        src = observation["evidence"]["screenshot"]
        blocks.append(
            f'<details><summary>HTTP 500 observed in an earlier attempt</summary><pre>{escape(json.dumps(observation, ensure_ascii=False, indent=2))}</pre><img loading="lazy" src="{escape(src)}" alt="HTTP 500 when submitting the procedure"></details>'
        )
        lines.extend([f"![HTTP 500 observation]({src})", ""])
    matrix = [
        (
            "OBS-01; form preserved; rejected save writes nothing",
            "Journey: new and existing risk rejections; PostgreSQL regressions",
        ),
        (
            "Missing / unapproved planning; valid regularization",
            "Journey: new revision, links, independent deliberations, new baseline",
        ),
        (
            "Outside window / expired urgency / requirements / direct, planned-risk and update links",
            "PostgreSQL regressions: test_pdca_authorization and test_risk_planning_guidance; not browser evidence",
        ),
        (
            "PDF required; decision invalidated after the treatment changes",
            "Journey: rejection without PDF, rejected execution, new decision and mitigation",
        ),
        (
            "Expired evidence; failed test without risk; withdrawal; return; duplicate campaign",
            "Main journey through the interface",
        ),
        (
            "Cancellation and temporary exception with independent decision",
            "Complementary browser tests and API-specific proofs — appendix",
        ),
        (
            "Roles, unit, incompatible login and independent review",
            "Main and complementary journeys; visibility regressions",
        ),
        (
            "Control correction and independent confirmation; separate residual; close with justification",
            "SSDP/TDA-06 journey and persisted history",
        ),
        (
            "Administrative closure separate from actions",
            "External audit journey; action completed after closure",
        ),
        (
            "Jobs, Mailpit, PDF/CSV, versions and audit",
            "persisted.json, mailpit.json, downloads and SHA256SUMS",
        ),
        ("Keyboard, focus, axe and 390 px", "accessibility.json and screenshots — limitations stated below"),
    ]
    blocks.append(
        "<h2>Coverage matrix</h2><table><tr><th>Requirement</th><th>Evidence / scope</th></tr>"
        + "".join(f"<tr><td>{escape(a)}</td><td>{escape(b)}</td></tr>" for a, b in matrix)
        + "</table>"
    )
    lines.extend(
        ["| Requirement | Evidence / scope |", "|---|---|", *[f"| {a} | {b} |" for a, b in matrix], ""]
    )
    for result in results:
        browser = result["browser"]
        folder = output / browser
        blocks.append(f"<h2>{escape(browser)}: {escape(result['status'])}</h2>")
        lines.extend([f"## {browser}: {result['status']}", ""])
        if browser == "webkit":
            note = "In the isolated Linux WebKit runtime, CSV attachments may open in the page without a download event. Capturing the text through the protocol may strip the leading UTF-8 BOM. The script keeps the navigation response in inline-exports and separately records an authenticated GET of the same URL as proof of the original bytes' integrity. browser-exports.jsonl distinguishes the UI observation from the HTTP proof; persisted hashes are checked against the originals. The inline rendering was reproduced outside the application and did not require a product change."
            blocks.append(f"<p>{escape(note)}</p>")
            lines.extend([note, ""])
        if result.get("error"):
            blocks.append(f"<p>{escape(result['error'])}</p>")
            lines.append(result["error"])
        steps = json.loads((folder / "steps.json").read_text()) if (folder / "steps.json").exists() else []
        complementary = folder / "exceptions/steps.jsonl"
        captures = len(complementary.read_text().splitlines()) if complementary.exists() else 0
        persisted_file = folder / "persisted.json"
        if persisted_file.exists():
            persisted = json.loads(persisted_file.read_text())
            summary = (
                f"{len(steps)} illustrated journey steps and {captures} complementary captures. "
                f"Risk: {persisted['risk']['status']}, residual {persisted['risk']['residual']}. "
                f"Planning authorized: {persisted['planning_authorized']}. "
                f"{len(persisted['jobs'])} jobs completed; "
                f"{len(persisted['verified_downloads'])} downloads checked against the persisted hashes. "
                f"Audit chain: {persisted['audit']['status']}."
            )
            blocks.append(f"<p>{escape(summary)}</p>")
            lines.extend([summary, ""])
        axe = (
            json.loads((folder / "accessibility.json").read_text())
            if (folder / "accessibility.json").exists()
            else []
        )
        for scan in axe:
            summary = f"{scan['screen']}: {len(scan['violations'])} automatic violations; {scan['passes']} rules passed."
            blocks.append(f"<p>{escape(summary)}</p>")
            lines.append(summary)
        blocks.append(
            "<p>Tab and Shift+Tab checked visible focus over a sequence of eight elements. The automatic analysis does not certify full accessibility. The 390 px screenshots check the identified flows and do not replace a full manual audit.</p>"
        )
        for step in steps:
            if step.get("kind") == "API preparation":
                continue
            prefix = f"{browser}/"
            title = f"{step['number']}. {step['title']}"
            metadata = {k: v for k, v in step.items() if k not in {"image", "number", "title"}}
            blocks.append(
                f'<details><summary>{escape(title)}</summary><pre>{escape(json.dumps(metadata, ensure_ascii=False, indent=2))}</pre><figure><a href="{prefix + step["image"]}"><img loading="lazy" alt="{escape(title)}" src="{prefix + step["image"]}"></a></figure></details>'
            )
            lines.extend(
                [
                    f"### {title}",
                    "",
                    f"Actor: {step.get('actor')} · role: {step.get('role')} · {step.get('time')}",
                    f"URL: {step.get('url')}",
                    "",
                    str(step.get("description", "")),
                    "",
                    f"Expected: {step.get('expected', '')}",
                    f"Observed: {step.get('observed', '')}",
                    f"Persistence: {json.dumps(step.get('persistence'), ensure_ascii=False)}",
                    "",
                    f"![{title}]({prefix + step['image']})",
                    "",
                ]
            )
        blocks.append("<h3>Appendix: preparation, complementary exceptions and persistence</h3>")
        lines.extend(["### Appendix: preparation, complementary exceptions and persistence", ""])
        for step in steps:
            if step.get("kind") == "API preparation":
                blocks.append(
                    f'<details><summary>{escape(step["title"])}</summary><pre>{escape(json.dumps(step, ensure_ascii=False, indent=2))}</pre><img loading="lazy" src="{browser}/{step["image"]}" alt="Context of the identified preparation"></details>'
                )
                lines.extend(
                    [
                        f"#### {step['title']} — API preparation",
                        "",
                        "```json",
                        json.dumps(step, ensure_ascii=False, indent=2),
                        "```",
                        "",
                        f"![Preparation context]({browser}/{step['image']})",
                        "",
                    ]
                )
        for name in [
            "prepare.log",
            "preparation-correction.json",
            "setup.json",
            "exceptions.log",
            "persisted.json",
            "mailpit.json",
            "web.log",
            "worker.log",
            "database.log",
            "browser.log",
            "browser-exports.jsonl",
            "server-errors.jsonl",
            "accessibility.json",
            "exports.json",
            "source-history.json",
            "engine.log",
        ]:
            if (folder / name).exists():
                blocks.append(f'<p><a href="{browser}/{name}">{escape(name)}</a></p>')
                lines.append(f"[{name}]({browser}/{name})")
        exception_file = folder / "exceptions/steps.jsonl"
        if exception_file.exists():
            for raw in exception_file.read_text().splitlines():
                step = json.loads(raw)
                src = f"{browser}/exceptions/{step['image']}"
                blocks.append(
                    f'<details><summary>{escape(step["title"])} — {escape(step.get("kind", ""))}</summary><pre>{escape(json.dumps(step, ensure_ascii=False, indent=2))}</pre><img loading="lazy" src="{src}" alt="Context of the complementary proof"></details>'
                )
                lines.extend(
                    [
                        f"#### {step['title']} — {step.get('kind', '')}",
                        "",
                        "```json",
                        json.dumps(step, ensure_ascii=False, indent=2),
                        "```",
                        "",
                        f"![Complementary proof context]({src})",
                        "",
                    ]
                )
        for file in sorted([*(folder / "downloads").glob("*"), *(folder / "inline-exports").glob("*")]):
            if file.is_file():
                relative = file.relative_to(output).as_posix()
                blocks.append(f'<p><a href="{relative}">{escape(relative)}</a></p>')
                lines.append(f"[{relative}]({relative})")
    blocks.append(
        '<h2>Integrity and reproduction</h2><p><a href="SHA256SUMS">SHA-256 manifest</a>. Run <code>.venv/bin/python -m tests.acceptance.compliance_risk --browser all</code> with the healthy acceptance stack, Chromium and Firefox installed, and the Playwright 1.62.1 image for WebKit. <a href="../">Earlier technical attempts</a> stay in the parent directory, outside the approved journey.</p></html>'
    )
    (output / "index.html").write_text("\n".join(blocks))
    lines.extend(
        [
            "",
            "## Integrity and reproduction",
            "",
            "[SHA-256 manifest](SHA256SUMS). Earlier technical attempts remain in the parent directory and are identified in attempts.json.",
            "",
            "Run `.venv/bin/python -m tests.acceptance.compliance_risk --browser all` with the healthy acceptance stack and the browsers described in docs/development/acceptance.md.",
            "",
            "Tab and Shift+Tab checked visible focus over a sequence of eight elements. The automatic checks and 390 px screenshots cover the identified screens only; they do not certify full accessibility.",
        ]
    )
    (output / "report.md").write_text("\n".join(lines))
    manifest = []
    for file in sorted(output.rglob("*")):
        if (
            file.is_file()
            and file.name not in {"SHA256SUMS", "source.dump"}
            and "media" not in file.relative_to(output).parts
        ):
            manifest.append(
                f"{hashlib.sha256(file.read_bytes()).hexdigest()}  {file.relative_to(output).as_posix()}"
            )
    (output / "SHA256SUMS").write_text("\n".join(manifest) + "\n")
