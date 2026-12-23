"""Persistent, resumable provider connection attempts.

Each user workspace owns one SQLite database (``connection_attempts.db``) that
survives page reloads and container restarts.  The store intentionally keeps the
provider-facing payload separate from the public status projection: device
codes and PKCE verifiers must never leak through ``GET /api/accounts``.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import time
from math import ceil
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..diagnostics import redact_text
from ..services.private_files import owner_only
from .qr import qr_svg

COOKIE = "soundpush_authorization"
TTL = 900
RETENTION = 24 * 3600
MAX_ACTIVE = 16

STATES = ("pending", "awaiting_user", "exchanging", "connected", "failed", "expired", "cancelled")
ACTIVE_STATES = ("pending", "awaiting_user", "exchanging")
TERMINAL_STATES = ("connected", "failed", "expired", "cancelled")


class PollTooSoon(ValueError):
    """A poll arrived before the provider's interval elapsed."""

    def __init__(self, retry_after: int):
        super().__init__("Polling too quickly. Wait a moment and try again.")
        self.retry_after = max(1, int(retry_after))


def with_query(url, **values):
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in values]
    return urlunsplit(parts._replace(query=urlencode(query + list(values.items()))))


def _hash(value):
    if not value:
        return None
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()


def _now():
    return time.time()


