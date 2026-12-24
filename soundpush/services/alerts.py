"""Telegram alert delivery for the in-app error journal (Stage 3).

Configuration comes exclusively from server environment variables and is never
returned by the API or written to logs:

* ``TELEGRAM_BOT_TOKEN`` — sender bot token (kept in memory only);
* ``TELEGRAM_ADMIN_CHAT_ID`` — one or more comma-separated admin chats;
* ``SOUNDPUSH_ALERTS_ENABLED=1`` — opt-in switch (off by default);
* ``TELEGRAM_ALERTS_MIN_LEVEL`` — minimum level to notify (default ``error``);
* ``SOUNDPUSH_ALERTS_COOLDOWN_SECONDS`` — per-fingerprint aggregation window
  (default 900 seconds);
* ``SOUNDPUSH_PUBLIC_BASE_URL`` — optional public origin used to build deep
  links to the admin user card and error journal (omit to hide links).

The service keeps its cursor, cooldown window and pending repeats in
``data/alerts.db`` so restarts neither duplicate sent alerts nor forget the
current aggregation state. Message text is always redacted and size-limited
before it is sent to Telegram or persisted as a last error.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from ..diagnostics import redact_text
from .observability import ObservabilityService, log_structured
from .private_files import owner_only

DEFAULT_COOLDOWN_SECONDS = 900.0
DEFAULT_MIN_LEVEL = "error"
DEFAULT_POLL_SECONDS = 2.0
DEFAULT_TIMEOUT_SECONDS = 10.0
MAX_TELEGRAM_TEXT = 4096
MAX_ALERT_MESSAGE = 500

_LEVEL_RANK = {
    "debug": 10,
    "info": 20,
    "warning": 30,
    "warn": 30,
    "error": 40,
    "critical": 50,
}
_LEVEL_ICON = {
    "debug": "🔵",
    "info": "🔵",
    "warning": "🟠",
    "error": "🔴",
    "critical": "🔴",
}

# Almaty (Asia/Almaty) is UTC+5 year-round with no DST, so a fixed offset is
# correct and avoids a tzdata dependency inside the container.
ALMATY_TZ = timezone(timedelta(hours=5))


class AlertSendError(RuntimeError):
    """Telegram delivery failed; the message is already safe to show."""


@dataclass(frozen=True)
class AlertConfig:
    token: str = ""
    chat_ids: tuple[str, ...] = ()
    enabled: bool = False
    min_level: str = DEFAULT_MIN_LEVEL
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS
    api_base_url: str = "https://api.telegram.org"
    poll_seconds: float = DEFAULT_POLL_SECONDS
    public_base_url: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat_ids)

    @property
    def active(self) -> bool:
        return bool(self.enabled and self.configured)

    @classmethod
    def from_env(cls, environ=None) -> "AlertConfig":
        env = os.environ if environ is None else environ
        token = str(env.get("TELEGRAM_BOT_TOKEN", "") or "").strip()
        raw_chats = str(env.get("TELEGRAM_ADMIN_CHAT_ID", "") or "")
        chats = tuple(part.strip() for part in re.split(r"[,;\s]+", raw_chats) if part.strip())
        enabled = str(env.get("SOUNDPUSH_ALERTS_ENABLED", "") or "").strip().lower() in {
            "1", "true", "yes", "on",
        }
        min_level = str(env.get("TELEGRAM_ALERTS_MIN_LEVEL", "") or DEFAULT_MIN_LEVEL).strip().lower()
        if min_level == "warn":
            min_level = "warning"
        if min_level not in _LEVEL_RANK:
            min_level = DEFAULT_MIN_LEVEL
        try:
            cooldown = float(env.get("SOUNDPUSH_ALERTS_COOLDOWN_SECONDS", DEFAULT_COOLDOWN_SECONDS))
        except (TypeError, ValueError):
            cooldown = DEFAULT_COOLDOWN_SECONDS
        if cooldown < 0 or cooldown != cooldown:
            cooldown = DEFAULT_COOLDOWN_SECONDS
        api_base = str(env.get("TELEGRAM_API_BASE_URL", "") or "https://api.telegram.org").strip()
        api_base = api_base.rstrip("/") or "https://api.telegram.org"
        public_base = str(env.get("SOUNDPUSH_PUBLIC_BASE_URL", "") or "").strip().rstrip("/")
        try:
            poll = float(env.get("SOUNDPUSH_ALERTS_POLL_SECONDS", DEFAULT_POLL_SECONDS))
        except (TypeError, ValueError):
            poll = DEFAULT_POLL_SECONDS
        if not (0.1 <= poll <= 300):
            poll = DEFAULT_POLL_SECONDS
        return cls(
            token=token,
            chat_ids=chats,
            enabled=enabled,
            min_level=min_level,
            cooldown_seconds=cooldown,
            api_base_url=api_base,
            poll_seconds=poll,
            public_base_url=public_base,
        )


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _level_rank(level) -> int:
    return _LEVEL_RANK.get(str(level or "error").strip().lower(), _LEVEL_RANK["error"])


def _safe_error(value, token: str = "") -> str:
    text = str(value or "")
    if token:
        text = text.replace(token, "[redacted]")
    return redact_text(text)[:MAX_ALERT_MESSAGE]


def _plural_ru(count: int) -> str:
    value = abs(int(count))
    if value % 10 == 1 and value % 100 != 11:
        return "раз"
    if value % 10 in (2, 3, 4) and value % 100 not in (12, 13, 14):
        return "раза"
    return "раз"


def _format_when(ts: float) -> str:
    local = datetime.fromtimestamp(float(ts), ALMATY_TZ)
    return local.strftime("%Y-%m-%d %H:%M:%S") + " +05:00"


def _admin_url(base_url: str, path: str) -> str:
    """Build a deep link into the admin UI from a configured public base URL."""
    if not base_url:
        return ""
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}"


def format_alert_text(
    event: dict, *, repeats: int = 1, aggregate: bool = False, base_url: str = "",
) -> str:
    """Render one redacted, Telegram-sized alert from a stored error event."""
    level = str(event.get("level") or "error").lower()
    icon = _LEVEL_ICON.get(level, "🔴")
    error_code = redact_text(str(event.get("error_code") or "internal"))[:120]
    error_id = str(event.get("error_id") or "")
    user_id = str(event.get("user_id") or "")
    user_display = event.get("user_login") or user_id or "—"
    lines = [
        f"{icon} SoundPush: {level.upper()}",
        f"код: {error_code} (error_id={error_id or '—'})",
        f"пользователь: {user_display}",
    ]
    service = str(event.get("provider") or "—")
    if event.get("profile_id"):
        service += f" / профиль {event.get('profile_id')}"
    metadata = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
    seen_jobs = set()
    for key, label in (("job_id", "задание"), ("import_id", "импорт"), ("sync_run_id", "синк")):
        value = metadata.get(key)
        if value and str(value) not in seen_jobs:
            seen_jobs.add(str(value))
            service += f" / {label} {str(value)[:16]}"
    lines.append(f"сервис: {service}")
    if event.get("route"):
        route = f"{event.get('method') or ''} {event.get('route')}".strip()
        if event.get("status_code"):
            route += f" → HTTP {event.get('status_code')}"
        lines.append(f"маршрут: {route}")
    lines.append(f"когда: {_format_when(event.get('ts') or time.time())}")
    what = " ".join(redact_text(str(event.get("message") or event.get("detail") or "без описания")).split())
    if len(what) > MAX_ALERT_MESSAGE:
        what = what[:MAX_ALERT_MESSAGE - 1].rstrip() + "…"
    lines.append(f"что: {what}")
    if aggregate:
        lines.append(f"повторов: {repeats} (ещё {repeats} {_plural_ru(repeats)})")
    else:
        lines.append(f"повторов: {repeats}")

    # Deep links to the admin user card and the error journal (only when a
    # public base URL is configured, and never with secret-bearing parameters).
    links = []
    if base_url and user_id:
        links.append(_admin_url(base_url, f"admin/users/{user_id}"))
    if base_url and error_id:
        links.append(_admin_url(base_url, f"admin/errors/{error_id}"))
    if links:
        lines.append("ссылки: " + " · ".join(links))

    text = redact_text("\n".join(lines))
    if len(text) > MAX_TELEGRAM_TEXT:
        text = text[:MAX_TELEGRAM_TEXT - 1].rstrip() + "…"
    return text


def _post_telegram(url: str, payload: dict, timeout: float):
    """Single HTTP POST; isolated so tests can mock Telegram without a network."""
    return requests.post(url, json=payload, timeout=timeout)


def _response_json(response) -> dict:
    json_method = getattr(response, "json", None)
    if callable(json_method):
        try:
            value = json_method()
            return value if isinstance(value, dict) else {}
        except Exception:
            return {}
    return response if isinstance(response, dict) else {}


def deliver_telegram_text(
    config: AlertConfig,
    text: str,
    *,
    retries: int = 2,
    retry_delay: float = 0.5,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> None:
    """Send one redacted text to every configured chat with bounded retries."""
    safe_text = redact_text(str(text or ""))
    if config.token:
        safe_text = safe_text.replace(config.token, "[redacted]")
    if len(safe_text) > MAX_TELEGRAM_TEXT:
        safe_text = safe_text[:MAX_TELEGRAM_TEXT - 1].rstrip() + "…"
    if not config.token:
        raise AlertSendError("Telegram bot token is not configured.")
    if not config.chat_ids:
        raise AlertSendError("Telegram admin chat id is not configured.")
    url = f"{config.api_base_url}/bot{config.token}/sendMessage"
    last_error = "Telegram send failed."
    for chat_id in config.chat_ids:
        payload = {
            "chat_id": chat_id,
            "text": safe_text,
            "disable_web_page_preview": True,
        }
        for attempt in range(max(0, int(retries)) + 1):
            try:
                response = _post_telegram(url, payload, timeout)
                status = int(getattr(response, "status_code", 0) or 0)
                data = _response_json(response)
                if 200 <= status < 300 and data.get("ok", True) is not False:
                    break
                description = str(data.get("description") or "")
                retry_after = None
                parameters = data.get("parameters")
                if isinstance(parameters, dict):
                    retry_after = parameters.get("retry_after")
                last_error = _safe_error(
                    f"Telegram API HTTP {status}: {description or 'send failed'}", config.token,
                )
                if 400 <= status < 500 and status != 429:
                    raise AlertSendError(last_error)
                if attempt < max(0, int(retries)):
                    delay = retry_delay * (2 ** attempt)
                    if status == 429 and retry_after is not None:
                        try:
                            delay = max(delay, min(float(retry_after), 30.0))
                        except (TypeError, ValueError):
                            pass
                    if delay > 0:
                        time.sleep(delay)
                    continue
                raise AlertSendError(last_error)
            except AlertSendError:
                raise
            except Exception as exc:
                last_error = _safe_error(f"Telegram send failed: {exc}", config.token)
                if attempt < max(0, int(retries)):
                    delay = retry_delay * (2 ** attempt)
                    if delay > 0:
                        time.sleep(delay)
                    continue
                raise AlertSendError(last_error) from None


class AlertService:
    """Polls the error journal, applies per-fingerprint cooldown and sends alerts."""

    def __init__(
        self,
        observability: ObservabilityService | None,
        data_dir=None,
        *,
        config: AlertConfig | None = None,
        sender=None,
        retries: int = 2,
        retry_delay: float = 0.5,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        poll_seconds: float | None = None,
    ):
        self.observability = observability
        self.config = config or AlertConfig.from_env()
        self._sender = sender
        self._retries = retries
        self._retry_delay = retry_delay
        self._timeout = timeout
        self._poll_seconds = float(poll_seconds if poll_seconds is not None else self.config.poll_seconds)
        self._lock = threading.RLock()
        self._run_lock = threading.Lock()
        self._task = None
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
            self.path = root / "alerts.db"
            connection = sqlite3.connect(
                str(self.path), timeout=30.0, check_same_thread=False, isolation_level=None,
            )
        connection.row_factory = sqlite3.Row
        self._db = connection
        with self._lock:
            self._db.execute("PRAGMA busy_timeout = 5000")
            if self.path is not None:
                # WAL must be enabled outside a transaction on older SQLite.
                self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute(
                """
                CREATE TABLE IF NOT EXISTS alert_state (
                    fingerprint TEXT PRIMARY KEY,
                    last_sent_at REAL,
                    last_event_row_id INTEGER,
                    pending_count INTEGER NOT NULL DEFAULT 0,
                    pending_since REAL,
                    pending_event_row_id INTEGER
                )
                """
            )
            self._db.execute(
                """
                CREATE TABLE IF NOT EXISTS alert_pending (
                    event_row_id INTEGER PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    ts REAL NOT NULL
                )
                """
            )
            self._db.execute(
                "CREATE INDEX IF NOT EXISTS idx_alert_pending_fp "
                "ON alert_pending(fingerprint, event_row_id)"
            )
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS alert_meta (key TEXT PRIMARY KEY, value TEXT)"
            )
            if self.path is not None and self.path.exists():
                try:
                    owner_only(self.path)
                except OSError:
                    pass

    # -- storage helpers -----------------------------------------------------
    def close(self) -> None:
        with self._lock:
            try:
                self._db.close()
            except sqlite3.Error:
                pass

    def _meta_get(self, key: str) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM alert_meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else row["value"]

    def _meta_set(self, key: str, value) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO alert_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, "" if value is None else str(value)),
            )

    @staticmethod
    def _float_meta(raw) -> float | None:
        try:
            return float(raw) if raw not in (None, "") else None
        except (TypeError, ValueError):
            return None

    def _cursor(self) -> int:
        raw = self._meta_get("last_event_id")
        return int(raw) if raw and raw.isdigit() else 0

    def _set_cursor(self, event_id: int) -> None:
        self._meta_set("last_event_id", int(event_id))

    def _set_error(self, message: str) -> None:
        safe = _safe_error(message, self.config.token)
        previous = self._meta_get("last_error") or ""
        now = time.time()
        self._meta_set("last_error", safe)
        self._meta_set("last_error_at", now)
        if safe != previous:
            try:
                log_structured(
                    "warning", "telegram_alert_failed", logger_name="soundpush.alerts",
                    message=safe, provider="telegram",
                )
            except Exception:
                pass

    def _clear_error(self) -> None:
        if self._meta_get("last_error"):
            self._meta_set("last_error", "")

    def _state(self, fingerprint: str):
        with self._lock:
            return self._db.execute(
                "SELECT * FROM alert_state WHERE fingerprint = ?", (fingerprint,)
            ).fetchone()

    def _pending_rows(self, fingerprint: str) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(
                "SELECT * FROM alert_pending WHERE fingerprint = ? ORDER BY event_row_id ASC",
                (fingerprint,),
            ).fetchall()

    def _add_pending(self, fingerprint: str, event: dict, now: float) -> bool:
        row_id = int(event["id"])
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cursor = self._db.execute(
                    "INSERT OR IGNORE INTO alert_pending (event_row_id, fingerprint, ts) VALUES (?, ?, ?)",
                    (row_id, fingerprint, float(event.get("ts") or now)),
                )
                inserted = bool(cursor.rowcount)
                if inserted:
                    self._db.execute(
                        """
                        UPDATE alert_state
                        SET pending_count = pending_count + 1,
                            pending_since = COALESCE(pending_since, ?),
                            pending_event_row_id = ?
                        WHERE fingerprint = ?
                        """,
                        (now, row_id, fingerprint),
                    )
                self._db.execute("COMMIT")
                return inserted
            except BaseException:
                try:
                    self._db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def _mark_sent(self, fingerprint: str, row_id: int, now: float, *, clear_pending: bool) -> None:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if clear_pending:
                    self._db.execute("DELETE FROM alert_pending WHERE fingerprint = ?", (fingerprint,))
                self._db.execute(
                    """
                    INSERT INTO alert_state
                        (fingerprint, last_sent_at, last_event_row_id, pending_count,
                         pending_since, pending_event_row_id)
                    VALUES (?, ?, ?, 0, NULL, NULL)
                    ON CONFLICT(fingerprint) DO UPDATE SET
                        last_sent_at = excluded.last_sent_at,
                        last_event_row_id = excluded.last_event_row_id,
                        pending_count = 0,
                        pending_since = NULL,
                        pending_event_row_id = NULL
                    """,
                    (fingerprint, now, int(row_id)),
                )
                self._db.execute("COMMIT")
            except BaseException:
                try:
                    self._db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        self._meta_set("last_sent_at", now)

    def _drop_pending(self, fingerprint: str) -> None:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute("DELETE FROM alert_pending WHERE fingerprint = ?", (fingerprint,))
                self._db.execute(
                    "UPDATE alert_state SET pending_count = 0, pending_since = NULL, "
                    "pending_event_row_id = NULL WHERE fingerprint = ?",
                    (fingerprint,),
                )
                self._db.execute("COMMIT")
            except BaseException:
                try:
                    self._db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def _mark_alerted(self, row_ids, now: float) -> None:
        if self.observability is None:
            return
        try:
            self.observability.mark_alerted(row_ids, now=now)
        except Exception:
            pass

    # -- delivery ------------------------------------------------------------
    def _send(self, text: str) -> None:
        if self._sender is not None:
            self._sender(text)
            return
        deliver_telegram_text(
            self.config, text,
            retries=self._retries, retry_delay=self._retry_delay, timeout=self._timeout,
        )

    def status(self) -> dict:
        with self._lock:
            pending = self._db.execute(
                "SELECT COALESCE(SUM(pending_count), 0) AS events, "
                "COALESCE(SUM(CASE WHEN pending_count > 0 THEN 1 ELSE 0 END), 0) AS fingerprints "
                "FROM alert_state"
            ).fetchone()
        return {
            "enabled": self.config.enabled,
            "configured": self.config.configured,
            "active": self.config.active,
            "token_configured": bool(self.config.token),
            "chat_configured": bool(self.config.chat_ids),
            "min_level": self.config.min_level,
            "cooldown_seconds": self.config.cooldown_seconds,
            "poll_seconds": self._poll_seconds,
            "last_sent_at": self._float_meta(self._meta_get("last_sent_at")),
            "last_test_at": self._float_meta(self._meta_get("last_test_at")),
            "last_error": self._meta_get("last_error") or None,
            "last_error_at": self._float_meta(self._meta_get("last_error_at")),
            "pending_events": int(pending["events"] or 0),
            "pending_fingerprints": int(pending["fingerprints"] or 0),
            "test_available": self.config.configured,
        }

    def send_test(self) -> dict:
        if not self.config.configured:
            raise AlertSendError("Telegram alerts are not configured.")
        now = time.time()
        text = "\n".join([
            "✅ SoundPush: тестовый алерт",
            f"когда: {_format_when(now)}",
            "что: Telegram-уведомления SoundPush настроены и доставляются.",
        ])
        try:
            self._send(text)
        except Exception as exc:
            safe = _safe_error(exc, self.config.token)
            self._set_error(safe)
            raise AlertSendError(safe) from None
        self._clear_error()
        self._meta_set("last_test_at", now)
        self._meta_set("last_sent_at", now)
        return {
            "ok": True,
            "sent_at": now,
            "timestamp": _iso_utc(now),
            "chats": len(self.config.chat_ids),
        }

    # -- alert loop ----------------------------------------------------------
    def _prime_cursor(self) -> None:
        if self.observability is None:
            return
        current_max = self.observability.max_event_id()
        if not self.config.active or self._meta_get("last_event_id") is None:
            self._set_cursor(current_max)

    def _flush_due(self, now: float, result: dict) -> bool:
        cooldown = max(0.0, float(self.config.cooldown_seconds))
        if cooldown <= 0:
            return True
        with self._lock:
            due = self._db.execute(
                "SELECT fingerprint, pending_count FROM alert_state "
                "WHERE pending_count > 0 AND last_sent_at IS NOT NULL AND last_sent_at <= ? "
                "ORDER BY last_sent_at ASC",
                (now - cooldown,),
            ).fetchall()
        for row in due:
            fingerprint = row["fingerprint"]
            pending = self._pending_rows(fingerprint)
            if not pending:
                self._drop_pending(fingerprint)
                continue
            latest_row = int(pending[-1]["event_row_id"])
            event = self.observability.get_event(str(latest_row)) if self.observability else None
            if event is None:
                self._drop_pending(fingerprint)
                continue
            repeats = len(pending)
            text = format_alert_text(
                event, repeats=repeats, aggregate=True, base_url=self.config.public_base_url,
            )
            try:
                self._send(text)
            except Exception as exc:
                self._set_error(_safe_error(exc, self.config.token))
                result["errors"] = int(result.get("errors", 0)) + 1
                return False
            self._mark_sent(fingerprint, latest_row, now, clear_pending=True)
            self._mark_alerted([int(item["event_row_id"]) for item in pending], now)
            self._clear_error()
            result["sent"] = int(result.get("sent", 0)) + 1
            result["flushed"] = int(result.get("flushed", 0)) + 1
        return True

    def _process_event(self, event: dict, now: float, result: dict) -> bool:
        fingerprint_value = str(event.get("fingerprint") or "")
        state = self._state(fingerprint_value)
        cooldown = max(0.0, float(self.config.cooldown_seconds))
        last_sent = float(state["last_sent_at"]) if state is not None and state["last_sent_at"] is not None else None
        immediate = state is None or last_sent is None or cooldown <= 0 or (now - last_sent) >= cooldown
        if not immediate:
            self._add_pending(fingerprint_value, event, now)
            self._set_cursor(int(event["id"]))
            result["suppressed"] = int(result.get("suppressed", 0)) + 1
            return True

        pending = self._pending_rows(fingerprint_value) if state is not None else []
        ids = [int(item["event_row_id"]) for item in pending] + [int(event["id"])]
        repeats = len(ids)
        text = format_alert_text(
            event, repeats=repeats, aggregate=repeats > 1, base_url=self.config.public_base_url,
        )
        try:
            self._send(text)
        except Exception as exc:
            self._set_error(_safe_error(exc, self.config.token))
            result["errors"] = int(result.get("errors", 0)) + 1
            return False
        self._mark_sent(fingerprint_value, int(event["id"]), now, clear_pending=bool(pending))
        self._mark_alerted(ids, now)
        self._set_cursor(int(event["id"]))
        self._clear_error()
        result["sent"] = int(result.get("sent", 0)) + 1
        return True

    def run_once(self, now: float | None = None) -> dict:
        """Process due aggregates and any new journal rows once (synchronous)."""
        result = {"processed": 0, "sent": 0, "suppressed": 0, "flushed": 0, "errors": 0}
        if not self.config.active or self.observability is None:
            return result
        with self._run_lock:
            stamp = float(now if now is not None else time.time())
            if not self._flush_due(stamp, result):
                return result
            minimum = _level_rank(self.config.min_level)
            while True:
                cursor = self._cursor()
                events = self.observability.events_after(cursor, limit=100)
                if not events:
                    break
                stop = False
                for event in events:
                    if _level_rank(event.get("level")) < minimum:
                        self._set_cursor(int(event["id"]))
                        result["processed"] += 1
                        continue
                    if not self._process_event(event, stamp, result):
                        stop = True
                        break
                    result["processed"] += 1
                if stop or len(events) < 100:
                    break
        return result

    async def _worker(self) -> None:
        while True:
            try:
                outcome = await asyncio.to_thread(self.run_once)
                delay = self._poll_seconds
                if outcome.get("errors"):
                    delay = max(delay, 15.0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                try:
                    log_structured(
                        "error", "alert_worker_failed", logger_name="soundpush.alerts",
                        message=_safe_error(exc, self.config.token), provider="telegram",
                    )
                except Exception:
                    pass
                delay = max(self._poll_seconds, 15.0)
            await asyncio.sleep(delay)

    async def start(self) -> None:
        self._prime_cursor()
        log_structured(
            "info", "alerts_lifecycle", logger_name="soundpush.alerts",
            message="started" if self.config.active else "inactive",
            enabled=self.config.enabled,
            configured=self.config.configured,
            min_level=self.config.min_level,
            cooldown_seconds=self.config.cooldown_seconds,
        )
        if not self.config.active:
            return
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._worker())

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
