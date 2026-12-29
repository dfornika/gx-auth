import csv
from datetime import UTC, datetime
from pathlib import Path

import pytest
from openfga_sdk import (
    AuthorizationModel,
    CheckResponse,
    Computed,
    ExpandResponse,
    FgaObject,
    Leaf,
    ListObjectsResponse,
    ListUsersResponse,
    Metadata,
    Node,
    Nodes,
    ReadAuthorizationModelResponse,
    ReadResponse,
    RelationMetadata,
    RelationReference,
    Tuple,
    TupleKey,
    User,
    Users,
    UsersetTree,
    UsersetTreeTupleToUserset,
)
from openfga_sdk.exceptions import ValidationException

SEED_CSV = Path(__file__).resolve().parent / "fga" / "seed.tuples.csv"


@pytest.fixture(autouse=True)
def _plain_static_storage(settings):
    """Use unhashed static URLs in tests.

    Settings use whitenoise's CompressedManifestStaticFilesStorage, whose
    manifest is produced by `collectstatic` during the image build at
    /src/static — which the compose bind mount then shadows. Any template
    rendering {% static %} (i.e. every admin page) would raise. Nothing here
    tests asset hashing.
    """
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


@pytest.fixture
def user(db, django_user_model):
    return django_user_model.objects.create_user(
        username="alice", email="alice@example.org", sub="cognito-sub-alice"
    )


# --- OpenFGA fake -----------------------------------------------------------
#
# Patches `authz.services.fga`'s two client factories rather than the module's public functions,
# so the SDK -> dataclass translation (the part most likely to be wrong) is
# actually exercised. Returns real SDK response objects.


def load_seed_tuples() -> list[tuple[str, str, str]]:
    """(user, relation, object) triples from the same CSV `just fga-seed` loads.

    Sharing the fixture file means the fake and the real store cannot drift.
    """
    with SEED_CSV.open() as fh:
        return [
            (
                f"{row['user_type']}:{row['user_id']}"
                + (f"#{row['user_relation']}" if row["user_relation"] else ""),
                row["relation"],
                f"{row['object_type']}:{row['object_id']}",
            )
            for row in csv.DictReader(fh)
        ]


def _users_leaf(*users: str) -> Node:
    return Node(name="n", leaf=Leaf(users=Users(users=list(users))))


def _ttu_leaf(tupleset: str, *computed: str) -> Node:
    return Node(
        name="n",
        leaf=Leaf(
            tuple_to_userset=UsersetTreeTupleToUserset(
                tupleset=tupleset, computed=[Computed(userset=c) for c in computed]
            )
        ),
    )


def _union(*nodes: Node, name: str = "n") -> Node:
    return Node(name=name, union=Nodes(nodes=list(nodes)))


