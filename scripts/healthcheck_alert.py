#!/usr/bin/env python3
"""Standalone SoundPush /health probe that reports to Telegram.

Intended for a systemd timer on the host so it can alert even when the web
container or Tailscale Funnel itself is down. Uses only the Python standard
library, reads credentials from the server environment (never logs them) and
rate-limits repeated failure alerts through a private state file.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

DEFAULT_HEALTH_URL = "http://127.0.0.1:8888/health"
DEFAULT_API_BASE = "https://api.telegram.org"
DEFAULT_COOLDOWN = 1800.0
DEFAULT_TIMEOUT = 10.0

_SECRET_QUERY = re.compile(
    r"(?i)([?&](?:access_token|refresh_token|token|password|secret|code|api_key)=)[^&\s]+"
)


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(ts))


def safe_text(value, token: str = "") -> str:
    text = str(value or "")
    if token:
        text = text.replace(token, "[redacted]")
    text = re.sub(r"(?i)(/bot)\d+:[A-Za-z0-9_-]{20,}", r"\1[redacted]", text)
    text = _SECRET_QUERY.sub(r"\1[redacted]", text)
    return text[:500]


def probe(url: str, timeout: float = DEFAULT_TIMEOUT) -> tuple[bool, str]:
    request = urllib.request.Request(url, headers={"User-Agent": "soundpush-healthcheck"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 0) or 0)
            body = response.read(2048)
        if not 200 <= status < 300:
            return False, f"HTTP {status}"
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, ValueError):
            payload = None
        if isinstance(payload, dict) and payload.get("ok") is False:
            return False, "health payload reported ok=false"
        return True, f"HTTP {status}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def send_telegram(token: str, chat_ids: list[str], text: str, *,
                  api_base: str = DEFAULT_API_BASE, timeout: float = DEFAULT_TIMEOUT) -> None:
    if not token or not chat_ids:
        raise RuntimeError("Telegram is not configured.")
    api_base = (api_base or DEFAULT_API_BASE).rstrip("/")
    for chat_id in chat_ids:
        payload = json.dumps({
            "chat_id": chat_id,
            "text": safe_text(text, token)[:4096],
            "disable_web_page_preview": True,
        }).encode("utf-8")
        request = urllib.request.Request(
            f"{api_base}/bot{token}/sendMessage",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if not 200 <= int(getattr(response, "status", 0) or 0) < 300:
                raise RuntimeError(f"Telegram HTTP {response.status}")


def _read_state(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(path: Path, state: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        os.replace(temporary, path)
    except OSError:
        pass


def _chat_ids(env) -> list[str]:
    raw = str(env.get("TELEGRAM_ADMIN_CHAT_ID", "") or "")
    return [part for part in re.split(r"[,;\s]+", raw) if part]


def run(env=None, *, now: float | None = None, state_path: Path | None = None,
        sender=None, prober=None) -> bool:
    env = os.environ if env is None else env
    now = float(now if now is not None else time.time())
    url = str(env.get("SOUNDPUSH_HEALTH_URL", "") or DEFAULT_HEALTH_URL)
    timeout = float(env.get("SOUNDPUSH_HEALTH_TIMEOUT", DEFAULT_TIMEOUT) or DEFAULT_TIMEOUT)
    cooldown = float(env.get("SOUNDPUSH_HEALTH_COOLDOWN_SECONDS", DEFAULT_COOLDOWN) or DEFAULT_COOLDOWN)
    token = str(env.get("TELEGRAM_BOT_TOKEN", "") or "").strip()
    chats = _chat_ids(env)
    api_base = str(env.get("TELEGRAM_API_BASE_URL", "") or DEFAULT_API_BASE)
    path = state_path or Path(
        str(env.get("SOUNDPUSH_HEALTH_STATE_FILE", "") or (Path.home() / ".cache" / "soundpush-health.state"))
    )
    state = _read_state(path)
    ok, detail = (prober or probe)(url, timeout)
    safe_detail = safe_text(detail, token)
    safe_url = safe_text(url, token)
    send = sender or (lambda text: send_telegram(token, chats, text, api_base=api_base, timeout=timeout))

    def try_send(text: str) -> bool:
        if not token or not chats:
            return False
        try:
            send(text)
            return True
        except Exception as exc:
            print(f"healthcheck: Telegram send failed: {safe_text(exc, token)}", file=sys.stderr)
            return False

    if ok:
        if state.get("down"):
            text = "\n".join([
                "✅ SoundPush healthcheck: сервис снова доступен",
                f"URL: {safe_url}",
                f"когда: {_iso(now)}",
            ])
            try_send(text)
            _write_state(path, {"down": False, "last_sent_at": 0.0, "since": 0.0})
        return True

    last_sent = float(state.get("last_sent_at") or 0.0)
    since = float(state.get("since") or now)
    if state.get("down") and last_sent and (now - last_sent) < max(0.0, cooldown):
        print(f"healthcheck: still down ({safe_detail}); alert suppressed by cooldown", file=sys.stderr)
        return False
    text = "\n".join([
        "🔴 SoundPush healthcheck: сервис недоступен",
        f"URL: {safe_url}",
        f"когда: {_iso(now)}",
        f"ошибка: {safe_detail}",
        f"недоступен с: {_iso(since)}",
    ])
    sent = try_send(text)
    _write_state(path, {
        "down": True,
        "last_sent_at": now if sent else last_sent,
        "since": since,
    })
    print(f"healthcheck: service is down ({safe_detail})", file=sys.stderr)
    return False


def main() -> int:
    return 0 if run() else 1


if __name__ == "__main__":
    raise SystemExit(main())
