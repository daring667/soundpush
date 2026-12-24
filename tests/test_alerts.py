"""Stage 3: Telegram alert delivery, aggregation state and admin API."""

from __future__ import annotations

import json
import time

import pytest
import requests
from fastapi.testclient import TestClient

from soundpush.services.alerts import (
    AlertConfig,
    AlertSendError,
    AlertService,
    deliver_telegram_text,
    format_alert_text,
)
from soundpush.services.observability import ObservabilityService
from soundpush.services.settings import SettingsStore
from soundpush.web import create_app

HEADERS = {"X-SoundPush-Request": "1"}
TOKEN = "123456789:AAF-test-token-value-never-leak-123456"


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {"ok": True}

    def json(self):
        return self._payload


def _event(obs, **overrides):
    payload = {
        "error_code": "connection_failed",
        "message": "Spotify cookie rejected token=event-secret",
        "detail": "Authorization: Bearer detail-secret",
        "error_type": "ConnectorError",
        "provider": "spotify",
        "route": "/api/accounts/spotify/connect",
        "method": "POST",
        "status_code": 502,
        "user_id": "user-1",
        "user_login": "alice",
        "metadata": {"job_id": "job-123", "access_token": "meta-secret"},
    }
    payload.update(overrides)
    return obs.record(**payload)


def test_alert_config_reads_environment_and_is_disabled_by_default():
    default = AlertConfig.from_env({})
    assert default.enabled is False
    assert default.configured is False
    assert default.active is False
    assert default.min_level == "error"
    assert default.cooldown_seconds == 900
    assert default.public_base_url == ""

    with_base = AlertConfig.from_env({"SOUNDPUSH_PUBLIC_BASE_URL": "https://example.com/"})
    assert with_base.public_base_url == "https://example.com"

    config = AlertConfig.from_env({
        "TELEGRAM_BOT_TOKEN": TOKEN,
        "TELEGRAM_ADMIN_CHAT_ID": " 1001, -1002 ",
        "SOUNDPUSH_ALERTS_ENABLED": "yes",
        "TELEGRAM_ALERTS_MIN_LEVEL": "warn",
        "SOUNDPUSH_ALERTS_COOLDOWN_SECONDS": "60",
    })
    assert config.enabled is True and config.configured is True and config.active is True
    assert config.chat_ids == ("1001", "-1002")
    assert config.min_level == "warning"
    assert config.cooldown_seconds == 60.0

    # Invalid values fall back safely instead of raising at startup.
    invalid = AlertConfig.from_env({
        "TELEGRAM_BOT_TOKEN": TOKEN,
        "TELEGRAM_ADMIN_CHAT_ID": "1001",
        "TELEGRAM_ALERTS_MIN_LEVEL": "loud",
        "SOUNDPUSH_ALERTS_COOLDOWN_SECONDS": "-5",
    })
    assert invalid.min_level == "error"
    assert invalid.cooldown_seconds == 900.0


def test_deliver_telegram_posts_redacted_truncated_text_and_retries(monkeypatch):
    calls = []

    def fake_post(url, payload, timeout):
        calls.append((url, payload, timeout))
        if len(calls) == 1:
            return FakeResponse(500, {"ok": False, "description": "temporary failure"})
        return FakeResponse(200, {"ok": True})

    monkeypatch.setattr("soundpush.services.alerts._post_telegram", fake_post)
    monkeypatch.setattr("soundpush.services.alerts.time.sleep", lambda _delay: None)
    config = AlertConfig(token=TOKEN, chat_ids=("42",), enabled=True)
    deliver_telegram_text(
        config,
        "token=secret-value code=oauth-code " + "x" * 5000,
        retries=2, retry_delay=0, timeout=3,
    )
    assert len(calls) == 2
    url, payload, timeout = calls[-1]
    assert url == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    assert timeout == 3
    assert payload["chat_id"] == "42"
    assert payload["disable_web_page_preview"] is True
    assert len(payload["text"]) <= 4096
    assert "secret-value" not in payload["text"]
    assert "oauth-code" not in payload["text"]


