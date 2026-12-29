# 005 — The project registry

gx-auth issues every project's id and owns the project tree
([ADR 0005](./decisions/0005-project-registry-and-service-contract.md)).
Services store the id in their own rows and keep their own fields there. This
doc covers the registry's data and its API under `/api/registry/`.

## What it holds

| table | holds |
|---|---|
| `AliasRoot` | registered alias prefixes, such as `org.example` |
| `Project` | opaque id (a ULID), alias, root, parent, display name, state, kind |
| `ProjectAlias` | every alias a project has had, so none is reused |
| `RegistryAudit` | every change, its engine tuples, and whether they landed |

Aliases are for people and ids are for services. A top-level project's alias
is its root plus one label; a child adds one label to its parent's. A rename
changes only the last label, and a move keeps the alias. Labels are DNS-style:
1 to 63 lowercase letters, digits or hyphens, not starting or ending with a
hyphen. The tree is at most `REGISTRY_MAX_DEPTH` levels deep (default 5).

A project's `state` is its own flag (`active`, `read_only` or `closed`). Its
`effective_state` also counts flags inherited from ancestors, which is what the
engine answers by (doc 002, "Archiving").

## The write path

Every change follows the order the grants API uses (doc 003):

1. Commit the registry change and a `RegistryAudit` row as `pending`, listing
   the tuples the change needs.
2. Write those tuples to OpenFGA in one request, which applies all or nothing.
3. Mark the row `applied`, or `failed`. If the engine was reached but did not
   confirm (a timeout, a 5xx), the outcome is unknown and the row stays
   `pending`.

The registry is the source of truth. When step 2 fails, the change stays
recorded, the API answers 503 naming the audit row, and reconciliation writes
the tuples later.

## Reconciliation

`just manage reconcile_registry` does two things:

1. Settles audit rows left `pending` for over five minutes (`--min-age`): a
   row whose writes are all in the store and whose deletes are all gone becomes
   `applied`, otherwise `failed`. A row followed by a later change to the same
   project is left pending and reported, as `reconcile_grant_audit` does.
2. Compares the tuples the registry implies (parent edges and archive flags)
   with the store's, and reports what is **missing**, what is **extra** on a
   registered project, and structural tuples on projects the registry never
   issued.

With `--fix` it writes the missing tuples and deletes the extra ones, one
audited `reconcile` row per project. Tuples on unknown projects are only
reported. `--dry-run` changes nothing. The inspector's project hierarchy page
(`/admin/fga/tree/`) shows the registry's tree with each project's state, and
the same drift from a capped scan.

| operation | tuples |
|---|---|
| create a top-level project | none |
| create a sub-project | `project:<parent> parent project:<id>` |
| rename | none |
| move | delete the old parent edge, write the new one |
| archive read-only, close, reopen | write or delete `user:* read_only` / `user:* closed` on the project |

## API

| call | who may |
|---|---|
| `GET /roots` | any caller |
| `POST /roots` `{name, description}` | platform admins |
| `POST /projects` `{label, name, root}` | platform admins (a top-level project) |
| `POST /projects` `{label, name, parent}` | `can_administer` on the parent |
| `GET /projects/{ref}` | anyone who can view or administer it, and platform delegates |
| `GET /projects?root=&parent=&state=` | platform admins and delegates see every project, closed ones included; others see the projects they administer |
| `POST /projects/{ref}/rename` `{label?, name?}` | `can_administer` on it |
| `POST /projects/{ref}/move` `{parent}` | `can_administer` on it and on the new parent; platform admins to move it to the top level |
| `POST /projects/{ref}/state` `{state}` | `can_administer` on it |

The grants API (`/api/authz/grants`) refuses a grant on a project id the
registry never issued, after checking the caller may manage it, so an
unauthorized caller learns nothing about which ids exist. Revokes are not
checked, so a stray tuple on an unknown id can still be removed.

For development and pilots, `just manage seed_dev_projects [--admin <sub>]`
creates a `dev.gx` root with a One Health project and its Avian influenza and
Salmonella sub-projects, through the same audited paths. Running it again
changes nothing.

`{ref}` is a project id, its alias, or an alias it had before. Writes take an
optional `reason` and, for platform delegates, `on_behalf_of`, as the grants
API does. Rule failures answer 422 with the reason; a project the caller may
not see answers 404.
