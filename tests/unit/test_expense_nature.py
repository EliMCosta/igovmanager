from types import SimpleNamespace

import pytest
from django.core.exceptions import ValidationError

from governance.expense_nature import class_for, normalize_expense_nature


def test_expense_nature_normalizes_codes_and_longest_prefix_sets_the_class():
    assert normalize_expense_nature("33904006") == "3.3.90.40.06"
    assert normalize_expense_nature(" 4 ") == "4"
    assert normalize_expense_nature("3.3.90.40") == "3.3.90.40"
    with pytest.raises(ValidationError):
        normalize_expense_nature("Material permanente")
    classes = [SimpleNamespace(match_prefix=prefix) for prefix in ("3", "4", "4.5")]
    assert class_for("4.5.90.66", classes).match_prefix == "4.5"
    assert class_for("4.4.90.52", classes).match_prefix == "4"
    assert class_for("3", classes).match_prefix == "3"
    assert class_for("Material permanente", classes) is None
    assert class_for("44905240", classes).match_prefix == "4"
    with pytest.raises(ValidationError):
        normalize_expense_nature("²")
