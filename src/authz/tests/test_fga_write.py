"""Grant and revoke writes are idempotent at the engine.

A tuple that already exists, or one that is already gone, must not turn a
grant or revoke into an engine error: consuming services re-apply the roles
they record, and any caller may retry.
"""

from contextlib import contextmanager

import pytest
from openfga_sdk.client.models.write_conflict_opts import (
    ClientWriteRequestOnDuplicateWrites,
    ClientWriteRequestOnMissingDeletes,
)

from authz.services import fga

REL = fga.Relationship(
    user="user:bob", relation="viewer", object="project:01ARZ3NDEKTSV4RRFFQ69G5FAV"
)


@pytest.fixture
def writes(monkeypatch):
    calls = []

    class FakeClient:
        def write(self, body, options=None):
            calls.append((body, options))

    @contextmanager
    def fake_client():
        yield FakeClient()

    monkeypatch.setattr(fga, "_client", fake_client)
    return calls


def _conflict(options):
    return options["conflict"]


def test_a_grant_ignores_a_tuple_that_already_exists(writes):
    fga.write_tuple(REL)

    (body, options) = writes[0]
    assert [(t.user, t.relation, t.object) for t in body.writes] == [
        (REL.user, REL.relation, REL.object)
    ]
    assert _conflict(options).on_duplicate_writes == ClientWriteRequestOnDuplicateWrites.IGNORE


def test_a_revoke_ignores_a_tuple_that_is_already_gone(writes):
    fga.delete_tuple(REL)

    (body, options) = writes[0]
    assert [(t.user, t.relation, t.object) for t in body.deletes] == [
        (REL.user, REL.relation, REL.object)
    ]
    assert _conflict(options).on_missing_deletes == ClientWriteRequestOnMissingDeletes.IGNORE
