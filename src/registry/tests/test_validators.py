import pytest
from django.core.exceptions import ValidationError

from registry.ids import new_project_id
from registry.validators import (
    child_alias,
    is_label_prefix,
    validate_alias,
    validate_label,
    validate_root_name,
)


@pytest.mark.parametrize("label", ["a", "onehealth", "avian-flu", "x1", "a" * 63, "0"])
def test_valid_labels(label):
    assert validate_label(label) == label


@pytest.mark.parametrize(
    "label", ["", "A", "-flu", "flu-", "avian_flu", "a.b", "a b", "é", "a" * 64]
)
def test_invalid_labels(label):
    with pytest.raises(ValidationError):
        validate_label(label)


def test_alias_is_dot_joined_labels():
    assert validate_alias("org.example.onehealth") == "org.example.onehealth"
    for bad in ("org..example", ".org", "org.", "Org.example", ""):
        with pytest.raises(ValidationError):
            validate_alias(bad)


def test_alias_length_limit():
    long = ".".join(["a" * 63] * 4)  # 255 characters
    with pytest.raises(ValidationError):
        validate_alias(long)


def test_root_needs_two_labels():
    assert validate_root_name("org.example") == "org.example"
    with pytest.raises(ValidationError):
        validate_root_name("example")


def test_child_alias_adds_one_label():
    assert child_alias("org.example", "onehealth") == "org.example.onehealth"
    with pytest.raises(ValidationError):
        child_alias("org.example", "one.health")


def test_label_prefix_is_by_whole_labels():
    assert is_label_prefix("org.ex", "org.ex")
    assert is_label_prefix("org.ex", "org.ex.a")
    assert not is_label_prefix("org.ex", "org.example")


def test_project_ids_are_ulids():
    ids = {new_project_id() for _ in range(200)}
    assert len(ids) == 200
    for i in ids:
        assert len(i) == 26
        assert set(i) <= set("0123456789ABCDEFGHJKMNPQRSTVWXYZ")
    a = new_project_id()
    b = new_project_id()
    assert a[:10] <= b[:10]  # the time part sorts
