"""Connect a consuming service (for example the sequence data submission
service) to this gx-auth, and print the lines its `.env` needs.

What it does, in order, and stops at the first problem:

1. Checks that `FGA_STORE_ID` is set and that the store answers with an
   authorization model (also catching a `FGA_MODEL_ID` that is not a model).
2. Mints an API key for the service's principal (creating it from `--sub`
   on first use), exactly as `create_api_key` does.
3. Makes that principal a platform delegate, so it can act on behalf of
   end users. Grants are idempotent, so re-running is safe.
4. Prints, on stdout and nothing else, the labelled lines to paste into the
   service's `.env`. Progress goes to stderr, so `> service.env` works.

Each run mints a new key; earlier keys keep working until revoked.
"""

import io
import urllib.error
import urllib.request

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

from accounts.management.commands.fga_bootstrap import _headers
from authz.services import fga
from registry.models import Project


class Command(BaseCommand):
    help = (
        "Connect a consuming service: check the store, mint its API key, make it a "
        "platform delegate, and print the lines for its .env."
    )

    def add_arguments(self, parser):
        parser.add_argument("username", help="The service's principal, e.g. sds-svc.")
        parser.add_argument(
            "--sub",
            default="",
            help="The principal's IdP subject claim. Needed the first time, when the user is created.",
        )
        parser.add_argument("--key-name", default="service-setup", help="Label for the new key.")

    def handle(self, *args, **opts):
        store_id = settings.FGA_STORE_ID
        if not store_id or store_id == "PENDING":
            raise CommandError(
                "FGA_STORE_ID is not set. Run `fga_bootstrap`, put the FGA_STORE_ID it prints "
                "into src/.env (not FGA_MODEL_ID), and run this again."
            )
        project = Project.objects.filter(pk=store_id).first()
        if project is not None:
            raise CommandError(
                f"FGA_STORE_ID {store_id} is the id of project {project.alias}, not of a store. "
                "Use the FGA_STORE_ID line that fga_bootstrap printed."
            )
        if not _store_exists(store_id):
            raise CommandError(
                f"The engine has no store {store_id}. Use the FGA_STORE_ID line that "
                "fga_bootstrap printed (not a project or model id)."
            )
        if not settings.FGA_API_TOKEN:
            self.stderr.write(
                self.style.WARNING(
                    "FGA_API_TOKEN is empty: the service will not be able to reach the engine."
                )
            )

        try:
            model = fga.read_model()
        except Exception as exc:  # the engine's answer is the useful part
            raise CommandError(
                f"The engine did not return a model for store {store_id}: {exc}\n"
                "Check FGA_STORE_ID (a store id from fga_bootstrap, not a project id) and that "
                "FGA_MODEL_ID is empty or a real model id; `fga_bootstrap` writes the model."
            ) from exc
        if not model.id:
            raise CommandError(
                f"Store {store_id} has no authorization model. Run `fga_bootstrap` to write it."
            )
        self.stderr.write(f"store {store_id} has model {model.id}")

        out = io.StringIO()
        call_command(
            "create_api_key",
            opts["username"],
            "--sub",
            opts["sub"],
            "--name",
            opts["key_name"],
            stdout=out,
            stderr=self.stderr,
        )
        raw_key = out.getvalue().strip().splitlines()[-1]

        from accounts.models import User

        sub = User.objects.get(username=opts["username"]).sub
        call_command(
            "grant_platform_role",
            "delegate",
            sub,
            "--reason",
            f"service_setup for {opts['username']}",
            stdout=self.stderr,
        )

        self.stdout.write(
            "\n".join(
                [
                    f"# Lines for the .env of the service acting as {opts['username']} (user:{sub}),",
                    "# from gx-auth's service_setup. Each run mints a new GXAUTH_API_KEY.",
                    f"FGA_STORE_ID={store_id}",
                    f"FGA_API_TOKEN={settings.FGA_API_TOKEN}",
                    f"GXAUTH_API_KEY={raw_key}",
                    "# FGA_API_URL and GXAUTH_URL depend on how the service reaches gx-auth",
                    "# (SDS's compose.gxauth.yml sets both). SDS also needs AUTHZ_BACKEND=gxauth.",
                ]
            )
        )


def _store_exists(store_id: str) -> bool:
    """Whether the engine knows the store. Any answer but 404 is left to the
    model read that follows, which reports it in the engine's own words."""
    url = f"{settings.FGA_API_URL.rstrip('/')}/stores/{store_id}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=_headers()), timeout=10):
            return True
    except urllib.error.HTTPError as exc:
        return exc.code != 404
    except OSError as exc:
        raise CommandError(f"Could not reach the engine at {settings.FGA_API_URL}: {exc}") from exc
