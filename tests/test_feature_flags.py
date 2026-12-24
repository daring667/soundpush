"""Deployment feature flags: API blocking, session metadata, scheduler pause, data retention."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from soundpush.services.events import EventBus
from soundpush.services.features import FeatureFlags
from soundpush.services.import_models import CreateTextImportRequest
from soundpush.services.imports import ImportService, ImportServiceError
from soundpush.services.settings import SettingsStore
from soundpush.services.transfers import (
    TransferLimitError,
    TransferPreviewError,
    TransferService,
)
from soundpush.web import create_app


def test_feature_flags_parse_validate_and_map_paths():
    flags = FeatureFlags(["Imports", "imports", "transfers"], environment="DEV")
    assert flags.development is True
    assert flags.disabled == ("imports", "transfers")
    assert flags.enabled("library") is True
    assert flags.enabled("imports") is False
    assert flags.session_payload() == {
        "environment": "development",
        "development": True,
        "features": {
            "library": True,
            "playlists": True,
            "sync": True,
            "transfers": False,
            "imports": False,
            "playlist_backups": True,
            "mappings": True,
        },
    }

    from_env = FeatureFlags.from_env({
        "SOUNDPUSH_ENVIRONMENT": "test",
        "SOUNDPUSH_DISABLED_FEATURES": "sync, playlist_backups",
    })
    assert from_env.environment == "development"
    assert from_env.disabled == ("sync", "playlist_backups")

    with pytest.raises(ValueError, match="Unknown feature"):
        FeatureFlags(["does-not-exist"])
    with pytest.raises(ValueError, match="SOUNDPUSH_ENVIRONMENT"):
        FeatureFlags(environment="staging")

    assert flags.feature_for_path("/api/imports") == "imports"
    assert flags.feature_for_path("/api/imports/text") == "imports"
    assert flags.feature_for_path("/api/imports-extra") is None
    assert flags.feature_for_path("/api/transfers/preview") == "transfers"
    assert flags.feature_for_path("/api/library/export") == "imports"
    assert flags.feature_for_path("/api/library") == "library"
    assert flags.feature_for_path("/api/sync-history/1/log") == "sync"
    assert flags.feature_for_path("/api/links") == "sync"
    assert flags.feature_for_path("/api/playlist-backups/spotify") == "playlist_backups"
    assert flags.feature_for_path("/api/resolve-cache") == "mappings"


def test_disabled_features_return_503_without_touching_other_endpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("SOUNDPUSH_DISABLED_FEATURES", "imports,transfers,playlist_backups,mappings")
    app = create_app(settings=SettingsStore(dir=tmp_path / "data", project_env=False))

    with TestClient(app) as client:
        for method, path in (
            ("GET", "/api/imports"),
            ("POST", "/api/imports/text"),
            ("POST", "/api/imports/file"),
            ("GET", "/api/transfers"),
            ("POST", "/api/transfers/preview"),
            ("GET", "/api/playlist-backups"),
            ("PUT", "/api/playlist-backups/spotify"),
            ("GET", "/api/resolve-cache"),
            ("POST", "/api/library/export"),
        ):
            response = client.request(method, path, json={})
            assert response.status_code == 503, (method, path, response.text)
            body = response.json()
            assert body["code"] == "feature_disabled"
            assert body["detail"] == "This feature is temporarily unavailable."
            assert body["feature"] in {
                "imports", "transfers", "playlist_backups", "mappings",
            }
            assert response.headers["retry-after"] == "300"

        # Non-disabled namespaces still work, including legacy session shape.
        assert client.get("/api/settings").status_code == 200
        assert client.get("/api/sync/status").status_code == 200
        assert client.get("/api/auth/session").json() == {
            "enabled": False, "authenticated": False,
        }


def test_multiuser_session_exposes_development_environment_and_feature_map(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><head></head><body>SoundPush</body></html>")
    monkeypatch.setattr("soundpush.web._DIST", dist)
    monkeypatch.setenv("SOUNDPUSH_ENVIRONMENT", "development")
    monkeypatch.setenv("SOUNDPUSH_DISABLED_FEATURES", "imports,transfers")
    app = create_app(
        settings=SettingsStore(dir=tmp_path / "data", project_env=False),
        multiuser=True,
    )

    with TestClient(app) as client:
        session = client.get("/api/auth/session").json()
        assert session["enabled"] is True
        assert session["multiuser"] is True
        assert session["environment"] == "development"
        assert session["development"] is True
        assert session["features"]["library"] is True
        assert session["features"]["imports"] is False
        assert session["features"]["transfers"] is False

        headers = {"X-SoundPush-Request": "1"}
        assert client.get("/api/transfers").status_code == 401
        registered = client.post(
            "/api/auth/register", headers=headers,
            json={"username": "devuser", "password": "friend-pass-123"},
        )
        assert registered.status_code == 201
        import_block = client.post("/api/imports/text", headers=headers, json={})
        assert import_block.status_code == 503
        assert import_block.json()["feature"] == "imports"
        transfer_block = client.get("/api/transfers")
        assert transfer_block.status_code == 503
        assert transfer_block.json()["feature"] == "transfers"


def test_disabling_features_keeps_saved_data_and_stops_schedulers(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    enabled_app = create_app(settings=SettingsStore(dir=data_dir, project_env=False))
    with TestClient(enabled_app) as client:
        assert client.put(
            "/api/settings", json={"DISPLAY_NAME": "Keep this profile"},
        ).status_code == 200
        assert client.post(
            "/api/syncs", json={"name": "Keep sync", "mode": "oneway", "source": "spotify"},
        ).status_code == 200
        assert client.put(
            "/api/playlist-backups/spotify", json={"enabled": True, "interval": "1h"},
        ).status_code == 200

    monkeypatch.setenv("SOUNDPUSH_DISABLED_FEATURES", "sync,playlist_backups")
    disabled_app = create_app(settings=SettingsStore(dir=data_dir, project_env=False))
    with TestClient(disabled_app) as client:
        assert client.get("/api/syncs").status_code == 503
        assert client.get("/api/sync/status").status_code == 503
        assert client.get("/api/sync-history").status_code == 503
        assert client.get("/api/playlist-backups").status_code == 503
        assert client.get("/api/settings").json()["DISPLAY_NAME"] == "Keep this profile"

        assert disabled_app.state.syncs.list()[0].name == "Keep sync"
        backup = disabled_app.state.playlist_backups.store.get("spotify")
        assert backup is not None and backup.enabled is True and backup.interval == "1h"
        assert disabled_app.state.sync._schedulers == {}
        assert disabled_app.state.playlist_backups._schedulers == {}

    monkeypatch.delenv("SOUNDPUSH_DISABLED_FEATURES")
    restored_app = create_app(settings=SettingsStore(dir=data_dir, project_env=False))
    with TestClient(restored_app) as client:
        assert client.get("/api/syncs").json()[0]["name"] == "Keep sync"
        restored_backup = client.get("/api/playlist-backups").json()[0]
        assert restored_backup["interval"] == "1h" and restored_backup["enabled"] is True
        assert client.get("/api/settings").json()["DISPLAY_NAME"] == "Keep this profile"
        assert restored_app.state.sync._schedulers
        assert restored_app.state.playlist_backups._schedulers


def test_services_refuse_disabled_work_directly(tmp_path):
    disabled = FeatureFlags(["imports", "transfers"])
    settings = SettingsStore(dir=tmp_path / "data", project_env=False)

    class Profiles:
        def resolve(self, identity):
            return SimpleNamespace(id=str(identity), provider=str(identity))

        def provider_of(self, identity):
            return str(identity)

    imports = ImportService(settings=settings, profiles=Profiles(), features=disabled)
    with pytest.raises(ImportServiceError, match="temporarily unavailable"):
        asyncio.run(imports.create_text_import(CreateTextImportRequest(
            text="Artist - Track", destination_account="spotify",
        )))
    with pytest.raises(ImportServiceError, match="temporarily unavailable"):
        asyncio.run(imports.create_library_import(
            [{"title": "Track"}], destination_account="spotify",
        ))

    transfers = TransferService(
        settings, EventBus(), SimpleNamespace(), profiles=Profiles(), features=disabled,
    )
    with pytest.raises(TransferLimitError, match="temporarily unavailable"):
        transfers.submit({"source_account": "spotify", "dest_account": "spotify"})
    with pytest.raises(TransferPreviewError, match="temporarily unavailable"):
        transfers.preview("https://open.spotify.com/playlist/abc")
