"""The engine's preshared key reaches every client the wrapper builds."""

import pytest
from django.core.management import call_command

from accounts.management.commands import fga_bootstrap
from authz.services import fga


@pytest.mark.parametrize("build", [fga._client, fga._inspect_client])
def test_both_clients_carry_the_key(settings, monkeypatch, build):
    settings.FGA_API_TOKEN = "s3cret"
    monkeypatch.setattr(fga, "_shared", None)
    monkeypatch.setattr(fga, "OpenFgaClient", lambda config: config)

    creds = build().credentials

    assert creds.method == "api_token"
    assert creds.configuration.api_token == "s3cret"


def test_no_credentials_without_a_key(settings, monkeypatch):
    settings.FGA_API_TOKEN = ""
    monkeypatch.setattr(fga, "_shared", None)
    monkeypatch.setattr(fga, "OpenFgaClient", lambda config: config)

    assert fga._client().credentials is None


@pytest.mark.parametrize(("token", "expected"), [("s3cret", "Bearer s3cret"), ("", None)])
def test_bootstrap_sends_the_key(settings, monkeypatch, token, expected):
    settings.FGA_API_TOKEN = token
    settings.FGA_STORE_ID = "01STORE"
    seen = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"authorization_model_id": "01MODEL"}'

    def fake_urlopen(req, timeout):
        seen.append(req.get_header("Authorization"))
        return _Resp()

    monkeypatch.setattr(fga_bootstrap.urllib.request, "urlopen", fake_urlopen)

    call_command("fga_bootstrap")

    assert seen == [expected]
