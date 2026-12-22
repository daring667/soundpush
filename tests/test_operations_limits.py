"""F11: explicit admin bootstrap, per-user quotas and multi-key auth limits."""

from __future__ import annotations

import asyncio
import io
import sys
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from soundpush import admin_cli, cli
from soundpush.engine import archive
from soundpush.services.events import EventBus
from soundpush.services.import_models import CreateTextImportRequest
from soundpush.services import limits
from soundpush.services.imports import ImportService, ImportServiceError
from soundpush.services.settings import SettingsStore
from soundpush.services.syncs import SyncJob, SyncJobLimitError, SyncStore
from soundpush.services.transfers import TransferLimitError, TransferService
from soundpush.services.users import (
    RegistrationLimitError,
    UserStore,
    UserStoreError,
)
from soundpush.web.user_auth import UserAuth


def test_admin_cli_bootstraps_an_explicit_administrator(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("owner-bootstrap-pass\n"))
    assert admin_cli.main([
        "create", "--username", "owner", "--password-stdin", "--data-dir", str(tmp_path),
    ]) == 0
    output = capsys.readouterr()
    assert "Created administrator" in output.out
    assert "owner-bootstrap-pass" not in output.out + output.err

    store = UserStore(tmp_path)
    admin = next(user for user in store.list_users() if user["username"] == "owner")
    assert admin["role"] == "admin"
    assert store.authenticate("owner", "owner-bootstrap-pass")[0]["id"] == admin["id"]

    # Public registration remains a regular user even after bootstrap.
    friend = store.create_user("friend", "friend-pass-123")
    assert friend["role"] == "user"

    # Duplicate bootstrap fails cleanly without printing the password.
    monkeypatch.setattr(sys, "stdin", io.StringIO("another-pass-123\n"))
    with pytest.raises(SystemExit) as exited:
        cli.main(["admin", "create", "--username", "owner", "--password-stdin",
                  "--data-dir", str(tmp_path)])
    assert exited.value.code == 1
    error = capsys.readouterr()
    assert "another-pass-123" not in error.out + error.err


def test_public_registration_respects_user_limit_and_never_grants_admin(tmp_path, monkeypatch):
    monkeypatch.setenv("SOUNDPUSH_MAX_USERS", "1")
    store = UserStore(tmp_path)
    first = store.create_user("alice", "friend-pass-123")
    assert first["role"] == "user"
    with pytest.raises(RegistrationLimitError):
        store.create_user("bob", "friend-pass-123")
    # The owner can still bootstrap an administrator when registration is full.
    admin = store.create_admin("owner", "owner-admin-pass")
    assert admin["role"] == "admin"


def test_saved_tracks_and_sync_jobs_have_per_user_limits(tmp_path, monkeypatch):
    store = UserStore(tmp_path)
    user = store.create_user("alice", "friend-pass-123")
    monkeypatch.setenv("SOUNDPUSH_MAX_SAVED_TRACKS", "2")
    items = [
        {"title": "One", "artist": "A"},
        {"title": "Two", "artist": "B"},
        {"title": "Three", "artist": "C"},
    ]
    assert store.add_tracks(user["id"], items[:2])["added"] == 2
    with pytest.raises(UserStoreError, match="Saved-track limit"):
        store.add_tracks(user["id"], items[2:])
    assert store.add_tracks(user["id"], items[:2])["skipped"] == 2

    monkeypatch.setenv("SOUNDPUSH_MAX_SYNC_JOBS", "1")
    syncs = SyncStore(dir=tmp_path)
    first = syncs.upsert(SyncJob(name="First"))
    assert first.id
    # Updating the existing job is not a new job and stays allowed.
    first.name = "Renamed"
    syncs.upsert(first)
    with pytest.raises(SyncJobLimitError):
        syncs.upsert(SyncJob(name="Second"))
    assert len(syncs.list()) == 1


def test_active_transfer_limit_rejects_new_jobs(tmp_path, monkeypatch):
    monkeypatch.setenv("SOUNDPUSH_MAX_ACTIVE_TRANSFERS", "1")
    settings = SettingsStore(dir=tmp_path)
    bus = EventBus()
    service = TransferService(settings, bus, None)
    monkeypatch.setattr(TransferService, "_schedule", staticmethod(lambda job, run: None))
    spec = {"source_provider": "ytmusic", "dest_provider": "ytmusic",
            "source_playlist_id": "source", "dest_playlist_id": "dest"}
    first = service.submit(spec)
    assert first["status"] == "queued"
    with pytest.raises(TransferLimitError, match="Transfer limit"):
        service.submit(spec)


