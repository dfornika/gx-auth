# ADR 0005 — The project registry and the service contract

- Status: Accepted
- Date: 2026-12-26
- Closes: STATUS items 1 (who owns project) and 3 (structural writes); narrows item 4 (reconciliation)

**Decision in one line.** gx-auth owns exactly one domain concept, the project tree. Every other resource stays in the service that owns it, mapped to a project in that service’s own database, and access is checked at project level.

## Context

gx-auth is meant to stand on its own: an authorization service that any microbial genomics lab or programme could adopt as the central piece of a cloud-deployed, service-oriented platform. The likely consumers are a sample data service (sample metadata plus sequence submission), one or more analysis pipeline runners, and later an intake platform that accepts sequencing data from outside labs such as hospitals and clinics. The worry is that gx-auth ends up absorbing each service’s data model, so every new service means a model change, a migration and a sync job. This ADR sets a boundary that stops that from happening.

The standalone sequence data submission service (SDS) is the test consumer. Its code is what the facts below come from.

What the code shows today, as of main at e583569:

- **Project ids are unowned.** SDS stores `Project.project_id` as free text, created by a superuser through `POST /projects`. Nothing stops a second service from creating `project:42` with a different meaning, and the store is shared (doc 003, STATUS item 1).
- **No parent edges are written.** SDS projects have no parent field, and nothing writes `project:P parent project:C`. The nested hierarchy in `model.fga` is tested but unused in practice (STATUS item 3).
- **The cycle and depth rules have no home.** Doc 002 says the application must forbid cycles and keep nesting near 5 levels. Only a single writer of parent edges can enforce that.
- **Resource types exist but carry nothing.** `sample` and `analysis_output` are in the model, but no tuples point at them. In SDS a sample is only a text field (`SubmissionFile.sample_id`); SDS checks every route at project level.
- **The SDK can write any tuple.** `gx_auth_sdk.write_relationship` writes straight to OpenFGA with no audit, and OpenFGA has no authentication (STATUS item 2). ADR 0004 already says structural edges belong to resource sync, not the grants API.
- **ListObjects over resources does not scale.** The 2026-12-26 benchmark (sizes were guesses, not lab numbers): Check stays near 5 ms at 300k samples; ListObjects over samples stops silently at 1,000 results at default settings and fails above about 250k; listing a user’s projects and filtering locally took 3 to 11 ms.

## Decision 1: gx-auth issues project ids and owns the tree

Decided: option A. A project is the unit roles are granted on, so it is already part of the authorization model rather than any one service’s domain. Making gx-auth its registry adds one small table, not a domain model.

| Option | What it means | Gains | Costs |
| --- | --- | --- | --- |
| **A. gx-auth registry** (recommended) | gx-auth issues the id and stores parent, display name and state. Services keep a mirror row with their own fields. | One id space; one writer of parent edges, so cycle and depth checks have a home; a project can span SDS, sample metadata and pipelines with one set of grants. | gx-auth joins the write path for project creation; services cannot create projects alone. |
| **B. A domain service owns projects** | For example, the sample metadata service issues ids and writes parent edges. | Projects live next to the data that gives them meaning. | Every other service depends on that service being up and stable; the authorization tree is coupled to one domain model. |
| **C. Each service owns its own projects** | Ids are namespaced (`project:sds.42`) and never shared. | No coordination at all; easy to start. | The same lab project needs separate grants in each service, which defeats a shared authorization plane. |

What the registry holds, and nothing more:

- **id**: opaque and issued by gx-auth (for example a UUID or ULID), never reused. Services store this.
- **alias**: a unique human name in reverse-domain notation, such as `org.example.onehealth.avian-flu`. People type and read this; services never store it.
- **parent**: optional; gx-auth refuses a cycle or a depth past the limit before it writes the edge.
- **name**: a display name for admin pages and the audit log.
- **state**: `active`, `read_only` or `closed` (see Archiving below).

Lifecycle runs through gx-auth: create, rename, move (re-parent) and archive. A move is the most sensitive step, because it changes access to the whole subtree at once (doc 002), so it is authorized like a grant: the actor needs `can_administer` on the project and on the new parent.

How other services reference it: a `project_id` column holding the gx-auth id. A service validates an id it is handed (does it exist, is it active) before storing it, and keeps its own fields (SDS’s description, a pipeline’s defaults) in its own row.

SDS today creates projects with a free-text id. It has no production deployment, so moving it onto the registry means recreating its development projects through gx-auth, with gx-auth ids, and changing `create_project` to call gx-auth first, then write the local row. No old ids are carried over.

Projects will overlap across services, and some projects will use only some services. The registry handles both: a project exists once, and a service simply holds no rows for a project it is not used in.

