from types import SimpleNamespace

import pytest
from django.core.exceptions import ValidationError

from work.task_query import compile_query


def test_task_query_parses_current_user_function():
    user = SimpleNamespace(get_username=lambda: "alice")

    condition, order, fields = compile_query("assignee = currentUser()", user)
    assert order == []
    assert fields == {"assignee"}
    assert ("assignee__username__exact", "alice") in condition.children

    in_condition, _, _ = compile_query("assignee IN (currentUser(), bob)", user)
    assert ("assignee__username__in", ["alice", "bob"]) in in_condition.children

    grouped_condition, _, _ = compile_query("(assignee = CURRENTUSER()) AND status = TODO", user)
    assert any(
        child == ("assignee__username__exact", "alice")
        or (hasattr(child, "children") and ("assignee__username__exact", "alice") in child.children)
        for child in grouped_condition.children
    )

    with pytest.raises(ValidationError):
        compile_query("assignee = currentUser(extra)", user)
