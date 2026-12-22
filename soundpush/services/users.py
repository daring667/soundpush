"""Multi-user accounts, sessions, and personal saved-track library in SQLite."""

from __future__ import annotations

import hashlib
import math
import os
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from . import limits
from .private_files import owner_only
from ..providers import SUPPORTED_PROVIDER_SET

SESSION_TTL_SECONDS = 30 * 24 * 60 * 60
MAX_SESSIONS_PER_USER = 32
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 256
MAX_USERNAME_LENGTH = 64
MAX_DISPLAY_NAME_LENGTH = 80
DEFAULT_SECURITY_AUDIT_DAYS = 90

_USERNAME_RE = re.compile(r"^[\w.@+-]{2,64}$", re.UNICODE)


class UserStoreError(ValueError):
    """Base validation or state error for UserStore."""


class UsernameConflictError(UserStoreError):
    pass


class LastAdminError(UserStoreError):
    pass


class UserNotFoundError(UserStoreError):
    pass


class RegistrationLimitError(UserStoreError):
    """Open registration is closed because the user quota is full."""


def _hash_password(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=2**14,
        r=8,
        p=1,
        maxmem=32 * 1024**2,
    )


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _clean_username(username: object) -> str:
    if not isinstance(username, str):
        raise UserStoreError("Enter a valid username.")
    clean = username.strip()
    if not _USERNAME_RE.fullmatch(clean):
        raise UserStoreError(
            "Username must be 2 to 64 characters using letters, digits, or . _ @ + -"
        )
    return clean


def _clean_password(password: object) -> str:
    if not isinstance(password, str) or not password.strip():
        raise UserStoreError("Enter a password.")
    if len(password) < MIN_PASSWORD_LENGTH or len(password) > MAX_PASSWORD_LENGTH:
        raise UserStoreError(
            f"Password must be between {MIN_PASSWORD_LENGTH} and {MAX_PASSWORD_LENGTH} characters."
        )
    return password


def _clean_display_name(display_name: object, fallback: str = "") -> str:
    if display_name is None:
        return fallback
    if not isinstance(display_name, str):
        raise UserStoreError("Display name must be text.")
    clean = " ".join(display_name.split())[:MAX_DISPLAY_NAME_LENGTH]
    return clean or fallback


def _dedupe_key(
    provider: str, track_id: str, title: str, artist: str, isrc: str
) -> str:
    if provider and track_id:
        return f"prov:{provider}:{track_id}"
    if isrc:
        return f"isrc:{isrc.upper()}"
    return f"meta:{title.casefold()}|{artist.casefold()}"


def _user_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "username": row["username"],
        "display_name": row["display_name"] or row["username"],
        "role": row["role"],
        "disabled": bool(row["disabled"]),
        "created_at": row["created_at"],
        "last_login_at": row["last_login_at"],
    }


def _track_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "provider": row["provider"],
        "track_id": row["track_id"],
        "title": row["title"],
        "artist": row["artist"],
        "album": row["album"],
        "album_art": row["album_art"],
        "isrc": row["isrc"],
        "duration_ms": row["duration_ms"],
        "source_url": row["source_url"],
        "notes": row["notes"],
        "added_at": row["added_at"],
        "updated_at": row["updated_at"],
    }


