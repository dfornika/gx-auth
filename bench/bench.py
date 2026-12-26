"""Time Check and ListObjects on projects against a local OpenFGA.

Model v2 has no resource types: services list the projects a user can see and
filter their own rows. So this measures what services now ask the engine,
Check and ListObjects on `project`, with the read-only and closed flags in
place, since `but not` exclusions can slow ListObjects (STATUS item 5).

    uv run bench.py seed  --profile medium            # new store, prints its id
    uv run bench.py run   --profile medium --store-id ID --label v2-flags
    uv run bench.py all   --profile small             # seed + run in one go

    # the same tree on the previous model, without flags, for comparison
    uv run bench.py all --profile small --model old-model.json --no-flags --label v1-noflags

Profiles (PROFILES below) are guesses at a public health genomics lab, not
measured numbers: change them, or override with --top/--branching/--depth/
--samples/--hot-samples. The same --seed gives the same tree, so `run` can
re-derive expected answers for a store seeded earlier. Samples are never
written to the engine; they stand in for a service's own rows in the
"list projects, then filter locally" pattern.

Writes go through the Write API (100 tuples per call), never SQL.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from openfga_sdk import ClientConfiguration
from openfga_sdk.client import OpenFgaClient as AsyncClient
from openfga_sdk.client.models import (
    ClientBatchCheckItem,
    ClientBatchCheckRequest,
    ClientCheckRequest,
    ClientListObjectsRequest,
    ClientTuple,
    ClientWriteRequest,
)
from openfga_sdk.credentials import CredentialConfiguration, Credentials
from openfga_sdk.sync import OpenFgaClient as SyncClient

MODEL_JSON = Path(__file__).resolve().parent.parent / "src" / "fga" / "model.json"

# top: top-level projects; branching/depth: each top-level project is the root
# of a tree `depth` levels deep with `branching` children per node. Samples
# live on leaf projects; one "hot" leaf holds `hot_samples` of them.
PROFILES: dict[str, dict] = {
    "small": dict(top=5, branching=3, depth=3, samples=10_000, hot_samples=3_000),
    "medium": dict(top=10, branching=4, depth=3, samples=100_000, hot_samples=20_000),
    "large": dict(top=10, branching=3, depth=4, samples=300_000, hot_samples=50_000),
    # "hundreds of projects per admin, unlikely over 1,000"
    "wide": dict(top=40, branching=4, depth=3, samples=300_000, hot_samples=50_000),
}
BACKGROUND_USERS = 300  # users with 1-3 random role grants, so the tuple table isn't only ours
EDIT_ROLES = {"admin", "member"}


@dataclass
class World:
    projects: list[str] = field(default_factory=list)
    parent: dict[str, str] = field(default_factory=dict)
    children: dict[str, list[str]] = field(default_factory=dict)
    level: dict[str, int] = field(default_factory=dict)
    leaves: list[str] = field(default_factory=list)
    hot: str = ""
    sample_project: dict[str, str] = field(default_factory=dict)
    grants: list[tuple[str, str, str]] = field(default_factory=list)  # (user, role, project)
    subjects: dict[str, str] = field(default_factory=dict)  # label -> user id
    # archive flags: the project each is written on (it covers the subtree)
    read_only: list[str] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)
    flags_on: bool = True

    def descendants(self, p: str) -> set[str]:
        out, stack = {p}, [p]
        while stack:
            for c in self.children.get(stack.pop(), []):
                out.add(c)
                stack.append(c)
        return out

    def _covered(self, roots: list[str]) -> set[str]:
        if not self.flags_on or not roots:
            return set()
        return set().union(*(self.descendants(r) for r in roots))

    def _granted(self, user: str, roles: set[str] | None = None) -> set[str]:
        out: set[str] = set()
        for u, role, p in self.grants:
            if u == user and (roles is None or role in roles):
                out |= self.descendants(p)
        return out

    def can_view(self, user: str) -> set[str]:
        return self._granted(user) - self._covered(self.closed)

    def can_edit(self, user: str) -> set[str]:
        return self._granted(user, EDIT_ROLES) - self._covered(self.closed + self.read_only)

    def can_administer(self, user: str) -> set[str]:
        return self._granted(user, {"admin"})


def build_world(p: dict, seed: int, flags: bool) -> World:
    rng = random.Random(seed)
    w = World(flags_on=flags)

    def add(pid: str, parent: str | None, lvl: int) -> None:
        w.projects.append(pid)
        w.level[pid] = lvl
        w.children[pid] = []
        if parent:
            w.parent[pid] = parent
            w.children[parent].append(pid)
        if lvl < p["depth"]:
            for i in range(p["branching"]):
                add(f"{pid}-{i}", pid, lvl + 1)
        else:
            w.leaves.append(pid)

    for t in range(p["top"]):
        add(f"p{t}", None, 1)
    w.hot = w.leaves[0]  # first leaf under p0

    n, hot_n = p["samples"], p["hot_samples"]
    others = [lf for lf in w.leaves if lf != w.hot]
    for i in range(n):
        w.sample_project[f"s{i}"] = w.hot if i < hot_n else rng.choice(others)

    # Archive flags: the last top-level tree closed, the one before it
    # read-only, and inside p0 (which holds the hot leaf) a read-only subtree
    # and a closed leaf. Chosen whether or not `flags` is on; only seeding and
    # the expected answers depend on it.
    top = p["top"]
    if top >= 4:
        w.closed.append(f"p{top - 1}")
        w.read_only.append(f"p{top - 2}")
    if "p0-1" in w.level:
        w.read_only.append("p0-1")
    if "p0-2" in w.level:
        w.closed.append(sorted(x for x in w.descendants("p0-2") if x in w.leaves)[0])

    tops = [x for x in w.projects if w.level[x] == 1]
    mids = [x for x in w.projects if w.level[x] == 2 and not x.startswith("p0-")]
    quiet_leaves = [lf for lf in others if not lf.startswith("p0-")]
    named = {
        "lab_admin": [("admin", t) for t in tops],  # admin on every top-level project
        "branch_member": [("member", "p0")],  # one top-level tree, incl. the hot leaf
        "mid_viewer": [("viewer", mids[0])],  # one mid-level subtree
        "leaf_viewer": [("viewer", quiet_leaves[0])],  # one ordinary leaf
        "hot_viewer": [("viewer", w.hot)],  # the biggest leaf
        "stranger": [],  # no grants at all
    }
    for label, roles in named.items():
        uid = f"user:bench-{label}"
        w.subjects[label] = uid
        w.grants += [(uid, r, pid) for r, pid in roles]
    for i in range(BACKGROUND_USERS):
        for _ in range(rng.randint(1, 3)):
            w.grants.append(
                (f"user:bg{i}", rng.choice(["admin", "member", "viewer"]), rng.choice(w.projects))
            )
    return w


def world_tuples(w: World) -> list[ClientTuple]:
    t = [
        ClientTuple(user=f"project:{w.parent[c]}", relation="parent", object=f"project:{c}")
        for c in w.parent
    ]
    t += [ClientTuple(user=u, relation=r, object=f"project:{p}") for u, r, p in set(w.grants)]
    if w.flags_on:
        t += [
            ClientTuple(user="user:*", relation=flag, object=f"project:{p}")
            for flag, roots in (("read_only", w.read_only), ("closed", w.closed))
            for p in roots
        ]
    return t


def fga_config(url: str, store_id: str | None = None) -> ClientConfiguration:
    """Client config for the bench engine, sending FGA_API_TOKEN if it is set."""
    token = os.environ.get("FGA_API_TOKEN", "")
    credentials = (
        Credentials(method="api_token", configuration=CredentialConfiguration(api_token=token))
        if token
        else None
    )
    return ClientConfiguration(api_url=url, store_id=store_id, credentials=credentials)


async def seed(url: str, w: World, model_json: Path, concurrency: int) -> tuple[str, str]:
    async with AsyncClient(fga_config(url)) as fga:
        store = await fga.create_store(body={"name": f"bench-{int(time.time())}"})
        fga.set_store_id(store.id)
        model = await fga.write_authorization_model(json.loads(model_json.read_text()))
        fga.set_authorization_model_id(model.authorization_model_id)
        tuples = world_tuples(w)
        chunks = [tuples[i : i + 100] for i in range(0, len(tuples), 100)]
        sem = asyncio.Semaphore(concurrency)
        t0 = time.perf_counter()

        async def one(chunk: list[ClientTuple]) -> None:
            async with sem:
                await fga.write(ClientWriteRequest(writes=chunk))

        await asyncio.gather(*(one(c) for c in chunks))
        dt = time.perf_counter() - t0
        print(f"seeded {len(tuples):,} tuples in {dt:.1f}s", file=sys.stderr)
        return store.id, model.authorization_model_id


def stats(xs: list[float]) -> dict:
    if not xs:
        return {}
    s = sorted(xs)
    pct = lambda q: s[min(len(s) - 1, int(round(q * (len(s) - 1))))]  # noqa: E731
    return {
        "n": len(s),
        "p50_ms": round(pct(0.5) * 1000, 1),
        "p95_ms": round(pct(0.95) * 1000, 1),
        "max_ms": round(s[-1] * 1000, 1),
        "mean_ms": round(statistics.fmean(s) * 1000, 1),
    }


def timed(fn, n: int) -> tuple[list[float], list]:
    lat, out = [], []
    for _ in range(n):
        t0 = time.perf_counter()
        try:
            out.append(fn())
        except Exception as e:  # deadline exceeded etc. are results, not crashes
            out.append(e)
        lat.append(time.perf_counter() - t0)
    return lat, out


def run(url: str, store_id: str, w: World, args) -> dict:
    rng = random.Random(args.seed + 1)
    fga = SyncClient(fga_config(url, store_id))  # one reused client, as SDK 0.3.0 does
    results: dict = {"subjects": {}}
    by_project: dict[str, list[str]] = {}
    for s, p in w.sample_project.items():
        by_project.setdefault(p, []).append(s)

    # warm-up: model cache, connection pool
    for _ in range(20):
        fga.check(
            ClientCheckRequest(user="user:bench-stranger", relation="can_view", object="project:p0")
        )

    for label, user in w.subjects.items():
        expected = {
            "can_view": w.can_view(user),
            "can_edit": w.can_edit(user),
            "can_administer": w.can_administer(user),
        }
        r: dict = {"expected": {k: len(v) for k, v in expected.items()}}
        print(f"[{label}] expects {r['expected']}", file=sys.stderr)

        # Check on random projects, verified against the generated tree and flags.
        for rel in ("can_view", "can_edit"):
            picks = [rng.choice(w.projects) for _ in range(args.check_iters)]
            it = iter(picks)
            lat, out = timed(
                lambda: (
                    fga.check(
                        ClientCheckRequest(user=user, relation=rel, object=f"project:{next(it)}")
                    ).allowed
                ),
                args.check_iters,
            )
            wrong = sum(1 for p, a in zip(picks, out, strict=True) if a is not (p in expected[rel]))
            r[f"check_{rel}"] = stats(lat) | {
                "wrong_answers": wrong,
                "allowed": sum(1 for a in out if a is True),
            }

        # BatchCheck: a page of 50 projects, as a list view filtering one page would.
        def batch() -> int:
            items = [
                ClientBatchCheckItem(
                    user=user, relation="can_view", object=f"project:{rng.choice(w.projects)}"
                )
                for _ in range(50)
            ]
            return len(fga.batch_check(ClientBatchCheckRequest(checks=items)).result)

        lat, _ = timed(batch, args.batch_iters)
        r["batch_check_50"] = stats(lat)

        # ListObjects on projects, per permission, verified.
        for rel in ("can_view", "can_edit", "can_administer"):
            lat, out = timed(
                lambda: (
                    fga.list_objects(
                        ClientListObjectsRequest(user=user, relation=rel, type="project")
                    ).objects
                ),
                args.list_iters,
            )
            ok = [o for o in out if not isinstance(o, Exception)]
            errs = [type(o).__name__ + ": " + str(o)[:160] for o in out if isinstance(o, Exception)]
            want = {f"project:{p}" for p in expected[rel]}
            r[f"list_{rel}"] = stats(lat) | {
                "returned": sorted({len(o) for o in ok}),
                "expected": len(want),
                "correct": bool(ok) and all(set(o) == want for o in ok),
                "errors": len(errs),
                "error_sample": errs[:1],
            }

        # The service pattern: list projects, then resolve its own rows locally
        # (an in-memory index stands in for the service's database).
        def via_projects() -> int:
            ps = fga.list_objects(
                ClientListObjectsRequest(user=user, relation="can_view", type="project")
            ).objects
            return sum(len(by_project.get(p.split(":", 1)[1], ())) for p in ps)

        lat, out = timed(via_projects, args.list_iters)
        r["list_projects_then_filter_locally"] = stats(lat) | {
            "samples_resolved": sorted({o for o in out if isinstance(o, int)})
        }

        results["subjects"][label] = r
    fga.close()
    return results


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("cmd", choices=["seed", "run", "all"])
    ap.add_argument("--profile", choices=list(PROFILES), default="small")
    ap.add_argument("--fga-url", default="http://localhost:8080")
    ap.add_argument("--store-id")
    ap.add_argument(
        "--label", default="v2-flags", help="name for this configuration in the output file"
    )
    ap.add_argument("--model", type=Path, default=MODEL_JSON, help="compiled model to write")
    ap.add_argument(
        "--no-flags", action="store_true", help="write no archive flags (for older models)"
    )
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--concurrency", type=int, default=16)
    ap.add_argument("--check-iters", type=int, default=200)
    ap.add_argument("--batch-iters", type=int, default=20)
    ap.add_argument("--list-iters", type=int, default=10)
    ap.add_argument("--out", default="results")
    for k in ("top", "branching", "depth", "samples", "hot_samples"):
        ap.add_argument(f"--{k.replace('_', '-')}", type=int, dest=k)
    args = ap.parse_args()

    prof = dict(PROFILES[args.profile])
    prof.update({k: getattr(args, k) for k in prof if getattr(args, k) is not None})
    w = build_world(prof, args.seed, flags=not args.no_flags)
    shape = prof | {
        "projects": len(w.projects),
        "leaves": len(w.leaves),
        "grants": len(set(w.grants)),
        "read_only_roots": w.read_only if w.flags_on else [],
        "closed_roots": w.closed if w.flags_on else [],
        "tuples": len(world_tuples(w)),
    }
    print(f"shape: {shape}", file=sys.stderr)

    store_id = args.store_id
    if args.cmd in ("seed", "all"):
        store_id, _ = asyncio.run(seed(args.fga_url, w, args.model, args.concurrency))
        print(store_id)
    if args.cmd in ("run", "all"):
        if not store_id:
            sys.exit("run needs --store-id (from `seed`)")
        res = {"profile": args.profile, "label": args.label, "shape": shape, "store_id": store_id}
        res |= run(args.fga_url, store_id, w, args)
        out = Path(args.out)
        out.mkdir(exist_ok=True)
        path = out / f"{args.profile}-{args.label}.json"
        path.write_text(json.dumps(res, indent=2))
        print(f"wrote {path}", file=sys.stderr)


if __name__ == "__main__":
    main()