class _FakeProfiles:
    def resolve(self, identity):
        if str(identity) != "spotify":
            return None
        return SimpleNamespace(id="spotify", provider="spotify")

    def provider_of(self, identity):
        profile = self.resolve(identity)
        if profile is None:
            raise KeyError(identity)
        return profile.provider


def test_import_job_limit_and_workspace_storage_quota(tmp_path, monkeypatch):
    settings = SettingsStore(dir=tmp_path / "data")
    settings.apply_to_env()
    service = ImportService(archive_module=archive, settings=settings, profiles=_FakeProfiles())

    monkeypatch.setenv("SOUNDPUSH_MAX_IMPORT_JOBS", "1")
    request = CreateTextImportRequest(
        text="AURORA - Runaway",
        destination_account="spotify",
        destination_mode="create",
        name="One",
    )
    assert asyncio.run(service.create_text_import(request)).destination_name == "One"
    with pytest.raises(ImportServiceError, match="Import job limit"):
        asyncio.run(service.create_text_import(request))

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "large.bin").write_bytes(b"x" * 20)
    monkeypatch.setenv("SOUNDPUSH_WORKSPACE_QUOTA_BYTES", "10")
    with pytest.raises(limits.StorageQuotaExceeded):
        limits.enforce_storage_quota(workspace)
    with pytest.raises(limits.StorageQuotaExceeded):
        limits.enforce_storage_quota(workspace, extra_bytes=1)
    monkeypatch.setenv("SOUNDPUSH_WORKSPACE_QUOTA_BYTES", "100")
    limits.enforce_storage_quota(workspace, extra_bytes=1)

    # The import path reports the same quota as a user-facing error.
    monkeypatch.setenv("SOUNDPUSH_WORKSPACE_QUOTA_BYTES", "5")
    with pytest.raises(ImportServiceError, match="quota"):
        asyncio.run(service.create_text_import(request))


def test_auth_rate_limits_use_client_and_account_keys():
    store = UserStore.__new__(UserStore)  # rate limiting runs before storage access
    auth = UserAuth(store)
    calls = []

    def authenticate(username, password):
        calls.append((username, password))
        return None, "invalid"

    auth.store.authenticate = authenticate

    async def login_attempt(client, username):
        try:
            await auth.login(client, username, "wrong-password")
        except HTTPException as exc:
            return exc.status_code

    async def same_client_limit():
        for index in range(8):
            assert await login_attempt("192.0.2.10", f"user-{index}") == 401
        return await login_attempt("192.0.2.10", "user-final")

    assert asyncio.run(same_client_limit()) == 429

    auth2 = UserAuth(store)
    auth2.store.authenticate = authenticate

    async def account_limit_across_clients():
        for index in range(10):
            assert await login_attempt_for(auth2, f"192.0.2.{index}", "target") == 401
        return await login_attempt_for(auth2, "198.51.100.1", "target")

    async def login_attempt_for(instance, client, username):
        try:
            await instance.login(client, username, "wrong-password")
        except HTTPException as exc:
            return exc.status_code

    assert asyncio.run(account_limit_across_clients()) == 429

    auth3 = UserAuth(store)
    created = []

    def fake_create_user(username, password, display_name=None):
        created.append(username)
        return {"id": f"usr_{len(created)}", "username": username, "role": "user"}

    auth3.store.create_user = fake_create_user
    auth3.store.create_session = lambda user_id: "token"

    async def username_limit_across_clients():
        for index in range(5):
            try:
                await auth3.register(f"198.51.100.{index}", "same-name", "friend-pass-123")
            except HTTPException as exc:
                raise AssertionError(f"unexpected early rejection: {exc.status_code}")
        try:
            await auth3.register("203.0.113.9", "same-name", "friend-pass-123")
        except HTTPException as exc:
            return exc.status_code
        return None

    assert asyncio.run(username_limit_across_clients()) == 429
    assert created.count("same-name") == 5
