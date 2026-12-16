"""Environment checks behind ``panoptis doctor``.

Every check returns ``(component, state, detail)`` rows where state is ``OK``, ``WARN`` or
``FAIL``. Only ``FAIL`` makes ``doctor`` exit non-zero. The checks never raise and never
print secrets: a Redis URL is reported by host and port only.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

Row = tuple[str, str, str]

MIN_PYTHON = (3, 12)
MIN_FREE_MB = 100
OPTIONAL_PACKAGES = {
    "psycopg": "PostgreSQL driver",
    "pgvector": "vector search on PostgreSQL",
    "mcp": "MCP gateway",
}


def check_runtime(version: tuple[int, ...] | None = None) -> list[Row]:
    """Python version, then the optional packages (missing ones are a warning only)."""
    version = version or tuple(sys.version_info[:3])
    found = ".".join(str(n) for n in version[:3])
    need = ".".join(str(n) for n in MIN_PYTHON)
    if tuple(version[:2]) < MIN_PYTHON:
        rows = [("Python", "FAIL", f"{found} found, {need} or newer is required")]
    else:
        rows = [("Python", "OK", found)]
    for package, purpose in OPTIONAL_PACKAGES.items():
        if importlib.util.find_spec(package):
            rows.append((f"Package {package}", "OK", "installed"))
        else:
            rows.append((f"Package {package}", "WARN", f"not installed ({purpose} unavailable)"))
    return rows


def check_storage(path: Path, min_free_mb: int = MIN_FREE_MB) -> Row:
    """The observation directory must be writable and have some room left."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path):
            pass
        free_mb = shutil.disk_usage(path).free // (1024 * 1024)
    except OSError as exc:
        return ("Storage", "FAIL", f"{path} is not writable: {exc.strerror or exc}")
    if free_mb < min_free_mb:
        return ("Storage", "WARN", f"{path}: only {free_mb} MB free (below {min_free_mb} MB)")
    return ("Storage", "OK", f"{path} is writable, {free_mb} MB free")


def check_database(engine: Any) -> Row:
    """Open a connection and run a trivial query."""
    from sqlalchemy import text

    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001 - reported, not raised
        return ("Database connection", "FAIL", f"{type(exc).__name__}: {exc}"[:200])
    return ("Database connection", "OK", f"{engine.dialect.name} answered")


def _redis_client(url: str) -> Any:
    import redis

    return redis.Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)


def check_redis(
    url: str | None = None, client_factory: Callable[[str], Any] = _redis_client
) -> Row:
    """Ping Redis when REDIS_URL is set; otherwise report that the check was skipped."""
    url = os.environ.get("REDIS_URL") if url is None else url
    if not url:
        return ("Redis", "OK", "skipped, REDIS_URL is not set")
    parts = urlsplit(url)
    where = f"{parts.hostname or 'unknown host'}:{parts.port or 6379}"
    try:
        client_factory(url).ping()
    except ImportError:
        return ("Redis", "WARN", f"{where}: the redis package is not installed")
    except Exception as exc:  # noqa: BLE001 - reported, not raised
        return ("Redis", "FAIL", f"{where} did not answer ({type(exc).__name__})")
    return ("Redis", "OK", f"{where} answered PING")


def run_checks(engine: Any, storage_dir: Path) -> list[Row]:
    return [
        *check_runtime(),
        check_storage(storage_dir),
        check_database(engine),
        check_redis(),
    ]
