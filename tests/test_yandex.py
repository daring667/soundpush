from types import SimpleNamespace

import pytest


def test_target_requires_and_uses_the_account_access_token(monkeypatch, tmp_path):
    from soundpush.engine.targets import yandex

    calls = []

    class Client:
        def __init__(self, *, token):
            calls.append(token)
            self.account_uid = None

        def init(self):
            self.account_uid = "account-1"
            return self

    monkeypatch.setattr("yandex_music.Client", Client)
    monkeypatch.setenv("YANDEX_CACHE_FILE", str(tmp_path / "cache.json"))
    monkeypatch.setenv("YANDEX_OAUTH_TOKEN", "")
    with pytest.raises(RuntimeError, match="YANDEX_OAUTH_TOKEN"):
        yandex.YandexTarget()

    monkeypatch.setenv("YANDEX_OAUTH_TOKEN", "access-token-1")
    target = yandex.YandexTarget()
    client, error = target._make_client()

    assert error is None
    assert client.account_uid == "account-1"
    assert calls == ["access-token-1"]


def test_track_normalization_supports_yandex_model_objects():
    from soundpush.engine.targets.yandex import _track_to_dict

    track = SimpleNamespace(
        id=42,
        title="Песня",
        artists=[SimpleNamespace(name="Исполнитель")],
        albums=[SimpleNamespace(id=7, title="Альбом")],
        track_number=3,
        duration_ms=185000,
        isrc="usabc2300001",
        cover_uri="avatars.yandex.net/get-music-content/cover/%%",
    )

    assert _track_to_dict(track) == {
        "id": "42:7",
        "relationship_id": None,
        "name": "Песня",
        "artist": "Исполнитель",
        "artists": ["Исполнитель"],
        "album": "Альбом",
        "album_position": 3,
        "duration_ms": 185000,
        "isrc": "USABC2300001",
        "image": "https://avatars.yandex.net/get-music-content/cover/200x200",
        "external_url": "https://music.yandex.ru/track/42",
        "added_at": "",
    }


def test_full_track_does_not_duplicate_album_id_in_trackshort_id():
    from soundpush.engine.targets.yandex import _full_track

    calls = []
    full_track = SimpleNamespace(title="Песня", id=42)

    class Client:
        def tracks(self, track_ids):
            calls.append(track_ids)
            return [full_track]

    short_track = SimpleNamespace(id=42, album_id="7", track_id="42:7")

    assert _full_track(Client(), short_track) is full_track
    assert calls == [["42:7"]]


def test_full_tracks_batches_yandex_lookups_and_preserves_order():
    from soundpush.engine.targets.yandex import _full_tracks

    short_tracks = [
        SimpleNamespace(id=index, album_id=str(index + 1000), track_id=f"{index}:{index + 1000}")
        for index in range(51)
    ]
    full_tracks = {
        f"{index}:{index + 1000}": SimpleNamespace(
            id=index,
            albums=[SimpleNamespace(id=index + 1000)],
            title=f"Track {index}",
        )
        for index in range(51)
    }
    calls = []

    class Client:
        def tracks(self, track_ids):
            calls.append(track_ids)
            return [full_tracks[track_id] for track_id in reversed(track_ids)]

    result = _full_tracks(Client(), short_tracks)

    assert [len(call) for call in calls] == [50, 1]
    assert [track.title for track in result] == [f"Track {index}" for index in range(51)]


def test_browse_playlists_exposes_track_count_and_cover_art():
    from soundpush.engine.targets.yandex import YandexTarget
    from soundpush.services.playlists import playlist_image

    playlist = SimpleNamespace(
        title="Mix",
        track_count=23,
        kind=9,
        owner=SimpleNamespace(uid="account-1"),
        cover=SimpleNamespace(uri=None),
        og_image="avatars.yandex.net/get-music-content/playlist-cover/300x300",
    )

    class Client:
        account_uid = "account-1"

        def users_playlists_list(self, *, user_id):
            assert user_id == self.account_uid
            return [playlist]

    target = object.__new__(YandexTarget)
    target._make_client = lambda: (Client(), None)

    [row] = target.browse_playlists()

    assert target.playlist_count(row) == 23
    assert playlist_image(row) == "https://avatars.yandex.net/get-music-content/playlist-cover/300x300"


