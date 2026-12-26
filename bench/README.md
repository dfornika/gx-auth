# ListObjects / Check benchmark

Measures what services ask the engine under model v2: Check and ListObjects on
`project`, with the read-only and closed archive flags in place, because `but
not` exclusions can slow ListObjects (STATUS item 5). Nothing here touches
gx-auth's own code or database.

```shell
./run-openfga.sh                                  # pinned OpenFGA + Postgres 16, default limits
uv run bench.py all --profile small               # new store, seed, time; writes results/small-v2-flags.json
uv run bench.py seed --profile large              # prints a store id
uv run bench.py run --profile large --store-id ID # time against that store

# the same tree on an older compiled model, without flags, for comparison
git show <commit>:src/fga/model.json > /tmp/old-model.json
uv run bench.py all --profile large --model /tmp/old-model.json --no-flags --label v1-noflags
```

With `FGA_API_TOKEN` set, `run-openfga.sh` requires it as a preshared key and
`bench.py` sends it.

Profiles (`PROFILES` in `bench.py`) are guesses, not measured lab numbers.
Override any part with `--top --branching --depth --samples --hot-samples`.

| profile | projects | samples (local only) | biggest project | tuples written |
|---|---|---|---|---|
| small  | 65  | 10,000  | 3,000  | ~670   |
| medium | 210 | 100,000 | 20,000 | ~810   |
| large  | 400 | 300,000 | 50,000 | ~1,000 |
| wide   | 840 | 300,000 | 50,000 | ~1,430 |

Samples are never written to the engine. They stand in for a service's own rows
in the "list projects, then filter locally" pattern.

Each tree gets four archive flags: the last top-level tree closed, the one
before it read-only, and inside `p0` a read-only subtree and a closed leaf.
Subjects: `lab_admin` (admin on every top-level project), `branch_member`
(member of the `p0` tree), `mid_viewer`, `leaf_viewer`, `hot_viewer` and
`stranger`, plus 300 background users with random grants.

For each subject: Check `can_view` and `can_edit` on random projects, BatchCheck
of 50 projects, ListObjects for `can_view`, `can_edit` and `can_administer`,
and ListObjects then a local filter. Every Check answer and every list is
verified against the generated tree and flags.

## Results (2026-12-26)

4-core cloud container, OpenFGA v1.23.1 on Postgres 16, everything on one
host, default engine limits. p50 in ms, `v2-flags` / `v1-noflags`:

| profile | subject | Check can_view | ListObjects can_view | ListObjects can_edit | BatchCheck 50 |
|---|---|---|---|---|---|
| large | lab_admin (359 visible) | 3.2 / 2.4 | 5.2 / 4.6 | 4.9 / 4.4 | 98 / 44 |
| large | leaf_viewer | 3.2 / 2.6 | 2.5 / 1.4 | 2.7 / 1.2 | 87 / 51 |
| wide | lab_admin (818 visible) | 3.1 / 2.2 | 6.6 / 5.8 | 6.5 / 5.4 | 90 / 42 |
| wide | stranger | 3.2 / 2.4 | 2.4 / 1.1 | 2.5 / 1.2 | 91 / 42 |

The flags add about 1 ms to a Check or a project list, and roughly double a
50-item BatchCheck. Every answer was correct in both runs. Lists stay under
7 ms at 840 projects, so the flags stay as stored relations. Full numbers are
in `results/*-v2-flags.json` and `results/*-v1-noflags.json`.

The `*-defaults.json` and `*-uncapped.json` files are the earlier runs on
model v1, which also measured samples as engine objects; that harness is in
git history (commit 61a4b0a).