def test_deliver_telegram_does_not_leak_token_or_retry_permanent_errors(monkeypatch):
    calls = []

    def network_error(url, payload, timeout):
        calls.append(url)
        raise requests.ConnectionError(f"POST {url} failed")

    monkeypatch.setattr("soundpush.services.alerts._post_telegram", network_error)
    monkeypatch.setattr("soundpush.services.alerts.time.sleep", lambda _delay: None)
    config = AlertConfig(token=TOKEN, chat_ids=("42",), enabled=True)
    with pytest.raises(AlertSendError) as failed:
        deliver_telegram_text(config, "hello", retries=1, retry_delay=0)
    assert len(calls) == 2
    assert TOKEN not in str(failed.value)
    assert "bot[redacted]" in str(failed.value).lower() or "[redacted]" in str(failed.value)

    calls.clear()

    def bad_request(url, payload, timeout):
        calls.append(url)
        return FakeResponse(400, {"ok": False, "description": "Bad Request: chat not found"})

    monkeypatch.setattr("soundpush.services.alerts._post_telegram", bad_request)
    with pytest.raises(AlertSendError, match="chat not found"):
        deliver_telegram_text(config, "hello", retries=2, retry_delay=0)
    assert len(calls) == 1

    calls.clear()

    def rate_limited(url, payload, timeout):
        calls.append(url)
        if len(calls) == 1:
            return FakeResponse(429, {"ok": False, "description": "Too Many Requests",
                                      "parameters": {"retry_after": 0}})
        return FakeResponse(200, {"ok": True})

    monkeypatch.setattr("soundpush.services.alerts._post_telegram", rate_limited)
    deliver_telegram_text(config, "hello", retries=1, retry_delay=0)
    assert len(calls) == 2


def test_format_alert_text_redacts_fields_and_uses_russian_repeats():
    event = {
        "id": 1, "ts": time.time(), "level": "error", "error_code": "connection_failed",
        "error_id": "abc123def456", "user_login": "alice", "provider": "spotify",
        "profile_id": "profile-1", "route": "/api/accounts/spotify/connect",
        "method": "POST", "status_code": 503,
        "message": "failed token=secret-value Cookie: sp_dc=cookie-secret",
        "metadata": {"job_id": "job-123", "access_token": "meta-secret"},
    }
    single = format_alert_text(event)
    assert "🔴 SoundPush: ERROR" in single
    assert "код: connection_failed (error_id=abc123def456)" in single
    assert "пользователь: alice" in single
    assert "сервис: spotify / профиль profile-1 / задание job-123" in single
    assert "повторов: 1" in single
    for secret in ("secret-value", "cookie-secret", "meta-secret"):
        assert secret not in single

    aggregate = format_alert_text(event, repeats=2, aggregate=True)
    assert "повторов: 2 (ещё 2 раза)" in aggregate
    aggregate5 = format_alert_text(event, repeats=5, aggregate=True)
    assert "повторов: 5 (ещё 5 раз)" in aggregate5

    huge = format_alert_text({**event, "message": "x" * 10000})
    assert len(huge) <= 4096


def test_format_alert_text_uses_almaty_time_and_deep_links():
    from datetime import datetime, timedelta, timezone

    ts = 1_700_000_000.0
    event = {
        "id": 1, "ts": ts, "level": "error", "error_code": "provider_unavailable",
        "error_id": "e42a63f7e45d", "user_id": "usr_1aa68f6a5901", "user_login": "Darling",
        "provider": "ytmusic", "route": "/api/playlists", "method": "GET", "status_code": 502,
        "message": "YouTube Music could not load playlists right now.",
    }
    base = "https://homeserver.tail4f778c.ts.net:8443"

    linked = format_alert_text(event, base_url=base)
    expected_when = datetime.fromtimestamp(ts, timezone(timedelta(hours=5))).strftime("%Y-%m-%d %H:%M:%S")
    assert f"когда: {expected_when} +05:00" in linked
    assert "ссылки: " in linked
    assert f"{base}/admin/users/usr_1aa68f6a5901" in linked
    assert f"{base}/admin/errors/e42a63f7e45d" in linked

    # Without a public base URL the links line is omitted entirely.
    plain = format_alert_text(event)
    assert "ссылки:" not in plain


