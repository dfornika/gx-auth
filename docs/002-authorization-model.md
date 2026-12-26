# 002 — Authorization model

Role-based access control over a nested project hierarchy, written in
OpenFGA's modelling language. The source of truth is
[`src/fga/model.fga`](../src/fga/model.fga). Its behaviour is pinned down by
[`src/fga/model.tests.yaml`](../src/fga/model.tests.yaml), which runs offline
(`just fga-model-test`).

## The rule to remember

**Users are assigned roles, never permissions.** Permissions are derived from
roles, and a role on a project flows down to every project beneath it. So
there are only three things to manage:

- which users (or groups) hold which role on which project,
- which project is each project's parent, and
- whether a project is archived, read-only or closed.

## Projects: roles, permissions, inheritance

```
type project
  relations
    define parent: [project]          # no tuple for a top-level project
    define platform: [platform]       # see "Who may manage roles" below

    # archive flags, each covering the whole subtree
    define read_only: [user:*] or read_only from parent
    define closed:    [user:*] or closed from parent

    # roles: the only relations you assign
    define admin:  [user, group#member] or admin from parent or admin from platform
    define member: [user, group#member] or member from parent
    define viewer: [user, group#member] or viewer from parent

    # permissions: derived, and what services Check
    define can_view:       (admin or member or viewer) but not closed
    define can_create:     (admin or member) but not (read_only or closed)
    define can_edit:       (admin or member) but not (read_only or closed)
    define can_delete:     admin but not (read_only or closed)
    define can_administer: admin
```

| permission     | admin | member | viewer | if read-only | if closed |
|----------------|:-----:|:------:|:------:|:------------:|:---------:|
| can_view       |   ✓   |   ✓    |   ✓    |   unchanged  |     ✗     |
| can_create     |   ✓   |   ✓    |        |       ✗      |     ✗     |
| can_edit       |   ✓   |   ✓    |        |       ✗      |     ✗     |
| can_delete     |   ✓   |        |        |       ✗      |     ✗     |
| can_administer |   ✓   |        |        |   unchanged  | unchanged |

`admin from parent` means "anyone who is an admin of this project's parent".
The parent follows the same rule, so a role granted high in the tree reaches
everything below it.

Rules the **application** must enforce, because OpenFGA does not:

- **No cycles.** Never make a project the parent of one of its ancestors.
- **Bounded depth.** Keep nesting shallow (about 5 levels). This stays well
  inside OpenFGA's default resolution limit of 25.

### The cost of inheritance

Effective access is no longer visible from one project:

- Removing a role on a child does not remove access the user still inherits
  from an ancestor.
- Changing a project's parent instantly changes access to everything under it.

The admin inspector (`/admin/fga/expand/`) shows why a relation resolves the
way it does.

## Archiving: read-only and closed

A flag is one tuple on the top of the archived subtree, `user:* read_only
project:P` or `user:* closed project:P`, and it covers everything below. Roles
are kept either way; a closed project's roles simply stop granting data access.
Because `can_administer` is never excluded, a project's admins (and platform
admins, through the contextual platform edge) can still reopen it. Services
need no archive logic of their own: their checks start answering no.

## Groups

```
type group
  relations
    define admin:  [user]          # manage the group's membership
    define member: [user] or admin
```

A group holds roles like a user does (`group:lab-x#member viewer project:P`),
and every member gets them. One type covers both teams and outside
organizations; which one a group is lives in gx-auth's database.

## Resources stay in services

There is no `sample` or other resource type. Each service keeps its own rows
with a `project_id`, lists the projects a user can see, and filters its own
rows by those ids. Add a resource type only when its access must differ from
its project's and more than one service needs that.

## Who may manage roles: `platform`

The grants API is itself authorized ([ADR 0004](./decisions/0004-control-plane-authorizes-itself.md)):
changing a role on a project needs `can_administer` there. The `platform` type
covers the two cases that rule leaves open.

```
type platform
  relations
    define admin:    [user]   # may manage roles on any project
    define delegate: [user]   # a service trusted to act for an end user
```

- **Bootstrap.** A new project has no admin. A platform admin can appoint one.
- **Services acting for people.** A delegate service names the end user it
  acts for, and the grant is checked against that user (doc 004).

The `project#platform` edge is **never stored**. gx-auth adds it as a
contextual tuple only while authorizing a grant. A platform admin can fix any
project's roles, but has no access to project data until they grant
themselves a role, which is audited. Platform roles are written only with
`manage.py grant_platform_role`.

## What services ask

| question                    | call                                      |
|-----------------------------|-------------------------------------------|
| may U edit project X?       | `Check(user:U, can_edit, project:X)`      |
| may U view sample S?        | `Check(user:U, can_view, project:<S's project>)` |
| may U manage X's members?   | `Check(user:U, can_administer, project:X)`|
| which projects can U see?   | `ListObjects(user:U, can_view, project)`  |
| which samples can U see?    | that list, then filter the service's own rows |

`ListObjects` on a user with a role near the top of the tree returns the whole
subtree. That is cheap for projects (see `bench/`). The engine cuts a list at
its result cap without an error, so the SDK raises `ListTruncated` at the
same cap.

## Changing the model

- **Derived relations** (`can_*`) have no stored tuples, so changing them is
  free.
- **Stored relations** (`admin`, `member`, `viewer`, `parent`, `read_only`,
  `closed`) are a data migration. OpenFGA never migrates tuples. A removed relation makes
  checks fail with an error. A removed *type* silently drops every grant that
  depended on it, while its tuples remain.

## Possible additions

Add these only when a real requirement appears:

- **Conditions.** Gate a relation on request-time facts, such as an access
  level, an embargo date or a consent code.
