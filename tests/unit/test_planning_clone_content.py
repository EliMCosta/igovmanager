from governance.services.planning import _same_content


def test_cloned_definitions_match_without_their_renewed_ids_and_differ_on_content():
    original = {
        "needs": [{"id": "1", "inventory_id": "9", "description": "Portal"}],
        "alternatives": [{"id": "a", "title": "Reuse"}, {"id": "b", "title": "Build"}],
        "solution": {"option_id": "a", "title": "Reuse"},
    }
    clone = {
        "needs": [{"id": "2", "inventory_id": "8", "description": "Portal"}],
        "alternatives": [{"id": "d", "title": "Build"}, {"id": "c", "title": "Reuse"}],
        "solution": {"option_id": "c", "title": "Reuse"},
    }

    assert _same_content(original, clone)
    clone["needs"][0]["description"] = "Portal and app"
    assert not _same_content(original, clone)