def test_alert_service_sends_first_suppresses_repeats_flushes_and_survives_restart(tmp_path):
    data = tmp_path / "data"
    obs = ObservabilityService(data)
    sent = []
    config = AlertConfig(
        token=TOKEN, chat_ids=("42",), enabled=True, min_level="error", cooldown_seconds=60,
    )
    service = AlertService(obs, data, config=config, sender=sent.append)
    now = 1_000_000.0
    first = _event(obs, ts=now - 5)
    assert service.run_once(now=now)["sent"] == 1
    assert len(sent) == 1
    assert "error_id=" + first["error_id"] in sent[0]
    stored = obs.get_event(first["error_id"])
    assert stored["alerted_at"] == now

    # Two more identical errors within the cooldown are suppressed, not sent.
    second = _event(obs, message="repeat one", ts=now + 1)
    third = _event(obs, message="repeat two", ts=now + 2)
    outcome = service.run_once(now=now + 5)
    assert outcome["sent"] == 0 and outcome["suppressed"] == 2
    assert len(sent) == 1
    assert obs.get_event(second["error_id"])["alerted_at"] is None
    assert obs.get_event(third["error_id"])["alerted_at"] is None
    status = service.status()
    assert status["pending_events"] == 2 and status["pending_fingerprints"] == 1
    assert TOKEN not in json.dumps(status)

    # Restart with the same files: cursor and cooldown state prevent duplicates.
    service.close()
    restarted = AlertService(obs, data, config=config, sender=sent.append)
    assert restarted.run_once(now=now + 10)["sent"] == 0
    assert len(sent) == 1

    # After the cooldown window, one aggregated message reports "ещё 2 раза".
    outcome = restarted.run_once(now=now + 61)
    assert outcome["sent"] == 1 and outcome["flushed"] == 1
    assert len(sent) == 2
    assert "ещё 2 раза" in sent[1]
    assert obs.get_event(second["error_id"])["alerted_at"] == now + 61
    assert obs.get_event(third["error_id"])["alerted_at"] == now + 61
    assert restarted.status()["pending_events"] == 0

    # A new event after the window is sent immediately again.
    fourth = _event(obs, message="fresh after cooldown", ts=now + 122)
    assert restarted.run_once(now=now + 122)["sent"] == 1
    assert "error_id=" + fourth["error_id"] in sent[-1]
    restarted.close()
    obs.close()


def test_alert_service_ignores_low_levels_disabled_and_send_failures(tmp_path):
    data = tmp_path / "data"
    obs = ObservabilityService(data)
    now = 2_000_000.0
    warning = _event(obs, level="warning", error_code="access_denied", ts=now)
    config = AlertConfig(token=TOKEN, chat_ids=("42",), enabled=True, min_level="error", cooldown_seconds=60)
    sent = []
    service = AlertService(obs, data, config=config, sender=sent.append)
    assert service.run_once(now=now)["sent"] == 0
    assert sent == []
    # Low-level rows are not marked alerted and do not starve later events.
    assert obs.get_event(warning["error_id"])["alerted_at"] is None
    failure = _event(obs, message="high level", ts=now + 1)
    assert service.run_once(now=now + 1)["sent"] == 1
    assert len(sent) == 1

    # Disabled or unconfigured services never send.
    disabled = AlertConfig(token=TOKEN, chat_ids=("42",), enabled=False, cooldown_seconds=60)
    another = _event(obs, message="while disabled", ts=now + 2)
    disabled_service = AlertService(obs, tmp_path / "disabled", config=disabled, sender=sent.append)
    assert disabled_service.run_once(now=now + 2)["sent"] == 0
    assert obs.get_event(another["error_id"])["alerted_at"] is None
    assert disabled_service.status()["active"] is False

    # Failed sends leave the cursor behind for a retry and store a safe error.
    def broken_sender(text):
        raise AlertSendError(f"POST https://api.telegram.org/bot{TOKEN}/sendMessage failed")

    retry_obs = ObservabilityService(tmp_path / "retry")
    failing = _event(retry_obs, message="will fail", ts=now)
    retry_service = AlertService(
        retry_obs, tmp_path / "retry", config=config, sender=broken_sender,
    )
    outcome = retry_service.run_once(now=now)
    assert outcome["sent"] == 0 and outcome["errors"] == 1
    assert retry_service.status()["last_error"] is not None
    assert TOKEN not in retry_service.status()["last_error"]
    assert retry_obs.get_event(failing["error_id"])["alerted_at"] is None
    retry_service._sender = sent.append
    assert retry_service.run_once(now=now + 1)["sent"] == 1
    assert retry_service.status()["last_error"] is None
    retry_service.close()
    disabled_service.close()
    service.close()
    obs.close()