class FakeFgaClient:
    """Stands in for `openfga_sdk.sync.OpenFgaClient`.

    `read` reproduces the server's real filter rule — object type required, and
    at least one of object id / user non-empty — so tests cannot bless a
    combination the engine rejects.
    """

    def __init__(self, tuples=None, expand=None, users=None, model=None, latest_model=None):
        self.tuples = list(tuples if tuples is not None else load_seed_tuples())
        self.expand_responses = dict(expand or {})  # (object, relation) -> Node
        self.users = list(users or [])
        self.model = model  # what a pinned FGA_MODEL_ID resolves to
        self.latest_model = latest_model  # set to simulate a stale pin
        # (user, relation, object) triples `check` answers True for. The fake
        # makes no decisions of its own — the model tests cover those.
        self.allowed: set[tuple[str, str, str]] = set()
        self.writes: list[tuple[str, str, str]] = []
        self.deletes: list[tuple[str, str, str]] = []
        self.fail_writes = False
        self.on_write = None  # optional callback, run as the engine write lands
        self.check_consistency: list[str | None] = []  # per check, in call order
        self.calls: list[tuple] = []

    # context-manager surface used by fga._inspect_client()
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        pass

    def read(self, body, options=None):
        self.calls.append(("read", body.user, body.relation, body.object))
        options = options or {}
        page_size = options.pop("page_size", 50) or 50
        token = options.pop("continuation_token", None)

        if body.user is not None or body.relation is not None or body.object is not None:
            obj_type, _, obj_id = (body.object or "").partition(":")
            if not obj_type or not (obj_id or body.user):
                raise ValidationException(
                    status=400,
                    reason=(
                        "the 'tuple_key' field was provided but the object type "
                        "field is required and both the object id and user cannot be empty"
                    ),
                )

        matched = [
            t for t in self.tuples if self._matches(t, body.user, body.relation, body.object)
        ]
        start = int(token) if token else 0
        window = matched[start : start + page_size]
        nxt = start + page_size
        return ReadResponse(
            tuples=[
                Tuple(
                    key=TupleKey(user=u, relation=r, object=o),
                    timestamp=datetime(2026, 1, 1, tzinfo=UTC),
                )
                for u, r, o in window
            ],
            continuation_token=str(nxt) if nxt < len(matched) else "",
        )

    @staticmethod
    def _matches(t, user, relation, obj):
        u, r, o = t
        if user and u != user:
            return False
        if relation and r != relation:
            return False
        if obj:
            obj_type, _, obj_id = obj.partition(":")
            if obj_id:
                if o != obj:
                    return False
            elif o.partition(":")[0] != obj_type:
                return False
        return True

    def check(self, body, options=None):
        ctx = tuple((t.user, t.relation, t.object) for t in (body.contextual_tuples or []))
        self.calls.append(("check", body.user, body.relation, body.object, ctx))
        self.check_consistency.append((options or {}).get("consistency"))
        return CheckResponse(allowed=(body.user, body.relation, body.object) in self.allowed)

    def list_objects(self, body, options=None):
        self.calls.append(("list_objects", body.user, body.relation, body.type))
        return ListObjectsResponse(
            objects=sorted(
                o
                for u, r, o in self.allowed
                if u == body.user and r == body.relation and o.startswith(f"{body.type}:")
            )
        )

    def write(self, body, options=None):
        if self.on_write is not None:
            self.on_write()
        if self.fail_writes:
            raise ValidationException(status=400, reason="simulated engine write failure")
        writes = [(t.user, t.relation, t.object) for t in (body.writes or [])]
        deletes = [(t.user, t.relation, t.object) for t in (body.deletes or [])]
        self.writes += writes
        self.deletes += deletes
        # Keep `read` truthful about what was written.
        self.tuples = [t for t in self.tuples if t not in deletes] + writes

    def expand(self, body, options=None):
        key = (body.object, body.relation)
        self.calls.append(("expand", *key))
        if key not in self.expand_responses:
            raise AssertionError(f"unexpected expand of {key}")
        return ExpandResponse(tree=UsersetTree(root=self.expand_responses[key]))

    def list_users(self, body, options=None):
        self.calls.append(("list_users", body.object.type, body.object.id, body.relation))
        return ListUsersResponse(
            users=[
                User(object=FgaObject(type=u.partition(":")[0], id=u.partition(":")[2]))
                for u in self.users
            ]
        )

    def read_latest_authorization_model(self, options=None):
        self.calls.append(("read_latest_authorization_model",))
        return ReadAuthorizationModelResponse(authorization_model=self.latest_model or self.model)

    def read_authorization_model(self, options=None):
        self.calls.append(("read_authorization_model",))
        return ReadAuthorizationModelResponse(authorization_model=self.model)

    @property
    def expand_calls(self) -> int:
        return sum(1 for c in self.calls if c[0] == "expand")


def build_model(model_id="01TESTMODEL0000000000000000"):
    """A stand-in for model v2 (`fga/model.fga`), with the storable-vs-computed
    split expressed the way the engine does: via directly_related_user_types."""

    def rel_meta(*types):
        refs = []
        for t in types:
            typ, _, relation = t.partition("#")
            refs.append(RelationReference(type=typ, relation=relation or None))
        return RelationMetadata(directly_related_user_types=refs)

    from openfga_sdk import TypeDefinition, Userset

    any_userset = Userset(this={})
    computed = RelationMetadata(directly_related_user_types=[])
    return AuthorizationModel(
        id=model_id,
        schema_version="1.1",
        type_definitions=[
            TypeDefinition(type="user"),
            TypeDefinition(
                type="group",
                relations={"admin": any_userset, "member": any_userset},
                metadata=Metadata(
                    relations={"admin": rel_meta("user"), "member": rel_meta("user")}
                ),
            ),
            TypeDefinition(
                type="project",
                relations={
                    "parent": any_userset,
                    "read_only": any_userset,
                    "closed": any_userset,
                    "admin": any_userset,
                    "member": any_userset,
                    "viewer": any_userset,
                    "can_view": any_userset,
                },
                metadata=Metadata(
                    relations={
                        "parent": rel_meta("project"),
                        "read_only": rel_meta("user"),
                        "closed": rel_meta("user"),
                        "admin": rel_meta("user", "group#member"),
                        "member": rel_meta("user", "group#member"),
                        "viewer": rel_meta("user", "group#member"),
                        "can_view": computed,
                    }
                ),
            ),
        ],
    )


@pytest.fixture
def fake_fga(monkeypatch, settings):
    """Patch the engine client. Tests may mutate `fake.tuples` / `expand_responses`."""
    settings.FGA_STORE_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    settings.FGA_MODEL_ID = ""
    fake = FakeFgaClient(model=build_model())
    monkeypatch.setattr("authz.services.fga._client", lambda: fake)
    monkeypatch.setattr("authz.services.fga._inspect_client", lambda: fake)
    return fake


@pytest.fixture
def superuser(db, django_user_model):
    return django_user_model.objects.create_superuser(
        username="root", email="root@example.org", password="pw"
    )
