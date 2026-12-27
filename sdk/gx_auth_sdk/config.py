"""Configuration resolution.

Reads from environment variables by default (the app is responsible for loading
its .env into the environment — e.g. via environs/django-environ). A consumer
may also call `configure(...)` explicitly to override.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Config:
    fga_api_url: str
    fga_store_id: str
    control_plane_url: str
    control_plane_api_key: str
    # The engine's preshared key, sent as a bearer token; empty sends none.
    fga_api_token: str = ""
    # Hot-path limits: each engine call gives up after this long, and is retried
    # at most this many times, so an outage fails closed in seconds.
    fga_timeout_ms: int = 2000
    fga_max_retries: int = 1
    # list_objects raises ListTruncated at this many results. Keep it equal to
    # the engine's OPENFGA_LIST_OBJECTS_MAX_RESULTS, which cuts lists silently.
    fga_list_max_results: int = 5000
    # After the engine fails to answer, further calls fail at once for this
    # long instead of each waiting out the timeout again; 0 turns it off.
    fga_down_cooldown_ms: int = 3000


_config: Config | None = None


def _int(explicit: int | None, var: str, default: int) -> int:
    """An explicit value, else the env var, else the default."""
    if explicit is not None:
        return explicit
    raw = os.environ.get(var, "")
    try:
        return int(raw) if raw else default
    except ValueError:
        raise RuntimeError(f"gx-auth-sdk: {var} must be an integer, got {raw!r}.") from None


def configure(
    *,
    fga_api_url: str | None = None,
    fga_store_id: str | None = None,
    control_plane_url: str | None = None,
    control_plane_api_key: str | None = None,
    fga_api_token: str | None = None,
    fga_timeout_ms: int | None = None,
    fga_max_retries: int | None = None,
    fga_list_max_results: int | None = None,
    fga_down_cooldown_ms: int | None = None,
) -> Config:
    """Set the active config, falling back to environment variables per field."""
    global _config
    store_id = fga_store_id or os.environ.get("FGA_STORE_ID", "")
    if not store_id:
        raise RuntimeError(
            "gx-auth-sdk: FGA_STORE_ID is not set (env var or configure(fga_store_id=...))."
        )
    _config = Config(
        fga_api_url=fga_api_url or os.environ.get("FGA_API_URL", "http://localhost:8080"),
        fga_store_id=store_id,
        control_plane_url=control_plane_url
        or os.environ.get("GXAUTH_URL", "http://localhost:8000"),
        control_plane_api_key=control_plane_api_key or os.environ.get("GXAUTH_API_KEY", ""),
        fga_api_token=fga_api_token or os.environ.get("FGA_API_TOKEN", ""),
        fga_timeout_ms=_int(fga_timeout_ms, "FGA_TIMEOUT_MS", 2000),
        fga_max_retries=_int(fga_max_retries, "FGA_MAX_RETRIES", 1),
        fga_list_max_results=_int(fga_list_max_results, "FGA_LIST_MAX_RESULTS", 5000),
        fga_down_cooldown_ms=_int(fga_down_cooldown_ms, "FGA_DOWN_COOLDOWN_MS", 3000),
    )
    return _config


def get_config() -> Config:
    if _config is None:
        return configure()  # lazy: resolve from the environment on first use
    return _config