class ConnectionAttempts:
    """SQLite-backed store of short-lived provider connection transactions.

    Passing ``data_dir=None`` uses an in-memory database (used by unit tests
    that only exercise the state machine).  In the web application every
    workspace passes its own private data directory.
    """

    def __init__(self, data_dir=None):
        self._lock = threading.RLock()
        if data_dir is None:
            self.path = None
            connection = sqlite3.connect(
                ":memory:", check_same_thread=False, isolation_level=None
            )
        else:
            root = Path(data_dir)
            root.mkdir(parents=True, exist_ok=True)
            self.path = root / "connection_attempts.db"
            connection = sqlite3.connect(
                str(self.path), check_same_thread=False, isolation_level=None, timeout=10.0
            )
        connection.row_factory = sqlite3.Row
        self._db = connection
        with self._lock:
            self._db.execute("PRAGMA busy_timeout = 5000")
            if self.path is not None:
                # WAL must be enabled outside a transaction (production SQLite
                # is older than the local one).
                self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute(
                """
                CREATE TABLE IF NOT EXISTS connection_attempts (
                    nonce TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL,
                    provider TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL,
                    state TEXT NOT NULL,
                    owner_session_hash TEXT,
                    browser_hash TEXT,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    error_code TEXT,
                    error_detail TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    last_polled_at REAL
                )
                """
            )
            self._db.execute(
                "CREATE INDEX IF NOT EXISTS idx_connection_attempts_profile "
                "ON connection_attempts(profile_id, state)"
            )
            self._db.execute(
                "CREATE INDEX IF NOT EXISTS idx_connection_attempts_expires "
                "ON connection_attempts(expires_at)"
            )
            if self.path is not None and self.path.exists():
                try:
                    owner_only(self.path)
                except OSError:
                    pass

    # -- storage helpers ------------------------------------------------------

    def _begin(self):
        self._db.execute("BEGIN IMMEDIATE")

    def _commit(self):
        self._db.execute("COMMIT")

    def _rollback(self):
        try:
            self._db.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    def _row_dict(self, row):
        if row is None:
            return None
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        result = {
            "nonce": row["nonce"],
            "attempt_id": row["nonce"],
            "profile": row["profile_id"],
            "profile_id": row["profile_id"],
            "provider": row["provider"],
            "kind": row["kind"],
            "state": row["state"],
            "owner_session_hash": row["owner_session_hash"],
            "browser_hash": row["browser_hash"],
            "payload": payload,
            "error_code": row["error_code"],
            "error_detail": row["error_detail"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "expires_at": row["expires_at"],
            "last_polled_at": row["last_polled_at"],
        }
        # Flatten the payload for the compatibility fields used by the router
        # (`url`, `redirect_uri`, `code_verifier`, `device_code`, ...).
        for key, value in payload.items():
            result.setdefault(key, value)
        return result

    def _fetch(self, nonce):
        row = self._db.execute(
            "SELECT * FROM connection_attempts WHERE nonce = ?", (str(nonce or ""),)
        ).fetchone()
        return self._row_dict(row)

    def _require_owner(self, attempt, owner_session):
        if owner_session is not None and (
            not owner_session
            or not attempt.get("owner_session_hash")
            or not secrets.compare_digest(
                attempt.get("owner_session_hash") or "", _hash(owner_session) or ""
            )
        ):
            raise ValueError("Authorization belongs to a different SoundPush session. Connect again.")

    @staticmethod
    def _require_browser(attempt, browser):
        if browser is not None and (
            not browser
            or not attempt.get("browser_hash")
            or not secrets.compare_digest(
                attempt.get("browser_hash") or "", _hash(browser) or ""
            )
        ):
            raise ValueError("Authorization belongs to a different browser. Connect again.")

    def _expire_one(self, nonce, now):
        self._db.execute(
            """
            UPDATE connection_attempts
               SET state = 'expired', updated_at = ?,
                   error_code = COALESCE(error_code, 'attempt_expired'),
                   error_detail = COALESCE(error_detail, 'The connection attempt expired. Start again.')
             WHERE nonce = ? AND state IN ('pending', 'awaiting_user', 'exchanging')
               AND expires_at <= ?
            """,
            (now, nonce, now),
        )

    def expire_stale(self, *, now=None, retention=RETENTION):
        """Move expired active attempts to ``expired`` and purge old rows."""
        now = _now() if now is None else float(now)
        with self._lock:
            self._begin()
            try:
                self._db.execute(
                    """
                    UPDATE connection_attempts
                       SET state = 'expired', updated_at = ?,
                           error_code = COALESCE(error_code, 'attempt_expired'),
                           error_detail = COALESCE(error_detail, 'The connection attempt expired. Start again.')
                     WHERE state IN ('pending', 'awaiting_user', 'exchanging')
                       AND expires_at <= ?
                    """,
                    (now, now),
                )
                self._db.execute(
                    "DELETE FROM connection_attempts WHERE expires_at <= ?",
                    (now - retention,),
                )
                self._commit()
            except BaseException:
                self._rollback()
                raise

    def close(self):
        with self._lock:
            try:
                self._db.close()
            except sqlite3.Error:
                pass

    # -- compatibility interface ---------------------------------------------

    def begin(self, profile, kind, *, include_profile=False, provider="", owner_session=None,
              browser=None, state="awaiting_user", expires_at=None, **data):
        if state not in STATES:
            raise ValueError("Unsupported connection attempt state.")
        now = _now()
        nonce = secrets.token_urlsafe(32)
        if include_profile:
            nonce = f"{profile}.{nonce}"
        owner_hash = _hash(owner_session) if owner_session is not None else None
        browser_hash = _hash(browser) if browser is not None else None
        expires = float(expires_at) if expires_at is not None else now + TTL
        payload = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
        with self._lock:
            self._begin()
            try:
                # Expire stale rows and enforce one active attempt per profile.
                self._db.execute(
                    """
                    UPDATE connection_attempts
                       SET state = 'expired', updated_at = ?,
                           error_code = COALESCE(error_code, 'attempt_expired'),
                           error_detail = COALESCE(error_detail, 'The connection attempt expired. Start again.')
                     WHERE state IN ('pending', 'awaiting_user', 'exchanging')
                       AND expires_at <= ?
                    """,
                    (now, now),
                )
                self._db.execute(
                    """
                    UPDATE connection_attempts
                       SET state = 'cancelled', updated_at = ?
                     WHERE profile_id = ? AND state IN ('pending', 'awaiting_user', 'exchanging')
                    """,
                    (now, str(profile)),
                )
                active = int(
                    self._db.execute(
                        "SELECT COUNT(*) AS c FROM connection_attempts "
                        "WHERE state IN ('pending', 'awaiting_user', 'exchanging')"
                    ).fetchone()["c"]
                )
                if active >= MAX_ACTIVE:
                    raise ValueError("Too many pending connections. Try again later.")
                self._db.execute(
                    """
                    INSERT INTO connection_attempts
                        (nonce, profile_id, provider, kind, state, owner_session_hash,
                         browser_hash, payload_json, error_code, error_detail,
                         created_at, updated_at, expires_at, last_polled_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, NULL)
                    """,
                    (nonce, str(profile), str(provider or ""), str(kind), state,
                     owner_hash, browser_hash, payload, now, now, expires),
                )
                self._commit()
            except BaseException:
                self._rollback()
                raise
        return nonce

    def get(self, nonce, profile, *, browser=None, owner_session=None, consume=False):
        now = _now()
        with self._lock:
            attempt = self._fetch(nonce)
            if not attempt or attempt["profile"] != str(profile):
                raise ValueError("Authorization attempt is missing or expired. Connect again.")
            self._require_owner(attempt, owner_session)
            if browser is not None:
                self._require_browser(attempt, browser)
            expired_now = False
            if attempt["state"] in ACTIVE_STATES and attempt["expires_at"] <= now:
                self._expire_one(attempt["nonce"], now)
                attempt = self._fetch(attempt["nonce"])
                expired_now = True
            if expired_now and not consume:
                raise ValueError("Authorization attempt is missing or expired. Connect again.")
            claimed = False
            if consume and attempt["state"] in ("pending", "awaiting_user"):
                self._begin()
                try:
                    cursor = self._db.execute(
                        """
                        UPDATE connection_attempts
                           SET state = 'exchanging', updated_at = ?
                         WHERE nonce = ?
                           AND state IN ('pending', 'awaiting_user')
                           AND expires_at > ?
                        """,
                        (now, attempt["nonce"], now),
                    )
                    self._commit()
                except BaseException:
                    self._rollback()
                    raise
                attempt = self._fetch(attempt["nonce"])
                claimed = cursor.rowcount == 1
            attempt["claimed"] = claimed
            return attempt

    def configure(self, nonce, **data):
        now = _now()
        with self._lock:
            self._begin()
            try:
                row = self._db.execute(
                    "SELECT * FROM connection_attempts WHERE nonce = ?", (str(nonce),)
                ).fetchone()
                if row is None:
                    raise ValueError("Authorization attempt is missing or expired. Connect again.")
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                except (TypeError, ValueError):
                    payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                state = data.pop("state", None)
                payload.update(data)
                if state in STATES and row["state"] in ACTIVE_STATES:
                    self._db.execute(
                        "UPDATE connection_attempts SET state = ?, updated_at = ? WHERE nonce = ?",
                        (state, now, str(nonce)),
                    )
                self._db.execute(
                    "UPDATE connection_attempts SET payload_json = ?, updated_at = ? WHERE nonce = ?",
                    (json.dumps(payload, separators=(",", ":"), ensure_ascii=False), now, str(nonce)),
                )
                self._commit()
            except BaseException:
                self._rollback()
                raise

    def device(self, profile, browser, code, *, owner_session=None):
        if not code:
            raise ValueError("Device authorization is missing or belongs to another browser. Connect again.")
        now = _now()
        with self._lock:
            rows = self._db.execute(
                """
                SELECT * FROM connection_attempts
                 WHERE profile_id = ? AND kind = 'device'
                 ORDER BY created_at DESC
                """,
                (str(profile),),
            ).fetchall()
            match = None
            for row in rows:
                attempt = self._row_dict(row)
                stored = str(attempt.get("device_code") or "")
                if stored and secrets.compare_digest(stored, str(code)):
                    match = attempt
                    break
            if match is None:
                raise ValueError("Device authorization is missing or belongs to another browser. Connect again.")
            self._require_owner(match, owner_session)
            if not browser or not match.get("browser_hash") or not secrets.compare_digest(
                match.get("browser_hash") or "", _hash(browser) or ""
            ):
                # An explicit browser is always required for device flows so a
                # different browser cannot drain or replay the same device_code.
                raise ValueError("Device authorization is missing or belongs to another browser. Connect again.")
            if match["state"] in ACTIVE_STATES and match["expires_at"] <= now:
                self._begin()
                try:
                    self._expire_one(match["nonce"], now)
                    self._commit()
                except BaseException:
                    self._rollback()
                    raise
                match = self._fetch(match["nonce"])
            return match["nonce"], match

    def bind(self, nonce, profile, browser, *, owner_session=None):
        now = _now()
        with self._lock:
            attempt = self._fetch(nonce)
            if not attempt or attempt["profile"] != str(profile):
                raise ValueError("Authorization attempt is missing or expired. Connect again.")
            if attempt["state"] in ACTIVE_STATES and attempt["expires_at"] <= now:
                self._begin()
                try:
                    self._expire_one(attempt["nonce"], now)
                    self._commit()
                except BaseException:
                    self._rollback()
                    raise
                raise ValueError("Authorization attempt is missing or expired. Connect again.")
            if attempt["state"] not in ("pending", "awaiting_user"):
                raise ValueError("Authorization attempt has already been used. Connect again.")
            self._require_owner(attempt, owner_session)
            if not browser:
                raise ValueError("Authorization belongs to a different browser. Connect again.")
            if attempt.get("browser_hash") and not secrets.compare_digest(
                attempt["browser_hash"], _hash(browser) or ""
            ):
                raise ValueError("Authorization already started in another browser.")
            if not attempt.get("browser_hash"):
                self._begin()
                try:
                    self._db.execute(
                        "UPDATE connection_attempts SET browser_hash = ?, updated_at = ? WHERE nonce = ?",
                        (_hash(browser), now, attempt["nonce"]),
                    )
                    self._commit()
                except BaseException:
                    self._rollback()
                    raise
                attempt = self._fetch(attempt["nonce"])
            return attempt

    def invalidate(self, profile):
        now = _now()
        with self._lock:
            self._db.execute(
                """
                UPDATE connection_attempts
                   SET state = 'cancelled', updated_at = ?
                 WHERE profile_id = ? AND state IN ('pending', 'awaiting_user', 'exchanging')
                """,
                (now, str(profile)),
            )

    def clear(self):
        with self._lock:
            self._db.execute("DELETE FROM connection_attempts")

    # -- connection-center interface -----------------------------------------

    def _public_view(self, attempt, *, now=None):
        if attempt is None:
            return None
        now = _now() if now is None else now
        kind = attempt["kind"]
        payload = attempt.get("payload") or {}
        view = {
            "attempt_id": attempt["nonce"],
            "nonce": attempt["nonce"],
            "profile_id": attempt["profile_id"],
            "provider": attempt["provider"],
            "kind": kind,
            "state": attempt["state"],
            "created_at": attempt["created_at"],
            "updated_at": attempt["updated_at"],
            "expires_at": attempt["expires_at"],
            "remaining_seconds": max(0, int(ceil(attempt["expires_at"] - now))),
            "error_code": attempt["error_code"],
            "error_detail": attempt["error_detail"],
        }
        if payload.get("error_id") is not None:
            view["error_id"] = payload.get("error_id")
        if kind == "device":
            for key in ("user_code", "verification_url", "interval"):
                if key in payload:
                    view[key] = payload[key]
        if kind == "redirect":
            if "redirect_uri" in payload:
                view["redirect_uri"] = payload["redirect_uri"]
        if payload.get("detail") is not None:
            view["detail"] = payload.get("detail")
        if payload.get("capabilities") is not None:
            view["capabilities"] = payload.get("capabilities")
        qr = payload.get("qr_svg")
        if qr is None and kind == "device" and view.get("verification_url"):
            try:
                qr = qr_svg(str(view["verification_url"]))
            except ValueError:
                qr = None
        if qr is not None:
            view["qr_svg"] = qr
        return view

    def get_status(self, nonce, *, profile=None, owner_session=None, browser=None):
        now = _now()
        with self._lock:
            attempt = self._fetch(nonce)
            if not attempt or (profile is not None and attempt["profile"] != str(profile)):
                raise ValueError("Authorization attempt is missing or expired. Connect again.")
            self._require_owner(attempt, owner_session)
            if browser is not None:
                self._require_browser(attempt, browser)
            if attempt["state"] in ACTIVE_STATES and attempt["expires_at"] <= now:
                self._begin()
                try:
                    self._expire_one(attempt["nonce"], now)
                    self._commit()
                except BaseException:
                    self._rollback()
                    raise
                attempt = self._fetch(attempt["nonce"])
            return self._public_view(attempt, now=now)

    def cancel(self, nonce, *, profile=None, owner_session=None, browser=None):
        now = _now()
        with self._lock:
            attempt = self._fetch(nonce)
            if not attempt or (profile is not None and attempt["profile"] != str(profile)):
                raise ValueError("Authorization attempt is missing or expired. Connect again.")
            self._require_owner(attempt, owner_session)
            if browser is not None and attempt.get("browser_hash"):
                self._require_browser(attempt, browser)
            if attempt["state"] in ("pending", "awaiting_user"):
                self._begin()
                try:
                    self._db.execute(
                        "UPDATE connection_attempts SET state = 'cancelled', updated_at = ? "
                        "WHERE nonce = ? AND state IN ('pending', 'awaiting_user')",
                        (now, attempt["nonce"]),
                    )
                    self._commit()
                except BaseException:
                    self._rollback()
                    raise
                attempt = self._fetch(attempt["nonce"])
            elif attempt["state"] in ACTIVE_STATES and attempt["expires_at"] <= now:
                self._begin()
                try:
                    self._expire_one(attempt["nonce"], now)
                    self._commit()
                except BaseException:
                    self._rollback()
                    raise
                attempt = self._fetch(attempt["nonce"])
            return self._public_view(attempt, now=now)

    def begin_poll(self, nonce, *, interval=5.0):
        """Record a poll and enforce a small minimum gap between provider calls."""
        now = _now()
        with self._lock:
            attempt = self._fetch(nonce)
            if attempt is None:
                raise ValueError("Device authorization is missing or belongs to another browser. Connect again.")
            if attempt["state"] in ACTIVE_STATES:
                if attempt["expires_at"] <= now:
                    self._expire_one(attempt["nonce"], now)
                    return self._fetch(attempt["nonce"])
                last = attempt.get("last_polled_at")
                try:
                    provider_interval = float(interval or 5.0)
                except (TypeError, ValueError):
                    provider_interval = 5.0
                gap = max(1.0, min(provider_interval, 30.0) - 0.5)
                if last is not None and now - float(last) < gap:
                    raise PollTooSoon(ceil(gap - (now - float(last))))
                self._db.execute(
                    "UPDATE connection_attempts SET last_polled_at = ?, updated_at = ? WHERE nonce = ?",
                    (now, now, attempt["nonce"]),
                )
                attempt = self._fetch(attempt["nonce"])
            return attempt

    def finish(self, nonce, state, *, error_code=None, error_detail=None, detail=None,
               capabilities=None, error_id=None):
        if state not in TERMINAL_STATES:
            raise ValueError("A connection attempt must finish in a terminal state.")
        now = _now()
        clean_detail = redact_text(error_detail) if error_detail else None
        with self._lock:
            self._begin()
            try:
                row = self._db.execute(
                    "SELECT * FROM connection_attempts WHERE nonce = ?", (str(nonce),)
                ).fetchone()
                if row is None:
                    raise ValueError("Authorization attempt is missing or expired. Connect again.")
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                except (TypeError, ValueError):
                    payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                if detail is not None:
                    payload["detail"] = redact_text(detail)
                if capabilities is not None:
                    payload["capabilities"] = sorted(capabilities)
                if error_id is not None:
                    payload["error_id"] = str(error_id)
                self._db.execute(
                    """
                    UPDATE connection_attempts
                       SET state = ?, updated_at = ?, payload_json = ?,
                           error_code = ?, error_detail = ?
                     WHERE nonce = ?
                    """,
                    (state, now, json.dumps(payload, separators=(",", ":"), ensure_ascii=False),
                     error_code, clean_detail, str(nonce)),
                )
                self._commit()
            except BaseException:
                self._rollback()
                raise
            return self._public_view(self._fetch(nonce), now=now)

    def summary_for_profiles(self, profiles=None, *, now=None):
        now = _now() if now is None else now
        with self._lock:
            self._begin()
            try:
                self._db.execute(
                    """
                    UPDATE connection_attempts
                       SET state = 'expired', updated_at = ?,
                           error_code = COALESCE(error_code, 'attempt_expired'),
                           error_detail = COALESCE(error_detail, 'The connection attempt expired. Start again.')
                     WHERE state IN ('pending', 'awaiting_user', 'exchanging')
                       AND expires_at <= ?
                    """,
                    (now, now),
                )
                self._commit()
            except BaseException:
                self._rollback()
                raise
            rows = self._db.execute(
                """
                SELECT * FROM connection_attempts
                 WHERE state IN ('pending', 'awaiting_user', 'exchanging')
                 ORDER BY created_at ASC
                """
            ).fetchall()
            summary = {}
            allowed = None if profiles is None else {str(p) for p in profiles}
            for row in rows:
                if allowed is not None and row["profile_id"] not in allowed:
                    continue
                attempt = self._row_dict(row)
                summary[attempt["profile_id"]] = self._public_view(attempt, now=now)
            return summary