### Aliases

Decided: reverse-domain aliases. Each hierarchy starts from a registered alias root, a top-level project’s alias is its root plus one label, and every child adds one more label. The alias is a name, not an address, so it stays the same when a project moves; the tree lives in parent edges.

| Option | Example top-level alias | Gains | Costs |
| --- | --- | --- | --- |
| **Root plus one label** (chosen) | root `org.example`, project `org.example.onehealth` | One organization can hold several top-level projects under its own root; who may use a root is a simple check | Roots are one more thing to register |
| **Top-level alias is the root** | `org.example.onehealth` | Nothing extra to register | Two hierarchies from the same organization share no common prefix |

Rules for aliases, checked by the registry:

- **Labels:** lowercase letters, digits and hyphens, 1 to 63 characters each, joined by dots, as in DNS names.
- **Roots:** at least two labels, registered by platform admins, and no root may be a prefix of another.
- **Children:** created as the parent’s alias plus one label. A later move keeps the alias; a rename changes only the last label.
- **Uniqueness:** across the whole platform, and an alias is never reused for a different project.

Services store the opaque id, so renaming or moving a project never touches their data.

### Who creates projects

- **Top-level projects:** platform admins only, through the same contextual `platform` edge ADR 0004 uses for grants.
- **Sub-projects:** anyone with `can_administer` on the parent.
- **Personal projects:** one per user, like a home directory, under a top-level `users` project (alias `<root>.users.<name>`), for data that does not fit a project yet. Created when a user is provisioned or first signs in. Because roles flow down, `users` holds no role grants of its own, and platform admins reach it only through the contextual edge.

Personal projects are the easiest part of this design to misuse, for example as an unofficial shared project that no one governs. Guardrails:

- **The personal project itself is private:** the registry refuses grants on it to anyone but its owner.
- **One level of sub-projects, which can be shared:** the owner may create sub-projects directly under their personal project, and no deeper. Because roles flow down and never up, someone granted a role on one sub-project sees nothing of the personal project or its other sub-projects.
- **The owner stays the only admin:** others can hold `member` or `viewer` on a personal sub-project, but not `admin`, so it cannot pick up admins of its own and drift away from its owner.
- **Promotion to a real project:** when shared work outgrows a personal sub-project, a platform admin, or an admin of the destination, moves it into a team hierarchy. This is the one move that also re-aliases the project, since an alias under `users` would mislead once it sits elsewhere.
- **When the owner leaves:** their shared sub-projects become read-only until someone promotes or closes them, so other people’s access does not vanish without warning.
- **Limits live in services:** quotas and how long data may sit in a personal project are each service’s rules.

### Archiving

Two operations, both registry calls that apply to the whole subtree and are audited like grants:

| Operation | Effect | Grants | Reversible |
| --- | --- | --- | --- |
| Archive read-only | Viewing works; creating, editing and deleting stop | Kept | Yes |
| Archive and close | All data access stops | Kept, but have no effect | Yes, reopening restores them |

In the model, each is a flag that inherits down the tree, and the derived permissions exclude it:

```
define read_only: [user:*] or read_only from parent
define closed:    [user:*] or closed from parent
define can_view:  (admin or member or viewer) but not closed
define can_edit:  (admin or member) but not (read_only or closed)
```

Services need no archive logic of their own: their existing checks start answering no. `can_administer` is not excluded, so a project’s admins can still reopen it. Both flags are new stored relations, so they need model tests and a rerun of the benchmark, since exclusion can slow ListObjects.

Closed projects stay visible to administrators. Admin lists and the inspector read the registry, not ListObjects, so they show every project with its state, and closed ones are clearly marked. Ordinary users stop seeing a closed project, because their lists come from `can_view`.

## Decision 2: structural tuples, who writes them and how they stay correct

Decided: parent edges are written only by gx-auth, inside its project registry. Resource-to-project edges are not written at all by default. That removes most of the sync problem doc 003 calls the hardest part of the system, rather than solving it.

| Tuple | Example | Owner | Written by |
| --- | --- | --- | --- |
| Role grant | `user:U admin project:P` | gx-auth | grants API, audited (built) |
| Platform role | `user:U delegate platform:gx` | operators | `grant_platform_role` (built) |
| Project parent | `project:P parent project:C` | gx-auth registry | registry create and move, audited |
| Resource to project | `project:P project sample:S` | owning service | not written unless Decision 3’s rule admits the type |

### Parent edges

The registry write follows the same pattern as `GrantAudit` (ADR 0004, rule 7): commit the registry row and an audit row as `pending`, write the tuple, then mark both `applied` or `failed`. One reconcile job then covers grants and structure, because both live in gx-auth’s own database. It compares registry parents with stored `parent` tuples and settles stale `pending` rows, as `reconcile_grant_audit` does today.

