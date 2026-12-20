# Яндекс Музыка — Provider Notes

**Last updated:** 2026-12-17
**Library:** `yandex-music==3.2.3` (MarshalX)
**Status:** Adapter implementation in progress (stages Y1–Y7 of `docs/PLAN_SOUNDPUSH_YANDEX.md`)

---

## 1. Identity & ISRC

| Field | Value / Finding |
|-------|-----------------|
| **Track ID** | `track.id` (string) — but playlist inserts **require** `track_id + album_id`. The canonical internal ID for writes is `f"{track.id}:{album_id}"` (or just `track.id` when album unknown). |
| **ISRC** | `Track.isrc: Optional[str]` exists in the library model. **Live population unknown** — Y1 verification pending. |
| **Album ID** | `track.albums[0].id` when available. |
| **Playlist ID** | `Playlist.kind` (int) + `owner.uid` (int) → composite `f"{owner.uid}:{kind}"` for uniqueness. |

---

## 2. Authentication

- **Primary:** OAuth Device Flow (exact parallel to YouTube Music).
  - `Client.request_device_code(device_id=None, device_name=None, client_id=None)` → `DeviceCode(user_code, verification_url, device_code, expires_in, interval)`.
  - `Client.poll_device_token(device_code, client_id=None, client_secret=None)` → `OAuthToken(access_token, refresh_token, expires_in, token_type)` or `None` (pending).
  - Built-in defaults: `_DEFAULT_CLIENT_ID`, `_DEFAULT_CLIENT_SECRET`, `_DEFAULT_DEVICE_NAME`, `_OAUTH_BASE_URL='https://oauth.yandex.ru'`.
- **Fallback:** Token paste (`YANDEX_OAUTH_TOKEN`) for accounts where device flow is blocked.
- **Token storage:** The access token is stored by `SettingsStore` in the account's owner-private profile (`0600`). It is not encrypted. Reconnect if Yandex rejects an expired token.

---

## 3. Catalog Read (Public & Private)

| Operation | Method | Notes |
|-----------|--------|-------|
| Search | `client.search(text, type_='all', page=0)` → `Search.tracks.results` | Paginated; `page` increments. Returns `TrackShort` (upgrade via `fetch_track`). |
| Fetch track by id | `client.tracks(track_ids)` | Accepts list of canonical ids (`track_id:album_id` or bare `track_id`). |
| Playlist list (owned) | `client.users_playlists_list(user_id=None)` | Returns `List[Playlist]`. |
| Playlist detail | `client.users_playlists(kind, user_id=None)` | Returns `Playlist` with `tracks: List[TrackShort]`. |
| Playlist by id (public) | Same call — works for public playlists. | |
| Liked tracks | `client.users_likes_tracks(user_id=None, if_modified_since_revision=0)` → `TracksList` | Revision-based incremental sync possible. |
| Revision | `Playlist.revision` (int); `TracksList.revision` | Required for writes — stale revision → re-read + retry. |

---

## 4. Playlist Write

| Operation | Method | Notes |
|-----------|--------|-------|
| Create playlist | `client.users_playlists_create(title, visibility='public')` | Returns new `Playlist`. |
| Insert track | `client.users_playlists_insert_track(kind, track_id, album_id, at=0, revision=1, user_id=None)` | `track_id` + `album_id` required; `at` is index; `revision` **must match current**. |
| Delete tracks | `client.users_playlists_delete_track(kind, from_, to, revision=1, user_id=None)` | Range delete by position (`from_`, `to`). Uses `Difference().add_delete()`. |
| Rename/visibility | `client.users_playlists_name`, `client.users_playlists_visibility` | |
| Delete playlist | `client.users_playlists_delete(kind, user_id=None)` | |

**Revision conflict handling:** On `BadRequestError` (revision mismatch), re-fetch playlist, recalc, retry. Not idempotent — each `add`/`remove` call returns new revision.

---

## 5. Liked Tracks Write

| Operation | Method | Notes |
|-----------|--------|-------|
| Add like | `client.users_likes_tracks_add(track_ids, user_id=None)` | `track_ids` list of canonical ids; returns `bool` (true = revision in response). |
| Remove like | `client.users_likes_tracks_remove(track_ids, user_id=None)` | Same signature. |

---

## 6. Known Unknowns (to verify at Y1)

1. **ISRC presence in live API** — library field exists but may be `None` for many tracks.
2. **Playlist public read availability** — prior widget/network tests returned HTTP 451 for public pages; signed-in API may differ.
3. **Track duration** — `Track.duration_ms` should be present; confirm non-null.
4. **Album cover URL** — `Track.get_cover_url(size='200x200')` and `Cover.uri`/`items_uri`; verify format.
5. **Search limits & throttling** — undocumented; measure in practice.
4. **Region/subscription gating** — some tracks `available=False` or `available_for_premium_users=True`.
5. **Rate limits** — library does not retry; must handle `NetworkError`, `TimedOutError`.

---

## 7. Canonical ID for Manual References

- **Track link:** `https://music.yandex.ru/album/{album_id}/track/{track_id}` or `https://music.yandex.ru/track/{track_id}`.
- **Parser pattern:** accept `track_id` alone, or `track_id:album_id` when album known (required for writes).
- **Playlist link:** `https://music.yandex.ru/users/{owner_login}/playlists/{kind}` or `https://music.yandex.ru/playlist/{kind}`. Owner login resolution needed for `fetch_playlist`.

---

## 8. Matching Strategy (no ISRC)

If live ISRC is sparse/absent: follow YouTube Music pattern (`ytmusic.py`):
- `resolve()` uses `ytmusicapi` public search (`songs` then `videos` filter).
- Candidate scoring via `matching.score_candidate` (romanized fallback for Cyrillic↔Latin).
- `search_candidates` / `search_import_catalog` / `search_public_catalog` for UI browse.
- `prepare_import_query` parses manual `track_id:album_id` or URL.

---

## 9. Test Checklist (Y5–Y6)

- [ ] Unit tests: auth flow (mock), playlist read/write, favorites read/write.
- [ ] `test_connectors.py`: exact CONNECTORS/PROVIDER_KEYS/label parity.
- [ ] `test_track_references.py`: parser rejects album/playlist URLs, accepts track URL/id.
- [ ] `test_targets_accessors.py`: `_CLASSES == _REGISTRY`, cache path non-empty, accessors work.
- [ ] `test_favorite_tracks.py`: add Yandex contract case.
- [ ] `test_new_providers.py::test_every_provider_answers_the_public_read_contract`: `fetch_playlist` callable.
- [ ] i18n: `Field` labels/help text + `SERVICE_BLURBS` extracted to all 16 locales (en + 15).
- [ ] Russian UI: `frontend/src/i18n/locales/ru.json` complete; `pnpm i18n:check` + `pnpm build` green.

---

## 10. Legal / ToS Caveats

- Unofficial library; no Yandex partnership.
- Device flow uses Yandex's public OAuth endpoints; client ID/secret are the library's built-in defaults (MIT licensed in upstream library).
- Tokens/cookies never committed; stored in owner-private `SettingsStore` (`0600`).
- Owner of the SoundPush instance decides whether to use this path.

---

## 11. Appendix: `yandex_music` Exception Hierarchy

```
YandexMusicError (base)
├── UnauthorizedError (401/403)
├── BadRequestError (400)
├── NotFoundError (404)
├── NetworkError
├── TimedOutError
└── DeviceAuthError (device flow failures)
```

All are raised from `Client._request` (which calls `requests.request` directly, no built-in retry).