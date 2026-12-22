"""Administrative security audit: auth events, admin changes and request correlation."""

from __future__ import annotations

import sqlite3

from fastapi.testclient import TestClient

from soundpush.services.settings import SettingsStore
from soundpush.web import create_app

HEADERS = {"X-SoundPush-Request": "1"}
ADMIN_PASSWORD = "owner-admin-pass"
FRIEND_PASSWORD = "friend-pass-123"


def _app(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><head></head><body>SoundPush</body></html>")
    monkeypatch.setattr("soundpush.web._DIST", dist)
    return create_app(
        settings=SettingsStore(dir=tmp_path / "data", project_env=False),
        multiuser=True,
    )


def _login(client, username, password):
    return client.post(
        "/api/auth/login",
        headers=HEADERS,
        json={"username": username, "password": password},
    )


def _register(client, username, password):
    return client.post(
        "/api/auth/register",
        headers=HEADERS,
        json={"username": username, "password": password},
    )


def test_admin_role_change_is_audited_with_request_id_and_actor(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    admin = app.state.user_store.create_admin("owner", ADMIN_PASSWORD)

    with TestClient(app) as client:
        login = _login(client, "owner", ADMIN_PASSWORD)
        assert login.status_code == 200
        assert login.headers.get("x-request-id")
        admin_cookies = dict(client.cookies)

        client.cookies.clear()
        registered = _register(client, "friend", FRIEND_PASSWORD)
        assert registered.status_code == 201
        friend = registered.json()["user"]
        friend_cookies = dict(client.cookies)

        # A regular user cannot read the security audit.
        assert client.get("/api/admin/security-audit").status_code == 403

        client.cookies.clear()
        client.cookies.update(admin_cookies)
        patch = client.patch(
            f"/api/admin/users/{friend['id']}",
            headers=HEADERS,
            json={"role": "admin"},
        )
        assert patch.status_code == 200
        patch_request_id = patch.headers["x-request-id"]
        assert patch_request_id

        audit = client.get(
            "/api/admin/security-audit",
            params={"target_user_id": friend["id"], "action": "user.role_granted"},
        )
        assert audit.status_code == 200
        assert audit.headers["cache-control"] == "no-store"
        payload = audit.json()
        assert payload["total"] == 1
        entry = payload["entries"][0]
        assert entry["action"] == "user.role_granted"
        assert entry["outcome"] == "success"
        assert entry["actor_id"] == admin["id"]
        assert entry["target_user_id"] == friend["id"]
        assert entry["request_id"] == patch_request_id
        assert entry["timestamp"].startswith("20")
        assert FRIEND_PASSWORD not in audit.text

        # Registration and successful sign-in events are recorded too.
        events = client.get(
            "/api/admin/security-audit",
            params={"target_user_id": friend["id"], "action": "auth.register"},
        ).json()["entries"]
        assert len(events) == 1
        assert events[0]["outcome"] == "success"
        assert events[0]["request_id"] == registered.headers["x-request-id"]

        # Failed sign-in is recorded without credentials or username payload.
        client.cookies.clear()
        failed = _login(client, "friend", "wrong-password-value")
        assert failed.status_code == 401
        failed_id = failed.headers["x-request-id"]
        client.cookies.update(admin_cookies)
        failure_entries = client.get(
            "/api/admin/security-audit",
            params={"action": "auth.login", "outcome": "invalid"},
        ).json()["entries"]
        assert any(item["request_id"] == failed_id for item in failure_entries)
        assert "wrong-password-value" not in client.get("/api/admin/security-audit").text

        # Sign-out is recorded and the audit API stays admin-only.
        client.post("/api/auth/logout", headers=HEADERS)
        client.cookies.clear()
        assert client.get("/api/admin/security-audit").status_code == 401
        assert _login(client, "owner", ADMIN_PASSWORD).status_code == 200
        logout_entries = client.get(
            "/api/admin/security-audit",
            params={"action": "auth.logout", "outcome": "success"},
        ).json()["entries"]
        assert len(logout_entries) == 1
        assert logout_entries[0]["actor_id"] == admin["id"]

        # Disable/delete actions are also captured for investigation.
        disable = client.patch(
            f"/api/admin/users/{friend['id']}", headers=HEADERS, json={"disabled": True}
        )
        assert disable.status_code == 200
        deleted = client.delete(
            f"/api/admin/users/{friend['id']}", headers=HEADERS
        )
        assert deleted.status_code == 200
        delete_entries = client.get(
            "/api/admin/security-audit",
            params={"target_user_id": friend["id"], "action": "user.deleted"},
        ).json()["entries"]
        assert len(delete_entries) == 1
        assert delete_entries[0]["actor_id"] == admin["id"]
        assert delete_entries[0]["request_id"] == deleted.headers["x-request-id"]
        disabled_entries = client.get(
            "/api/admin/security-audit",
            params={"target_user_id": friend["id"], "action": "user.disabled"},
        ).json()["entries"]
        assert len(disabled_entries) == 1

        # Secrets never enter the audit store.
        raw = app.state.user_store.db_path.read_bytes()
        assert FRIEND_PASSWORD.encode() not in raw
        assert ADMIN_PASSWORD.encode() not in raw


def test_security_audit_retention_prunes_old_entries(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    monkeypatch.setenv("SOUNDPUSH_SECURITY_AUDIT_DAYS", "30")
    admin = app.state.user_store.create_admin("owner", ADMIN_PASSWORD)

    with sqlite3.connect(app.state.user_store.db_path) as db:
        db.execute(
            "INSERT INTO security_audit (timestamp, actor_id, target_user_id, action, outcome, request_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (1.0, admin["id"], None, "old.event", "success", "old-request"),
        )
        db.commit()

    with TestClient(app) as client:
        assert _login(client, "owner", ADMIN_PASSWORD).status_code == 200
        result = client.get("/api/admin/security-audit").json()
        assert result["entries"]
        assert all(item["action"] != "old.event" for item in result["entries"])
        assert client.get(
            "/api/admin/security-audit", params={"action": "old.event"}
        ).json()["total"] == 0