This also answers STATUS item 4’s worry that structural tuples would all show as drift: they are audited like grants, so they are not a special category.

### Failure and drift

- **gx-auth commits, the engine write fails.** The row is `failed`; the project is not usable until a retry or the reconcile job writes the edge. Creation returns an error, so the caller knows.
- **gx-auth succeeds, the service’s local row fails.** A project exists in gx-auth that no service uses. That is harmless and visible in the admin tree; the caller retries with the same id.
- **A service holds an id gx-auth does not know, or an archived one.** The service refuses to store it. A periodic check in each service can list its `project_id` values that gx-auth reports as missing or archived.
- **Someone writes a tuple straight to OpenFGA.** The engine requires a preshared key (STATUS item 2), so only key holders can, and the inspector’s tuple view plus reconciliation is the backstop.

### If a resource type is ever admitted

The owning service writes its edges through a transactional outbox: commit the resource and an outbox row together, and a relay drains the outbox to a gx-auth structural endpoint, not to the engine directly. gx-auth accepts `project` edges only for types that service is registered as owning, and only to active projects. Reconciliation for those edges runs from the service’s side, since only it knows its resources.

As a consequence, `gx_auth_sdk.write_relationship` and `delete_relationship` should be removed from the public SDK or limited to tests. Today they let any consumer write any tuple with no audit.

## Decision 3: the contract between gx-auth and services

Decided: the contract is small and fixed. It is four types (user, platform, project and group), the role and permission names on `project`, the project id, and the SDK. A new service should be able to join without any change to `model.fga`.

### What lives where

| In the authorization model | In each service’s own data model |
| --- | --- |
| `user` (IdP `sub`, ADR 0003) | Its resources: submissions, files, sample metadata, pipeline runs |
| `platform` (control-plane roles, ADR 0004) | Each resource’s `project_id` column, and any sharing between projects |
| `project`: parent, roles, archive flags, derived permissions | Fields, validation, workflow state, display data |
| `group`: teams and organizations whose members get roles on projects | The mapping from its own permission names to shared ones |

SDS already works this way. Its `CODENAME_TO_RELATION` maps `submit_sequence_data` to `can_create` and `manage_project` to `can_administer`, and it checks every route at project level.

### When a new type is warranted

Add a resource type to the model only when both are true:

1. **Access to some instances must differ from access to their project.** For example, one sample shared with an outside lab without sharing the project, or an embargo or consent condition on individual records.
2. **More than one service needs that decision.** If only one service cares, it can enforce the difference locally.

A type that merely inherits everything from its project adds tuples to sync and buys nothing a project-level check does not already give. `analysis_output` fails both rules and should be removed now, while no tuples point at it and removal is free. `sample` is the harder case, covered next.

### Samples that are shared or moved

Decided: option A, and remove `sample` from the model along with `analysis_output`. No one should reach a sample without a role on one of its projects, which rules out option C, and option A needs no `sample` type at all. Removing it now is free, and adding a type back later is a model change with no data to migrate.

| Option | How sharing and transfer work | Gains | Costs |
| --- | --- | --- | --- |
| **A. Service-local** (recommended) | The sample data service gives each sample a home `project_id` plus share rows naming other projects. Transfer changes the home project. | No tuples to sync; lists stay fast | Other services ask the sample data service which projects a sample is in |
| **B. Sample edges in the model** | `sample` gets one `project` edge per project it belongs to; `can_view from project` unions them. | Every service gets the same answer from the engine | A tuple write for every sample, share and transfer; lists still have to go through projects |

Under option A, the sample data service applies three rules, each a project-level check:

- **View:** the user can view the sample’s home project or any project it is shared into, answered from the visible-projects set or a batch check.
- **Share:** the user needs `can_administer` on the home project and `can_create` on the project it is shared into.
- **Transfer:** the user needs `can_delete` on the source project and `can_create` on the destination. This is also how data leaves a personal project.

Whether only leaf projects may hold samples is the sample data service’s rule; authorization works the same at any level.

### Groups and organizations

Decided: one `group` type covers both teams and organizations, so a separate organization type waits for a real need.

```
type group
  relations
    define admin:  [user]
    define member: [user] or admin

type project
  relations
    define member: [user, group#member] or member from parent
```

A hospital or clinic sending data becomes a group. Its own admins manage its membership, and the group holds roles on the projects it submits to, so no platform admin is needed to add a technician. Whether a group is a team or an organization is a field in gx-auth’s database, not a second type in the model.

