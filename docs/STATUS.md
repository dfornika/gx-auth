# Status

Where gx-auth stands, and what is open. Update this file as items close; it
replaces the July 2026 working notes, which are in git history.

## Built

- **Model.** Projects with nested inheritance, read-only and closed flags that
  cover a subtree, groups that hold roles, and a `platform` type for
  control-plane roles. No resource types: services filter their own rows by
  project.
  Covered by offline model tests (doc 002).
- **Control-plane API.** `check`, `list-objects`, and audited `grants`. The
  API authorizes its own callers: an actor needs `can_administer` to change a
  role, and delegates may act for end users (ADR 0004).
- **Audit.** Every grant and revoke is recorded before it is applied;
  `reconcile_grant_audit` settles rows whose outcome is unknown (doc 003).
- **Identity.** OIDC login (Cognito), API keys, the `user:<sub>` subject
  contract, and `provision_user` for users who have not signed in yet (doc
  004).
- **Admin inspector.** Read-only pages for live tuples (`/admin/fga/tuples/`),
  why a relation resolves (`/admin/fga/expand/`) and the project tree
  (`/admin/fga/tree/`).
- **Admin project management.** Superuser pages to create alias roots and
  projects (`/admin/fga/projects/new/`), and, per project
  (`/admin/fga/projects/<id>/`), to grant and revoke roles and set the state
  (active, read-only, closed), with its recent audit rows. They call the same
  audited services as the API; a superuser acts as an operator, recorded as
  `performed_by`. Rename, move and `on_behalf_of` stay API-only.
- **SDK** (`sdk/`, 0.4.2). `check`, `list_objects` (raising `ListTruncated` at
  the cap), audited `grant`/`revoke` with `on_behalf_of`, a registry client
  (`create_project`, `get_project`, `require_active_project`,
  `visible_project_ids`), id validation, and a Cognito JWT authenticator. One
  reused engine client with short timeouts; `EngineUnavailable` lets services
  fail closed. Direct tuple writes live in `gx_auth_sdk.testing`.
- **First consumer.** sequence-data-submission-service answers per-project
  checks from OpenFGA when `AUTHZ_BACKEND=gxauth`. It is read-only so far:
  its role changes still go to its local store.

## Open, roughly by priority

1. **Who owns "project"?** Decided in ADR 0005: gx-auth's project registry
   issues every project id, and services store it. The registry and its API
   are built (doc 005); SDS does not use them yet.
2. **Engine key handling.** OpenFGA now requires a preshared key
   (`FGA_API_TOKEN`), so network reach alone no longer lets anyone write
   tuples. Anyone holding the key still can, so give it only to gx-auth and
   read-only consumers, and give each deployment a home for it (for example
   SSM) and a way to rotate it.
3. **Structural tuples.** Done: the registry API writes parent edges and
   archive flags, audited like grants, and `reconcile_registry` repairs drift
   (doc 005).
4. **General reconciliation.** Project structure is reconciled:
   `reconcile_registry` settles pending registry audit rows and compares the
   registry's parent edges and archive flags with the store (`--fix` repairs
   them, audited), and the inspector's tree shows the same drift. Still open:
   comparing role grants in the store with `GrantAudit`, and running both
   commands on a schedule.
5. **`ListObjects` at realistic volume.** Measured locally (`bench/`): with
   model v2's archive flags, a project Check takes about 3 ms and listing 840
   projects under 7 ms. Resource-level tuples were dropped from the model
   instead of scaled. Left open: real lab numbers and production hardware.
6. **Token handling** (doc 004). The SDK accepts only ID tokens, which shuts
   out machine-to-machine clients, and SDS's own bearer validation is too
   loose.
7. **Hot-path timeouts.** Done, in the SDK (0.3.0) and in gx-auth's own
   wrapper: one reused client, 2 s timeouts, one retry, and
   `EngineUnavailable`, which gx-auth's API answers as a 503 (doc 003).
   Left open: the engine's ListObjects
   deadline cuts lists without an error, which the SDK can only log.
8. **Service-specific permissions.** `can_create` means "submit sequences" in
   SDS, and would mean something else elsewhere. Consider permissions named
   per service, derived from the shared roles.
9. **Deployment.** No cloud deployment yet. The engine image is pinned to
   `openfga/openfga:v1.23.1` and the CLI to `openfga/cli:v0.9.0` (compose,
   justfile, CI); bump them together.

### Inspector follow-ups

- **Orphaned tuples.** Built (`/admin/fga/orphans/`): stored tuples whose
  type, relation or subject type the active model no longer defines.
- **Model viewer**, with a check for drift between the store's model and
  `fga/model.json`.
- **Check / list-objects sandbox.** Forms over the existing functions,
  clearly marked as read-only.

## Environment gotchas

- **`.env` is gitignored**, so `FGA_STORE_ID` and `FGA_MODEL_ID` do not travel
  between machines. Leave `FGA_MODEL_ID` blank to follow the store's latest
  model; a stale pin silently answers against an old model. The inspector
  warns when this happens.
- **Two Postgres databases locally.** `db` holds gx-auth's Django data;
  `openfga-db` holds OpenFGA's. Never edit OpenFGA's tables with SQL, which
  bypasses model validation.
- **Editing `.env` needs a container recreate** (`just reload <service>`).
  `docker compose restart` keeps the old environment.
