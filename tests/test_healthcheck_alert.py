"""External /health probe and Telegram fallback script."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("healthcheck_alert", ROOT / "scripts" / "healthcheck_alert.py")
healthcheck = importlib.util.module_from_spec(spec)
spec.loader.exec_module(healthcheck)

TOKEN = "123456789:AAF-healthcheck-secret-token-value-123"


def test_healthcheck_alerts_once_then_rate_limits_and_sends_recovery(tmp_path):
    state = tmp_path / "health.state"
    env = {
        "SOUNDPUSH_HEALTH_URL": "https://music.example/health",
        "TELEGRAM_BOT_TOKEN": TOKEN,
        "TELEGRAM_ADMIN_CHAT_ID": "42",
        "SOUNDPUSH_HEALTH_COOLDOWN_SECONDS": "600",
    }
    sent = []
    results = iter([(False, "URLError: timed out"), (False, "URLError: timed out"), (True, "HTTP 200")])

    assert healthcheck.run(
        env, now=1000.0, state_path=state, sender=sent.append, prober=lambda *_: next(results),
    ) is False
    assert len(sent) == 1
    assert "сервис недоступен" in sent[0]
    assert TOKEN not in sent[0]

    assert healthcheck.run(
        env, now=1100.0, state_path=state, sender=sent.append, prober=lambda *_: next(results),
    ) is False
    assert len(sent) == 1  # suppressed inside the cooldown window

    assert healthcheck.run(
        env, now=1200.0, state_path=state, sender=sent.append, prober=lambda *_: next(results),
    ) is True
    assert len(sent) == 2
    assert "снова доступен" in sent[1]
    assert healthcheck._read_state(state)["down"] is False

    # Healthy and already recovered: no extra notifications.
    assert healthcheck.run(
        env, now=1300.0, state_path=state, sender=sent.append, prober=lambda *_: (True, "HTTP 200"),
    ) is True
    assert len(sent) == 2


def test_healthcheck_sanitizes_errors_and_handles_unconfigured_telegram(tmp_path, monkeypatch):
    calls = []

    class FakeResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, _limit):
            return b'{"ok":true}'

    def fake_urlopen(request, timeout=0):
        calls.append((request.full_url, timeout))
        return FakeResponse()

    monkeypatch.setattr(healthcheck.urllib.request, "urlopen", fake_urlopen)
    assert healthcheck.probe("http://localhost:8888/health", 5)
    assert calls[0][0] == "http://localhost:8888/health"

    text = healthcheck.safe_text(
        f"POST https://api.telegram.org/bot{TOKEN}/sendMessage?token=secret&x=1", TOKEN,
    )
    assert TOKEN not in text and "secret" not in text

    env = {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_ADMIN_CHAT_ID": ""}
    assert healthcheck.run(
        env, now=10.0, state_path=tmp_path / "s", sender=lambda *_: calls.append("sent"),
        prober=lambda *_: (False, "HTTP 503"),
    ) is False
    assert calls[-1] != "sent"