Only platform admins may grant a role on a project to an organization’s group, because outside access follows an agreement negotiated between organizations. Project admins may still grant roles to people and to their own teams’ groups. The grants API enforces this from the group’s kind, before the engine is called, and the rule can be loosened later without a model change.

### Data-sharing agreements

Agreements will matter in a mature platform. They are usually negotiated between organizations, sometimes with project-specific terms. Most agreements reduce to the same statement: group G may hold role R on project P and everything under it, until date D, under agreement A.

Decided: express that with two additions, and add an agreement type only when an agreement needs rules of its own.

1. **Group grants**, as above.
2. **Grants with an expiry.** An OpenFGA condition on the role tuple compares the grant’s end date with the request time, so access stops on the date without a cleanup job. The `GrantAudit` row records which agreement the grant comes from.

```
condition not_expired(current_time: timestamp, expires_at: timestamp) {
  current_time < expires_at
}
define viewer: [user, user with not_expired, group#member, group#member with not_expired] or viewer from parent
```

An `organization` or `agreement` type earns its place when a decision depends on the agreement itself, for example terms that limit which purposes data may be used for, or one agreement covering many projects that must be revoked in one step.

### Service-specific permissions (STATUS item 8)

A service that needs a permission name of its own asks for a **derived** relation on `project`, such as `can_submit_sequences: admin or member`. Derived relations store no tuples, so adding one changes no data. The service then maps its codename to it, as SDS does now. New roles (stored relations) stay rare and go through review, because each is a migration.

### Versioning

| Change | Kind | What consumers do |
| --- | --- | --- |
| New derived relation on `project` | compatible | Nothing; new consumers may use it |
| New stored relation or type | breaking for writers | Data migration plan before rollout |
| Removed or renamed relation | breaking | Consumers move first; checks against a removed relation error (doc 002) |
| Registry API or SDK change | SemVer on the SDK | Pin the SDK version, follow the store’s latest model |

Each consumer adds the checks it relies on to `model.tests.yaml`, so a model change that would break a consumer fails the model tests before rollout.

## Decision 4: how services answer list and filter queries

Decided: ask the engine which projects a user can see, then filter and paginate in the service’s own database. Never call ListObjects over a resource type. This is the pattern SDS’s `_owned_project_ids` already uses, and the benchmark timed it at 3 to 11 ms.

```python
project_ids = authz.list_objects(subject, "can_view", "project")   # projects only, never samples
qs = Submission.objects.filter(project__project_id__in=project_ids)
page = qs.order_by("-created_at")[offset:offset + limit]    # pagination stays local
```

The rules:

- **Single resource:** look up its `project_id` locally, then `Check` on the project. One engine call, about 5 ms.
- **Lists:** ListObjects over `project`, then a local `IN` filter. Keep only ids the service knows, as doc 003 already says.
- **Truncation must be loud.** ListObjects returns every project in the user’s visible subtrees, interior and leaf alike. An admin-like user on an established platform could see hundreds, and probably under 1,000, which is too close to the engine’s default cap of 1,000 results. Set the cap to 5,000, and have the SDK raise when a result reaches it, since the engine returns no error when it truncates.
- **Fresh grants:** a list right after a grant may lag. Use higher consistency or a contextual tuple for that flow only (doc 003).
- **Break-glass** stays service-local: a superuser short-circuit, as SDS does (ADR 0003, rule 5).
- **Hot path settings:** the SDK needs short timeouts and a reused client (STATUS item 7), since every list now starts with one engine call.

The rejected alternative is resource-level ListObjects with a raised cap or streaming. The benchmark showed it failing above about 250k samples through the HTTP API and being cut off at the deadline with no error when streamed.

## Consequences

- **The coupling is one column.** Each service holds a `project_id` that points at gx-auth’s registry. Adding a pipeline runner or an intake service for outside labs needs no model change, only the SDK and that column.
- **Model changes:** remove `analysis_output` and `sample`; add `group` and the two archive flags on `project` (model v2); later, an expiry condition on role grants.
- **gx-auth is on the project write path.** Creating, moving or archiving a project fails while gx-auth is down. Checks are unaffected, since they go straight to the engine.
- **gx-auth gains tables and an API:** the registry with aliases and alias roots, its audit rows, and create, rename, move, archive and reopen endpoints. The inspector’s tree view can read from the registry and compare it with stored edges.
- **SDS changes:** create projects through gx-auth, recreate its development projects there, and drop its free-text ids.
- **OpenFGA authentication** (STATUS item 2) matters more once the registry is the only intended writer of parent edges. The engine now requires a preshared key; the key's handling in each deployment is still open.

## Open questions

1. What does the first real data-sharing agreement look like? Its terms decide whether group grants with an expiry are enough, and this can wait until one exists.
