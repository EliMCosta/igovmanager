import json
import subprocess
from pathlib import Path

import pytest
from django.urls import reverse

from core.models import Role
from governance.models import InstitutionalPage, Publication
from governance.services.publication import approve, prepare_draft, submit_for_review


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_publication_readers_keep_the_approved_title_in_the_browser(client, user_factory, live_server):
    editor = user_factory(role=Role.EDITOR)
    publisher = user_factory(role=Role.PUBLISHER)
    reader = user_factory(role=Role.VIEWER)
    source = InstitutionalPage.objects.create(
        title="Approved organizational page", slug="browser-publication", body="Approved public content"
    )
    publication = prepare_draft(source, editor)
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    prepare_draft(source, editor)
    client.force_login(editor)
    editor_session = client.session.session_key
    # Keep independent browser identities without invalidating the editor's session.
    reader_client = type(client)()
    reader_client.force_login(reader)
    artifacts = Path("artifacts/codebase-fixes-2026-10-22/browser").resolve()
    artifacts.mkdir(parents=True, exist_ok=True)
    private_title = "Private editorial title awaiting approval"
    result = subprocess.run(
        ["node", "tests/acceptance/publication.browser.cjs"],
        input=json.dumps(
            {
                "base": live_server.url,
                "editorSession": editor_session,
                "readerSession": reader_client.session.session_key,
                "detail": reverse("management:publication-detail", args=[publication.pk]),
                "list": reverse("management:publication-list") + "?scope_content=institutional",
                "approvedTitle": source.title,
                "privateTitle": private_title,
                "artifacts": str(artifacts),
            }
        ),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert Publication.objects.get(pk=publication.pk).title == private_title
    assert publication.snapshots.get().title == source.title