def test_search_candidates_uses_the_authenticated_yandex_catalog(monkeypatch):
    from soundpush.engine.targets import yandex

    track = SimpleNamespace(
        id=42,
        title="Песня",
        artists=[SimpleNamespace(name="Исполнитель")],
        albums=[SimpleNamespace(id=7, title="Альбом")],
        duration_ms=185000,
    )
    calls = []

    class Client:
        def __init__(self, *, token):
            assert token == "access-token-1"
            self.account_uid = None

        def init(self):
            self.account_uid = "account-1"
            return self

        def search(self, query, *, type_):
            calls.append((query, type_))
            return SimpleNamespace(tracks=SimpleNamespace(results=[track]))

    monkeypatch.setattr("yandex_music.Client", Client)
    monkeypatch.setenv("YANDEX_OAUTH_TOKEN", "access-token-1")
    target = yandex.YandexTarget()

    results = target.search_candidates("Песня Исполнитель")

    assert calls == [("Песня Исполнитель", "track")]
    assert results[0]["id"] == "42:7"
    assert results[0]["name"] == "Песня"


def test_playlist_writes_use_yandex_revision_and_range_arguments(monkeypatch):
    from soundpush.engine.targets import yandex

    calls = []
    current_playlist = SimpleNamespace(
        revision=8,
        track_count=1,
        tracks=[
            SimpleNamespace(
                id=42,
                album_id="7",
                title="Песня",
                artists=[SimpleNamespace(name="Исполнитель")],
                albums=[SimpleNamespace(id=7, title="Альбом")],
                duration_ms=185000,
            )
        ],
    )

    class Client:
        account_uid = "account-1"

        def __init__(self, *, token):
            assert token == "access-token-1"

        def init(self):
            return self

        def users_playlists(self, *, kind, user_id):
            calls.append(("get", kind, user_id))
            return current_playlist

        def users_playlists_insert_track(self, **kwargs):
            calls.append(("insert", kwargs))
            return SimpleNamespace(revision=9)

        def users_playlists_delete_track(self, **kwargs):
            calls.append(("delete", kwargs))
            return current_playlist

    monkeypatch.setattr("yandex_music.Client", Client)
    monkeypatch.setenv("YANDEX_OAUTH_TOKEN", "access-token-1")
    target = yandex.YandexTarget()
    playlist = {"kind": 3, "owner": "account-1"}

    assert target.add(playlist, ["100:200"]) == ["100:200"]
    assert calls[1] == ("insert", {
        "kind": 3,
        "track_id": "100",
        "album_id": "200",
        "at": 1,
        "revision": 8,
        "user_id": "account-1",
    })
    assert target.remove(playlist, {"id": "42:7"})
    assert calls[-1] == ("delete", {
        "kind": 3,
        "from_": 0,
        "to": 1,
        "revision": 8,
        "user_id": "account-1",
    })


def test_liked_tracks_are_exposed_as_a_read_only_collection(monkeypatch):
    from soundpush.engine.targets import yandex

    track = SimpleNamespace(
        id=42,
        title="Песня",
        artists=[SimpleNamespace(name="Исполнитель")],
        albums=[SimpleNamespace(id=7, title="Альбом")],
        duration_ms=185000,
    )

    class Client:
        account_uid = "account-1"

        def __init__(self, *, token):
            assert token == "access-token-1"

        def init(self):
            return self

        def users_likes_tracks(self, *, user_id):
            assert user_id == "account-1"
            return SimpleNamespace(tracks=[track])

    monkeypatch.setattr("yandex_music.Client", Client)
    monkeypatch.setenv("YANDEX_OAUTH_TOKEN", "access-token-1")
    target = yandex.YandexTarget()

    collection = target.find_playlist("liked-tracks")

    assert collection["_kind"] == "liked_tracks"
    assert collection["name"] == "Мои треки"
    assert target.is_editable(collection) is False
    assert [row["name"] for row in target.playlist_tracks(collection)] == ["Песня"]


