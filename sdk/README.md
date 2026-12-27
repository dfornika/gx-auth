# gx-auth-sdk

Consumer SDK for the [`gx-auth`](../) authorization plane. A service imports this
to enforce authorization: it talks to **OpenFGA** for decisions (the hot path)
and to the **gx-auth control plane** for audited grants.

It lives in the gx-auth repo (under `sdk/`) but is a **separate, independently
published package** — it must never import gx-auth's service code (`../src`).

## Install

Install from the repo subdirectory, pinned to a tag:

```toml
# pyproject.toml
dependencies = ["gx-auth-sdk[ninja]"]

[tool.uv.sources]
gx-auth-sdk = { git = "https://github.com/…/gx-auth.git", subdirectory = "sdk", tag = "sdk-v0.1.0" }
```

For local development against a checkout, use a path instead:

```toml
[tool.uv.sources]
gx-auth-sdk = { path = "../gx-auth/sdk", editable = true }
```

Because it shares the repo with the service, release it under a **prefixed tag**
(e.g. `sdk-v0.1.0`) so the SDK's versions stay independent of gx-auth's, and
consumers pin `tag=…, subdirectory=sdk`.

## Configure

Reads these environment variables (load your `.env` first):

| var | meaning | default |
|---|---|---|
| `FGA_API_URL` | OpenFGA HTTP endpoint | `http://localhost:8080` |
| `FGA_STORE_ID` | OpenFGA store id | *(required)* |
| `FGA_API_TOKEN` | OpenFGA preshared key, sent as a bearer token | `""` (none sent) |
| `FGA_TIMEOUT_MS` | give up on an engine call after this long | `2000` |
| `FGA_MAX_RETRIES` | retries per engine call (connection errors, 429, 5xx) | `1` |
| `FGA_LIST_MAX_RESULTS` | `list_objects` raises `ListTruncated` at this many results; match the engine's `OPENFGA_LIST_OBJECTS_MAX_RESULTS` | `5000` |
| `GXAUTH_URL` | gx-auth control-plane base url | `http://localhost:8000` |
| `GXAUTH_API_KEY` | service-account key for the control plane | `""` |

Or call `gx_auth_sdk.configure(fga_store_id=..., ...)` explicitly.

### Django

`environs`/`django-environ` load `.env` into Django **settings**, not
`os.environ`, so the env-var path above won't see them. Wire the SDK from your
app's `AppConfig.ready()` instead:

```python
class MyAppConfig(AppConfig):
    name = "myapp"

    def ready(self):
        from django.conf import settings
        import gx_auth_sdk
        gx_auth_sdk.configure(
            fga_api_url=settings.FGA_API_URL,
            fga_store_id=settings.FGA_STORE_ID,
            fga_api_token=settings.FGA_API_TOKEN,
            control_plane_url=settings.GXAUTH_URL,
            control_plane_api_key=settings.GXAUTH_API_KEY,
        )
```

### Import ordering

`import gx_auth_sdk` is safe anywhere — the core is framework-agnostic and pulls
in nothing but `openfga-sdk` and `httpx`.

`require` and `StubHeaderAuth` are different: they import django-ninja, which
evaluates its pydantic settings model at import time and so needs Django
settings to already be loaded. They are resolved lazily, on first attribute
access, so reach for them **after `django.setup()`** — from a views/api module,
`AppConfig.ready()`, or inside a function. Naming them at module scope in
`settings.py` raises an `ImportError` that says so.

## Use

```python
import gx_auth_sdk as authz
from gx_auth_sdk import require, StubHeaderAuth  # in an app module, not settings.py

# enforce (django-ninja):
@router.post("/projects/{pid}/samples")
@require("can_edit", "project:{pid}")
def create_sample(request, pid: int, payload): ...

# reads:
authz.check("user:anne", "can_view", "sample:1")          # -> bool
authz.list_objects("user:anne", "can_view", "sample")     # -> ["sample:1", ...]

# audited grants (control plane):
authz.grant("user:anne", "viewer", "project:1", reason="shared")
authz.revoke("user:anne", "viewer", "project:1")
```

## Projects (the registry)

gx-auth issues every project id (ADR 0005). Store that id in your own rows, and
keep your own fields there.

```python
import gx_auth_sdk as authz

# create: gx-auth first, then your own row with the returned id
project = authz.create_project("avian-flu", "Avian influenza",
                               parent="org.example.onehealth",
                               on_behalf_of=f"user:{request.user.sub}")
Project.objects.create(project_id=project.id, description=...)

# before storing an id you were handed, or adding data to a project
authz.require_active_project(project_id)      # ProjectNotFound / ProjectNotActive

# lists: one engine call over projects, then filter your own rows
ids = authz.visible_project_ids(f"user:{sub}", "can_view")
qs = Submission.objects.filter(project__project_id__in=ids)
```

