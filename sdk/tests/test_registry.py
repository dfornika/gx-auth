"""Tests for the registry client: request shapes, error mapping, list helper."""

from unittest.mock import patch

import gx_auth_sdk as authz
import httpx
import pytest
from gx_auth_sdk import registry
from openfga_sdk import ListObjectsResponse

_REQ = httpx.Request("GET", "http://test")

BODY = {
    "id": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
    "alias": "org.example.onehealth.avian-flu",
    "name": "Avian influenza",
    "root": "org.example",
    "parent": "01ARZ3NDEKTSV4RRFFQ69G5FAA",
    "state": "active",
    "effective_state": "active",
    "kind": "standard",
    "created_at": "2026-12-27T00:00:00Z",
}


@pytest.fixture
def http(sdk_config):
    with patch("gx_auth_sdk.registry.httpx.request") as mock:
        mock.return_value = httpx.Response(200, json=BODY, request=_REQ)
        yield mock


def _respond(http, status, body):
    http.return_value = httpx.Response(status, json=body, request=_REQ)


class TestCreateProject:
    def test_posts_a_sub_project(self, http):
        project = authz.create_project(
            "avian-flu", "Avian influenza", parent="org.example.onehealth"
        )

        args, kwargs = http.call_args
        assert args == ("POST", "http://gxauth-test:8000/api/registry/projects")
        assert kwargs["json"] == {
            "label": "avian-flu",
            "name": "Avian influenza",
            "reason": "",
            "parent": "org.example.onehealth",
        }
        assert kwargs["headers"]["Authorization"] == "Bearer test-key"
        assert project.id == BODY["id"]
        assert project.fga_object == f"project:{BODY['id']}"
        assert project.active

    def test_top_level_takes_a_root(self, http):
        authz.create_project("onehealth", "One Health", root="org.example")
        assert http.call_args.kwargs["json"]["root"] == "org.example"
        assert "parent" not in http.call_args.kwargs["json"]

    def test_needs_exactly_one_of_parent_and_root(self, http):
        with pytest.raises(ValueError):
            authz.create_project("x", "X")
        with pytest.raises(ValueError):
            authz.create_project("x", "X", parent="a.b.c", root="a.b")
        http.assert_not_called()

    def test_sends_on_behalf_of(self, http):
        authz.create_project("x", "X", parent="p", on_behalf_of="user:carol")
        assert http.call_args.kwargs["json"]["on_behalf_of"] == "user:carol"

    def test_rejects_a_malformed_on_behalf_of(self, http):
        with pytest.raises(ValueError):
            authz.create_project("x", "X", parent="p", on_behalf_of="group:lab#member")
        http.assert_not_called()


class TestGetProject:
    def test_gets_by_id_or_alias(self, http):
        authz.get_project("org.example.onehealth.avian-flu")
        args, kwargs = http.call_args
        assert args == (
            "GET",
            "http://gxauth-test:8000/api/registry/projects/org.example.onehealth.avian-flu",
        )
        assert kwargs["params"] == {}

    def test_strips_the_type_prefix(self, http):
        authz.get_project(f"project:{BODY['id']}")
        assert http.call_args.args[1].endswith(f"/projects/{BODY['id']}")

    def test_sends_on_behalf_of_as_a_query_parameter(self, http):
        authz.get_project("a.b.c", on_behalf_of="user:carol")
        assert http.call_args.kwargs["params"] == {"on_behalf_of": "user:carol"}

    @pytest.mark.parametrize("ref", ["", "a/b"])
    def test_rejects_a_bad_ref(self, http, ref):
        with pytest.raises(ValueError):
            authz.get_project(ref)
        http.assert_not_called()


class TestRequireActiveProject:
    def test_returns_an_active_project(self, http):
        assert authz.require_active_project(BODY["id"]).alias == BODY["alias"]

    @pytest.mark.parametrize("state", ["read_only", "closed"])
    def test_refuses_an_archived_one_even_by_inheritance(self, http, state):
        _respond(http, 200, BODY | {"effective_state": state})
        with pytest.raises(authz.ProjectNotActive) as info:
            authz.require_active_project(BODY["id"])
        assert info.value.project.effective_state == state


class TestErrors:
    @pytest.mark.parametrize(
        ("status", "error"),
        [
            (404, authz.ProjectNotFound),
            (403, authz.RegistryForbidden),
            (422, authz.RegistryRejected),
            (503, authz.RegistryUnavailable),
            (500, authz.RegistryUnavailable),
            (409, authz.RegistryError),
        ],
    )
    def test_status_codes_map_to_errors(self, http, status, error):
        _respond(http, status, {"detail": "nope"})
        with pytest.raises(error) as info:
            authz.get_project("a.b.c")
        assert info.value.status == status
        assert "nope" in str(info.value)

    def test_a_rejection_is_a_value_error(self, http):
        _respond(http, 422, {"detail": "taken"})
        with pytest.raises(ValueError):
            authz.create_project("x", "X", parent="p")

    def test_unreachable_is_unavailable(self, http):
        http.side_effect = httpx.ConnectError("refused")
        with pytest.raises(authz.RegistryUnavailable):
            authz.get_project("a.b.c")

    def test_non_json_error_body(self, http):
        http.return_value = httpx.Response(502, text="Bad gateway", request=_REQ)
        with pytest.raises(authz.RegistryUnavailable, match="Bad gateway"):
            authz.get_project("a.b.c")


class TestVisibleProjectIds:
    def test_lists_projects_and_strips_the_prefix(self, fake_fga):
        fake_fga.list_objects_response = ListObjectsResponse(objects=["project:A", "project:B"])

        assert authz.visible_project_ids("user:alice") == ["A", "B"]
        req = fake_fga._last_list_objects
        assert (req.relation, req.type) == ("can_view", "project")

    def test_other_relations(self, fake_fga):
        authz.visible_project_ids("user:alice", "can_create")
        assert fake_fga._last_list_objects.relation == "can_create"

    def test_truncation_raises(self, fake_fga, monkeypatch, sdk_config):
        import dataclasses

        import gx_auth_sdk.config as config_mod

        monkeypatch.setattr(
            config_mod, "_config", dataclasses.replace(sdk_config, fga_list_max_results=2)
        )
        fake_fga.list_objects_response = ListObjectsResponse(objects=["project:A", "project:B"])
        with pytest.raises(authz.ListTruncated):
            authz.visible_project_ids("user:alice")

    def test_rejects_a_malformed_subject(self, fake_fga):
        with pytest.raises(ValueError):
            authz.visible_project_ids("user:")


def test_registry_names_are_exported():
    for name in ("create_project", "get_project", "require_active_project", "visible_project_ids"):
        assert name in authz.__all__
    assert registry.Project is authz.Project