def test_device_flow_saves_validated_access_token(tmp_path, monkeypatch):
    from soundpush.services.accounts import yandex as connector_module
    from soundpush.services.accounts.base import DeviceCode
    from soundpush.services.accounts.yandex import YandexConnector
    from soundpush.services.settings import SettingsStore

    class OAuthToken:
        access_token = "device-access-token"

    class Client:
        def __init__(self, **kwargs):
            pass

        def poll_device_token(self, *_args, **_kwargs):
            return OAuthToken()

        def init(self):
            self.account_uid = "account-1"
            return self

    monkeypatch.setattr(connector_module, "Client", Client)
    connector = YandexConnector(SettingsStore(dir=tmp_path))
    result = connector.poll_device(DeviceCode("code", "https://example.test", "device"))

    assert result.state == "connected"
    assert connector._store.get("YANDEX_OAUTH_TOKEN") == "device-access-token"


def test_device_flow_reports_pending_and_real_auth_errors(tmp_path, monkeypatch):
    from yandex_music.exceptions import DeviceAuthError

    from soundpush.services.accounts import yandex as connector_module
    from soundpush.services.accounts.base import DeviceCode
    from soundpush.services.accounts.yandex import YandexConnector
    from soundpush.services.settings import SettingsStore

    class Client:
        error = None

        def __init__(self, **kwargs):
            pass

        def poll_device_token(self, *_args, **_kwargs):
            if self.error:
                raise self.error
            return None

    monkeypatch.setattr(connector_module, "Client", Client)
    connector = YandexConnector(SettingsStore(dir=tmp_path))
    dc = DeviceCode("code", "https://example.test", "device")

    assert connector.poll_device(dc).state == "unconfigured"
    Client.error = DeviceAuthError("expired")
    result = connector.poll_device(dc)
    assert result.state == "error"
    assert result.detail == "Yandex device authorization failed (DeviceAuthError)"


def test_config_rejects_invalid_tokens_without_echoing_them(tmp_path, monkeypatch):
    from yandex_music.exceptions import UnauthorizedError

    from soundpush.services.accounts import yandex as connector_module
    from soundpush.services.accounts.yandex import YandexConnector
    from soundpush.services.settings import SettingsStore

    secret = "private-access-token"

    class Client:
        def __init__(self, *, token):
            assert token == secret

        def init(self):
            raise UnauthorizedError(secret)

    monkeypatch.setattr(connector_module, "Client", Client)
    connector = YandexConnector(SettingsStore(dir=tmp_path))

    with pytest.raises(ValueError) as error:
        connector.normalize_config({"YANDEX_OAUTH_TOKEN": secret})

    assert str(error.value) == "Yandex rejected the access token"
    assert secret not in str(error.value)


def test_yandex_is_listed_as_a_sync_provider():
    from soundpush.engine.targets import provider_ids

    assert "yandex" in provider_ids()


def test_profile_token_reaches_the_registered_target(tmp_path, monkeypatch):
    from soundpush.engine.config import parse_args
    from soundpush.engine.targets import AccountBoundTarget, build_one
    from soundpush.services.account_profiles import AccountProfileStore
    from soundpush.services.settings import SettingsStore

    for key in ("YANDEX_OAUTH_CLIENT_ID", "YANDEX_OAUTH_CLIENT_SECRET", "YANDEX_OAUTH_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    profiles = AccountProfileStore(SettingsStore(dir=tmp_path))
    profile = profiles.resolve("yandex")
    profiles.settings_for(profile.id).save({"YANDEX_OAUTH_TOKEN": "profile-token"})

    opts = parse_args([])
    opts.account_profiles = profiles
    target = build_one(profile.id, opts)

    assert isinstance(target, AccountBoundTarget)
    assert target.provider == "yandex"
    assert target._target._token == "profile-token"
