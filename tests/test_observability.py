"""Stage 2 observability: structured JSON logs, error_events journal, admin API."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from soundpush.engine import archive
from soundpush.services.events import EventBus
from soundpush.services.import_models import CreateTextImportRequest, ImportStatus
from soundpush.services.imports import ImportService
from soundpush.services.observability import (
    JsonLogFormatter,
    ObservabilityService,
    format_log_record,
    log_structured,
)
from soundpush.services.settings import SettingsStore
from soundpush.services.syncs import SyncJob, SyncStore
from soundpush.web import create_app

HEADERS = {"X-SoundPush-Request": "1"}


def _record(obs, **overrides):
    payload = {
        "error_code": "connection_failed",
        "message": "authorization failed",
        "error_type": "ConnectorError",
        "provider": "spotify",
        "route": "/api/accounts/{account_id}/connect",
        "method": "POST",
        "status_code": 502,
        "user_id": "user-1",
        "user_login": "alice",
    }
    payload.update(overrides)
    return obs.record(**payload)


def test_store_schema_wal_file_is_private_and_retention_prunes_old_events(tmp_path, monkeypatch):
    obs = ObservabilityService(tmp_path)
    db = tmp_path / "observability.db"
    assert db.exists()
    assert (db.stat().st_mode & 0o077) == 0
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        columns = {row[1] for row in conn.execute("PRAGMA table_info(error_events)")}
    finally:
        conn.close()
    assert {
        "id", "ts", "level", "error_code", "error_id", "fingerprint", "user_id",
        "user_login", "profile_id", "provider", "route", "method", "status_code",
        "message", "detail", "metadata_json", "acknowledged_at", "alerted_at",
    } <= columns

    now = time.time()
    old = obs.record(error_code="old_error", message="old", ts=now - 40 * 86400)
    fresh = obs.record(error_code="fresh_error", message="new", ts=now)
    assert obs.prune(30) == 1
    assert obs.get_event(old["error_id"]) is None
    assert obs.get_event(fresh["error_id"]) is not None

    monkeypatch.setenv("SOUNDPUSH_ERROR_RETENTION_DAYS", "7")
    assert obs.retention_days == 7
    monkeypatch.setenv("SOUNDPUSH_ERROR_RETENTION_DAYS", "not-a-number")
    assert obs.retention_days == 30
    obs.close()


def test_fingerprint_is_stable_and_changes_for_each_component():
    from soundpush.services.observability import fingerprint

    baseline = fingerprint("ConnectorError", "/api/accounts", "connection_failed", "spotify")
    assert baseline == fingerprint("ConnectorError", "/api/accounts", "connection_failed", "spotify")
    assert len(baseline) == 32
    assert baseline != fingerprint("OtherError", "/api/accounts", "connection_failed", "spotify")
    assert baseline != fingerprint("ConnectorError", "/api/other", "connection_failed", "spotify")
    assert baseline != fingerprint("ConnectorError", "/api/accounts", "expired_token", "spotify")
    assert baseline != fingerprint("ConnectorError", "/api/accounts", "connection_failed", "yandex")


def test_record_redacts_secrets_metadata_and_is_idempotent(tmp_path):
    obs = ObservabilityService(tmp_path)
    event = obs.record(
        error_code="connection_failed",
        message=(
            "request failed token=secret-token-value Bearer abc.def.ghi "
            "code=oauth-secret-code error_code=connection_failed"
        ),
        detail=(
            'Cookie: sp_dc=cookie-secret; Authorization: Bearer another-secret '
            "https://api.example/path?access_token=url-secret&index=2"
        ),
        error_type="ConnectorError",
        provider="spotify",
        profile_id="profile-1",
        user_id="user-1",
        user_login="alice",
        route="/api/accounts/spotify/connect",
        method="POST",
        status_code=502,
        metadata={
            "access_token": "meta-secret",
            "SPOTIFY_SP_DC": "meta-cookie",
            "safe": "visible",
            "nested": {"Authorization": "Bearer nested-secret", "error_code": "connection_failed"},
        },
    )
    serialized = json.dumps(event, ensure_ascii=False)
    for secret in (
        "secret-token-value", "abc.def.ghi", "oauth-secret-code", "cookie-secret",
        "another-secret", "url-secret", "meta-secret", "meta-cookie", "nested-secret",
    ):
        assert secret not in serialized
    # `error_code=` is a field name, not an OAuth callback code.
    assert "error_code=connection_failed" in event["message"]
    assert event["error_code"] == "connection_failed"
    assert event["metadata"]["safe"] == "visible"
    assert event["metadata"]["nested"]["error_code"] == "connection_failed"
    assert event["metadata"]["error_type"] == "ConnectorError"
    assert event["acknowledged"] is False
    assert len(event["fingerprint"]) == 32

    # Repeating the same error_id returns the existing row instead of failing UNIQUE.
    again = obs.record(
        error_code="other", message="other", error_id=event["error_id"], log=False,
    )
    assert again["id"] == event["id"]
    assert again["message"] == event["message"]
    assert obs.list_events()["total"] == 1

    # Dedupe suppresses an immediate duplicate for the same fingerprint/user/profile/provider.
    duplicate = _record(obs, dedupe_seconds=60)
    suppressed = _record(obs, dedupe_seconds=60)
    assert suppressed["error_id"] == duplicate["error_id"]
    assert obs.list_events()["total"] == 2
    obs.close()


def test_list_filters_groups_pagination_acknowledge_and_summary(tmp_path):
    obs = ObservabilityService(tmp_path)
    now = time.time()
    first = obs.record(
        error_code="connection_failed", message="first failure", error_type="ConnectorError",
        provider="spotify", route="/api/accounts/spotify/connect", method="POST",
        status_code=502, user_id="user-1", user_login="alice", profile_id="p-1", ts=now - 30,
    )
    second = obs.record(
        error_code="connection_failed", message="first failure again", error_type="ConnectorError",
        provider="spotify", route="/api/accounts/spotify/connect", method="POST",
        status_code=502, user_id="user-1", user_login="alice", profile_id="p-1", ts=now - 20,
    )
    assert second["fingerprint"] == first["fingerprint"]
    third = obs.record(
        error_code="sync_failed", message="yandex sync failed", error_type="SyncPassFailure",
        level="warning", provider="yandex", route="sync_job", method="RUN", status_code=500,
        user_id="user-2", user_login="bob", profile_id="p-2", ts=now - 10,
    )

    listing = obs.list_events()
    assert listing["total"] == 3 and listing["pages"] == 1
    assert [item["id"] for item in listing["items"]] == [third["id"], second["id"], first["id"]]
    assert listing["unacknowledged"] == 3
    assert listing["counts"]["by_provider"] == {"spotify": 2, "yandex": 1}
    assert listing["counts"]["by_level"] == {"error": 2, "warning": 1}
    assert listing["counts"]["by_error_code"] == {"connection_failed": 2, "sync_failed": 1}
    assert listing["groups"][0]["count"] == 1  # latest group first
    spotify_group = next(g for g in listing["groups"] if g["fingerprint"] == first["fingerprint"])
    assert spotify_group["count"] == 2 and spotify_group["unacknowledged"] == 2
    assert spotify_group["acknowledged"] is False
    assert spotify_group["error_id"] == second["error_id"]

    page = obs.list_events(page=2, limit=2)
    assert page["total"] == 3 and page["pages"] == 2 and page["page"] == 2
    assert [item["id"] for item in page["items"]] == [first["id"]]

    assert obs.list_events(provider="yandex")["total"] == 1
    assert obs.list_events(user_id="user-1")["total"] == 2
    assert obs.list_events(level="warning")["total"] == 1
    assert obs.list_events(q="first failure again")["total"] == 1
    assert obs.list_events(q="alice")["total"] == 2
    assert obs.list_events(error_id=third["error_id"])["total"] == 1
    assert obs.list_events(fingerprint_value=first["fingerprint"])["total"] == 2
    assert obs.list_events(profile_id="p-2")["total"] == 1
    assert obs.list_events(route="sync_job")["total"] == 1
    assert obs.list_events(from_ts=now - 15)["total"] == 1
    assert obs.list_events(to_ts=now - 25)["total"] == 1
    assert obs.list_events(acknowledged=True)["total"] == 0

    assert obs.get_event(str(first["id"]))["error_id"] == first["error_id"]
    assert obs.get_event(first["error_id"])["id"] == first["id"]
    assert obs.get_event("missing") is None

    acked = obs.acknowledge(first["error_id"])
    assert acked["acknowledged"] is True and acked["acknowledged_at"] is not None
    assert obs.list_events(acknowledged=True)["total"] == 1
    # Bulk acknowledge by fingerprint only touches still-unacknowledged rows.
    assert obs.acknowledge_by_fingerprint(first["fingerprint"]) == 1
    assert obs.acknowledge_by_fingerprint(first["fingerprint"]) == 0
    group_after = next(
        g for g in obs.list_events(fingerprint_value=first["fingerprint"])["groups"]
    )
    assert group_after["acknowledged"] is True
    assert obs.acknowledge("missing") is None

    summary = obs.summary(24)
    assert summary["hours"] == 24 and summary["total"] == 3
    assert summary["unacknowledged"] == 1
    assert summary["by_provider"] == {"spotify": 2, "yandex": 1}
    assert summary["by_error_code"]["connection_failed"] == 2
    assert summary["top_fingerprints"][0]["count"] == 2
    assert summary["last_event_at"] == pytest.approx(now - 10, abs=1)
    assert obs.summary(0.01)["hours"] == 0.1
    obs.close()


def test_structured_json_logger_redacts_and_formats_json_lines():
    stream = io.StringIO()
    logger = logging.getLogger("soundpush")
    existing = [h for h in logger.handlers if getattr(h, "_soundpush_json", False)]
    previous_stream = existing[0].stream if existing else None
    try:
        from soundpush.services.observability import configure_json_logging

        configured = configure_json_logging(stream)
        json_handlers = [h for h in configured.handlers if getattr(h, "_soundpush_json", False)]
        assert len(json_handlers) == 1
        assert isinstance(json_handlers[0].formatter, JsonLogFormatter)
        log_structured(
            "error",
            "request_error",
            message="failed token=secret-token Bearer bearer-secret code=oauth-code",
            detail="Cookie: sp_dc=cookie-secret; Authorization: Bearer detail-secret",
            error_code="expired_token",
            request_id="req-1234567890",
            provider="yandex",
            status_code=410,
            duration_ms=12.5,
        )
        line = stream.getvalue().strip().splitlines()[-1]
        payload = json.loads(line)
        assert payload["level"] == "ERROR"
        assert payload["event"] == "request_error"
        assert payload["logger"] == "soundpush"
        assert payload["error_code"] == "expired_token"
        assert payload["request_id"] == "req-1234567890"
        assert payload["provider"] == "yandex"
        assert payload["status_code"] == 410
        assert payload["duration_ms"] == 12.5
        assert payload["ts"].endswith("Z")
        text = json.dumps(payload)
        for secret in ("secret-token", "bearer-secret", "oauth-code", "cookie-secret", "detail-secret"):
            assert secret not in text
    finally:
        handler = next((h for h in logger.handlers if getattr(h, "_soundpush_json", False)), None)
        if handler is not None and previous_stream is not None:
            handler.setStream(previous_stream)

    record = logging.LogRecord(
        "soundpush.legacy", logging.WARNING, __file__, 1,
        "legacy message token=legacy-secret", (), None,
    )
    legacy = json.loads(format_log_record(record))
    assert legacy["level"] == "WARNING"
    assert legacy["event"] == "soundpush.legacy"
    assert "legacy-secret" not in legacy["message"]


def test_configure_json_logging_reformats_existing_uvicorn_handlers():
    stream = io.StringIO()
    access = logging.getLogger("uvicorn.access")
    handler = logging.StreamHandler(stream)
    access.addHandler(handler)
    previous_level = access.level
    previous_propagate = access.propagate
    access.setLevel(logging.INFO)
    access.propagate = False
    try:
        from soundpush.services.observability import configure_json_logging

        configure_json_logging()
        access.info(
            '%s - "%s %s HTTP/%s" %d',
            "127.0.0.1:1234", "GET", "/oauth/spotify/callback?code=uvicorn-secret", "1.1", 200,
        )
        lines = stream.getvalue().strip().splitlines()
        assert len(lines) == 1
        payload = json.loads(lines[0])
        assert payload["logger"] == "uvicorn.access"
        assert payload["level"] == "INFO"
        assert "/oauth/spotify/callback?[redacted]" in payload["message"]
        assert "uvicorn-secret" not in lines[0]
    finally:
        access.removeHandler(handler)
        access.setLevel(previous_level)
        access.propagate = previous_propagate


def test_request_context_adds_ids_records_5xx_and_preserves_detail(tmp_path, monkeypatch):
    monkeypatch.setenv("SPOTIFY_AUTH_MODE", "oauth")
    monkeypatch.setenv("SOUNDPUSH_PUBLIC_URL", "music.example.test?from=compose")
    app = create_app(settings=SettingsStore(dir=tmp_path, project_env=False))
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/accounts/spotify/connect", headers={"X-Request-ID": "client-request-1234"},
        )
        invalid_id = client.get("/health", headers={"X-Request-ID": "bad id"})
    assert response.status_code == 500
    body = response.json()
    error_id = response.headers["x-error-id"]
    assert body["error_id"] == error_id
    assert "SOUNDPUSH_PUBLIC_URL" in body["detail"]
    assert response.headers["x-request-id"] == "client-request-1234"
    assert invalid_id.status_code == 200
    assert invalid_id.headers["x-request-id"] != "bad id"
    assert len(invalid_id.headers["x-request-id"]) == 24

    event = app.state.observability.get_event(error_id)
    assert event is not None
    assert event["status_code"] == 500
    assert event["route"] == "/api/accounts/{account_id}/connect"
    assert event["method"] == "POST"
    assert event["error_code"] == "internal_error"
    assert event["metadata"]["request_id"] == "client-request-1234"


def test_unhandled_exception_is_recorded_once_with_redacted_detail(tmp_path):
    from fastapi import FastAPI

    from soundpush.web.request_context import RequestContext

    observability = ObservabilityService(tmp_path)
    app = FastAPI()

    @app.get("/api/_test_boom")
    def boom():
        raise RuntimeError("exploded with token=boom-secret")

    app.add_middleware(RequestContext, observability=observability)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/api/_test_boom", headers={"X-Request-ID": "unhandled-req-1234"})
    assert response.status_code == 500
    error_id = response.headers["x-error-id"]
    assert response.json()["error_id"] == error_id
    assert response.json()["detail"] == "Internal server error"

    events = observability.list_events()
    assert events["total"] == 1
    event = events["items"][0]
    assert event["error_id"] == error_id
    assert event["error_code"] == "unhandled_exception"
    assert event["metadata"]["error_type"] == "RuntimeError"
    assert len(event["metadata"]["request_id"]) == 24
    assert event["route"] == "/api/_test_boom"
    assert "boom-secret" not in json.dumps(event)
    assert "boom-secret" not in response.text


def test_connection_failure_gets_error_id_and_is_stored_without_expected_4xx_spam(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("SPOTIFY_AUTH_MODE", "oauth")
    monkeypatch.delenv("SPOTIFY_CLIENT_ID", raising=False)
    monkeypatch.delenv("SPOTIFY_CLIENT_SECRET", raising=False)
    app = create_app(settings=SettingsStore(dir=tmp_path, project_env=False))
    with TestClient(app) as client:
        failed = client.post(
            "/api/accounts/spotify/connect", headers={"host": "localhost:8888"},
        )
        assert failed.status_code >= 400
        body = failed.json()
        assert body["error_id"] == failed.headers["x-error-id"]
        assert body["error_id"]
        listing = app.state.observability.list_events()
        assert listing["total"] == 1
        stored = listing["items"][0]
        assert stored["error_id"] == body["error_id"]
        assert stored["error_code"] == body["error_code"]
        assert stored["provider"] == "spotify"
        assert stored["route"] == "/api/accounts/{account_id}/connect"
        assert stored["status_code"] == failed.status_code

        # Expected 4xx outcomes (expired attempt) are logged but not stored.
        expected = client.get("/api/accounts/ytmusic/connections/missing")
        assert expected.status_code == 400
        assert expected.json()["error_code"] == "attempt_expired"
        assert expected.headers["x-error-id"]
        assert app.state.observability.list_events()["total"] == 1


def test_sync_and_import_failures_are_recorded_for_background_services(tmp_path, monkeypatch):
    import soundpush.services.sync_service as sync_module

    async def boom(opts, should_continue=None):
        raise RuntimeError("sync exploded token=sync-secret")

    monkeypatch.setattr(sync_module, "_run_pass_async", boom)
    obs = ObservabilityService(tmp_path / "obs")
    store = SyncStore(dir=tmp_path / "data")
    job = store.upsert(SyncJob(name="Nightly", source="spotify"))

    async def run_sync():
        bus = EventBus()
        bus.bind_loop(asyncio.get_running_loop())
        service = sync_module.SyncService(
            SettingsStore(dir=tmp_path / "data"), bus, store,
            observability=obs, user_id="user-1", user_login="alice",
        )
        await service.run_job(job.id, True)

    asyncio.run(run_sync())
    sync_events = [e for e in obs.list_events(limit=50)["items"] if e["route"] == "sync_job"]
    assert len(sync_events) >= 1
    event = sync_events[0]
    assert event["error_code"] == "sync_failed"
    assert event["provider"] == "spotify"
    assert event["user_id"] == "user-1"
    assert event["user_login"] == "alice"
    assert event["status_code"] == 500
    assert event["metadata"]["job_id"] == job.id
    assert "sync-secret" not in json.dumps(event)
    assert "sync-secret" not in (event["detail"] or "")

    from soundpush.services.settings import SettingsStore as Store

    settings = Store(dir=tmp_path / "import-data")
    service = ImportService(
        archive_module=archive, settings=settings, observability=obs,
        user_id="user-2", user_login="bob",
    )
    created = asyncio.run(service.create_text_import(CreateTextImportRequest(
        text="AURORA - Runaway", destination_account="spotify", destination_mode="create",
        name="Imported",
    )))

    def mark_matching(conn):
        archive.update_import_job(
            conn, created.id,
            {"status": ImportStatus.matching.value, "finished_at": None, "error": None},
        )

    service._with_conn(mark_matching)
    assert asyncio.run(service.recover_orphaned_jobs()) == 1
    saved = asyncio.run(service.get_job(created.id))
    assert saved.job.status == ImportStatus.failed
    assert saved.job.error_id
    recovered = obs.get_event(saved.job.error_id)
    assert recovered is not None
    assert recovered["error_code"] == "import_interrupted"
    assert recovered["user_id"] == "user-2"
    assert recovered["route"] == "import_job"
    assert recovered["metadata"]["job_id"] == created.id


def _multi_app(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><head></head><body>SoundPush</body></html>")
    monkeypatch.setattr("soundpush.web._DIST", dist)
    return create_app(
        settings=SettingsStore(dir=tmp_path / "data", project_env=False), multiuser=True,
    )


def test_admin_errors_api_access_filters_detail_and_acknowledge(tmp_path, monkeypatch):
    app = _multi_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        assert client.get("/api/admin/errors").status_code == 401
        assert client.get("/api/admin/errors/summary").status_code == 401
        assert client.get("/api/admin/errors/1").status_code == 401
        assert client.post("/api/admin/errors/1/acknowledge", headers=HEADERS).status_code == 401

        registered = client.post(
            "/api/auth/register", headers=HEADERS,
            json={"username": "alice", "password": "friend-pass-123"},
        )
        assert registered.status_code == 201
        alice = registered.json()["user"]
        assert client.get("/api/admin/errors").status_code == 403
        assert client.post("/api/admin/errors/1/acknowledge", headers=HEADERS).status_code == 403
        alice_cookies = dict(client.cookies)
        client.cookies.clear()

        app.state.user_store.create_admin("owner", "owner-admin-pass")
        login = client.post(
            "/api/auth/login", headers=HEADERS,
            json={"username": "owner", "password": "owner-admin-pass"},
        )
        assert login.status_code == 200

        obs = app.state.observability
        now = time.time()
        spotify = obs.record(
            error_code="connection_failed", message="spotify token=api-secret failed",
            detail="Authorization: Bearer header-secret", error_type="ConnectorError",
            provider="spotify", route="/api/accounts/spotify/connect", method="POST",
            status_code=502, user_id=alice["id"], user_login="alice", profile_id="p-1",
            ts=now - 60,
        )
        yandex = obs.record(
            error_code="sync_failed", message="yandex sync failed", error_type="SyncPassFailure",
            level="warning", provider="yandex", route="sync_job", method="RUN",
            status_code=500, user_id="user-2", user_login="bob", ts=now - 120,
        )
        obs.acknowledge(yandex["id"])

        listing = client.get("/api/admin/errors?provider=spotify")
        assert listing.status_code == 200
        data = listing.json()
        assert data["total"] == 1
        assert data["items"][0]["error_id"] == spotify["error_id"]
        assert "api-secret" not in listing.text and "header-secret" not in listing.text
        assert data["items"][0]["detail"] == "Authorization: [redacted]"
        assert data["groups"][0]["fingerprint"] == spotify["fingerprint"]
        assert data["unacknowledged"] == 1
        assert data["counts"]["by_provider"] == {"spotify": 1}

        assert client.get(f"/api/admin/errors?q={spotify['error_id']}").json()["total"] == 1
        assert client.get("/api/admin/errors?level=warning").json()["total"] == 1
        assert client.get("/api/admin/errors?error_code=sync_failed").json()["total"] == 1
        assert client.get(f"/api/admin/errors?user_id={alice['id']}").json()["total"] == 1
        assert client.get("/api/admin/errors?acknowledged=true").json()["total"] == 1
        assert client.get("/api/admin/errors?acknowledged=false").json()["total"] == 1
        assert client.get("/api/admin/errors?page=2&limit=1").json()["total"] == 2
        assert client.get("/api/admin/errors?page=0").status_code == 422
        assert client.get("/api/admin/errors?limit=500").status_code == 422
        assert client.get("/api/admin/errors?from=not-a-date").status_code == 422
        assert client.get(
            f"/api/admin/errors?from={now}&to={now - 100}"
        ).status_code == 422
        from_iso = "2020-01-01T00:00:00Z"
        assert client.get(f"/api/admin/errors?from={from_iso}").json()["total"] == 2

        detail = client.get(f"/api/admin/errors/{spotify['error_id']}")
        assert detail.status_code == 200
        assert detail.json()["metadata"]["error_type"] == "ConnectorError"
        assert "api-secret" not in detail.text and "header-secret" not in detail.text
        assert client.get(f"/api/admin/errors/{spotify['id']}").status_code == 200
        assert client.get("/api/admin/errors/does-not-exist").status_code == 404

        summary = client.get("/api/admin/errors/summary?hours=24")
        assert summary.status_code == 200
        summary_data = summary.json()
        assert summary_data["total"] == 2 and summary_data["unacknowledged"] == 1
        assert summary_data["by_provider"] == {"spotify": 1, "yandex": 1}
        assert summary_data["top_fingerprints"][0]["count"] == 1
        assert client.get("/api/admin/errors/summary?hours=0").status_code == 422

        ack = client.post(
            f"/api/admin/errors/{spotify['error_id']}/acknowledge", headers=HEADERS,
        )
        assert ack.status_code == 200 and ack.json()["acknowledged"] is True
        assert client.post(
            f"/api/admin/errors/{spotify['error_id']}/acknowledge", headers=HEADERS,
        ).json()["acknowledged"] is True
        assert client.post(
            "/api/admin/errors/missing/acknowledge", headers=HEADERS,
        ).status_code == 404

        fingerprint = obs.record(
            error_code="transfer_failed", message="transfer failed", error_type="TransferFailure",
            provider="soundcloud", user_id=alice["id"], user_login="alice", ts=now - 30,
        )
        bulk = client.post(
            "/api/admin/errors/acknowledge", headers=HEADERS,
            json={"fingerprints": [fingerprint["fingerprint"], fingerprint["fingerprint"]]},
        )
        assert bulk.status_code == 200 and bulk.json() == {"updated": 1}
        assert client.post(
            "/api/admin/errors/acknowledge", headers=HEADERS, json={},
        ).status_code == 422
        assert client.get("/api/admin/errors/summary").json()["unacknowledged"] == 0

        # Actual user-facing connection failures from the user's workspace share the admin journal.
        client.cookies.clear()
        client.cookies.update(alice_cookies)
        monkeypatch.delenv("SPOTIFY_CLIENT_ID", raising=False)
        monkeypatch.delenv("SPOTIFY_CLIENT_SECRET", raising=False)
        configured = client.post(
            "/api/accounts/spotify/config", headers=HEADERS,
            json={"SPOTIFY_AUTH_MODE": "oauth"},
        )
        assert configured.status_code == 200
        failed = client.post("/api/accounts/spotify/connect", headers=HEADERS)
        assert failed.status_code == 503
        workspace_error_id = failed.headers["x-error-id"]
        assert failed.json()["error_id"] == workspace_error_id
        stored_workspace = obs.get_event(workspace_error_id)
        assert stored_workspace["user_id"] == alice["id"]
        assert stored_workspace["user_login"] == "alice"
        assert stored_workspace["error_code"] == "config_missing"