class UserStore:
    """Thread-safe SQLite backing store for multi-user auth and personal libraries."""

    def __init__(self, data_dir: Path | str):
        self._dir = Path(data_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        owner_only(self._dir, directory=True)
        self._db_path = self._dir / "users.db"
        self._init_schema()
        if self._db_path.exists():
            owner_only(self._db_path)

    @property
    def db_path(self) -> Path:
        return self._db_path

    @contextmanager
    def _connect(self, *, immediate: bool = False):
        conn = sqlite3.connect(
            str(self._db_path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.create_function("CF", 1, lambda value: "" if value is None else str(value).casefold(), deterministic=True)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            if immediate:
                conn.execute("BEGIN IMMEDIATE")
            else:
                conn.execute("BEGIN")
            yield conn
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        # Older SQLite builds refuse to switch journal mode inside a
        # transaction, so enable WAL on its own connection first.
        conn = sqlite3.connect(str(self._db_path), timeout=30.0, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA journal_mode = WAL")
        finally:
            conn.close()
        with self._connect(immediate=True) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    display_name TEXT NOT NULL DEFAULT '',
                    password_salt BLOB NOT NULL,
                    password_hash BLOB NOT NULL,
                    role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('admin', 'user')),
                    disabled INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    last_login_at REAL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS saved_tracks (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    provider TEXT NOT NULL DEFAULT '',
                    track_id TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    artist TEXT NOT NULL DEFAULT '',
                    album TEXT NOT NULL DEFAULT '',
                    album_art TEXT NOT NULL DEFAULT '',
                    isrc TEXT NOT NULL DEFAULT '',
                    duration_ms INTEGER,
                    source_url TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    dedupe_key TEXT NOT NULL,
                    added_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(user_id, dedupe_key)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_saved_tracks_user_added ON saved_tracks(user_id, added_at DESC)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS security_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp REAL NOT NULL,
                    actor_id TEXT,
                    target_user_id TEXT,
                    action TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    request_id TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_security_audit_ts ON security_audit(timestamp)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_security_audit_target ON security_audit(target_user_id, timestamp)"
            )

    # -- security audit --------------------------------------------------------

    @staticmethod
    def _audit_retention_days() -> int:
        raw = os.getenv("SOUNDPUSH_SECURITY_AUDIT_DAYS", "").strip()
        if raw.isdigit():
            value = int(raw)
            if value > 0:
                return value
        return DEFAULT_SECURITY_AUDIT_DAYS

    def record_security_event(
        self,
        action: str,
        outcome: str,
        *,
        actor_id: str | None = None,
        target_user_id: str | None = None,
        request_id: str = "",
    ) -> None:
        """Append one immutable security-relevant event (never request bodies or secrets)."""
        clean_action = str(action)[:64]
        clean_outcome = str(outcome)[:32]
        clean_actor = str(actor_id)[:64] if actor_id else None
        clean_target = str(target_user_id)[:64] if target_user_id else None
        clean_request = str(request_id or "")[:64]
        now = time.time()
        cutoff = now - self._audit_retention_days() * 86400
        with self._connect(immediate=True) as conn:
            conn.execute(
                "DELETE FROM security_audit WHERE timestamp < ?", (cutoff,)
            )
            conn.execute(
                """
                INSERT INTO security_audit
                    (timestamp, actor_id, target_user_id, action, outcome, request_id)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (now, clean_actor, clean_target, clean_action, clean_outcome, clean_request),
            )

    @staticmethod
    def _security_audit_dict(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "timestamp": datetime.fromtimestamp(float(row["timestamp"]), UTC).isoformat(),
            "actor_id": row["actor_id"],
            "target_user_id": row["target_user_id"],
            "action": row["action"],
            "outcome": row["outcome"],
            "request_id": row["request_id"],
        }

    def list_security_audit(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
        action: str = "",
        outcome: str = "",
        actor_id: str = "",
        target_user_id: str = "",
    ) -> dict:
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        where = []
        params: list = []
        for column, value in (
            ("action", action),
            ("outcome", outcome),
            ("actor_id", actor_id),
            ("target_user_id", target_user_id),
        ):
            clean = str(value or "").strip()
            if clean:
                where.append(f"{column} = ?")
                params.append(clean)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        cutoff = time.time() - self._audit_retention_days() * 86400
        with self._connect(immediate=True) as conn:
            conn.execute("DELETE FROM security_audit WHERE timestamp < ?", (cutoff,))
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) AS c FROM security_audit{clause}", params
                ).fetchone()["c"]
            )
            rows = conn.execute(
                f"SELECT * FROM security_audit{clause} ORDER BY timestamp DESC, id DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        return {
            "entries": [self._security_audit_dict(row) for row in rows],
            "total": total,
            "limit": limit,
            "offset": offset,
        }

    # -- users -----------------------------------------------------------------

    def count_users(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()
            return int(row["c"])

    def create_user(
        self, username: str, password: str, *, display_name: str | None = None
    ) -> dict:
        clean_user = _clean_username(username)
        clean_pass = _clean_password(password)
        clean_name = _clean_display_name(display_name, fallback=clean_user)
        salt = secrets.token_bytes(16)
        pw_hash = _hash_password(clean_pass, salt)
        user_id = f"usr_{uuid.uuid4().hex[:12]}"
        now = time.time()

        with self._connect(immediate=True) as conn:
            # SQLite's built-in NOCASE folds ASCII only; usernames may be
            # Cyrillic or other Unicode. Compare with Python's casefold in the
            # same immediate transaction so the uniqueness check is atomic.
            existing = conn.execute(
                "SELECT 1 FROM users WHERE CF(username) = ?", (clean_user.casefold(),)
            ).fetchone()
            if existing is not None:
                raise UsernameConflictError("That username is already taken.")
            total = int(conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"])
            if total >= limits.max_users():
                raise RegistrationLimitError(
                    "Registration is closed: this SoundPush instance has reached its user limit."
                )
            # Public registration never grants administrator access. The owner
            # runs the explicit bootstrap command once for a fresh deployment.
            conn.execute(
                """
                INSERT INTO users (
                    id, username, display_name, password_salt, password_hash,
                    role, disabled, created_at, last_login_at
                ) VALUES (?, ?, ?, ?, ?, 'user', 0, ?, ?)
                """,
                (user_id, clean_user, clean_name, salt, pw_hash, now, now),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return _user_dict(row)

    def create_admin(
        self, username: str, password: str, *, display_name: str | None = None
    ) -> dict:
        """Create an administrator explicitly (CLI bootstrap, never public HTTP)."""
        clean_user = _clean_username(username)
        clean_pass = _clean_password(password)
        clean_name = _clean_display_name(display_name, fallback=clean_user)
        salt = secrets.token_bytes(16)
        pw_hash = _hash_password(clean_pass, salt)
        user_id = f"usr_{uuid.uuid4().hex[:12]}"
        now = time.time()
        with self._connect(immediate=True) as conn:
            existing = conn.execute(
                "SELECT 1 FROM users WHERE CF(username) = ?", (clean_user.casefold(),)
            ).fetchone()
            if existing is not None:
                raise UsernameConflictError("That username is already taken.")
            conn.execute(
                """
                INSERT INTO users (
                    id, username, display_name, password_salt, password_hash,
                    role, disabled, created_at, last_login_at
                ) VALUES (?, ?, ?, ?, ?, 'admin', 0, ?, ?)
                """,
                (user_id, clean_user, clean_name, salt, pw_hash, now, now),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return _user_dict(row)

    def authenticate(self, username: str, password: str) -> tuple[dict | None, str | None]:
        if not isinstance(username, str) or not isinstance(password, str) or not username.strip() or not password:
            return None, "invalid"
        clean_user = username.strip()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE CF(username) = ?", (clean_user.casefold(),)
            ).fetchone()
        if row is None:
            # Constant-time decoy scrypt work so enumeration timing is muted.
            _hash_password(password, b"soundpush-decoy!")
            return None, "invalid"
        candidate = _hash_password(password, bytes(row["password_salt"]))
        if not secrets.compare_digest(bytes(row["password_hash"]), candidate):
            return None, "invalid"
        if row["disabled"]:
            return None, "disabled"
        now = time.time()
        with self._connect(immediate=True) as conn:
            conn.execute(
                "UPDATE users SET last_login_at = ? WHERE id = ?", (now, row["id"])
            )
            fresh = conn.execute(
                "SELECT * FROM users WHERE id = ?", (row["id"],)
            ).fetchone()
        return _user_dict(fresh), None

    def get_user(self, user_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return _user_dict(row) if row is not None else None

    def list_users(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT u.*, COUNT(t.id) AS saved_tracks_count
                FROM users u
                LEFT JOIN saved_tracks t ON t.user_id = u.id
                GROUP BY u.id
                ORDER BY u.created_at ASC
                """
            ).fetchall()
            out = []
            for row in rows:
                item = _user_dict(row)
                item["saved_tracks_count"] = int(row["saved_tracks_count"])
                out.append(item)
            return out

    def update_user(
        self,
        user_id: str,
        *,
        role: str | None = None,
        disabled: bool | None = None,
        display_name: str | None = None,
    ) -> dict:
        if role is not None and role not in {"admin", "user"}:
            raise UserStoreError("Role must be 'admin' or 'user'.")
        with self._connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if row is None:
                raise UserNotFoundError("User not found.")
            next_role = role if role is not None else row["role"]
            next_disabled = bool(disabled) if disabled is not None else bool(row["disabled"])
            if row["role"] == "admin" and not row["disabled"] and (next_role != "admin" or next_disabled):
                other_admins = int(
                    conn.execute(
                        "SELECT COUNT(*) AS c FROM users WHERE role = 'admin' AND disabled = 0 AND id != ?",
                        (user_id,),
                    ).fetchone()["c"]
                )
                if other_admins == 0:
                    raise LastAdminError("At least one active administrator is required.")
            next_name = (
                _clean_display_name(display_name, fallback=row["username"])
                if display_name is not None
                else row["display_name"]
            )
            conn.execute(
                "UPDATE users SET role = ?, disabled = ?, display_name = ? WHERE id = ?",
                (next_role, 1 if next_disabled else 0, next_name, user_id),
            )
            if next_disabled:
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return _user_dict(updated)

    def delete_user(self, user_id: str) -> bool:
        with self._connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if row is None:
                raise UserNotFoundError("User not found.")
            if row["role"] == "admin" and not row["disabled"]:
                other_admins = int(
                    conn.execute(
                        "SELECT COUNT(*) AS c FROM users WHERE role = 'admin' AND disabled = 0 AND id != ?",
                        (user_id,),
                    ).fetchone()["c"]
                )
                if other_admins == 0:
                    raise LastAdminError("Cannot delete the last active administrator.")
            conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            return True

    # -- sessions --------------------------------------------------------------

    def create_session(self, user_id: str, ttl: int = SESSION_TTL_SECONDS) -> str:
        token = secrets.token_urlsafe(32)
        digest = _token_hash(token)
        now = time.time()
        expires = now + ttl
        with self._connect(immediate=True) as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            conn.execute(
                "INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (digest, user_id, now, expires),
            )
            rows = conn.execute(
                "SELECT token_hash FROM sessions WHERE user_id = ? ORDER BY created_at DESC",
                (user_id,),
            ).fetchall()
            if len(rows) > MAX_SESSIONS_PER_USER:
                stale = [(r["token_hash"],) for r in rows[MAX_SESSIONS_PER_USER:]]
                conn.executemany("DELETE FROM sessions WHERE token_hash = ?", stale)
        return token

    def get_session_user(self, token: str | None) -> dict | None:
        if not token or not isinstance(token, str):
            return None
        digest = _token_hash(token)
        now = time.time()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT u.*, s.expires_at AS session_expires
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token_hash = ?
                """,
                (digest,),
            ).fetchone()
        if row is None:
            return None
        if row["session_expires"] <= now or row["disabled"]:
            with self._connect(immediate=True) as conn:
                conn.execute("DELETE FROM sessions WHERE token_hash = ?", (digest,))
            return None
        return _user_dict(row)

    def delete_session(self, token: str | None) -> None:
        if not token or not isinstance(token, str):
            return
        digest = _token_hash(token)
        with self._connect(immediate=True) as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (digest,))

    def delete_user_sessions(self, user_id: str) -> None:
        with self._connect(immediate=True) as conn:
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))

    # -- saved tracks library --------------------------------------------------

    def count_tracks(self, user_id: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM saved_tracks WHERE user_id = ?", (user_id,)
            ).fetchone()
            return int(row["c"])

    def total_tracks_count(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM saved_tracks").fetchone()
            return int(row["c"])

    def list_tracks(
        self,
        user_id: str,
        *,
        query: str = "",
        provider: str = "",
        offset: int = 0,
        limit: int = 100,
    ) -> dict:
        offset = max(0, int(offset))
        limit = max(1, min(int(limit), 500))
        where = ["user_id = ?"]
        params: list = [user_id]
        clean_provider = str(provider or "").strip().lower()
        if clean_provider:
            where.append("provider = ?")
            params.append(clean_provider)
        clean_query = str(query or "").strip().casefold()
        if clean_query:
            like = f"%{clean_query}%"
            where.append(
                "(CF(title) LIKE ? OR CF(artist) LIKE ? OR CF(album) LIKE ? OR CF(isrc) LIKE ? OR CF(notes) LIKE ?)"
            )
            params.extend([like, like, like, like, like])
        clause = " AND ".join(where)
        with self._connect() as conn:
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) AS c FROM saved_tracks WHERE {clause}", params
                ).fetchone()["c"]
            )
            rows = conn.execute(
                f"SELECT * FROM saved_tracks WHERE {clause} ORDER BY added_at DESC, id DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            prov_rows = conn.execute(
                "SELECT DISTINCT provider FROM saved_tracks WHERE user_id = ? AND provider != '' ORDER BY provider",
                (user_id,),
            ).fetchall()
        return {
            "total": total,
            "tracks": [_track_dict(r) for r in rows],
            "providers": [r["provider"] for r in prov_rows],
        }

    def get_tracks_by_ids(self, user_id: str, track_ids: list[str] | None = None) -> list[dict]:
        with self._connect() as conn:
            if track_ids is None:
                rows = conn.execute(
                    "SELECT * FROM saved_tracks WHERE user_id = ? ORDER BY added_at DESC, id DESC",
                    (user_id,),
                ).fetchall()
            elif not track_ids:
                # Explicitly selected nothing must not mean "the whole library".
                rows = []
            else:
                placeholders = ",".join("?" for _ in track_ids)
                rows = conn.execute(
                    f"SELECT * FROM saved_tracks WHERE user_id = ? AND id IN ({placeholders}) ORDER BY added_at DESC",
                    [user_id, *track_ids],
                ).fetchall()
        return [_track_dict(r) for r in rows]

    def add_tracks(self, user_id: str, items: list[dict]) -> dict:
        if not items:
            raise UserStoreError("Provide at least one track.")
        now = time.time()
        added_rows = []
        skipped = 0
        with self._connect(immediate=True) as conn:
            current_total = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM saved_tracks WHERE user_id = ?", (user_id,)
                ).fetchone()["c"]
            )
            track_limit = limits.max_saved_tracks()
            for item in items:
                if not isinstance(item, dict):
                    raise UserStoreError("Each track must be an object.")
                title = str(item.get("title") or item.get("name") or "").strip()[:300]
                if not title:
                    raise UserStoreError("Track title is required.")
                artist = str(item.get("artist") or "").strip()[:300]
                album = str(item.get("album") or "").strip()[:300]
                album_art = str(item.get("album_art") or item.get("image") or "").strip()[:1000]
                isrc = str(item.get("isrc") or "").strip().upper()[:32]
                provider = str(item.get("provider") or "").strip().lower()
                if provider and provider not in SUPPORTED_PROVIDER_SET and provider != "manual":
                    raise UserStoreError(f"Unsupported provider: {provider}")
                track_id = str(item.get("track_id") or "").strip()[:200]
                source_url = str(item.get("source_url") or item.get("external_url") or "").strip()[:1000]
                notes = str(item.get("notes") or "").strip()[:500]
                duration = item.get("duration_ms")
                if duration is None:
                    duration_ms = None
                elif (
                    isinstance(duration, bool)
                    or not isinstance(duration, (int, float))
                    or not math.isfinite(duration)
                    or duration < 0
                    or duration > 2**63 - 1
                ):
                    raise UserStoreError(
                        "duration_ms must be a non-negative finite number of milliseconds."
                    )
                else:
                    duration_ms = int(duration)
                dkey = _dedupe_key(provider, track_id, title, artist, isrc)
                existing = conn.execute(
                    "SELECT id FROM saved_tracks WHERE user_id = ? AND dedupe_key = ?",
                    (user_id, dkey),
                ).fetchone()
                if existing is not None:
                    skipped += 1
                    continue
                if current_total + len(added_rows) >= track_limit:
                    raise UserStoreError(
                        f"Saved-track limit reached. Maximum is {track_limit} tracks per user."
                    )
                pk = f"trk_{uuid.uuid4().hex[:16]}"
                conn.execute(
                    """
                    INSERT INTO saved_tracks (
                        id, user_id, provider, track_id, title, artist, album, album_art,
                        isrc, duration_ms, source_url, notes, dedupe_key, added_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pk, user_id, provider, track_id, title, artist, album, album_art,
                        isrc, duration_ms, source_url, notes, dkey, now, now,
                    ),
                )
                row = conn.execute("SELECT * FROM saved_tracks WHERE id = ?", (pk,)).fetchone()
                added_rows.append(_track_dict(row))
        return {"added": len(added_rows), "skipped": skipped, "tracks": added_rows}

    def update_track(self, user_id: str, item_id: str, patch: dict) -> dict:
        with self._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT * FROM saved_tracks WHERE id = ? AND user_id = ?",
                (item_id, user_id),
            ).fetchone()
            if row is None:
                raise UserNotFoundError("Saved track not found.")
            title = str(patch.get("title", row["title"]) or "").strip()[:300]
            if not title:
                raise UserStoreError("Track title cannot be blank.")
            artist = str(patch.get("artist", row["artist"]) or "").strip()[:300]
            album = str(patch.get("album", row["album"]) or "").strip()[:300]
            isrc = str(patch.get("isrc", row["isrc"]) or "").strip().upper()[:32]
            source_url = str(patch.get("source_url", row["source_url"]) or "").strip()[:1000]
            notes = str(patch.get("notes", row["notes"]) or "").strip()[:500]
            provider = str(patch.get("provider", row["provider"]) or "").strip().lower()
            if provider and provider not in SUPPORTED_PROVIDER_SET and provider != "manual":
                raise UserStoreError(f"Unsupported provider: {provider}")
            track_id = str(patch.get("track_id", row["track_id"]) or "").strip()[:200]
            dkey = _dedupe_key(provider, track_id, title, artist, isrc)
            dup = conn.execute(
                "SELECT id FROM saved_tracks WHERE user_id = ? AND dedupe_key = ? AND id != ?",
                (user_id, dkey, item_id),
            ).fetchone()
            if dup is not None:
                raise UserStoreError("Another saved track already matches this track.")
            now = time.time()
            conn.execute(
                """
                UPDATE saved_tracks
                SET title = ?, artist = ?, album = ?, isrc = ?, source_url = ?, notes = ?,
                    provider = ?, track_id = ?, dedupe_key = ?, updated_at = ?
                WHERE id = ? AND user_id = ?
                """,
                (title, artist, album, isrc, source_url, notes, provider, track_id, dkey, now, item_id, user_id),
            )
            updated = conn.execute("SELECT * FROM saved_tracks WHERE id = ?", (item_id,)).fetchone()
            return _track_dict(updated)

    def delete_track(self, user_id: str, item_id: str) -> bool:
        with self._connect(immediate=True) as conn:
            cur = conn.execute(
                "DELETE FROM saved_tracks WHERE id = ? AND user_id = ?", (item_id, user_id)
            )
            return cur.rowcount > 0
