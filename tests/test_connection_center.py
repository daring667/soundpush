"""Stage 1 connection center: persistent attempts, status API, errors, shared OAuth."""

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from soundpush.services.account_profiles import AccountProfileStore
from soundpush.services.accounts.base import ConnStatus, ConnectorError, DeviceCode
from soundpush.services.settings import SettingsStore
from soundpush.web import create_app
from soundpush.web import connection_attempts as attempts_module
from soundpush.web.connection_attempts import COOKIE, MAX_ACTIVE, ConnectionAttempts, qr_svg


def test_attempts_persist_across_reopen_and_keep_owner_hash(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(attempts_module, "_now", lambda: clock[0])
    store = ConnectionAttempts(tmp_path)
    nonce = store.begin(
        "profile-a", "device", provider="ytmusic", owner_session="owner-token",
        browser="browser-token", user_code="ABCD-EFGH",
        verification_url="https://www.google.com/device",
        device_code="device-secret", interval=7,
    )
    store.configure(nonce, state="awaiting_user")
    store.begin_poll(nonce, interval=0)
    store.finish(nonce, "connected", detail="authorized", capabilities={"library_read"})
    store.close()

    reopened = ConnectionAttempts(tmp_path)
    view = reopened.get_status(nonce, profile="profile-a", owner_session="owner-token")
    assert view["attempt_id"] == nonce
    assert view["state"] == "connected"
    assert view["detail"] == "authorized"
    assert view["capabilities"] == ["library_read"]
    # Public status never exposes the provider's device code or raw tokens.
    assert "device_code" not in view
    assert "owner-token" not in json.dumps(view)
    assert "browser-token" not in json.dumps(view)
    reopened.close()


def test_attempts_sqlite_file_is_private(tmp_path):
    store = ConnectionAttempts(tmp_path)
    db = tmp_path / "connection_attempts.db"
    assert db.exists()
    assert (db.stat().st_mode & 0o077) == 0
    store.close()


def test_attempt_expiry_retention_and_cancel(tmp_path, monkeypatch):
    clock = [10.0]
    monkeypatch.setattr(attempts_module, "_now", lambda: clock[0])
    store = ConnectionAttempts(tmp_path)
    nonce = store.begin("profile-a", "redirect", owner_session="owner")
    store.configure(nonce, state="awaiting_user")
    clock[0] += attempts_module.TTL + 1
    summary = store.summary_for_profiles(["profile-a"])
    assert summary == {}  # expired attempts are no longer active
    view = store.get_status(nonce, profile="profile-a", owner_session="owner")
    assert view["state"] == "expired"
    assert view["error_code"] == "attempt_expired"
    clock[0] += attempts_module.RETENTION + 1
    store.expire_stale()
    with pytest.raises(ValueError):
        store.get_status(nonce, profile="profile-a", owner_session="owner")

    active = store.begin("profile-b", "device", owner_session="owner", browser="b1")
    cancelled = store.cancel(active, profile="profile-b", owner_session="owner")
    assert cancelled["state"] == "cancelled"
    store.close()


def test_one_active_attempt_per_profile_and_user_limit(tmp_path):
    store = ConnectionAttempts()
    first = store.begin("profile-a", "device", browser="b")
    second = store.begin("profile-a", "device", browser="b")
    assert store.get_status(first, profile="profile-a")["state"] == "cancelled"
    assert store.get_status(second, profile="profile-a")["state"] == "awaiting_user"
    for index in range(1, MAX_ACTIVE):
        store.begin(f"profile-{index}", "device", browser="b")
    with pytest.raises(ValueError, match="Too many"):
        store.begin("profile-overflow", "device", browser="b")
    store.close()


def test_device_connect_status_qr_cancel_and_accounts_summary(tmp_path, monkeypatch):
    from soundpush.services.accounts.ytmusic import YTMusicConnector

    monkeypatch.setattr(YTMusicConnector, "begin_device", lambda self: DeviceCode(
        "ABCD-EFGH", "https://www.google.com/device", "device-secret-code", 5,
    ))
    app = create_app(settings=SettingsStore(dir=tmp_path, project_env=False))
    with TestClient(app) as client:
        started = client.post("/api/accounts/ytmusic/connect")
        assert started.status_code == 200
        assert started.headers["cache-control"] == "no-store"
        assert started.headers["referrer-policy"] == "no-referrer"
        body = started.json()
        attempt_id = body["attempt_id"]
        assert body["kind"] == "device" and body["state"] == "awaiting_user"
        assert body["qr_svg"].startswith("<svg")
        assert body["verification_url"] == "https://www.google.com/device"

        status = client.get(f"/api/accounts/ytmusic/connections/{attempt_id}")
        assert status.status_code == 200
        assert status.headers["cache-control"] == "no-store"
        assert status.json()["attempt_id"] == attempt_id
        assert status.json()["qr_svg"].startswith("<svg")
        assert "device-secret-code" not in status.text

        qr = client.get(f"/api/accounts/ytmusic/connections/{attempt_id}/qr")
        assert qr.status_code == 200
        assert qr.headers["content-type"].startswith("image/svg+xml")
        assert qr.text.startswith("<svg")

        accounts = client.get("/api/accounts").json()
        ytmusic = next(row for row in accounts if row["provider"] == "ytmusic" and row.get("is_default"))
        assert ytmusic["connection"]["attempt_id"] == attempt_id
        assert ytmusic["connection"]["user_code"] == "ABCD-EFGH"
        assert "device-secret-code" not in json.dumps(accounts)

        cancelled = client.post(f"/api/accounts/ytmusic/connections/{attempt_id}/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json()["state"] == "cancelled"
        # The transition was published to the per-profile EventBus.
        client.get("/health")
        recent = app.state.bus.recent()
        assert any(e.kind == "account_connection" and e.data.get("attempt_id") == attempt_id
                   and e.data.get("state") == "cancelled" for e in recent)


def test_connect_errors_are_typed_not_500(tmp_path, monkeypatch):
    from soundpush.services.accounts.ytmusic import YTMusicConnector

    def missing(self):
        raise ConnectorError("config_missing", "YouTube Music OAuth client is not configured on the server.")

    monkeypatch.setattr(YTMusicConnector, "begin_device", missing)
    with TestClient(create_app(settings=SettingsStore(dir=tmp_path / "a", project_env=False))) as client:
        response = client.post("/api/accounts/ytmusic/connect")
        assert response.status_code == 503
        body = response.json()
        assert body["error_code"] == "config_missing"
        assert body["error_id"]
        assert response.headers["cache-control"] == "no-store"

    def invalid(self):
        raise ValueError("Google rejected this OAuth client.")

    monkeypatch.setattr(YTMusicConnector, "begin_device", invalid)
    with TestClient(create_app(settings=SettingsStore(dir=tmp_path / "b", project_env=False))) as client:
        response = client.post("/api/accounts/ytmusic/connect")
        assert response.status_code == 422
        assert "Google rejected" in response.json()["detail"]
        assert response.json()["error_code"] == "config_invalid"
        assert response.json()["error_id"]


def test_ytmusic_preflight_failure_never_stores_token(tmp_path, monkeypatch):
    from ytmusicapi.auth.oauth import OAuthCredentials

    from soundpush.services.accounts.ytmusic import YTMusicConnector

    store = SettingsStore(dir=tmp_path, project_env=False)
    store.save({"YTMUSIC_OAUTH_CLIENT_ID": "client", "YTMUSIC_OAUTH_CLIENT_SECRET": "secret"})
    token_path = tmp_path / "ytmusic_token.json"
    monkeypatch.setattr(YTMusicConnector, "begin_device", lambda self: DeviceCode(
        "CODE", "https://www.google.com/device", "device",
    ))
    monkeypatch.setattr(YTMusicConnector, "_auth_file", lambda self: str(token_path))
    monkeypatch.setattr(OAuthCredentials, "token_from_code", lambda self, code: {
        "access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 3600,
    })
    monkeypatch.setattr(YTMusicConnector, "_preflight", staticmethod(
        lambda token: ("access_denied", "Google denied YouTube Music access (403).")
    ))
    with TestClient(create_app(settings=store)) as client:
        started = client.post("/api/accounts/ytmusic/connect").json()
        polled = client.post("/api/accounts/ytmusic/poll", json={
            "attempt_id": started["attempt_id"],
        })
        assert polled.status_code == 200
        body = polled.json()
        assert body["attempt_state"] == "failed"
        assert body["state"] == "error"
        assert body["error_code"] == "access_denied"
        assert body["error_id"]
        assert "Google denied" in body["detail"]
        assert not token_path.exists()
        # Replaying the finished attempt is idempotent: still failed, no new token.
        replay = client.post("/api/accounts/ytmusic/poll", json={
            "attempt_id": started["attempt_id"],
        })
        assert replay.status_code == 200
        assert replay.json()["attempt_state"] == "failed"
        assert not token_path.exists()


def test_poll_rate_limit_returns_429_retry_after(tmp_path, monkeypatch):
    from soundpush.services.accounts.ytmusic import YTMusicConnector

    count = [0]

    def poll(self, code):
        count[0] += 1
        return ConnStatus("unconfigured", "waiting for authorization (authorization_pending)")

    monkeypatch.setattr(YTMusicConnector, "begin_device", lambda self: DeviceCode(
        "CODE", "https://www.google.com/device", "device", 5,
    ))
    monkeypatch.setattr(YTMusicConnector, "poll_device", poll)
    with TestClient(create_app(settings=SettingsStore(dir=tmp_path, project_env=False))) as client:
        started = client.post("/api/accounts/ytmusic/connect").json()
        first = client.post("/api/accounts/ytmusic/poll", json={"attempt_id": started["attempt_id"]})
        assert first.status_code == 200
        second = client.post("/api/accounts/ytmusic/poll", json={"attempt_id": started["attempt_id"]})
        assert second.status_code == 429
        assert second.json()["error_code"] == "rate_limited"
        assert int(second.headers["retry-after"]) >= 1
        assert count[0] == 1


def test_shared_oauth_defaults_apply_to_custom_profiles_without_persisting(tmp_path):
    base = {
        "YTMUSIC_OAUTH_CLIENT_ID": "shared-yt-id",
        "YTMUSIC_OAUTH_CLIENT_SECRET": "shared-yt-secret",
        "SOUNDCLOUD_CLIENT_ID": "shared-sc-id",
        "SOUNDCLOUD_CLIENT_SECRET": "shared-sc-secret",
        "SPOTIFY_CLIENT_ID": "shared-sp-id",
        "SPOTIFY_CLIENT_SECRET": "shared-sp-secret",
        "SPOTIFY_SP_DC": "personal-cookie-must-not-leak",
    }
    settings = SettingsStore(dir=tmp_path, project_env=False)
    profiles = AccountProfileStore(settings, base_environment=base)
    custom_yt = profiles.create("ytmusic", "Second")
    custom_sc = profiles.create("soundcloud", "Third")
    custom_sp = profiles.create("spotify", "Fourth")

    assert profiles.settings_for(custom_yt.id).get("YTMUSIC_OAUTH_CLIENT_ID") == "shared-yt-id"
    assert profiles.settings_for(custom_yt.id).get("YTMUSIC_OAUTH_CLIENT_SECRET") == "shared-yt-secret"
    assert profiles.settings_for(custom_sc.id).get("SOUNDCLOUD_CLIENT_ID") == "shared-sc-id"
    assert profiles.settings_for(custom_sc.id).get("SOUNDCLOUD_CLIENT_SECRET") == "shared-sc-secret"
    assert profiles.settings_for(custom_sp.id).get("SPOTIFY_CLIENT_ID") == "shared-sp-id"
    assert profiles.settings_for(custom_sp.id).get("SPOTIFY_CLIENT_SECRET") == "shared-sp-secret"
    yt_env = profiles.environment_snapshot(custom_yt.id)
    assert yt_env["YTMUSIC_OAUTH_CLIENT_ID"] == "shared-yt-id"
    assert yt_env["YTMUSIC_OAUTH_CLIENT_SECRET"] == "shared-yt-secret"
    sc_env = profiles.environment_snapshot(custom_sc.id)
    assert sc_env["SOUNDCLOUD_CLIENT_ID"] == "shared-sc-id"
    assert sc_env["SOUNDCLOUD_CLIENT_SECRET"] == "shared-sc-secret"
    sp_env = profiles.environment_snapshot(custom_sp.id)
    assert sp_env["SPOTIFY_CLIENT_ID"] == "shared-sp-id"
    assert sp_env["SPOTIFY_CLIENT_SECRET"] == "shared-sp-secret"
    assert "SPOTIFY_SP_DC" not in yt_env and "SPOTIFY_SP_DC" not in sc_env
    assert "SPOTIFY_SP_DC" not in sp_env

    for profile in (custom_yt, custom_sc, custom_sp):
        saved = SettingsStore(dir=profiles.profile_dir(profile.id), project_env=False).load()
        assert "shared-" not in json.dumps(saved)


def test_empty_legacy_values_do_not_shadow_shared_oauth_config(tmp_path):
    settings = SettingsStore(dir=tmp_path, project_env=False)
    settings.save({"YTMUSIC_OAUTH_CLIENT_ID": "", "YTMUSIC_OAUTH_CLIENT_SECRET": ""})
    base = {
        "YTMUSIC_OAUTH_CLIENT_ID": "shared-yt-id",
        "YTMUSIC_OAUTH_CLIENT_SECRET": "shared-yt-secret",
    }
    profiles = AccountProfileStore(settings, base_environment=base)
    profile = profiles.resolve("ytmusic")
    store = profiles.settings_for(profile.id)
    assert store.get("YTMUSIC_OAUTH_CLIENT_ID") == "shared-yt-id"
    assert store.get("YTMUSIC_OAUTH_CLIENT_SECRET") == "shared-yt-secret"
    assert profiles.environment_snapshot(profile.id)["YTMUSIC_OAUTH_CLIENT_ID"] == "shared-yt-id"


def test_accounts_api_hides_server_managed_fields_and_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("YTMUSIC_OAUTH_CLIENT_ID", "shared-yt-id")
    monkeypatch.setenv("YTMUSIC_OAUTH_CLIENT_SECRET", "shared-yt-secret")
    monkeypatch.setenv("SOUNDCLOUD_CLIENT_ID", "shared-sc-id")
    monkeypatch.setenv("SOUNDCLOUD_CLIENT_SECRET", "shared-sc-secret")
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "shared-sp-id")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "shared-sp-secret")
    with TestClient(create_app(settings=SettingsStore(dir=tmp_path, project_env=False))) as client:
        response = client.get("/api/accounts")
        assert response.status_code == 200
        rows = {row["provider"]: row for row in response.json() if row.get("is_default")}
        assert "shared-yt-secret" not in response.text
        assert "shared-sc-secret" not in response.text
        assert "shared-sp-secret" not in response.text
        for provider in ("ytmusic", "soundcloud", "spotify"):
            keys = {field["key"] for field in rows[provider]["fields"]}
            assert not any(key.endswith(("CLIENT_ID", "CLIENT_SECRET")) and
                           any(name in key for name in ("YTMUSIC", "SOUNDCLOUD", "SPOTIFY"))
                           for key in keys)
        assert rows["spotify"]["auth_kind"] == "oauth_redirect"


