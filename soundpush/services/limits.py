"""Deployment-tunable user, job and workspace storage quotas.

Every limit is read from the environment at call time so operators can tune a
deployment without a code change and tests can exercise boundaries cheaply.
Invalid or non-positive values fall back to the documented default.
"""

from __future__ import annotations

import os
from pathlib import Path


def _positive_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def max_users() -> int:
    return _positive_env("SOUNDPUSH_MAX_USERS", 50)


def max_sync_jobs() -> int:
    return _positive_env("SOUNDPUSH_MAX_SYNC_JOBS", 50)


def max_active_transfers() -> int:
    return _positive_env("SOUNDPUSH_MAX_ACTIVE_TRANSFERS", 5)


def max_import_jobs() -> int:
    return _positive_env("SOUNDPUSH_MAX_IMPORT_JOBS", 100)


def max_active_imports() -> int:
    return _positive_env("SOUNDPUSH_MAX_ACTIVE_IMPORTS", 10)


def max_saved_tracks() -> int:
    return _positive_env("SOUNDPUSH_MAX_SAVED_TRACKS", 20_000)


def workspace_quota_bytes() -> int:
    default_mb = _positive_env("SOUNDPUSH_WORKSPACE_QUOTA_MB", 512)
    return _positive_env("SOUNDPUSH_WORKSPACE_QUOTA_BYTES", default_mb * 1024 * 1024)


def dir_size_bytes(root: Path | str) -> int:
    """Best-effort recursive size of regular files below root (never follows symlinks)."""
    base = Path(root)
    if not base.exists():
        return 0
    total = 0
    for directory, _dirs, files in os.walk(base, followlinks=False):
        for name in files:
            path = Path(directory) / name
            try:
                if path.is_symlink():
                    continue
                total += path.stat().st_size
            except OSError:
                continue
    return total


class StorageQuotaExceeded(ValueError):
    """A workspace write would exceed the configured per-user storage quota."""


def enforce_storage_quota(root: Path | str, extra_bytes: int = 0) -> None:
    used = dir_size_bytes(root)
    if used + max(0, int(extra_bytes)) > workspace_quota_bytes():
        raise StorageQuotaExceeded(
            "Workspace storage quota exceeded. Remove downloads or backups, or ask the administrator to raise the limit."
        )