def test_prime_cursor_skips_old_backlog_on_first_start(tmp_path):
    data = tmp_path / "data"
    obs = ObservabilityService(data)
    old = _event(obs, message="old before enabling alerts", ts=100.0)
    config = AlertConfig(token=TOKEN, chat_ids=("42",), enabled=True, cooldown_seconds=60)
    sent = []
    service = AlertService(obs, data, config=config, sender=sent.append)
    service._prime_cursor()
    assert service.run_once(now=101)["sent"] == 0
    assert obs.get_event(old["error_id"])["alerted_at"] is None
    fresh = _event(obs, message="fresh after start", ts=102.0)
    assert service.run_once(now=102)["sent"] == 1
    assert "error_id=" + fresh["error_id"] in sent[0]
    service.close()
    obs.close()


def test_admin_alerts_status_and_test_endpoint_never_leak_token(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><head></head><body>SoundPush</body></html>")
    monkeypatch.setattr("soundpush.web._DIST", dist)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_ADMIN_CHAT_ID", "42")
    monkeypatch.setenv("SOUNDPUSH_ALERTS_ENABLED", "0")
    monkeypatch.setenv("TELEGRAM_ALERTS_MIN_LEVEL", "warning")
    calls = []

    def fake_post(url, payload, timeout):
        calls.append((url, payload))
        return FakeResponse(200, {"ok": True})

    monkeypatch.setattr("soundpush.services.alerts._post_telegram", fake_post)
    app = create_app(
        settings=SettingsStore(dir=tmp_path / "data", project_env=False), multiuser=True,
    )
    with TestClient(app) as client:
        assert client.get("/api/admin/alerts/status").status_code == 401
        assert client.post("/api/admin/alerts/test", headers=HEADERS).status_code == 401
        registered = client.post(
            "/api/auth/register", headers=HEADERS,
            json={"username": "alice", "password": "friend-pass-123"},
        )
        assert registered.status_code == 201
        assert client.get("/api/admin/alerts/status").status_code == 403
        client.cookies.clear()
        app.state.user_store.create_admin("owner", "owner-admin-pass")
        login = client.post(
            "/api/auth/login", headers=HEADERS,
            json={"username": "owner", "password": "owner-admin-pass"},
        )
        assert login.status_code == 200

        status = client.get("/api/admin/alerts/status")
        assert status.status_code == 200
        data = status.json()
        assert data["enabled"] is False and data["configured"] is True
        assert data["active"] is False
        assert data["min_level"] == "warning"
        assert data["test_available"] is True
        assert TOKEN not in status.text and "42" not in status.text

        sent = client.post("/api/admin/alerts/test", headers=HEADERS)
        assert sent.status_code == 200
        body = sent.json()
        assert body["ok"] is True and body["chats"] == 1
        assert TOKEN not in sent.text
        assert len(calls) == 1
        assert "тестовый алерт" in calls[0][1]["text"]
        assert calls[0][1]["chat_id"] == "42"
        after = client.get("/api/admin/alerts/status").json()
        assert after["last_test_at"] is not None
        assert after["last_error"] is None

        # A Telegram failure is reported with a redacted error and recorded in state.
        def broken_post(url, payload, timeout):
            return FakeResponse(400, {"ok": False, "description": f"chat not found for {TOKEN}"})

        monkeypatch.setattr("soundpush.services.alerts._post_telegram", broken_post)
        failed = client.post("/api/admin/alerts/test", headers=HEADERS)
        assert failed.status_code == 502
        assert TOKEN not in failed.text
        assert "chat not found" in failed.text
        failed_status = client.get("/api/admin/alerts/status").json()
        assert TOKEN not in json.dumps(failed_status)
        assert "chat not found" in failed_status["last_error"]

    app.state.observability.close()
    app.state.alerts.close()