def test_soundcloud_verification_and_redirect_errors_are_typed(tmp_path, monkeypatch):
    from soundpush.services.accounts.soundcloud import SoundCloudConnector
    from soundpush.services.settings import SettingsStore
    from soundpush.soundcloud_web import BrowserVerificationRequired

    store = SettingsStore(dir=tmp_path, project_env=False)
    connector = SoundCloudConnector(store)

    import soundpush.services.accounts.soundcloud as module

    class Challenged:
        def __init__(self, session):
            pass

        def profile(self):
            raise BrowserVerificationRequired("Complete the browser check")

    monkeypatch.setattr(module, "parse_browser_request", lambda raw: {})
    monkeypatch.setattr(module, "parse_page_request", lambda raw: [])
    monkeypatch.setattr(module, "SoundCloudWeb", Challenged)
    status = connector.enable_browser('{"cookies": {"a": "b"}}')
    assert status.state == "error"
    assert status.error_code == "provider_verification_required"

    # Missing server credentials for redirect start map to config_missing.
    monkeypatch.delenv("SOUNDCLOUD_CLIENT_ID", raising=False)
    monkeypatch.delenv("SOUNDCLOUD_CLIENT_SECRET", raising=False)
    with pytest.raises(ConnectorError) as excinfo:
        connector.begin_redirect("https://example.test/oauth/soundcloud/callback")
    assert excinfo.value.error_code == "config_missing"
