"""Opaque project ids.

A project id is a ULID: 26 Crockford base32 characters, sortable by creation
time, issued only by gx-auth and never reused. Services store it; people read
the alias instead. See ADR 0005, Decision 1.
"""

from __future__ import annotations

import os
import time

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def new_project_id() -> str:
    """A new ULID: 48 bits of milliseconds, then 80 random bits."""
    value = (int(time.time() * 1000) << 80) | int.from_bytes(os.urandom(10), "big")
    out = []
    for _ in range(26):
        value, rem = divmod(value, 32)
        out.append(_CROCKFORD[rem])
    return "".join(reversed(out))
