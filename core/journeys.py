"""Task-oriented guidance; navigation and domain services retain all access/state decisions."""

from dataclasses import dataclass

from django.urls import reverse
from django.utils.translation import gettext_lazy as _


@dataclass(frozen=True)
class Journey:
    title: str
    purpose: str
    steps: tuple[str, ...]
    terms: tuple[tuple[str, str], ...] = ()


JOURNEYS = {
    "work": Journey(
        _("Receive, perform and follow work"),
        _("Use your tasks for execution, followed tasks for observation and managed tasks for coordination."),
        (
            _("Open the task and check its owner, source, unit and due date."),
            _("Resolve the displayed prerequisites, checklist and required fields before finishing."),
            _("If another person must act, follow the source record and its next responsible person."),
        ),
    ),
    "planning": Journey(
        _("Find the right plan and revision"),
        _(
            "The cycle organizes planning. The plan holds its content; each revision has its own approval history."
        ),
        (
            _("Choose the approved version to consult commitments, or the draft to prepare changes."),
            _("Follow preparation, diagnosis, needs, plan and monitoring in the selected revision."),
            _("Resolve the pending items before submitting. Approval makes the new revision current."),
        ),
        (
            (
                _("Revision"),
                _("A version of plan content. A draft does not replace approved commitments until approval."),
            ),
        ),
    ),
    "governance": Journey(
        _("Prepare and follow institutional decisions"),
        _(
            "Guiding documents define direction; decisions and supervision record institutional responsibilities."
        ),
        (
            _("Consult the current direction and the body responsible for the subject."),
            _("Prepare the document or proposal with its evidence and required participants."),
            _(
                "Follow the responsible decision maker and the recorded outcome; keep previous versions as history."
            ),
        ),
    ),
    "risk": Journey(
        _("Assess, treat and follow risks"),
        _("Technical assessment, treatment execution and institutional acceptance are separate steps."),
        (
            _("Identify the event, cause, impact and responsible person before choosing treatment."),
            _("Check the next action and obtain any required external decision before executing treatment."),
            _(
                "Record evidence and reassess residual exposure. A protocol alone is not an acceptance decision."
            ),
        ),
    ),
    "compliance": Journey(
        _("Prepare controls and assess compliance"),
        _(
            "Prepare the program and baseline first; campaigns distribute assessments to executors and reviewers."
        ),
        (
            _("Select the program, control baseline and assessment period."),
            _("Record the technical result, test and evidence, then submit to the assigned reviewer."),
            _("Resolve returns and track findings, exceptions or risk treatment through their own records."),
        ),
        (
            (
                _("Baseline"),
                _("The approved set of controls and procedures used as the reference for assessments."),
            ),
            (_("Campaign"), _("An organized assessment round with scope, dates and responsible people.")),
        ),
    ),
    "contracts": Journey(
        _("Follow contractual delivery and acceptance"),
        _(
            "The contract identifies the agreement; instruments change its terms; obligations describe what must be delivered."
        ),
        (
            _("Check the contract, current instruments, obligations and responsible people."),
            _("Record execution monitoring or measurement for the relevant delivery and period."),
            _(
                "Send for independent review or acceptance. Record financial events separately with the authorized finance role."
            ),
        ),
        (
            (
                _("Instrument"),
                _("A formal contractual document that establishes or changes terms, dates or values."),
            ),
            (
                _("Measurement"),
                _("The record of delivered quantities or results used to verify contractual execution."),
            ),
        ),
    ),
    "finance": Journey(
        _("Follow spending from appropriation to payment"),
        _("Budget planning, financial execution and payment require their respective permissions."),
        (
            _("Check the fiscal year, appropriation, available credit and any linked plan budget item."),
            _(
                "Open the contract for its financial entries; use standalone entries for expenses without a contract."
            ),
            _(
                "Follow commitment, recognized obligation and payment in order. Correct records through the supported reversal flow."
            ),
        ),
    ),
    "projects": Journey(
        _("Choose the project view for your work"),
        _(
            "The project approach determines the available views; changing views does not change that approach."
        ),
        (
            _(
                "Use the overview for goals and responsibilities, and the task list or board for daily execution."
            ),
            _("Use Gantt for dates and dependencies, or backlog and sprints for iterative planning."),
            _(
                "Review the impact before applying changes. Team, workflow rules and history remain in project management."
            ),
        ),
    ),
    "catalogs": Journey(
        _("Understand services and their dependencies"),
        _("Catalog records describe elements; architecture and topology explain relationships and impact."),
        (
            _("Open the element to check its owner, unit, lifecycle and related records."),
            _("Use the diagram for relationships and the inventory or matrix for a textual view."),
            _("Check both endpoints and the impact before changing a dependency."),
        ),
    ),
    "processes": Journey(
        _("Distinguish process design from execution"),
        _(
            "A process defines the flow; an instance records an execution; a routine creates recurring occurrences."
        ),
        (
            _("Consult the process, required input and roles before starting an execution."),
            _("Open the instance or occurrence to find its current step and responsible person."),
            _("Perform the task at its source when completion is controlled by the process."),
        ),
    ),
    "operations": Journey(
        _("Prepare, approve and execute operational work"),
        _(
            "Service results, changes, continuity exercises and releases keep their own approval and execution records."
        ),
        (
            _("Check the affected service, dependencies, evidence and execution prerequisites."),
            _("Prepare the record and follow the assigned approval before execution."),
            _("Record the actual result, then follow monitoring, recovery or closure at the source."),
        ),
    ),
    "publication": Journey(
        _("Take approved content to the public portal"),
        _("The internal source, editorial draft and public version are distinct records."),
        (
            _("Correct the source with the responsible team, then prepare or refresh its editorial draft."),
            _(
                "Check the public preview and send it for independent review; resolve any return before resubmitting."
            ),
            _("After approval, open the public version. Earlier publications remain in history."),
        ),
    ),
    "files": Journey(
        _("Import records or obtain a usable report"),
        _("A queued request is not a completed file. Follow processing through to its final result."),
        (
            _("For imports, use the template and resolve validation errors before confirmation."),
            _("For exports, choose the resource filters, scope and format, then follow the queued request."),
            _("Download when available. If the file expires, generate another with current permissions."),
        ),
    ),
    "administration": Journey(
        _("Configure access and application dependencies"),
        _("Modules control availability; roles define actions; unit assignments limit their scope."),
        (
            _("Choose the configuration objective: modules, people, roles, units, calendar or integrations."),
            _("Check the current assignment and segregation rules before changing access."),
            _(
                "Verify the result with the affected profile. Keep integration credentials in their protected settings."
            ),
        ),
    ),
}

