"""The compiled model holds the contract services code against.

Services rely on these type and relation names; a change here is a change to
every consumer, so it should be deliberate. The model's behaviour is tested
by `src/fga/model.tests.yaml`.
"""

import json
from pathlib import Path

MODEL = json.loads((Path(__file__).resolve().parents[2] / "fga" / "model.json").read_text())
TYPES = {t["type"]: t for t in MODEL["type_definitions"]}


def test_types_are_the_contract():
    assert set(TYPES) == {"user", "platform", "group", "project"}


def test_project_relations():
    assert set(TYPES["project"]["relations"]) == {
        "platform",
        "parent",
        "read_only",
        "closed",
        "admin",
        "member",
        "viewer",
        "can_view",
        "can_create",
        "can_edit",
        "can_delete",
        "can_administer",
    }


def test_roles_accept_users_and_group_members():
    meta = TYPES["project"]["metadata"]["relations"]
    for role in ("admin", "member", "viewer"):
        allowed = {
            (t["type"], t.get("relation")) for t in meta[role]["directly_related_user_types"]
        }
        assert allowed == {("user", None), ("group", "member")}, role


def test_archive_flags_take_only_the_wildcard():
    meta = TYPES["project"]["metadata"]["relations"]
    for flag in ("read_only", "closed"):
        assert meta[flag]["directly_related_user_types"] == [{"type": "user", "wildcard": {}}]
