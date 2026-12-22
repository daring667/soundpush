"""Multi-user mode: auth, workspace isolation, library, admin, and 4-provider restriction."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from soundpush.engine.logs import Event
from soundpush.providers import SUPPORTED_PROVIDER_SET
from soundpush.services.settings import SettingsStore
from soundpush.services.users import UserStore
from soundpush.web import create_app

HEADERS = {"X-SoundPush-Request": "1"}


@pytest.fixture
def multi_app(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><head></head><body>SoundPush</body></html>")
    monkeypatch.setattr("soundpush.web._DIST", dist)
    return create_app(
        settings=SettingsStore(dir=tmp_path / "data", project_env=False),
        multiuser=True,
    )


def _register(client: TestClient, username: str, password: str = "friend-pass-123", display_name: str = ""):
    payload = {"username": username, "password": password}
    if display_name:
        payload["display_name"] = display_name
    return client.post("/api/auth/register", headers=HEADERS, json=payload)


def _login(client: TestClient, username: str, password: str = "friend-pass-123"):
    return client.post(
        "/api/auth/login",
        headers=HEADERS,
        json={"username": username, "password": password},
    )


def _bootstrap_admin(app, username: str = "owner", password: str = "owner-admin-pass"):
    return app.state.user_store.create_admin(username, password)


def _login_admin(client: TestClient, app, username: str = "owner", password: str = "owner-admin-pass"):
    _bootstrap_admin(app, username, password)
    response = _login(client, username, password)
    assert response.status_code == 200
    return response.json()["user"]


def test_user_store_enables_wal_outside_transaction(tmp_path):
    import sqlite3

    store = UserStore(tmp_path)
    conn = sqlite3.connect(store.db_path)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
    finally:
        conn.close()


def test_first_user_is_admin_and_auth_boundaries(multi_app):
    with TestClient(multi_app) as client:
        sess = client.get("/api/auth/session")
        assert sess.status_code == 200
        assert sess.json()["enabled"] is True
        assert sess.json()["authenticated"] is False
        assert sess.json()["multiuser"] is True
        assert set(sess.json()["providers"]) == SUPPORTED_PROVIDER_SET

        for method, path in (
            ("GET", "/api/accounts"),
            ("GET", "/api/library"),
            ("GET", "/api/admin/users"),
            ("GET", "/events"),
        ):
            r = client.request(method, path, headers=HEADERS)
            assert r.status_code == 401
            assert r.headers["x-soundpush-auth-required"] == "1"

        # Mutation without X-SoundPush-Request header is rejected.
        assert client.post("/api/auth/register", json={"username": "alice", "password": "friend-pass-123"}).status_code == 403

        # Invalid username / short password.
        assert _register(client, "a", "friend-pass-123").status_code == 422
        assert _register(client, "alice", "short").status_code == 422

        r1 = _register(client, "Alice", "friend-pass-123", display_name="Alice M")
        assert r1.status_code == 201
        u1 = r1.json()["user"]
        # Public registration never grants administrator access.
        assert u1["role"] == "user"
        assert u1["display_name"] == "Alice M"
        assert client.get("/api/admin/users").status_code == 403

        # Case-insensitive duplicate fails.
        client.cookies.clear()
        assert _register(client, "alice", "friend-pass-123").status_code == 409
        r2 = _register(client, "bob", "friend-pass-123")
        assert r2.status_code == 201
        assert r2.json()["user"]["role"] == "user"
        assert client.get("/api/admin/users").status_code == 403

        # The owner bootstraps an administrator explicitly (never through HTTP).
        client.cookies.clear()
        admin = _login_admin(client, multi_app)
        assert admin["role"] == "admin"
        assert admin["username"] == "owner"
        assert client.get("/api/admin/users").status_code == 200


def test_user_workspace_isolation_and_provider_restriction(multi_app, tmp_path, monkeypatch):
    with TestClient(multi_app) as client:
        alice = _register(client, "alice").json()["user"]
        alice_cookies = dict(client.cookies)
        client.cookies.clear()
        bob = _register(client, "bob").json()["user"]
        bob_cookies = dict(client.cookies)

        # Only the 4 supported providers are exposed.
        client.cookies.clear()
        client.cookies.update(alice_cookies)
        alice_accounts = client.get("/api/accounts").json()
        assert {a["provider"] for a in alice_accounts} == SUPPORTED_PROVIDER_SET

        for bad_provider in ("tidal", "apple", "lastfm", "jellyfin", "deezer"):
            assert client.post(
                "/api/accounts", headers=HEADERS, json={"provider": bad_provider, "label": "X"}
            ).status_code == 422
            assert client.get(f"/api/playlists?provider={bad_provider}").status_code == 422
            assert client.post(
                "/api/syncs",
                headers=HEADERS,
                json={"name": "Bad", "mode": "oneway", "source": bad_provider, "providers": bad_provider},
            ).status_code == 422

        # Settings isolation.
        assert client.put("/api/settings", headers=HEADERS, json={"DISPLAY_NAME": "Alice Space"}).status_code == 200
        client.cookies.clear()
        client.cookies.update(bob_cookies)
        assert client.put("/api/settings", headers=HEADERS, json={"DISPLAY_NAME": "Bob Space"}).status_code == 200
        assert client.get("/api/settings").json()["DISPLAY_NAME"] == "Bob Space"
        client.cookies.clear()
        client.cookies.update(alice_cookies)
        assert client.get("/api/settings").json()["DISPLAY_NAME"] == "Alice Space"

        # Account profile credentials & file paths isolation.
        assert client.post(
            "/api/accounts/spotify/config",
            headers=HEADERS,
            json={"SPOTIFY_SP_DC": "alice-secret-cookie"},
        ).status_code == 200
        client.cookies.clear()
        client.cookies.update(bob_cookies)
        assert client.post(
            "/api/accounts/spotify/config",
            headers=HEADERS,
            json={"SPOTIFY_SP_DC": "bob-secret-cookie"},
        ).status_code == 200

        ws_alice = multi_app.state.workspaces._workspaces[alice["id"]]
        ws_bob = multi_app.state.workspaces._workspaces[bob["id"]]
        assert ws_alice.data_dir != ws_bob.data_dir
        assert ws_alice.account_profiles.settings_for("spotify").get("SPOTIFY_SP_DC") == "alice-secret-cookie"
        assert ws_bob.account_profiles.settings_for("spotify").get("SPOTIFY_SP_DC") == "bob-secret-cookie"

        env_a = ws_alice.account_profiles.settings_for("spotify").environment()
        env_b = ws_bob.account_profiles.settings_for("spotify").environment()
        assert env_a["SPOTIFY_TOKEN_CACHE"] != env_b["SPOTIFY_TOKEN_CACHE"]
        assert env_a["SPOTIFY_SP_DC_FILE"] != env_b["SPOTIFY_SP_DC_FILE"]

        # Switching active Spotify default profiles across users resets spotify_cookie session.
        from soundpush.engine import spotify_cookie
        resets = []
        monkeypatch.setattr(spotify_cookie, "reset_session", lambda: resets.append(True))
        with ws_alice.account_profiles.activate("spotify"):
            assert os.environ["SPOTIFY_SP_DC"] == "alice-secret-cookie"
        with ws_bob.account_profiles.activate("spotify"):
            assert os.environ["SPOTIFY_SP_DC"] == "bob-secret-cookie"
        assert len(resets) == 2

        # FolderBrowser isolates users from each other.
        client.cookies.clear()
        client.cookies.update(alice_cookies)
        assert client.get(f"/api/folders?path={ws_bob.data_dir}").status_code == 422

        # Sync jobs isolation.
        assert client.post(
            "/api/syncs",
            headers=HEADERS,
            json={"name": "Alice Sync", "mode": "oneway", "source": "spotify", "providers": "spotify,yandex"},
        ).status_code == 200
        assert len(client.get("/api/syncs").json()) == 1
        client.cookies.clear()
        client.cookies.update(bob_cookies)
        assert len(client.get("/api/syncs").json()) == 0

        # EventBus log dispatch stays scoped to the active workspace.
        with multi_app.state.workspaces.use_workspace(ws_alice):
            multi_app.state.workspaces.dispatch_log_event(Event(time.time(), "note", "spotify", "alice-only-msg"))
        client.get("/health")
        assert any(e.message == "alice-only-msg" for e in ws_alice.bus.recent())
        assert not any(e.message == "alice-only-msg" for e in ws_bob.bus.recent())


def test_personal_library_crud_import_and_export(multi_app, monkeypatch):
    with TestClient(multi_app) as client:
        _register(client, "alice")
        alice_cookies = dict(client.cookies)
        client.cookies.clear()
        _register(client, "bob")
        bob_cookies = dict(client.cookies)

        client.cookies.clear()
        client.cookies.update(alice_cookies)

        # Add tracks (with deduplication).
        res = client.post(
            "/api/library",
            headers=HEADERS,
            json={
                "tracks": [
                    {"title": "Midnight City", "artist": "M83", "provider": "spotify", "track_id": "sp1", "isrc": "FR123"},
                    {"title": "Midnight City", "artist": "M83", "provider": "spotify", "track_id": "sp1"},
                    {"title": "Группа крови", "artist": "Кино", "provider": "yandex", "track_id": "ya1"},
                ]
            },
        )
        assert res.status_code == 201
        assert res.json()["added"] == 2
        assert res.json()["skipped"] == 1

        # Bob's library is empty.
        client.cookies.clear()
        client.cookies.update(bob_cookies)
        assert client.get("/api/library").json()["total"] == 0

        client.cookies.clear()
        client.cookies.update(alice_cookies)

        # Search & filter.
        listing = client.get("/api/library?q=Кино").json()
        assert listing["total"] == 1
        track_id = listing["tracks"][0]["id"]

        # Update track.
        upd = client.patch(
            f"/api/library/{track_id}",
            headers=HEADERS,
            json={"notes": "Классика"},
        )
        assert upd.status_code == 200
        assert upd.json()["notes"] == "Классика"

        # Import from a connected playlist.
        from soundpush.services.playlists import PlaylistService
        monkeypatch.setattr(
            PlaylistService,
            "detail",
            lambda self, account, pid: {
                "id": pid,
                "name": "Liked Vibe",
                "provider": "yandex",
                "tracks": [
                    {"id": "ya2", "name": "Кукушка", "artist": "Кино", "album": "Чёрный альбом"},
                    {"id": "ya1", "name": "Группа крови", "artist": "Кино"},
                ],
            },
        )
        imp = client.post(
            "/api/library/import-playlist",
            headers=HEADERS,
            json={"account": "yandex", "playlist_id": "pl-1"},
        )
        assert imp.status_code == 201
        assert imp.json()["added"] == 1
        assert imp.json()["skipped"] == 1

        # Export to playlist via ImportService.
        alice_ws = next(iter(multi_app.state.workspaces._workspaces.values()))
        started = []

        async def fake_start_matching(job_id: str):
            started.append(job_id)
            row = alice_ws.imports._with_conn(lambda conn: alice_ws.imports.archive.get_import_job(conn, job_id))
            return alice_ws.imports._job_from_row(row)

        monkeypatch.setattr(alice_ws.imports, "start_matching", fake_start_matching)
        exp = client.post(
            "/api/library/export",
            headers=HEADERS,
            json={
                "destination_account": "spotify",
                "destination_mode": "create",
                "name": "From My Library",
            },
        )
        assert exp.status_code == 201
        assert exp.json()["total_tracks"] == 3
        assert exp.json()["destination_name"] == "From My Library"
        assert len(started) == 1

        # Delete track.
        assert client.delete(f"/api/library/{track_id}", headers=HEADERS).status_code == 200
        assert client.get("/api/library").json()["total"] == 2


def test_admin_user_management_and_secret_redaction(multi_app):
    with TestClient(multi_app) as client:
        admin = _login_admin(client, multi_app)
        admin_cookies = dict(client.cookies)
        client.cookies.clear()
        friend = _register(client, "friend").json()["user"]
        friend_cookies = dict(client.cookies)

        # Friend saves a secret in Spotify config and a track in library.
        assert client.post(
            "/api/accounts/spotify/config",
            headers=HEADERS,
            json={"SPOTIFY_SP_DC": "super-secret-sp-dc-value"},
        ).status_code == 200
        assert client.patch(
            "/api/accounts/spotify",
            headers=HEADERS,
            json={"label": "Мой Spotify"},
        ).status_code == 200
        # Cookie-mode connection also selects the cookie backend.
        ws = multi_app.state.workspaces._workspaces[friend["id"]]
        ws.account_profiles.settings_for("spotify").save({"SPOTIFY_WRITE_BACKEND": "cookie"})
        assert client.post(
            "/api/library",
            headers=HEADERS,
            json={"title": "Track One", "artist": "Artist One"},
        ).status_code == 201
        assert client.post(
            "/api/syncs",
            headers=HEADERS,
            json={"name": "Friend Sync", "mode": "oneway", "source": "spotify", "providers": "spotify,yandex"},
        ).status_code == 200

        client.cookies.clear()
        client.cookies.update(admin_cookies)

        overview = client.get("/api/admin/users").json()
        assert overview["summary"]["total_users"] == 2
        assert overview["summary"]["total_saved_tracks"] == 1

        detail = client.get(f"/api/admin/users/{friend['id']}")
        assert detail.status_code == 200
        assert "super-secret-sp-dc-value" not in detail.text
        payload = detail.json()
        assert payload["user"]["saved_tracks_count"] == 1
        assert any(a["label"] == "Мой Spotify" and a["configured"] is True for a in payload["accounts"])
        # Unconfigured providers (including default profiles) must not appear in admin.
        assert [a["provider"] for a in payload["accounts"]] == ["spotify"]
        assert payload["user"]["accounts_count"] == 1
        assert payload["library"]["total"] == 1
        assert [job["name"] for job in payload["sync_jobs"]] == ["Friend Sync"]
        assert payload["user"]["sync_jobs_count"] == 1
        filtered = client.get(f"/api/admin/users/{friend['id']}/library?q=track")
        assert filtered.status_code == 200 and filtered.json()["total"] == 1
        missing = client.get(f"/api/admin/users/{friend['id']}/library?q=missing")
        assert missing.status_code == 200 and missing.json()["total"] == 0
        admin_row = next(u for u in overview["users"] if u["id"] == admin["id"])
        assert admin_row["accounts_count"] == 0
        assert admin_row["sync_jobs_count"] == 0

        # Admin cannot demote, disable, or delete themselves.
        assert client.patch(f"/api/admin/users/{admin['id']}", headers=HEADERS, json={"disabled": True}).status_code == 400
        assert client.patch(f"/api/admin/users/{admin['id']}", headers=HEADERS, json={"role": "user"}).status_code == 400
        assert client.delete(f"/api/admin/users/{admin['id']}", headers=HEADERS).status_code == 400

        # Disable friend revokes friend's active session immediately.
        assert client.patch(f"/api/admin/users/{friend['id']}", headers=HEADERS, json={"disabled": True}).status_code == 200
        client.cookies.clear()
        client.cookies.update(friend_cookies)
        assert client.get("/api/library").status_code == 401
        assert _login(client, "friend").status_code == 403

        # Re-enable and promote friend; admin access follows the role and
        # blocking revokes it immediately.
        client.cookies.clear()
        client.cookies.update(admin_cookies)
        assert client.patch(f"/api/admin/users/{friend['id']}", headers=HEADERS, json={"disabled": False, "role": "admin"}).status_code == 200
        client.cookies.clear()
        assert _login(client, "friend").status_code == 200
        assert client.get("/api/admin/users").status_code == 200
        friend_cookies = dict(client.cookies)
        client.cookies.clear()
        client.cookies.update(admin_cookies)
        assert client.patch(f"/api/admin/users/{friend['id']}", headers=HEADERS, json={"disabled": True}).status_code == 200
        client.cookies.clear()
        client.cookies.update(friend_cookies)
        assert client.get("/api/admin/users").status_code == 401
        client.cookies.clear()
        assert _login(client, "friend").status_code == 403
        client.cookies.clear()
        client.cookies.update(admin_cookies)
        assert client.patch(f"/api/admin/users/{friend['id']}", headers=HEADERS, json={"disabled": False}).status_code == 200

        # Deleting the user also removes their workspace files.
        friend_dir = multi_app.state.workspaces.users_root / friend["id"]
        assert friend_dir.exists()
        assert client.delete(f"/api/admin/users/{friend['id']}", headers=HEADERS).status_code == 200
        assert not friend_dir.exists()
        assert client.get(f"/api/admin/users/{friend['id']}").status_code == 404


def test_admin_accounts_reflect_actual_credentials(multi_app):
    with TestClient(multi_app) as client:
        admin = _login_admin(client, multi_app)
        admin_cookies = dict(client.cookies)
        client.cookies.clear()
        friend = _register(client, "friend").json()["user"]
        assert client.get("/api/library").status_code == 200
        ws = multi_app.state.workspaces._workspaces[friend["id"]]

        # Yandex account with a saved token counts as connected.
        yandex_token = "yandex-test-token-value"
        ws.account_profiles.settings_for("yandex").save({"YANDEX_OAUTH_TOKEN": yandex_token})

        # YouTube Music app credentials alone are not an authorized account.
        assert client.post(
            "/api/accounts/ytmusic/config",
            headers=HEADERS,
            json={"YTMUSIC_OAUTH_CLIENT_ID": "client-id", "YTMUSIC_OAUTH_CLIENT_SECRET": "client-secret-value"},
        ).status_code == 200

        # SoundCloud signs in by writing its token file, without settings values.
        soundcloud_dir = ws.account_profiles.profile_dir("profile_default_soundcloud")
        soundcloud_dir.mkdir(parents=True, exist_ok=True)
        (soundcloud_dir / "soundcloud_oauth.json").write_text(
            json.dumps({"refresh_token": "soundcloud-refresh-value", "access_token": "access"}),
            encoding="utf-8",
        )

        # A custom profile that was added but not connected is listed as empty.
        added = client.post("/api/accounts", headers=HEADERS, json={"provider": "ytmusic"})
        assert added.status_code == 200
        added_id = added.json()["id"]
        assert client.post(
            "/api/library", headers=HEADERS, json={"title": "Track", "artist": "Artist"}
        ).status_code == 201

        client.cookies.clear()
        client.cookies.update(admin_cookies)
        detail = client.get(f"/api/admin/users/{friend['id']}")
        assert detail.status_code == 200
        for secret in (yandex_token, "soundcloud-refresh-value", "client-secret-value"):
            assert secret not in detail.text
        payload = detail.json()
        summary = {a["id"]: (a["provider"], a["configured"]) for a in payload["accounts"]}
        assert summary["profile_default_yandex"] == ("yandex", True)
        assert summary["profile_default_soundcloud"] == ("soundcloud", True)
        assert "profile_default_ytmusic" not in summary
        assert summary[added_id] == ("ytmusic", False)
        assert payload["user"]["accounts_count"] == 3
        overview = client.get("/api/admin/users").json()
        row = next(u for u in overview["users"] if u["id"] == friend["id"])
        assert row["accounts_count"] == 3

        # Invalid payloads are rejected before admin self/last-admin checks.
        assert client.patch(f"/api/admin/users/{friend['id']}", headers=HEADERS, json={"role": "root"}).status_code == 422
        assert client.patch(f"/api/admin/users/{friend['id']}", headers=HEADERS, json={"disabled": "yes"}).status_code == 422
        assert client.patch(f"/api/admin/users/{friend['id']}", headers=HEADERS, json={"display_name": 5}).status_code == 422
        assert client.patch(f"/api/admin/users/{friend['id']}", headers=HEADERS, json={"display_name": None}).status_code == 422
        patched = client.patch(
            f"/api/admin/users/{friend['id']}", headers=HEADERS, json={"display_name": "  Friend  Name "}
        )
        assert patched.status_code == 200
        assert patched.json()["display_name"] == "Friend Name"
        assert patched.json()["saved_tracks_count"] == 1
        assert client.patch(f"/api/admin/users/{friend['id']}", json={"disabled": True}).status_code == 403