ITEM_JOURNEYS = {
    **dict.fromkeys(("tasks", "notifications"), "work"),
    **dict.fromkeys(("planning", "planning-value", "management-overview"), "planning"),
    **dict.fromkeys(("guiding_documents", "decisions", "organization", "governance-overview"), "governance"),
    "risks": "risk",
    "grc-overview": "compliance",
    **dict.fromkeys(
        (
            "contracts",
            "suppliers",
            "supplier-performance",
            "contract-reviews",
            "acquisition-items",
            "acquisition-catalogs",
        ),
        "contracts",
    ),
    "finance": "finance",
    **dict.fromkeys(("projects", "portfolio-overview"), "projects"),
    **dict.fromkeys(
        ("architecture", "topology", "services", "products", "applications", "configuration-items"),
        "catalogs",
    ),
    "processes": "processes",
    **dict.fromkeys(("service-management", "indicators", "changes", "continuity", "releases"), "operations"),
    **dict.fromkeys(("publications", "pages", "transparency-overview"), "publication"),
    **dict.fromkeys(("imports", "exports", "jobs", "operation-overview"), "files"),
}

# Read destinations only: the destination itself exposes the actions the person may perform.
INTENTS = (
    (
        "tasks",
        _("My work and pending items"),
        _("Perform tasks; finish checklist; follow work; waiting for another person"),
    ),
    (
        "planning",
        _("Approved plans and drafts"),
        _("Find revision; prepare IT plan; PDTI; monitor commitments"),
    ),
    (
        "decisions",
        _("Decisions and responsible bodies"),
        _("Prepare proposal; follow deliberation; supervision"),
    ),
    (
        "risks",
        _("Risk assessment and treatment"),
        _("Treat risk; obtain external decision; residual exposure"),
    ),
    (
        "compliance-assessments",
        _("Assessments and independent review"),
        _("Execute assessment; review evidence; correct return"),
    ),
    (
        "compliance-programs",
        _("Programs, baselines and campaigns"),
        _("Prepare compliance; select controls; distribute assessments"),
    ),
    (
        "contracts",
        _("Deliveries, contracts and acceptance"),
        _("Record delivery; measure execution; accept work; renew contract"),
    ),
    (
        "finance",
        _("Budget and financial execution"),
        _("Appropriation; commitment; recognized obligation; payment; reversal"),
    ),
    (
        "projects",
        _("Projects, schedule and team"),
        _("Gantt; Scrum; backlog; sprint; project tasks; dependencies"),
    ),
    ("processes", _("Processes and executions"), _("BPMN; process instance; routine; recurring occurrence")),
    ("topology", _("Dependencies and impact"), _("Service graph; architecture; textual inventory; matrix")),
    ("changes", _("Changes and execution prerequisites"), _("Approve change; assess impact; execute change")),
    ("continuity", _("Continuity and recovery"), _("Recovery plan; exercise; recovery evidence")),
    (
        "releases",
        _("Releases and deployment records"),
        _("Prepare release; approval; execution; prerequisites"),
    ),
    (
        "publications",
        _("Editorial review and public content"),
        _("Prepare publication; update draft; correct source; publish on portal"),
    ),
    ("exports", _("Reports and generated files"), _("Download report; export CSV; PDF; XLSX; expired file")),
    ("jobs", _("Processing and failures"), _("Queued; processing; retry job; completed; failed")),
    (
        "settings-overview",
        _("People, access and configuration"),
        _("Modules; permissions; roles; units; integrations; calendar"),
    ),
)


def guidance(navigation):
    item = navigation.get("item", "")
    local_item = navigation.get("local_item", "")
    key = (
        "administration"
        if navigation.get("section") == "settings"
        else (ITEM_JOURNEYS.get(local_item) or ITEM_JOURNEYS.get(item))
    )
    if item.startswith("compliance") or local_item.startswith("compliance"):
        key = "compliance"
    journey = JOURNEYS.get(key)
    return {"journey": journey, "anchor": navigation.get("help_anchor") or "#index"} if journey else None


def shortcuts(*, destinations, section=None):
    from .navigation import ITEMS

    # Reuse the final palette, including parent-area, configuration and module gates.
    authorized = {entry.get("url") for entry in destinations}
    result = []
    for key, label, terms in INTENTS:
        item = ITEMS[key]
        if section is not None and item.section != section:
            continue
        url = reverse(item.url_name)
        if url in authorized:
            result.append({"label": label, "url": url, "description": terms, "icon": item.icon})
    return result


def search_terms():
    from .navigation import ITEMS

    return {reverse(ITEMS[key].url_name): f"{label}; {terms}" for key, label, terms in INTENTS}
