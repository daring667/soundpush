"""Deployment feature flags and environment identity.

A single registry keeps switchable features consistent across HTTP routes,
background schedulers, the session payload and the frontend. Disabling a
feature never deletes user data: settings, schedules, libraries and history
stay on disk and become available again when the flag is removed.
"""

from __future__ import annotations

import os
from collections.abc import Iterable

FEATURE_NAMES = (
    "library",
    "playlists",
    "sync",
    "transfers",
    "imports",
    "playlist_backups",
    "mappings",
)

_ENVIRONMENT_ALIASES = {
    "production": "production",
    "prod": "production",
    "development": "development",
    "dev": "development",
    "test": "development",
}

# API path prefixes owned by each feature. RequestSecurity uses this map so a
# disabled feature is blocked even when the browser calls its API directly.
FEATURE_PATH_PREFIXES = (
    ("/api/library", "library"),
    ("/api/playlists", "playlists"),
    ("/api/links", "sync"),
    ("/api/sync", "sync"),
    ("/api/syncs", "sync"),
    ("/api/sync-history", "sync"),
    ("/api/transfers", "transfers"),
    ("/api/imports", "imports"),
    ("/api/playlist-backups", "playlist_backups"),
    ("/api/resolve-cache", "mappings"),
)

# Endpoints inside a still-enabled namespace that create work for a different
# feature. Exporting a library to a playlist starts an import job.
FEATURE_EXACT_PATHS = {
    "/api/library/export": "imports",
}


def _parse_names(raw: str | None) -> tuple[str, ...]:
    names = []
    for part in (raw or "").split(","):
        name = part.strip().lower()
        if name and name not in names:
            names.append(name)
    return tuple(names)


class FeatureFlags:
    """Immutable snapshot of deployment flags for one application instance."""

    def __init__(
        self,
        disabled: Iterable[str] = (),
        *,
        environment: str | None = None,
    ) -> None:
        known = set(FEATURE_NAMES)
        normalized = []
        for name in disabled:
            key = str(name).strip().lower()
            if not key:
                continue
            if key not in known:
                raise ValueError(
                    f"Unknown feature {key!r} in SOUNDPUSH_DISABLED_FEATURES; "
                    f"expected one of: {', '.join(FEATURE_NAMES)}"
                )
            if key not in normalized:
                normalized.append(key)
        self.disabled = tuple(normalized)
        resolved_env = _ENVIRONMENT_ALIASES.get(str(environment or "").strip().lower())
        if environment and resolved_env is None:
            raise ValueError(
                "SOUNDPUSH_ENVIRONMENT must be 'production' or 'development'"
            )
        self.environment = resolved_env or "production"

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> "FeatureFlags":
        env = os.environ if environ is None else environ
        raw = env.get("SOUNDPUSH_DISABLED_FEATURES", "")
        return cls(
            _parse_names(raw),
            environment=env.get("SOUNDPUSH_ENVIRONMENT") or "production",
        )

    @property
    def development(self) -> bool:
        return self.environment == "development"

    def enabled(self, feature: str) -> bool:
        if feature not in FEATURE_NAMES:
            raise KeyError(feature)
        return feature not in self.disabled

    def feature_for_path(self, path: str) -> str | None:
        if path in FEATURE_EXACT_PATHS:
            return FEATURE_EXACT_PATHS[path]
        for prefix, feature in FEATURE_PATH_PREFIXES:
            if path == prefix or path.startswith(prefix + "/"):
                return feature
        return None

    def as_dict(self) -> dict[str, bool]:
        return {name: self.enabled(name) for name in FEATURE_NAMES}

    def session_payload(self) -> dict[str, object]:
        return {
            "environment": self.environment,
            "development": self.development,
            "features": self.as_dict(),
        }

