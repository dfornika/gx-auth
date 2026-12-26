# ListObjects / Check benchmark

Measures STATUS.md item 5: how Check and ListObjects behave when the store
holds realistic numbers of projects, samples and analysis outputs. Nothing
here touches gx-auth's own code or database.

```shell
./run-openfga.sh                                     # pinned OpenFGA + Postgres 16, default limits
uv run bench.py all --profile small                  # new store, seed, time; writes results/small-defaults.json
uv run bench.py seed --profile large                 # prints a store id
uv run bench.py run --profile large --store-id ID    # time against that store
./run-openfga.sh uncapped                            # restart with no ListObjects cap, 60s deadline
uv run bench.py run --profile large --store-id ID --label uncapped --list-iters 5
```

Profiles (`PROFILES` in `bench.py`) are guesses, not measured lab numbers.
Override any part with `--top --branching --depth --samples --hot-samples`.

| profile | projects | samples | biggest project | analysis outputs | tuples |
|---|---|---|---|---|---|
| small  | 65  | 10,000  | 3,000  | 5,000   | ~16k  |
| medium | 210 | 100,000 | 20,000 | 50,000  | ~151k |
| large  | 400 | 300,000 | 50,000 | 150,000 | ~451k |

Subjects: `lab_admin` (admin on every top-level project), `branch_member`
(member of one top-level tree, which holds the biggest project),
`mid_viewer`, `leaf_viewer`, `hot_viewer` (viewer on the biggest project) and
`stranger` (no grants), plus 300 background users with random grants.

For each subject: Check on random samples (answers verified against the
generated tree), Check on projects, BatchCheck of 50 samples, ListObjects for
project / sample / analysis_output, streamed ListObjects for samples, and the
doc 003 mitigation (ListObjects over projects, then resolve samples locally).
It also times a Check that builds a new client per call, as the SDK does
today. `results/` holds the runs from 2026-12-26 (4-core cloud container,
everything on one host).
