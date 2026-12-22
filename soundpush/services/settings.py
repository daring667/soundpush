"""SettingsStore — the UI's single source of truth for engine config.

`settings.json` holds everything the wizard and settings page manage (provider
app credentials, sync options, download/Jellyfin config). On save it also
regenerates a managed env file (`app.env`) and updates `os.environ`.

Why a managed env file: the engine reads `os.getenv(...)` and reloads its env
each pass via `load_dotenv(..., override=True)`. `override=True` makes the file
win over the process environment, so a stale hand-edited `.env` would clobber a
freshly wizard-saved token. Pointing the engine at THIS file (via SOUNDPUSH_ENV_FILE,
wired in the app factory) makes wizard saves authoritative instead.
"""

import json
import logging
import os
import threading
from pathlib import Path

from .private_files import owner_only, write_private_text

logger = logging.getLogger(__name__)


# Provider adapters still inherit part of their runtime configuration through
# ``os.environ``.  Root settings projection and account-profile activation must
# therefore serialize on the same lock: otherwise a settings request can swap
# credentials while a target call is in flight.
_ENV_LOCK = threading.RLock()


def _scalar(v):
    return v is not None and not isinstance(v, (dict, list))


# Default source mode for Create Playlist. Options: "text", "file", "url".
CREATE_PLAYLIST_DEFAULT_SOURCE = "file"
VALID_CREATE_PLAYLIST_DEFAULT_SOURCES = frozenset({"text", "file", "url"})

# Non-secret UI defaults applied when a key is absent from settings.json.
# Keep this narrow: only values the Settings page / Create Playlist wizard
# expect to exist without an explicit save.
DEFAULT_SETTINGS = {
    "create_playlist_default_source": CREATE_PLAYLIST_DEFAULT_SOURCE,
}


