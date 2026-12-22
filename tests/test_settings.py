"""SettingsStore: json + managed env file; wizard saves survive engine reload."""

import os
import stat

import pytest
from dotenv import load_dotenv

from soundpush.services.settings import SettingsStore


def test_saved_credential_survives_dotenv_reload(tmp_path, monkeypatch):
    monkeypatch.delenv("APPLE_BEARER_TOKEN", raising=False)
    store = SettingsStore(dir=tmp_path)
    store.save({"APPLE_BEARER_TOKEN": "NEW"})
    # The engine reloads the managed file each pass; it must win — this is the
    # regression guard for load_dotenv(override=True) clobbering wizard saves.
    load_dotenv(store.env_path, override=True)
    assert os.environ["APPLE_BEARER_TOKEN"] == "NEW"


def test_roundtrip_persists(tmp_path):
    SettingsStore(dir=tmp_path).save({"SYNC_INTERVAL": "30m", "SPOTIFY_CLIENT_ID": "abc"})
    reopened = SettingsStore(dir=tmp_path)
    assert reopened.get("SYNC_INTERVAL") == "30m"
    assert reopened.get("SPOTIFY_CLIENT_ID") == "abc"


def test_create_playlist_default_source_defaults_to_file(tmp_path):
    store = SettingsStore(dir=tmp_path)
    assert store.get("create_playlist_default_source") == "file"
    assert store.load()["create_playlist_default_source"] == "file"
    store.save({"create_playlist_default_source": "url"})
    assert SettingsStore(dir=tmp_path).get("create_playlist_default_source") == "url"


def test_none_values_ignored(tmp_path):
    store = SettingsStore(dir=tmp_path)
    store.save({"A": "1", "B": None})
    assert store.get("A") == "1"
    assert "B" not in store.load()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes are ignored on Windows")
def test_credential_files_owner_only(tmp_path):
    store = SettingsStore(dir=tmp_path)
    store.save({"APPLE_BEARER_TOKEN": "secret"})
    for p in (store._json, store.env_path):
        assert stat.S_IMODE(os.stat(p).st_mode) == 0o600


def test_env_file_quotes_spaces(tmp_path, monkeypatch):
    monkeypatch.delenv("APPLE_STOREFRONT", raising=False)
    store = SettingsStore(dir=tmp_path)
    store.save({"NOTE": "two words"})
    load_dotenv(store.env_path, override=True)
    assert os.environ["NOTE"] == "two words"


def test_atomic_save_leaves_no_temporary_files_and_keeps_backup(tmp_path):
    store = SettingsStore(dir=tmp_path)
    store.save({"NOTE": "first"})
    store.save({"NOTE": "second"})
    names = sorted(path.name for path in tmp_path.iterdir())
    assert ".tmp" not in " ".join(names)
    assert store._backup.is_file()
    assert store._corrupt_copy.exists() is False
    with open(store._json, encoding="utf-8") as handle:
        assert '"second"' in handle.read()
    store2 = SettingsStore(dir=tmp_path)
    assert store2.get("NOTE") == "second"
    assert store2.recovered_from_backup is False
    assert store2.corruption_detected is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes are ignored on Windows")
def test_backup_and_env_files_are_owner_only(tmp_path):
    store = SettingsStore(dir=tmp_path)
    store.save({"APPLE_BEARER_TOKEN": "secret"})
    for path in (store._json, store._backup, store.env_path):
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_corrupted_settings_recovers_from_backup_and_quarantines_copy(tmp_path):
    store = SettingsStore(dir=tmp_path)
    store.save({"SYNC_INTERVAL": "45m"})
    store._json.write_text("{not valid json", encoding="utf-8")

    recovered = SettingsStore(dir=tmp_path)
    assert recovered.recovered_from_backup is True
    assert recovered.corruption_detected is True
    assert recovered.get("SYNC_INTERVAL") == "45m"
    assert recovered._corrupt_copy.read_text(encoding="utf-8") == "{not valid json"
    assert recovered._json.is_file()
    # The restored file is valid JSON and survives another save.
    recovered.save({"SPOTIFY_CLIENT_ID": "client"})
    assert SettingsStore(dir=tmp_path).get("SPOTIFY_CLIENT_ID") == "client"


def test_corrupted_settings_without_backup_starts_clean(tmp_path):
    store = SettingsStore(dir=tmp_path)
    store._json.write_text("[]", encoding="utf-8")  # valid JSON, wrong shape

    recovered = SettingsStore(dir=tmp_path)
    assert recovered.recovered_from_backup is False
    assert recovered.corruption_detected is True
    assert recovered._corrupt_copy.read_text(encoding="utf-8") == "[]"
    assert recovered._json.exists() is False
    recovered.save({"NOTE": "fresh"})
    assert SettingsStore(dir=tmp_path).get("NOTE") == "fresh"


def test_concurrent_saves_are_serialized_and_preserve_every_key(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    store = SettingsStore(dir=tmp_path)

    def write(index):
        store.save({f"KEY_{index}": f"value-{index}"})

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write, range(40)))

    reopened = SettingsStore(dir=tmp_path)
    for index in range(40):
        assert reopened.get(f"KEY_{index}") == f"value-{index}"
