"""Helpers for tests and local fixtures that write tuples straight to the engine.

Not for services. In gx-auth's model, structural tuples (`parent`, project
flags) are written only by gx-auth, and role grants go through the audited
`grant` / `revoke`. These helpers bypass both, which is what a test fixture
wants and what production code must not do. They moved here from the top-level
package in 0.3.0.
"""

from __future__ import annotations

from openfga_sdk.client.models import ClientTuple, ClientWriteRequest

from . import client as _engine
from .ids import validate_object, validate_subject

__all__ = ["write_relationship", "delete_relationship"]


def write_relationship(user: str, relation: str, obj: str) -> None:
    validate_subject(user, "write_relationship() user")
    validate_object(obj, "write_relationship() object")
    req = ClientWriteRequest(writes=[ClientTuple(user=user, relation=relation, object=obj)])
    _engine._call("write", lambda: _engine._client().write(req))


def delete_relationship(user: str, relation: str, obj: str) -> None:
    validate_subject(user, "delete_relationship() user")
    validate_object(obj, "delete_relationship() object")
    req = ClientWriteRequest(deletes=[ClientTuple(user=user, relation=relation, object=obj)])
    _engine._call("delete", lambda: _engine._client().write(req))
