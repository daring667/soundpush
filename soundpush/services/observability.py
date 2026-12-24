"""Structured JSON logs and the in-app error events journal.

Two related observability primitives live here:

* :class:`ObservabilityService` owns ``data/observability.db`` (SQLite, WAL)
  and stores redacted failure records (``error_events``) for the owner's admin
  UI with fingerprint grouping and retention.
* structured JSON logging helpers write one redacted JSON object per line so
  ``podman logs``/journald output stays machine-readable and secret-free.

The module is intentionally leaf-like (only depends on ``diagnostics``) so the
web middleware and background services can share it without cycles.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import sqlite3
import sys
import threading
import time
import traceback
from datetime import datetime, timezone
from math import ceil
from pathlib import Path

from ..diagnostics import redact_data, redact_text
from .private_files import owner_only

DEFAULT_RETENTION_DAYS = 30
MAX_MESSAGE_LENGTH = 4000
MAX_DETAIL_LENGTH = 16000
MAX_METADATA_BYTES = 16000
LEVELS = ("debug", "info", "warning", "error", "critical")

_LOG_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "warn": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
}


def fingerprint(error_type: str = "", route: str = "", error_code: str = "", provider: str = "") -> str:
    """Stable grouping key: hash of error_type + route + error_code + provider."""
    raw = "|".join(str(part or "") for part in (error_type, route, error_code, provider))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _redacted_metadata(metadata) -> str:
    clean = redact_data(metadata or {})
    try:
        text = json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        text = json.dumps({"unserializable": type(metadata).__name__})
    if len(text.encode("utf-8")) > MAX_METADATA_BYTES:
        text = json.dumps({"truncated": True, "keys": list(clean)[:50] if isinstance(clean, dict) else []})
    return text


def _clean_text(value) -> str | None:
    if value is None or value == "":
        return None
    return redact_text(str(value))[:MAX_MESSAGE_LENGTH]


def _clean_detail(value) -> str | None:
    if value is None or value == "":
        return None
    return redact_text(str(value))[:MAX_DETAIL_LENGTH]


def _clean_field(value) -> str | None:
    if value is None or value == "":
        return None
    return redact_text(str(value))[:256]


def _clean_json(value):
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {str(key): _clean_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean_json(item) for item in value]
    return value


def log_structured(level: str, event: str, *, logger_name: str = "soundpush", message: str = "",
                   detail: str | None = None, **fields) -> dict:
    """Emit one structured, redacted JSON log record.

    Fields explicitly passed as keyword arguments become top-level JSON keys;
    ``None`` values are omitted. Request/response bodies and headers are never
    accepted here — callers pass only safe metadata.
    """
    lvl = str(level or "info").lower()
    payload = {
        "ts": _iso_utc(time.time()),
        "level": (lvl if lvl != "warn" else "warning").upper(),
        "logger": logger_name,
        "event": _clean_field(event) or "event",
    }
    safe_message = _clean_text(message)
    if safe_message is not None:
        payload["message"] = safe_message
    safe_detail = _clean_detail(detail)
    if safe_detail is not None:
        payload["detail"] = safe_detail
    for key, value in fields.items():
        if value is None:
            continue
        if key in {"message", "detail", "ts", "level", "logger", "event"}:
            continue
        if isinstance(value, (dict, list)):
            payload[key] = _clean_json(value)
        elif isinstance(value, (int, float, bool)):
            payload[key] = value
        else:
            payload[key] = _clean_field(value)
    logger = logging.getLogger(logger_name)
    logger.log(_LOG_LEVELS.get(lvl, logging.INFO), payload["event"], extra={"soundpush_payload": payload})
    return payload


def format_log_record(record: logging.LogRecord) -> str:
    """JSON formatter used for both structured payloads and legacy log lines."""
    payload = getattr(record, "soundpush_payload", None)
    if not isinstance(payload, dict):
        payload = {
            "ts": _iso_utc(record.created),
            "level": record.levelname,
            "logger": record.name,
            "event": record.name,
            "message": redact_text(record.getMessage()),
        }
        if record.exc_info:
            payload["detail"] = redact_text("".join(traceback.format_exception(*record.exc_info)))
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return format_log_record(record)


_configure_logging_lock = threading.Lock()


def configure_json_logging(stream=None) -> logging.Logger:
    """Attach the JSON handler to the ``soundpush`` logger exactly once."""
    logger = logging.getLogger("soundpush")
    with _configure_logging_lock:
        if not any(getattr(handler, "_soundpush_json", False) for handler in logger.handlers):
            handler = logging.StreamHandler(stream or sys.stderr)
            handler.setFormatter(JsonLogFormatter())
            handler._soundpush_json = True
            logger.addHandler(handler)
            logger.propagate = False
            if logger.level == logging.NOTSET or logger.level > logging.INFO:
                logger.setLevel(logging.INFO)
        elif stream is not None:
            for handler in logger.handlers:
                if getattr(handler, "_soundpush_json", False):
                    handler.setStream(stream)
        # Uvicorn installs its own plain-text handlers before importing the app.
        # Keep startup/access lines in the same redacted JSON stream when present;
        # when tests create the app without uvicorn there are simply no handlers.
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            for handler in logging.getLogger(name).handlers:
                if not isinstance(handler.formatter, JsonLogFormatter):
                    handler.setFormatter(JsonLogFormatter())
    return logger


class ObservabilityService:
    """SQLite journal of failures + JSON logging for one SoundPush deployment."""

    def __init__(self, data_dir=None, *, retention_days: int | None = None):
        self._lock = threading.RLock()
        self._retention_days = retention_days
        if data_dir is None:
            self.path = None
            connection = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
        else:
            root = Path(data_dir)
            root.mkdir(parents=True, exist_ok=True)
            try:
                owner_only(root, directory=True)
            except OSError:
                pass
            self.path = root / "observability.db"
            connection = sqlite3.connect(
                str(self.path), timeout=30.0, check_same_thread=False, isolation_level=None
            )
        connection.row_factory = sqlite3.Row
        self._db = connection
        with self._lock:
            self._db.execute("PRAGMA busy_timeout = 5000")
            if self.path is not None:
                # WAL must be enabled outside a transaction (older production SQLite).
                self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute(
                """
                CREATE TABLE IF NOT EXISTS error_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    level TEXT NOT NULL DEFAULT 'error',
                    error_code TEXT,
                    error_id TEXT NOT NULL UNIQUE,
                    fingerprint TEXT NOT NULL,
                    user_id TEXT,
                    user_login TEXT,
                    profile_id TEXT,
                    provider TEXT,
                    route TEXT,
                    method TEXT,
                    status_code INTEGER,
                    message TEXT,
                    detail TEXT,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    acknowledged_at REAL,
                    alerted_at REAL
                )
                """
            )
            for statement in (
                "CREATE INDEX IF NOT EXISTS idx_error_events_ts ON error_events(ts DESC)",
                "CREATE INDEX IF NOT EXISTS idx_error_events_fp ON error_events(fingerprint, ts DESC)",
                "CREATE INDEX IF NOT EXISTS idx_error_events_user ON error_events(user_id, ts DESC)",
                "CREATE INDEX IF NOT EXISTS idx_error_events_provider ON error_events(provider, ts DESC)",
                "CREATE INDEX IF NOT EXISTS idx_error_events_code ON error_events(error_code, ts DESC)",
            ):
                self._db.execute(statement)
            if self.path is not None and self.path.exists():
                try:
                    owner_only(self.path)
                except OSError:
                    pass

    # -- lifecycle -----------------------------------------------------------
    @property
    def retention_days(self) -> int:
        if self._retention_days is not None:
            return max(1, int(self._retention_days))
        raw = os.getenv("SOUNDPUSH_ERROR_RETENTION_DAYS", "").strip()
        if raw.isdigit() and int(raw) > 0:
            return int(raw)
        return DEFAULT_RETENTION_DAYS

    def close(self) -> None:
        with self._lock:
            try:
                self._db.close()
            except sqlite3.Error:
                pass

    def prune(self, retention_days: int | None = None) -> int:
        days = max(1, int(retention_days)) if retention_days is not None else self.retention_days
        cutoff = time.time() - days * 86400
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cursor = self._db.execute("DELETE FROM error_events WHERE ts < ?", (cutoff,))
                self._db.execute("COMMIT")
                return int(cursor.rowcount or 0)
            except BaseException:
                try:
                    self._db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    # -- writes --------------------------------------------------------------
    def record(
        self,
        *,
        error_code: str = "internal",
        message: str = "",
        detail: str | None = None,
        error_type: str = "",
        level: str = "error",
        error_id: str | None = None,
        provider: str | None = None,
        profile_id: str | None = None,
        user_id: str | None = None,
        user_login: str | None = None,
        route: str | None = None,
        method: str | None = None,
        status_code: int | None = None,
        metadata=None,
        ts: float | None = None,
        fingerprint_value: str | None = None,
        dedupe_seconds: float = 0,
        log: bool = True,
        logger_name: str = "soundpush.errors",
        **log_fields,
    ) -> dict:
        now = float(ts if ts is not None else time.time())
        clean_code = _clean_field(error_code) or "internal"
        clean_type = _clean_field(error_type) or ""
        clean_provider = _clean_field(provider)
        clean_route = _clean_field(route)
        clean_profile = _clean_field(profile_id)
        clean_user = _clean_field(user_id)
        clean_login = _clean_field(user_login)
        clean_level = str(level or "error").lower()
        if clean_level == "warn":
            clean_level = "warning"
        if clean_level not in LEVELS:
            clean_level = "error"
        clean_message = _clean_text(message) or clean_code
        clean_detail = _clean_detail(detail)
        clean_metadata = redact_data(metadata or {})
        if clean_type and isinstance(clean_metadata, dict) and "error_type" not in clean_metadata:
            clean_metadata = {**clean_metadata, "error_type": clean_type}
        fp = fingerprint_value or fingerprint(clean_type, clean_route or "", clean_code, clean_provider or "")
        provided_id = bool(_clean_field(error_id))
        event_id = _clean_field(error_id) or secrets.token_hex(6)

        with self._lock:
            if provided_id:
                existing = self._db.execute(
                    "SELECT * FROM error_events WHERE error_id = ?", (event_id,)
                ).fetchone()
                if existing is not None:
                    return self._event_dict(existing)
            if dedupe_seconds and dedupe_seconds > 0:
                cutoff = now - float(dedupe_seconds)
                query = [
                    "SELECT * FROM error_events WHERE fingerprint = ? AND ts >= ?",
                    "AND COALESCE(user_id, '') = ?",
                    "AND COALESCE(profile_id, '') = ?",
                    "AND COALESCE(provider, '') = ?",
                    "AND COALESCE(error_code, '') = ?",
                    "ORDER BY ts DESC, id DESC LIMIT 1",
                ]
                existing = self._db.execute(
                    " ".join(query),
                    (fp, cutoff, clean_user or "", clean_profile or "", clean_provider or "", clean_code),
                ).fetchone()
                if existing is not None:
                    return self._event_dict(existing)
            metadata_json = _redacted_metadata(clean_metadata)
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute(
                    """
                    INSERT INTO error_events
                        (ts, level, error_code, error_id, fingerprint, user_id, user_login,
                         profile_id, provider, route, method, status_code, message, detail,
                         metadata_json, acknowledged_at, alerted_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                    """,
                    (
                        now, clean_level, clean_code, event_id, fp, clean_user, clean_login,
                        clean_profile, clean_provider, clean_route,
                        _clean_field(method), int(status_code) if status_code is not None else None,
                        clean_message, clean_detail, metadata_json,
                    ),
                )
                row = self._db.execute(
                    "SELECT * FROM error_events WHERE error_id = ?", (event_id,)
                ).fetchone()
                self._db.execute("COMMIT")
            except BaseException:
                try:
                    self._db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        event = self._event_dict(row)
        if log:
            log_structured(
                clean_level, "error_event",
                logger_name=logger_name,
                message=clean_message,
                detail=clean_detail,
                error_id=event_id,
                error_type=clean_type or None,
                error_code=clean_code,
                provider=clean_provider,
                profile_id=clean_profile,
                user_id=clean_user,
                route=clean_route,
                method=method,
                status_code=status_code,
                fingerprint=fp,
                **log_fields,
            )
        return event

    # -- reads ---------------------------------------------------------------
    @staticmethod
    def _event_dict(row, *, include_metadata: bool = True) -> dict:
        metadata = {}
        raw_metadata = row["metadata_json"] if "metadata_json" in row.keys() else "{}"
        try:
            parsed = json.loads(raw_metadata or "{}")
            metadata = parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            metadata = {}
        event = {
            "id": int(row["id"]),
            "ts": float(row["ts"]),
            "timestamp": _iso_utc(row["ts"]),
            "level": row["level"],
            "error_code": row["error_code"],
            "error_id": row["error_id"],
            "fingerprint": row["fingerprint"],
            "user_id": row["user_id"],
            "user_login": row["user_login"],
            "profile_id": row["profile_id"],
            "provider": row["provider"],
            "route": row["route"],
            "method": row["method"],
            "status_code": row["status_code"],
            "message": row["message"],
            "acknowledged_at": row["acknowledged_at"],
            "acknowledged": row["acknowledged_at"] is not None,
            "alerted_at": row["alerted_at"],
        }
        if include_metadata:
            event["detail"] = row["detail"]
            event["metadata"] = metadata
        else:
            event["metadata"] = {
                key: value for key, value in metadata.items()
                if key in {"error_type", "job_id", "import_id", "sync_run_id", "account_id", "stage"}
            }
        return event

    def _where(self, *, level="", error_code="", user_id="", provider="", q="",
               from_ts=None, to_ts=None, fingerprint_value="", acknowledged=None,
               route="", error_id="", profile_id=""):
        where = []
        params: list = []
        if level:
            where.append("level = ?")
            params.append(str(level).strip().lower())
        if error_code:
            where.append("error_code = ?")
            params.append(str(error_code).strip())
        if user_id:
            where.append("user_id = ?")
            params.append(str(user_id).strip())
        if profile_id:
            where.append("profile_id = ?")
            params.append(str(profile_id).strip())
        if provider:
            where.append("provider = ?")
            params.append(str(provider).strip().lower())
        if fingerprint_value:
            where.append("fingerprint = ?")
            params.append(str(fingerprint_value).strip())
        if route:
            where.append("route = ?")
            params.append(str(route).strip())
        if error_id:
            where.append("error_id = ?")
            params.append(str(error_id).strip())
        if from_ts is not None:
            where.append("ts >= ?")
            params.append(float(from_ts))
        if to_ts is not None:
            where.append("ts <= ?")
            params.append(float(to_ts))
        if acknowledged is not None:
            where.append("acknowledged_at IS NOT NULL" if acknowledged else "acknowledged_at IS NULL")
        needle = str(q or "").strip()
        if needle:
            like = "%" + needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            fields = ("message", "detail", "error_id", "user_login", "error_code", "route", "provider", "fingerprint")
            where.append("(" + " OR ".join(f"{field} LIKE ? ESCAPE '\\'" for field in fields) + ")")
            params.extend([like] * len(fields))
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        return clause, params

    def list_events(
        self,
        *,
        level: str = "",
        error_code: str = "",
        user_id: str = "",
        provider: str = "",
        q: str = "",
        from_ts: float | None = None,
        to_ts: float | None = None,
        page: int = 1,
        limit: int = 50,
        fingerprint_value: str = "",
        acknowledged: bool | None = None,
        route: str = "",
        error_id: str = "",
        profile_id: str = "",
    ) -> dict:
        page = max(1, int(page or 1))
        limit = max(1, min(int(limit or 50), 200))
        clause, params = self._where(
            level=level, error_code=error_code, user_id=user_id, provider=provider, q=q,
            from_ts=from_ts, to_ts=to_ts, fingerprint_value=fingerprint_value,
            acknowledged=acknowledged, route=route, error_id=error_id, profile_id=profile_id,
        )
        offset = (page - 1) * limit
        with self._lock:
            total = int(self._db.execute(
                f"SELECT COUNT(*) AS c FROM error_events{clause}", params
            ).fetchone()["c"])
            rows = self._db.execute(
                f"SELECT * FROM error_events{clause} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            group_rows = self._db.execute(
                f"""
                SELECT fingerprint, COUNT(*) AS count,
                       SUM(CASE WHEN acknowledged_at IS NULL THEN 1 ELSE 0 END) AS unacknowledged,
                       MIN(ts) AS first_seen, MAX(ts) AS last_seen,
                       SUM(CASE WHEN acknowledged_at IS NOT NULL THEN 1 ELSE 0 END) AS acknowledged_count
                FROM error_events{clause}
                GROUP BY fingerprint
                ORDER BY last_seen DESC, count DESC
                LIMIT 50
                """,
                params,
            ).fetchall()
            groups = []
            for group in group_rows:
                latest = self._db.execute(
                    "SELECT * FROM error_events WHERE fingerprint = ? ORDER BY ts DESC, id DESC LIMIT 1",
                    (group["fingerprint"],),
                ).fetchone()
                if latest is None:
                    continue
                latest_event = self._event_dict(latest, include_metadata=False)
                groups.append({
                    "fingerprint": group["fingerprint"],
                    "count": int(group["count"]),
                    "unacknowledged": int(group["unacknowledged"] or 0),
                    "acknowledged": int(group["acknowledged_count"] or 0) == int(group["count"]),
                    "first_seen": float(group["first_seen"]),
                    "last_seen": float(group["last_seen"]),
                    "latest_timestamp": _iso_utc(group["last_seen"]),
                    "level": latest_event["level"],
                    "error_code": latest_event["error_code"],
                    "provider": latest_event["provider"],
                    "route": latest_event["route"],
                    "message": latest_event["message"],
                    "error_id": latest_event["error_id"],
                })
            def counts(column):
                result = self._db.execute(
                    f"SELECT {column} AS value, COUNT(*) AS count FROM error_events{clause} "
                    f"GROUP BY {column} ORDER BY count DESC",
                    params,
                ).fetchall()
                return {str(row["value"] or ""): int(row["count"]) for row in result}
            unacknowledged = int(self._db.execute(
                f"SELECT COUNT(*) AS c FROM error_events{clause}"
                + (" AND " if clause else " WHERE ")
                + "acknowledged_at IS NULL",
                params,
            ).fetchone()["c"])
            counts_map = {
                "by_level": counts("level"),
                "by_provider": counts("provider"),
                "by_error_code": counts("error_code"),
            }
        return {
            "items": [self._event_dict(row) for row in rows],
            "total": total,
            "page": page,
            "limit": limit,
            "pages": max(1, ceil(total / limit)) if total else 1,
            "groups": groups,
            "counts": counts_map,
            "unacknowledged": unacknowledged,
        }

    def max_event_id(self) -> int:
        with self._lock:
            row = self._db.execute("SELECT COALESCE(MAX(id), 0) AS id FROM error_events").fetchone()
        return int(row["id"] or 0)

    def events_after(self, last_id: int = 0, limit: int = 100) -> list[dict]:
        """Return journal rows with id > last_id in insertion order for the alerter."""
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM error_events WHERE id > ? ORDER BY id ASC LIMIT ?",
                (int(last_id or 0), max(1, min(int(limit or 100), 500))),
            ).fetchall()
        return [self._event_dict(row) for row in rows]

    def mark_alerted(self, event_ids, *, now: float | None = None) -> int:
        """Mark journal rows as handled by the Telegram alerter (idempotently)."""
        ids = sorted({int(value) for value in (event_ids or []) if str(value).isdigit()})
        if not ids:
            return 0
        stamp = float(now if now is not None else time.time())
        updated = 0
        with self._lock:
            for offset in range(0, len(ids), 400):
                chunk = ids[offset:offset + 400]
                placeholders = ",".join("?" for _ in chunk)
                self._db.execute("BEGIN IMMEDIATE")
                try:
                    cursor = self._db.execute(
                        f"UPDATE error_events SET alerted_at = COALESCE(alerted_at, ?) "
                        f"WHERE id IN ({placeholders})",
                        [stamp, *chunk],
                    )
                    updated += int(cursor.rowcount or 0)
                    self._db.execute("COMMIT")
                except BaseException:
                    try:
                        self._db.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
        return updated

    def get_event(self, identifier) -> dict | None:
        text = str(identifier or "").strip()
        if not text:
            return None
        with self._lock:
            row = None
            if text.isdigit():
                row = self._db.execute(
                    "SELECT * FROM error_events WHERE id = ?", (int(text),)
                ).fetchone()
            if row is None:
                row = self._db.execute(
                    "SELECT * FROM error_events WHERE error_id = ?", (text,)
                ).fetchone()
        return self._event_dict(row) if row is not None else None

    def acknowledge(self, identifier, *, now: float | None = None) -> dict | None:
        text = str(identifier or "").strip()
        event = self.get_event(text)
        if event is None:
            return None
        stamp = float(now if now is not None else time.time())
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute(
                    "UPDATE error_events SET acknowledged_at = COALESCE(acknowledged_at, ?) "
                    "WHERE id = ?", (stamp, event["id"]),
                )
                self._db.execute("COMMIT")
            except BaseException:
                try:
                    self._db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        return self.get_event(event["id"])

    def acknowledge_by_fingerprint(self, fingerprint_value: str, *, now: float | None = None) -> int:
        fp = str(fingerprint_value or "").strip()
        if not fp:
            return 0
        stamp = float(now if now is not None else time.time())
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cursor = self._db.execute(
                    "UPDATE error_events SET acknowledged_at = ? "
                    "WHERE fingerprint = ? AND acknowledged_at IS NULL",
                    (stamp, fp),
                )
                updated = int(cursor.rowcount or 0)
                self._db.execute("COMMIT")
                return updated
            except BaseException:
                try:
                    self._db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def summary(self, hours: float = 24) -> dict:
        hours = max(0.1, min(float(hours or 24), 24 * 365))
        since = time.time() - hours * 3600
        with self._lock:
            def grouped(column, limit=10):
                rows = self._db.execute(
                    f"SELECT {column} AS value, COUNT(*) AS count FROM error_events "
                    f"WHERE ts >= ? GROUP BY {column} ORDER BY count DESC LIMIT ?",
                    (since, limit),
                ).fetchall()
                return {str(row["value"] or ""): int(row["count"]) for row in rows}
            total = int(self._db.execute(
                "SELECT COUNT(*) AS c FROM error_events WHERE ts >= ?", (since,)
            ).fetchone()["c"])
            unack = int(self._db.execute(
                "SELECT COUNT(*) AS c FROM error_events WHERE ts >= ? AND acknowledged_at IS NULL",
                (since,),
            ).fetchone()["c"])
            fp_rows = self._db.execute(
                """
                SELECT fingerprint, COUNT(*) AS count, MAX(ts) AS last_seen
                FROM error_events WHERE ts >= ?
                GROUP BY fingerprint ORDER BY count DESC, last_seen DESC LIMIT 10
                """,
                (since,),
            ).fetchall()
            top = []
            for row in fp_rows:
                latest = self._db.execute(
                    "SELECT * FROM error_events WHERE fingerprint = ? ORDER BY ts DESC LIMIT 1",
                    (row["fingerprint"],),
                ).fetchone()
                if latest is None:
                    continue
                latest_event = self._event_dict(latest, include_metadata=False)
                top.append({
                    "fingerprint": row["fingerprint"],
                    "count": int(row["count"]),
                    "last_seen": float(row["last_seen"]),
                    "error_code": latest_event["error_code"],
                    "provider": latest_event["provider"],
                    "message": latest_event["message"],
                    "error_id": latest_event["error_id"],
                })
            last_ts = self._db.execute(
                "SELECT MAX(ts) AS ts FROM error_events WHERE ts >= ?", (since,)
            ).fetchone()["ts"]
        return {
            "hours": hours,
            "since": _iso_utc(since),
            "total": total,
            "unacknowledged": unack,
            "by_level": grouped("level"),
            "by_provider": grouped("provider"),
            "by_error_code": grouped("error_code"),
            "top_fingerprints": top,
            "last_event_at": float(last_ts) if last_ts is not None else None,
        }
