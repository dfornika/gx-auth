"""The engine's preshared key reaches every client the wrapper builds."""

import pytest
from django.core.management import call_command

from accounts.management.commands import fga_bootstrap
from authz.services import fga


def test_configuration_sends_the_key_as_bearer_credentials(settings):
    settings.FGA_API_TOKEN = "s3cret"

    creds = fga._configuration().credentials

    assert creds.method == "api_token"
    assert creds.configuration.api_token == "s3cret"


def test_configuration_sends_no_credentials_without_a_key(settings):
    settings.FGA_API_TOKEN = ""

    assert fga._configuration().credentials is None


def test_inspector_client_carries_the_key(settings, monkeypatch):
    """The inspector builds its own fast-failing client; it must send the key too."""
    settings.FGA_API_TOKEN = "s3cret"
    monkeypatch.setattr(fga, "OpenFgaClient", lambda config: config)

    config = fga._inspect_client()

    assert config.credentials.configuration.api_token == "s3cret"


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