def _open_private(path):
    """Open for writing with owner-only perms (0o600) from creation — these files
    hold OAuth secrets and service tokens. Windows also receives a protected
    DACL for the current process user, SYSTEM and Administrators."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        owner_only(path)
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "w", encoding="utf-8")


class SettingsStore:
    def __init__(self, dir=None, *, project_env=True, base_env=None, managed_env_keys=None):
        # Default to $SOUNDPUSH_DATA_DIR (Docker points it at the /data bind mount) so
        # wizard-saved config + OAuth secrets land on the persistent volume, not
        # the container's ephemeral filesystem. Falls back to a local ./data.
        self._dir = Path(dir or os.getenv("SOUNDPUSH_DATA_DIR") or "data")
        self._dir.mkdir(parents=True, exist_ok=True)
        owner_only(self._dir, directory=True)
        self._json = self._dir / "settings.json"
        self._backup = self._dir / "settings.json.bak"
        self._corrupt_copy = self._dir / "settings.json.corrupt"
        self.env_path = str(self._dir / "app.env")
        self._project_env = project_env
        self._base_env = dict(base_env) if base_env is not None else None
        self._managed_env_keys = frozenset(managed_env_keys) if managed_env_keys is not None else None
        self._allowed_keys = None
        self._lock = threading.RLock()
        self.recovered_from_backup = False
        self.corruption_detected = False
        self._data = self._read()

    @property
    def allowed_keys(self):
        return self._allowed_keys

    def restrict_to(self, keys):
        """Treat stored web settings as data, never arbitrary process options.

        Keep unsupported legacy values in JSON for operator review, but do not
        return, export or reactivate them. apply_to_env regenerates app.env
        before the engine can reload an older, unsafe managed file.
        """
        self._allowed_keys = frozenset(keys)

    def _values(self):
        return {key: value for key, value in self._data.items()
                if self._allowed_keys is None or key in self._allowed_keys}

    @property
    def data_dir(self):
        """Persistent application-data directory for sibling service caches."""
        return self._dir

    @staticmethod
    def _read_file(path):
        """Return (kind, payload) where kind is ok/missing/damaged/error."""
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
        except FileNotFoundError:
            return "missing", None
        except json.JSONDecodeError as exc:
            return "damaged", f"invalid JSON at line {exc.lineno} column {exc.colno}"
        except (OSError, UnicodeDecodeError) as exc:
            return "error", type(exc).__name__
        if not isinstance(raw, dict):
            return "damaged", "top-level JSON value is not an object"
        return "ok", raw

    def _read(self):
        kind, data = self._read_file(self._json)
        if kind == "ok":
            return data
        if kind == "missing":
            return {}
        if kind == "error":
            logger.error("Could not read settings file %s (%s); using defaults", self._json, data)
            return {}
        self.corruption_detected = True
        logger.error(
            "Settings file %s is corrupted (%s); preserving a copy and trying the last good backup",
            self._json, data,
        )
        try:
            raw_text = self._json.read_text(encoding="utf-8", errors="replace")
            write_private_text(self._corrupt_copy, raw_text)
        except OSError:
            logger.exception("Could not preserve a copy of the corrupted settings file")
        backup_kind, backup = self._read_file(self._backup)
        if backup_kind == "ok":
            self.recovered_from_backup = True
            try:
                write_private_text(self._json, json.dumps(backup, indent=2))
            except OSError:
                logger.exception("Could not restore settings from backup")
            logger.warning("Recovered SoundPush settings from %s", self._backup)
            return backup
        # Without a usable backup, keep the quarantined copy and start clean
        # so a later save can create a fresh valid settings.json.
        try:
            self._json.unlink(missing_ok=True)
        except OSError:
            logger.exception("Could not move the corrupted settings file aside")
        logger.error("No valid backup found at %s; starting with empty settings", self._backup)
        return {}

    def load(self):
        with self._lock:
            data = dict(DEFAULT_SETTINGS)
            data.update(self._values())
            return data

    def has_persisted_values(self):
        """True only when settings.json actually contained data.

        ``load()`` always merges effective UI defaults, so callers that need to
        distinguish "empty store" from "defaults only" must use this instead of
        truthiness of ``load()``.
        """
        with self._lock:
            return bool(self._values())

    def get(self, key, default=None):
        with self._lock:
            if key in self._values():
                return self._data[key]
            if default is not None:
                return default
            return DEFAULT_SETTINGS.get(key)

    def _write_json(self):
        payload = json.dumps(self._data, indent=2)
        try:
            write_private_text(self._backup, payload)
        except OSError:
            logger.exception("Could not update the settings backup copy")
        write_private_text(self._json, payload)

    def save(self, values):
        """Merge non-None `values`, persist json + env file, apply to os.environ."""
        if self._allowed_keys is not None and set(values) - self._allowed_keys:
            raise ValueError("Unsupported managed setting.")
        with self._lock, _ENV_LOCK:
            # Read-modify-write is serialized in-process and refreshed from disk
            # so two stores pointing at the same directory never drop each
            # other's fields.  A half-written file can never be observed because
            # both writes replace their target atomically.
            current = self._read()
            current.update({k: v for k, v in values.items() if v is not None})
            self._data = current
            self._write_json()
            self._render_env()
            if self._project_env:
                self.apply_to_env()

    def _render_env(self):
        # Shell quote concatenation is not dotenv syntax. JSON double-quoted
        # strings keep embedded quotes/newlines within one physical assignment.
        lines = [f"{k}={json.dumps(str(v), ensure_ascii=False)}" for k, v in self._values().items() if _scalar(v)]
        write_private_text(self.env_path, "\n".join(lines) + "\n")

    def apply_to_env(self):
        """Project scalar settings into the process env (engine reads os.getenv)."""
        with _ENV_LOCK:
            self._render_env()
            if self._managed_env_keys is not None:
                base = self._base_env or {}
                for k in self._managed_env_keys:
                    if k in base:
                        os.environ[k] = base[k]
                    else:
                        os.environ.pop(k, None)
                os.environ["SOUNDPUSH_DATA_DIR"] = str(self._dir)
                os.environ["SOUNDPUSH_ENV_FILE"] = self.env_path
            with self._lock:
                items = list(self._values().items())
            for k, v in items:
                if _scalar(v):
                    os.environ[k] = str(v)
