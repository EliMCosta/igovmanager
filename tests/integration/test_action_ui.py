from __future__ import annotations

from tests.support.action_ui import action_pages as _fixture_action_pages
from tests.support.paths import REPO_ROOT as REPO_ROOT

action_pages = _fixture_action_pages


def test_action_templates_preserve_semantics(action_pages):
    assert 'aria-label="Edit incompatibility between Requester and Approver"' in action_pages["rules"]
    assert ">Remove</button>" in action_pages["rules"]
    assert 'aria-label="Open external evidence: External audit report"' in action_pages["evidence"]
    assert (
        'aria-label="Mark as read: Infrastructure contract nearing expiration"'
        in action_pages["notifications"]
    )
    assert "data-secondary-action" in action_pages["task"]
    assert "data-secondary-action" not in action_pages["readonly"]
    assert 'name="justification" required' in action_pages["task"]
    assert "/block/" in action_pages["task"] and "/cancel/" in action_pages["task"]
