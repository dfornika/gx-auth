import io

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from accounts.models import APIKey, User
from authz.models import GrantAudit

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def store_exists(monkeypatch):
    """The engine knows the store, unless a test says otherwise."""
    from accounts.management.commands import service_setup

    monkeypatch.setattr(service_setup, "_store_exists", lambda store_id: True)
    return monkeypatch


def run(*args):
    out, err = io.StringIO(), io.StringIO()
    call_command("service_setup", *args, stdout=out, stderr=err)
    return out.getvalue(), err.getvalue()


def _env(out):
    return dict(
        line.split("=", 1) for line in out.splitlines() if line and not line.startswith("#")
    )


def test_prints_the_lines_a_service_needs(fake_fga, settings):
    settings.FGA_API_TOKEN = "dev-key"

    out, err = run("sds-svc", "--sub", "sds-svc")

    env = _env(out)
    assert env["FGA_STORE_ID"] == settings.FGA_STORE_ID
    assert env["FGA_API_TOKEN"] == "dev-key"
    key = APIKey.objects.get(user__username="sds-svc")
    assert key.verify(env["GXAUTH_API_KEY"])
    assert "has model" in err, "progress goes to stderr, so stdout can be redirected to a file"


def test_makes_the_service_a_delegate(fake_fga):
    run("sds-svc", "--sub", "sds-svc")

    assert ("user:sds-svc", "delegate", "platform:gx") in fake_fga.writes
    assert GrantAudit.objects.get().status == GrantAudit.Status.APPLIED


def test_running_again_mints_a_new_key_and_keeps_the_user(fake_fga):
    first, _ = run("sds-svc", "--sub", "sds-svc")
    second, _ = run("sds-svc")  # --sub only matters the first time

    assert _env(first)["GXAUTH_API_KEY"] != _env(second)["GXAUTH_API_KEY"]
    assert User.objects.filter(username="sds-svc").count() == 1
    assert APIKey.objects.filter(user__username="sds-svc").count() == 2


def test_refuses_without_a_store_id(fake_fga, settings):
    settings.FGA_STORE_ID = ""

    with pytest.raises(CommandError, match="not FGA_MODEL_ID"):
        run("sds-svc", "--sub", "sds-svc")
    assert not User.objects.filter(username="sds-svc").exists()


def test_refuses_when_the_engine_has_no_model_for_the_store(fake_fga, monkeypatch):
    from authz.services import fga

    def no_model():
        raise RuntimeError(
            "HTTP 400 No authorization models found (latest_authorization_model_not_found)"
        )

    monkeypatch.setattr(fga, "read_model", no_model)

    with pytest.raises(CommandError, match="not a project id"):
        run("sds-svc", "--sub", "sds-svc")
    assert not APIKey.objects.exists(), "nothing is minted for a store that cannot answer"


def test_names_the_project_when_its_id_was_used_as_the_store_id(fake_fga, settings):
    from registry import services

    root = services.create_root("dev.gx")
    project, _audit = services.create_project("onehealth", "One Health", root=root)
    settings.FGA_STORE_ID = project.pk

    with pytest.raises(CommandError, match="id of project dev.gx.onehealth"):
        run("sds-svc", "--sub", "sds-svc")


def test_refuses_a_store_the_engine_does_not_know(fake_fga, monkeypatch):
    from accounts.management.commands import service_setup

    monkeypatch.setattr(service_setup, "_store_exists", lambda store_id: False)

    with pytest.raises(CommandError, match="has no store"):
        run("sds-svc", "--sub", "sds-svc")
