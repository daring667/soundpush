"""Regression tests for isolation boundaries found by the 2026-12-22 audit."""

from __future__ import annotations

import asyncio
import os
import threading

import pytest

from soundpush.services.events import EventBus
from soundpush.services.settings import SettingsStore
from soundpush.services.sync_service import SyncService
from soundpush.services.transfers import TransferService
from soundpush.services.syncs import SyncStore
from soundpush.web import create_app


def _app(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><head></head><body>SoundPush</body></html>")
    monkeypatch.setattr("soundpush.web._DIST", dist)
    return create_app(
        settings=SettingsStore(dir=tmp_path / "data", project_env=False),
        multiuser=True,
    )


def _register(client, username, password="friend-pass-123"):
    from fastapi.testclient import TestClient  # noqa: F401  (documentation only)

    return client.post(
        "/api/auth/register",
        headers={"X-SoundPush-Request": "1"},
        json={"username": username, "password": password},
    )


# -- F01: cancelling a sync pass must not release the engine early ----------


def test_cancelled_sync_pass_holds_engine_until_worker_ends(tmp_path, monkeypatch):
    import soundpush.services.sync_service as module

    started, release = threading.Event(), threading.Event()
    order = []

    def fake_run_pass(opts, should_continue=None):
        order.append("worker-start")
        started.set()
        assert release.wait(5)
        order.append("worker-end")
        return {"ok": True, "per_target": []}

    async def scenario():
        monkeypatch.setattr(module, "run_pass", fake_run_pass)
        bus = EventBus()
        bus.bind_loop(asyncio.get_running_loop())
        store = SyncStore(dir=tmp_path)
        from soundpush.services.syncs import SyncJob

        job = store.upsert(SyncJob(name="J"))
        svc = SyncService(SettingsStore(dir=tmp_path), bus, store)
        task = asyncio.create_task(svc.run_job(job.id, False))
        while not started.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        follower = asyncio.create_task(svc.run_exclusive(lambda: order.append("next")))
        await asyncio.sleep(0.1)
        assert "next" not in order, "cancelled pass must keep the engine slot"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await follower

    asyncio.run(scenario())
    assert order == ["worker-start", "worker-end", "next"]


def test_sync_shutdown_cancels_and_awaits_scheduler_tasks(tmp_path):
    async def scenario():
        store = SyncStore(dir=tmp_path)
        svc = SyncService(SettingsStore(dir=tmp_path), EventBus(), store)
        started = asyncio.Event()

        async def stuck():
            started.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(stuck())
        await started.wait()
        svc._schedulers["j"] = task
        await svc.shutdown()
        assert task.done()

    asyncio.run(scenario())


# -- F02: workspace teardown drains transfer/import tasks -------------------


def test_transfer_shutdown_waits_for_blocking_worker(tmp_path):
    import soundpush.services.transfers as transfers_mod

    started, release = threading.Event(), threading.Event()

    async def scenario():
        bus = EventBus()
        bus.bind_loop(asyncio.get_running_loop())
        sync = SyncService(SettingsStore(dir=tmp_path), bus, SyncStore(dir=tmp_path))
        svc = TransferService(SettingsStore(dir=tmp_path), bus, sync)
        job = {
            "id": "transfer-1", "status": "queued", "added": 0, "conflicts": [],
            "source": {"account": "spotify"}, "dest": {"account": "yandex"},
            "phase": "waiting", "_spec": {}, "deferred": 0,
        }
        svc._jobs[job["id"]] = job

        def blocking():
            started.set()
            assert release.wait(5)

        async def worker(job, spec):
            await transfers_mod._run_blocking(blocking)

        svc._schedule(job, lambda j, s: svc._execute(j, s, worker))
        while not started.is_set():
            await asyncio.sleep(0.01)

        shutdown = asyncio.create_task(svc.shutdown())
        await asyncio.sleep(0.05)
        assert not shutdown.done(), "shutdown must wait for the blocking worker"
        release.set()
        await shutdown
        assert job["status"] == "stopped"

    asyncio.run(scenario())


# -- F03: multiuser GET /api/settings must not read projected os.environ ----


def test_multiuser_settings_do_not_leak_from_projected_process_env(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        alice = _register(client, "alice").json()["user"]
        alice_cookies = dict(client.cookies)
        client.cookies.clear()
        bob = _register(client, "bob").json()["user"]
        bob_cookies = dict(client.cookies)

        client.cookies.clear()
        client.cookies.update(alice_cookies)
        assert client.put(
            "/api/settings",
            headers={"X-SoundPush-Request": "1"},
            json={"DISPLAY_NAME": "Alice Space"},
        ).status_code == 200

        ws_alice = app.state.workspaces._workspaces[alice["id"]]
        with app.state.workspaces.use_workspace(ws_alice):
            ws_alice.settings.apply_to_env()
        assert os.environ.get("DISPLAY_NAME") == "Alice Space"

        client.cookies.clear()
        client.cookies.update(bob_cookies)
        assert client.get("/api/settings").json().get("DISPLAY_NAME") != "Alice Space"


# -- F04: personal provider grants in process env must not be inherited -----


def test_workspace_does_not_inherit_personal_provider_token_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("YANDEX_OAUTH_TOKEN", "operator-personal-token")
    monkeypatch.setenv("YANDEX_OAUTH_CLIENT_ID", "shared-client-id")
    monkeypatch.setenv("SPOTIFY_SP_DC", "operator-cookie")
    app = _app(tmp_path, monkeypatch)
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        alice = _register(client, "alice").json()["user"]
        ws = app.state.workspaces._workspaces[alice["id"]]
        yandex = ws.account_profiles.settings_for("yandex")
        spotify = ws.account_profiles.settings_for("spotify")

        assert yandex.get("YANDEX_OAUTH_TOKEN") in (None, "")
        assert spotify.get("SPOTIFY_SP_DC") in (None, "")
        # Deployment-level OAuth application config is still available.
        assert yandex.get("YANDEX_OAUTH_CLIENT_ID") == "shared-client-id"

        ws.settings.apply_to_env()
        assert "YANDEX_OAUTH_TOKEN" not in os.environ
        assert "SPOTIFY_SP_DC" not in os.environ


# -- F05-F08: validation regressions -----------------------------------------


def test_admin_patch_role_wrong_type_is_422_not_500(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        admin = app.state.user_store.create_admin("owner", "owner-admin-pass")
        login = client.post(
            "/api/auth/login",
            headers={"X-SoundPush-Request": "1"},
            json={"username": "owner", "password": "owner-admin-pass"},
        )
        assert login.status_code == 200
        for bad_role in ([], {}, 5, True):
            r = client.patch(
                f"/api/admin/users/{admin['id']}",
                headers={"X-SoundPush-Request": "1"},
                json={"role": bad_role},
            )
            assert r.status_code == 422, (bad_role, r.status_code)


def test_library_rejects_invalid_duration_ms(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        _register(client, "alice")
        headers = {"X-SoundPush-Request": "1"}
        for bad in (1e100, True, -5, "180000"):
            r = client.post(
                "/api/library", headers=headers,
                json={"title": "Bad duration", "duration_ms": bad},
            )
            assert r.status_code == 422, (bad, r.status_code)
        from soundpush.services.users import UserStoreError

        me = client.get("/api/auth/session").json()["user"]
        with pytest.raises(UserStoreError):
            app.state.user_store.add_tracks(
                me["id"], [{"title": "Inf duration", "duration_ms": float("inf")}]
            )
        ok = client.post(
            "/api/library", headers=headers,
            json={"title": "Good duration", "duration_ms": 180000},
        )
        assert ok.status_code == 201
        assert ok.json()["tracks"][0]["duration_ms"] == 180000


def test_empty_track_selection_does_not_mean_whole_library(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        user = _register(client, "alice").json()["user"]
        headers = {"X-SoundPush-Request": "1"}
        assert client.post(
            "/api/library", headers=headers, json={"title": "One", "artist": "A"}
        ).status_code == 201
        store = app.state.user_store
        assert store.get_tracks_by_ids(user["id"], None)
        assert store.get_tracks_by_ids(user["id"], []) == []

        empty = client.post(
            "/api/library/export", headers=headers,
            json={"destination_account": "profile_default_spotify", "track_ids": []},
        )
        assert empty.status_code == 422
        assert "track ID" in empty.json()["detail"]

        bad_public = client.post(
            "/api/library/export", headers=headers,
            json={
                "destination_account": "profile_default_spotify",
                "track_ids": ["whatever"],
                "public": "false",
            },
        )
        assert bad_public.status_code == 422
        assert "boolean" in bad_public.json()["detail"]


def test_unicode_username_casefold_is_deduplicated(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        first = _register(client, "Иван")
        assert first.status_code == 201
        client.cookies.clear()
        dup = _register(client, "иван")
        assert dup.status_code == 409
        client.cookies.clear()
        login = client.post(
            "/api/auth/login",
            headers={"X-SoundPush-Request": "1"},
            json={"username": "ИВАН", "password": "friend-pass-123"},
        )
        assert login.status_code == 200
