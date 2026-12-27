"""Alias rules for the project registry (ADR 0005, "Aliases").

- A label is lowercase letters, digits and hyphens, 1 to 63 characters, and
  does not start or end with a hyphen, as in DNS names.
- An alias is labels joined by dots, at most 253 characters.
- An alias root has at least two labels; a top-level project's alias is its
  root plus one label, and a child's alias is its parent's plus one label.

These are pure checks on strings. Rules that need the database (root prefixes,
uniqueness, cycles, depth) live in `registry.rules`.
"""

from __future__ import annotations

import re

from django.core.exceptions import ValidationError

_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
MAX_ALIAS_LENGTH = 253


def validate_label(value: str) -> str:
    if not isinstance(value, str) or not _LABEL.match(value):
        raise ValidationError(
            "%(value)r is not a valid label: use 1 to 63 lowercase letters, digits or "
            "hyphens, not starting or ending with a hyphen.",
            code="invalid_label",
            params={"value": value},
        )
    return value


def validate_alias(value: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValidationError("An alias must be a non-empty string.", code="invalid_alias")
    if len(value) > MAX_ALIAS_LENGTH:
        raise ValidationError(
            "An alias may be at most %(max)d characters.",
            code="alias_too_long",
            params={"max": MAX_ALIAS_LENGTH},
        )
    for label in value.split("."):
        validate_label(label)
    return value


def validate_root_name(value: str) -> str:
    validate_alias(value)
    if value.count(".") < 1:
        raise ValidationError(
            "%(value)r is not a valid alias root: it needs at least two labels, "
            "such as org.example.",
            code="root_too_short",
            params={"value": value},
        )
    return value


def child_alias(parent_alias: str, label: str) -> str:
    """The alias a new project gets under a root or a parent project."""
    validate_label(label)
    return validate_alias(f"{parent_alias}.{label}")


def is_label_prefix(prefix: str, alias: str) -> bool:
    """Whether `prefix` is `alias` or covers it label by label (org.ex covers org.ex.a)."""
    return alias == prefix or alias.startswith(prefix + ".")
