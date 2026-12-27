# gx-auth

A genomics authorization service

## Stack

- Django + django-ninja (API), uv-managed, `config/` project package
- OpenFGA (ReBAC decision engine), Postgres datastore
- mozilla-django-oidc for Cognito/Entra login (identity only)

## Quick start

```shell
just bootstrap          # .env + uv.lock + build images
just up                 # start db, openfga (+ its db), web
just migrate            # apply Django migrations
just fga-store-create   # create a store; put the printed id in .env as FGA_STORE_ID
just reload web         # recreate web so it reads FGA_STORE_ID (restart does NOT reload .env!)
just fga-model-write    # load fga/model.fga into the store
just fga-seed           # optional: load the demo tuples (fga/seed.tuples.csv)
just createsuperuser
```

> **Gotcha:** editing `.env` requires recreating the affected container
> (`just reload <service>`). `docker compose restart` reuses the old
> environment, so a freshly-set `FGA_STORE_ID` won't be seen and OpenFGA calls
> fail with "store_id is required but not configured".

API docs: http://localhost:8000/api/docs

Inspect OpenFGA with the `fga` CLI (the built-in playground is deprecated and
not exposed): `just fga-check`, `just fga-tuple-write`, `just fga-model-list`.

## Layout

```
config/                  Django project (settings, urls, wsgi/asgi)
accounts/                User (IdP `sub`), API keys, OIDC backend, management commands
authz/
  api.py                 check / list-objects / grants endpoints
  policy.py              who may call the control plane (ADR 0004)
  services/fga.py        the single integration point with OpenFGA
  services/grants.py     audited grant/revoke: audit row first, then the engine
  services/inspector.py  read-only store inspector behind /admin/fga/
registry/                the project registry (ADR 0005): ids, aliases, tree rules, audit rows
  admin_views.py         admin pages to create projects, grant/revoke roles, set state
fga/                     model.fga, its compiled model.json, model tests, demo tuples
compose.yml              db, openfga, openfga-db, web, utility
```

## Operating it

```shell
just manage grant_platform_role admin <sub>      # an operator: may manage any project's roles
just manage grant_platform_role delegate <sub>   # a service allowed to act for end users
just manage provision_user <username> --sub <sub>
just manage create_api_key <username> --sub <sub>
just manage reconcile_grant_audit [--dry-run]    # settle audit rows left pending
just manage seed_dev_projects [--admin <sub>]    # a dev project tree in the registry (idempotent)
just service-setup <username> <sub>              # connect a service; prints the lines for its .env
just manage reconcile_registry [--fix]           # settle registry audit rows; report or repair drift
```

To connect a consuming service such as the sequence data submission service,
run `just service-setup sds-svc sds-svc` after `fga_bootstrap`. It checks that
`FGA_STORE_ID` names a store with a model (and isn't a project or model id),
mints the service's API key, makes it a platform delegate, and prints the
`FGA_STORE_ID`, `FGA_API_TOKEN` and `GXAUTH_API_KEY` lines for the service's
`.env`. Progress goes to stderr, so `just service-setup … > sds.env` works.
Each run mints a new key.

Grants need a project the registry knows: create projects through
`/api/registry/projects` (doc 005) and grant on their ids.

## Tests

```shell
just test                # Django tests (fake OpenFGA client, real Postgres)
just fga-model-test      # model decisions, offline
```
