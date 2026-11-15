from compliance.templatetags.compliance_lifecycle import followup_summary
from governance.templatetags.igovmanager import same_page, term

DONE = {
    "owner": "assigned",
    "risks": "linked",
    "disposition": "decided",
    "actions": "clear",
    "verification": "verified",
    "verification_work": "idle",
    "response": "not_required",
}


def test_followup_summary_names_the_first_pending_obligation():
    assert followup_summary(DONE)["next"] is None
    assert followup_summary({**DONE, "risks": "pending", "actions": "pending"})["next"] == "risk_triage"
    assert followup_summary({**DONE, "verification": "awaiting"})["next"] == "verification"
    unowned = followup_summary({**DONE, "owner": "pending"})
    assert unowned["next"] == "finding_owner" and unowned["items"][0]["key"] == "finding_owner"
    keys = [row["key"] for row in followup_summary({**DONE, "response": "pending"})["items"]]
    assert keys[-1] == "external_response"
    assert "external_response" not in [row["key"] for row in followup_summary(DONE)["items"]]


def test_same_page_only_matches_in_page_jumps():
    assert same_page("#finding-risks", "/f/1/")
    assert same_page("/f/1/#finding-risks", "/f/1/")
    assert not same_page("/f/2/#finding-risks", "/f/1/")
    assert not same_page("/f/1/", "/f/1/")


def test_term_shows_plain_label_and_keeps_the_concept_in_the_tooltip():
    html = term("rasci")
    assert ">Responsibilities</button>" in html and "RASCI matrix" in html
    assert term("rasci", plain_text=True) == "Responsibilities"
    assert term("UNKNOWN") == "UNKNOWN"