`create_project` and `get_project` call the control plane (`GXAUTH_URL`), so
they need the service's API key, and `on_behalf_of` needs the service to be a
platform delegate. They raise `RegistryUnavailable` when gx-auth is down,
`RegistryForbidden` (403), `RegistryRejected` (422, a `ValueError`: a taken
alias, a bad label) and `ProjectNotFound` (404, also for a project the actor
may not see). `visible_project_ids` goes straight to the engine, like
`list_objects`, and raises `ListTruncated` and `EngineUnavailable` the same
way.

An archived project needs no code in your service: its checks start
answering no. Use `require_active_project` where you would otherwise accept
new data for it.

## Failing closed

The SDK builds one engine client per process and reuses it. Each call gives up
after `FGA_TIMEOUT_MS` with at most `FGA_MAX_RETRIES` retries, so when OpenFGA
is down, `check` and `list_objects` raise `EngineUnavailable` within a few
seconds. Treat it as a denial and answer 503:

```python
try:
    allowed = authz.check(f"user:{sub}", "can_view", f"project:{pid}")
except authz.EngineUnavailable:
    raise ServiceUnavailable("authorization is unavailable; try again shortly")
```

Two things keep an outage cheap. Once the engine has failed to answer, calls
fail at once for `FGA_DOWN_COOLDOWN_MS` (3 s by default; 0 turns it off), so an
outage costs one slow call rather than one per request. And a host name that
does not resolve, as when the engine's container is stopped, is not retried:
the lookup alone can take seconds, and no timeout covers it.

When the engine refuses because of this client's settings (a missing or wrong
`FGA_API_TOKEN`, an unknown `FGA_STORE_ID`, a store with no model), the SDK
raises `EngineMisconfigured`. It is a kind of `EngineUnavailable`, so the code
above fails closed unchanged, and its message names the setting to check.

`list_objects` raises `ListTruncated` when a result reaches
`FGA_LIST_MAX_RESULTS`, because the engine cuts long lists without an error.
List projects rather than samples, and filter your own rows by project id.
The engine also stops a list at its deadline (3 s by default) without saying
so; result counts and times are logged at debug level on the `gx_auth_sdk`
logger so a short answer can be spotted.

## Writing tuples

Services do not write tuples. Structural tuples belong to gx-auth, and role
grants go through `grant` / `revoke`, which are audited. Test fixtures that need
a tuple in a store can use `gx_auth_sdk.testing.write_relationship` and
`delete_relationship` (moved there from the top-level package in 0.3.0).

## Layout

- `client.py` — OpenFGA wrapper (framework-agnostic)
- `testing.py` — direct tuple writes for test fixtures only
- `control_plane.py` — gx-auth HTTP client for audited grants (framework-agnostic)
- `registry.py` — gx-auth HTTP client for projects, and `visible_project_ids`
- `ninja.py` — `require()` decorator (needs the `ninja` extra)
- `identity.py` — `StubHeaderAuth` for dev; real OIDC JWT auth belongs here later
- `ids.py` — shallow validation of `type:id` ids (see below)
- `config.py` — env/explicit configuration

It carries **no policy**: the authorization model and object-id conventions live
in gx-auth and each service, not here.

## Malformed ids raise, they do not deny

Every call validates its ids and raises `ValueError` on one that is obviously
malformed — a missing or empty half (`"user:"`, `"project:"`), a bare name with
no type (`"alice"`), embedded whitespace.

This is deliberate. OpenFGA answers a malformed Check with `allowed: false`,
which is indistinguishable from a legitimate denial, so a data bug would surface
as a permissions problem — for one user, at the point of use. The canonical case
is an account with **no IdP `sub`**, whose subject renders as `"user:"`.

Validation is shallow by design: wrongly rejecting a valid id is worse than
passing an odd one through, so the engine stays the authority on its own grammar.
Usersets (`group:lab-x#member`) and wildcards (`user:*`) are valid subjects but
not valid objects.

A caller that wants a denial rather than an exception should check for the
condition itself — an account with no subject has no authorization, and that is a
decision the service should make explicitly:

```python
if not user.sub:
    logger.error("user %s has no sub, so no OpenFGA subject; denying", user.pk)
    return False
return authz.check(f"user:{user.sub}", "can_view", f"project:{pid}")
```
