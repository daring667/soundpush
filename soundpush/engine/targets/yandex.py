"""Yandex Music target adapter for SoundPush.

Subclass of `MirrorTarget` (soundpush/engine/targets/base.py). Provides read
and write access to Yandex Music, Russian catalog, and ISRC-fallback matching.

`auth_kind = "oauth_device"` connects via `soundpush/services/accounts/yandex.py`.

NOTES
-----
- ISRC: library `Track.isrc` exists but live population unknown. Adapt matcher
  using fuzzy `track_key` + romanized fallback if absent.
- Revision: writes use the latest playlist revision returned by Yandex.
- Chronology: replay disabled (`replay_chronology = None`) as most provider
  APIs cannot set historical timestamps; sync preserves relative order instead.
- The synchronous API client is used sequentially to preserve playlist order.
"""

import os

from ..config import cache_file_path
from ..logs import log_warn
from ..matching import normalize_isrc, normalize_text, romanized, track_key
from .base import (
    MirrorTarget,
    TargetAuthError,
    TargetCapabilityError,
    TargetTransientError,
)
from .provider_utils import best_candidate, compatible_isrc_candidates, source_playlist_details

# yandex-music library notice: prints once per process; tests should not assert clean stdout.
# Import after base to avoid circulars; the library prints version + copyright on first Client().

# ---- Yandex canonical IDs ----
# A durable internal track key. When album_id is available, append it to avoid
# two tracks with the same id in different albums being conflated.
# When album_id is absent, bare track.id works (accepted as “same track” for
# source-level compare; resolve() handles deduplication).
_CANONICAL_ID_SEP = ":"
_TRACK_LOOKUP_BATCH_SIZE = 50


def _value(obj, key, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _canonical_track_id(track_id: str, album_id: str | None) -> str:
    """Provider-internal stable id for a track."""
    if album_id:
        return f"{track_id}{_CANONICAL_ID_SEP}{album_id}"
    return str(track_id)


# ---- Tag/artist normalization helpers ----

def _artist_name(track):
    """Extract the first artist name from a Yandex Track model or dict."""
    artists = _value(track, "artists") or []
    if artists and (name := _value(artists[0], "name")):
        return name
    return _value(track, "artist") or ""


def _duration_ms(track):
    """Extract duration_ms from track; Yandex returns numeric ms."""
    return _value(track, "duration_ms") or 0


def _isrc_from_track(track):
    """Extract ISRC if present; normalize to uppercase."""
    isrc = _value(track, "isrc")
    if isrc:
        return isrc.strip().upper()
    return None


def _cover_url_from_track(track, size="200x200"):
    """Build cover URL; yandex_music cover_uri is relative path."""
    try:
        url = track.get_cover_url(size=size)
        if url:
            return url
    except Exception:
        pass
    cover_uri = _value(track, "cover_uri")
    if cover_uri:
        url = cover_uri.replace("%%", size)
        return url if "://" in url else f"https://{url}"
    return _value(track, "og_image") or None


def _track_lookup_id(item):
    track = _value(item, "track") or item
    if _value(track, "title"):
        return None
    track_id = _value(item, "track_id") or _value(item, "id")
    album_id = _value(item, "album_id")
    if not track_id:
        return None
    lookup_id = str(track_id)
    if album_id and _CANONICAL_ID_SEP not in lookup_id:
        lookup_id = _canonical_track_id(lookup_id, str(album_id))
    return lookup_id


def _full_track_keys(track):
    track_id = _value(track, "id")
    if track_id is None:
        return set()
    album_ids = {
        str(album_id)
        for album in (_value(track, "albums") or [])
        if (album_id := _value(album, "id")) is not None
    }
    if album_id := _value(track, "album_id"):
        album_ids.add(str(album_id))
    if album_ids:
        return {_canonical_track_id(str(track_id), album_id) for album_id in album_ids}
    return {str(track_id)}


def _full_tracks(client, items):
    items = list(items)
    result = [_value(item, "track") or item for item in items]
    requested = {}
    for index, item in enumerate(items):
        if lookup_id := _track_lookup_id(item):
            requested.setdefault(lookup_id, []).append(index)
    if not requested:
        return result

    by_id = {}
    by_base_id = {}
    lookup_ids = list(requested)
    for start in range(0, len(lookup_ids), _TRACK_LOOKUP_BATCH_SIZE):
        for track in client.tracks(lookup_ids[start : start + _TRACK_LOOKUP_BATCH_SIZE]):
            keys = _full_track_keys(track)
            for key in keys:
                by_id[key] = track
            if track_id := _value(track, "id"):
                by_base_id.setdefault(str(track_id), []).append(track)

    for lookup_id, indexes in requested.items():
        track = by_id.get(lookup_id)
        if track is None:
            base_id = lookup_id.split(_CANONICAL_ID_SEP, maxsplit=1)[0]
            candidates = by_base_id.get(base_id, [])
            if len(candidates) == 1:
                track = candidates[0]
        if track is not None:
            for index in indexes:
                result[index] = track
    return result


def _full_track(client, item):
    track = _value(item, "track") or item
    lookup_id = _track_lookup_id(item)
    if lookup_id is None:
        return track
    tracks = client.tracks([lookup_id])
    return tracks[0] if tracks else track


def _track_to_dict(track) -> dict:
    """Normalized dict a la `_normalized_track` in qobuz, from yandex Track model."""
    track = _value(track, "track") or track
    albums = _value(track, "albums") or []
    album = albums[0] if albums else None
    track_id = _value(track, "id")
    album_id = _value(album, "id") or _value(track, "album_id")
    title = _value(track, "title") or _value(track, "name") or ""
    artists = _artist_name(track)
    return {
        "id": _canonical_track_id(str(track_id), str(album_id) if album_id else None) if track_id else "",
        "relationship_id": None,  # not standard in YT; could be track.position
        "name": title,
        "artist": artists,
        "artists": [artists] if artists else [""],
        "album": _value(album, "title"),
        "album_position": _value(track, "track_number"),
        "duration_ms": _duration_ms(track),
        "isrc": _isrc_from_track(track),
        "image": _cover_url_from_track(track, size="200x200"),
        "external_url": f"https://music.yandex.ru/track/{track_id}" if track_id else "",
        "added_at": "",  # unknown unless via library metadata
    }


class YandexTarget(MirrorTarget):
    name = "Яндекс Музыка"
    tag = "yandex"
    source = "yandex"
    replay_chronology = None  # timestamps not settable; sync preserves order
    stable_occurrence_ids = False
    transfer_batch_size = 1  # writes per-track to keep date-added order
    favorite_tracks_name = "Мои треки"
    favorite_tracks_id = "liked-tracks"

    @classmethod
    def resolve_cache_path(cls, opts=None):
        return cache_file_path("YANDEX_CACHE_FILE", "yandex_resolve_cache.json")

    def __init__(self):
        self.cache_file = self.resolve_cache_path()
        self._token = os.getenv("YANDEX_OAUTH_TOKEN", "").strip()
        if not self._token:
            raise RuntimeError("YANDEX_OAUTH_TOKEN is not configured")
        try:
            from yandex_music import Client
            self._Client = Client
        except ImportError:
            raise RuntimeError("yandex-music is not installed") from None

    # ---- MirrorTarget API -----------------------------------------------------------------

    def list_playlists(self):
        """{casefolded name: playlist} of owned library playlists."""
        client, err = self._make_client()
        if err:
            raise TargetAuthError(err)
        playlists = client.users_playlists_list(user_id=client.account_uid)
        result = {}
        for pl in playlists:
            name = (_value(pl, "title") or "").strip()
            if name:
                owner_uid = _value(_value(pl, "owner"), "uid") or _value(pl, "uid")
                kind = _value(pl, "kind")
                result[name.casefold()] = {
                    "id": f"{owner_uid}:{kind}",
                    "name": name,
                    "track_count": _value(pl, "track_count"),
                    "revision": _value(pl, "revision"),
                    "kind": kind,
                    "owner": owner_uid,
                    "description": _value(pl, "description") or "",
                    "visibility": _value(pl, "visibility"),
                    "cover": _value(_value(pl, "cover"), "uri") or _value(pl, "og_image"),
                }
        return result

    def _make_client(self):
        """Return an authenticated Yandex client, without exposing its token."""
        try:
            from yandex_music.exceptions import UnauthorizedError

            client = self._Client(token=self._token).init()
        except UnauthorizedError:
            return None, "Yandex OAuth token was rejected"
        except Exception as exc:
            return None, f"Yandex request failed ({type(exc).__name__})"
        if not client.account_uid:
            return None, "Yandex did not return an authenticated account"
        return client, None

    def browse_playlists(self):
        """Flat list of all library playlists (for transfer pickers).

        Each dict may carry `_owned` — the engine sets it, we don't modify.
        Returns list; UI maps it to name-keyed dict via `list_playlists()`.
        """
        client, err = self._make_client()
        if err:
            raise TargetAuthError(err)
        playlists = client.users_playlists_list(user_id=client.account_uid)
        out = []
        for pl in playlists:
            owner_uid = _value(_value(pl, "owner"), "uid") or _value(pl, "uid")
            kind = _value(pl, "kind")
            out.append({
                "id": f"{owner_uid}:{kind}",
                "name": _value(pl, "title") or "",
                "track_count": _value(pl, "track_count"),
                "kind": kind,
                "owner": owner_uid,
                "description": _value(pl, "description") or "",
                "visibility": _value(pl, "visibility"),
                "cover": _value(_value(pl, "cover"), "uri") or _value(pl, "og_image"),
                "_owned": True,
            })
        return out

    def playlist_public(self, playlist):
        """Visibility from listing: True/False/None."""
        visibility = playlist.get("visibility")
        if isinstance(visibility, bool):
            return visibility
        if visibility in ("public", "private"):
            return visibility == "public"
        return None

    def find_playlist(self, playlist_id):
        if str(playlist_id) == self.favorite_tracks_id:
            return self.favorite_tracks_resource()
        return super().find_playlist(playlist_id)

    def is_editable(self, playlist):
        return not self.is_favorite_tracks_resource(playlist)

    def playlist_count(self, playlist):
        if self.is_favorite_tracks_resource(playlist):
            return playlist.get("count")
        count = playlist.get("track_count")
        return count if isinstance(count, int) else None

    def playlist_name(self, playlist):
        return playlist.get("name", "") or ""

    def playlist_description(self, playlist):
        return playlist.get("description", "") or ""

    def playlist_id(self, playlist):
        """Stable playlist id for explicit pairing lookups."""
        return playlist.get("id")

    def fetch_playlist(self, playlist_id):
        client, err = self._make_client()
        if err:
            raise TargetAuthError(err)
        parts = str(playlist_id).split(":", maxsplit=1)
        if len(parts) == 2:
            owner_uid, kind = parts
        else:
            owner_uid, kind = client.account_uid, parts[0]
        playlist = client.users_playlists(kind=kind, user_id=owner_uid)
        if playlist is None:
            return None
        return {
            "id": f"{owner_uid}:{kind}",
            "kind": kind,
            "owner": owner_uid,
            "name": _value(playlist, "title") or "",
            "track_count": _value(playlist, "track_count"),
            "revision": _value(playlist, "revision"),
            "description": _value(playlist, "description") or "",
            "visibility": _value(playlist, "visibility"),
        }

    @classmethod
    def creates_public_playlists(cls):
        return True

    def create(self, source_playlist):
        name, description = source_playlist_details(source_playlist)
        client, err = self._make_client()
        if err:
            raise TargetCapabilityError(err)
        playlist = client.users_playlists_create(
            title=name,
            visibility="public" if self._create_public(source_playlist) else "private",
            user_id=client.account_uid,
        )
        if playlist is None:
            raise TargetTransientError("Yandex did not return the created playlist")
        owner_uid = _value(_value(playlist, "owner"), "uid") or _value(playlist, "uid") or client.account_uid
        kind = _value(playlist, "kind")
        if description:
            playlist = client.users_playlists_description(
                kind=kind,
                description=description,
                user_id=owner_uid,
            ) or playlist
        return {
            "id": f"{owner_uid}:{kind}",
            "kind": kind,
            "owner": owner_uid,
            "name": _value(playlist, "title") or name,
            "track_count": _value(playlist, "track_count") or 0,
            "revision": _value(playlist, "revision"),
            "description": _value(playlist, "description") or description,
            "visibility": _value(playlist, "visibility"),
        }

    @classmethod
    def editable_details(cls):
        return frozenset({"name", "description", "public"})

    def update_details(self, playlist, changes):
        """Update playlist name / description / public visibility.

        Calls `users_playlists_name` / `users_playlists_visibility` / both.
        Requires current revision — will raise if stale.
        """
        client, err = self._make_client()
        if err:
            raise TargetCapabilityError(err)
        changes_made = {}
        if "name" in changes:
            client.users_playlists_name(
                kind=playlist["kind"],
                name=str(changes["name"]),
                user_id=playlist.get("owner") or client.account_uid,
            )
            changes_made["name"] = changes["name"]
        if "description" in changes:
            client.users_playlists_description(
                kind=playlist["kind"],
                description=str(changes["description"]),
                user_id=playlist.get("owner") or client.account_uid,
            )
            changes_made["description"] = changes["description"]
        if "public" in changes:
            client.users_playlists_visibility(
                kind=playlist["kind"],
                visibility="public" if changes["public"] else "private",
                user_id=playlist.get("owner") or client.account_uid,
            )
            changes_made["public"] = changes["public"]
        # Re-read to get fresh revision
        fresh = client.users_playlists(
            kind=playlist["kind"],
            user_id=playlist.get("owner") or client.account_uid,
        )
        if fresh:
            playlist["_revision"] = _value(fresh, "revision")
        return changes_made

    # ---- Track accessors --------------------------------------------------------

    def _normalize_track(self, track) -> dict:
        """Convert yandex Track to engine dict shape."""
        return _track_to_dict(track)

    def playlist_tracks(self, playlist):
        """Read all tracks from a playlist, returning engine-dict rows.

        Carries ISRC when present; also `name`, `artists`/`artist`, `duration_ms`,
        `added_at` (unknown from live API), and a stable id.
        """
        if self.is_favorite_tracks_resource(playlist):
            return self.favorite_tracks()
        client, err = self._make_client()
        if err:
            raise TargetAuthError(err)
        kind = playlist.get("kind")
        owner_uid = playlist.get("owner") or client.account_uid
        pdata = client.users_playlists(kind=kind, user_id=owner_uid)
        items = _value(pdata, "tracks") or []
        out = []
        for item, track in zip(items, _full_tracks(client, items)):
            row = self._normalize_track(track)
            row["relationship_id"] = _value(item, "id")
            out.append(row)
        return out

    def track_id(self, track):
        """Stable id of an existing target track (for diffing / linking)."""
        return track.get("id")  # already canonical in our dict shape

    # ---- Resolve / search / candidates ------------------------------------------

    def resolve(self, track, cache):
        """(target_id, method) for an unlinked track, or (None, None).

        Yandex-specific strategy:
        1. Try saved manual resolution (cache["manual"]).
        2. Try ISRC lookup via cache["isrc"] (if ISRC present).
        3. Fuzzy search: primary `name + artist`, then romanized fallback.
        4. Cache the result and return (target_id, method).
        """
        if manual := self.manual_resolution(track, cache):
            return manual

        # 2. ISRC lookup
        isrc = track.get("isrc")
        if isrc:
            norm_isrc = normalize_isrc(isrc)
            if norm_isrc:
                candidates = compatible_isrc_candidates(track, cache)
                if candidates:
                    best = best_candidate(track, candidates)
                    if best:
                        return best, "isrc"

        key = track_key(track.get("name", ""), " ".join(
            artist.get("name", "") if isinstance(artist, dict) else str(artist)
            for artist in (track.get("artists") or [])
        ))
        if key in cache.setdefault("search", {}):
            return self._cached_id(key, cache), "search"

        # 3. Search the Yandex catalog, retrying in the other writing system.
        artists = track.get("artists") or ([track.get("artist")] if track.get("artist") else [])
        primary = artists[0] if artists else ""
        if isinstance(primary, dict):
            primary = primary.get("name", "")
        name = track.get("name", "")
        queries = [f"{name} {primary}".strip()]
        roman = f"{romanized(name)} {romanized(primary)}".strip()
        if roman and roman != normalize_text(queries[0]):
            queries.append(roman)
        best = None
        for query in queries:
            best = best_candidate(track, self.search_candidates(query, limit=20))
            if best:
                break
        cache["search"][key] = best
        cache["dirty"] = True
        return (best, "search") if best else (None, None)

    # ---- Search candidates for UI browse --------------------------------------

    def search_candidates(self, query, *, limit=5):
        """Search catalog candidates from Yandex Music.

        Returns normalized dicts with at least ``id``, ``name``, and ``artist``.
        """
        query = str(query or "").strip()
        if not query or limit <= 0:
            return []
        client, err = self._make_client()
        if err:
            raise TargetAuthError(err)
        search = client.search(query, type_="track")
        tracks = _value(_value(search, "tracks"), "results") or []
        results = []
        seen = set()
        for item in tracks:
            track = _full_track(client, item)
            row = self._normalize_track(track)
            if not row.get("name") or not row.get("id") or row["id"] in seen:
                continue
            seen.add(row["id"])
            results.append(row)
            if len(results) >= limit:
                break
        return results

    # ---- Import catalog (search with mode="catalog") --------------------------

    def search_import_catalog(self, query, *, limit, mode="auto"):
        """Search imported tracks with explicit catalog awareness."""
        # Delegates to search_candidates for now
        return self.search_candidates(query, limit=limit)

    # ---- Liked / favorite tracks ----------------------------------------------

    def favorite_tracks(self):
        """Read the user's "Мне нравится" (Liked Tracks) collection.

        Returns list of dicts with id/name/artist/duration_ms etc.
        """
        client, err = self._make_client()
        if err:
            raise TargetAuthError(err)
        likes = client.users_likes_tracks(user_id=client.account_uid)
        return [self._normalize_track(track) for track in _full_tracks(
            client, _value(likes, "tracks") or []
        )]

    def add_favorite_tracks(self, target_ids):
        """Add tracks to 'Мне нравится'.

        Yandex API: `users_likes_tracks_add(track_ids, user_id)`.
        Each id should be a canonical track id (may be `track_id:album_id`).
        Returns list of successfully added ids.
        """
        client, err = self._make_client()
        if err:
            raise TargetAuthError(err)
        ids = list(target_ids)
        if not ids:
            return []
        if not client.users_likes_tracks_add(track_ids=ids, user_id=client.account_uid):
            raise TargetTransientError("Yandex did not confirm adding liked tracks")
        return ids

    def remove_favorite_track(self, track):
        """Remove a track from 'Мне нравится'.

        Yandex API: `users_likes_tracks_remove(track_ids, user_id)`.
        """
        client, err = self._make_client()
        if err:
            raise TargetAuthError(err)
        tid = self.track_id(track)
        if tid and not client.users_likes_tracks_remove(
            track_ids=[tid],
            user_id=client.account_uid,
        ):
            raise TargetTransientError("Yandex did not confirm removing the liked track")

    # ---- Add / remove playlist tracks -----------------------------------------

    def add(self, playlist, target_ids):
        """Append target_ids IN ORDER, one request per id (never batch).

        Yandex requires `track_id` + `album_id` for each insert. The engine
        passes dicts with at least `id`. We extract album_id from the resolve
        cache when available; when absent, we try a write with just track_id and
        accept that the provider may reject or auto-resolve.

        Returns list of written ids (some may already be present).
        """
        client, err = self._make_client()
        if err:
            raise TargetCapabilityError(err)
        kind = playlist.get("kind")
        owner_uid = playlist.get("owner") or client.account_uid
        current = client.users_playlists(kind=kind, user_id=owner_uid)
        revision = _value(current, "revision") or 1
        position = _value(current, "track_count") or 0
        written = []
        for tid in target_ids:
            parts = str(tid).split(_CANONICAL_ID_SEP)
            track_id = parts[0]
            album_id = parts[1] if len(parts) > 1 else None
            if not album_id:
                fetched = client.tracks([track_id])
                if fetched and _value(fetched[0], "albums"):
                    album_id = str(_value(_value(fetched[0], "albums")[0], "id") or "")
            if not album_id:
                log_warn(f"Could not add Yandex track {track_id}: album ID is unavailable", tag=self.tag)
                continue
            updated = client.users_playlists_insert_track(
                kind=kind,
                track_id=track_id,
                album_id=album_id,
                at=position,
                revision=revision,
                user_id=owner_uid,
            )
            written.append(tid)
            position += 1
            revision = _value(updated, "revision") or revision
        return written

    def remove(self, playlist, track):
        """Remove one existing target track from playlist.

        Yandex: `users_playlists_delete_track(kind, from_, to, revision)`.
        We use position-based delete; need track's position in playlist.
        If track has no position info, we can't reliably remove it via position;
        we fall back to searching by id if possible.
        """
        # Find track position in playlist
        tracks = self.playlist_tracks(playlist)
        target_id = self.track_id(track)
        # Find matching track by id
        target_pos = None
        for pos, pl_track in enumerate(tracks):
            if pl_track.get("id") == target_id:
                target_pos = pos
                break
        if target_pos is None:
            # Cannot find by id — try to find by name/artist match as last resort
            log_warn(f"Yandex remove: track {target_id} not found in playlist positions", tag=self.tag)
            return False
        # Delete from `target_pos` to `target_pos+1` (one track)
        client, err = self._make_client()
        if err:
            raise TargetCapabilityError(err)
        kind = playlist.get("kind")
        owner_uid = playlist.get("owner") or client.account_uid
        current = client.users_playlists(kind=kind, user_id=owner_uid)
        revision = _value(current, "revision") or 1
        updated = client.users_playlists_delete_track(
            kind=kind,
            from_=target_pos,
            to=target_pos + 1,
            revision=revision,
            user_id=owner_uid,
        )
        return updated is not None

    # ---- Miscellaneous -----------------------------------------------------------------

    def prefetch(self, source_tracks, cache, *, should_continue=None):
        """Optional: prefetch ISRC data for source tracks before resolve passes.

        Yandex: populate cache["isrc"] with known ISRCs so resolve() can use
        the ISRC crosswalk without hitting the API each time.
        """
        isrcs = {t.get("isrc") for t in source_tracks if t.get("isrc")}
        for isrc in isrcs:
            if should_continue and should_continue() != "run":
                return
            if isrc in cache.get("isrc", {}):
                continue
            candidates = self.search_candidates(isrc, limit=10)
            cache.setdefault("isrc", {})[isrc] = [
                candidate for candidate in candidates
                if normalize_isrc(candidate.get("isrc")) == normalize_isrc(isrc)
            ]
            cache["dirty"] = True

    def native_isrc_map(self, cache):
        """{track_id: ISRC} this provider can supply out-of-band.

        Returns mapping when source tracks have ISRC present and the cache
        has resolved them; otherwise empty.
        """
        isrc_map = {}
        for isrc, candidates in cache.get("isrc", {}).items():
            for candidate in candidates:
                if candidate.get("id"):
                    isrc_map[str(candidate["id"])] = isrc
        return isrc_map

    def expected_ids(self, source_tracks, links, cache):
        """{spotify_id: set(target_ids)} the track is known to correspond to."""
        out = {}
        for track in source_tracks:
            sp_id = track.get("id")
            # Collect all known target ids for this source track
            ids = set()
            # From ISRC crosswalk
            norm = normalize_isrc(track.get("isrc"))
            if norm:
                for cand in compatible_isrc_candidates(track, cache):
                    if cand and cand.get("id"):
                        ids.add(str(cand["id"]))
            # From links dict
            if links.get(sp_id):
                ids.add(str(links[sp_id]))
            # From cache search entries
            key = track_key(track.get("name", ""), " ".join(a.get("name", "") if isinstance(a, dict) else a for a in (track.get("artists") or [])))
            if key in cache.get("search", {}):
                cached = cache["search"][key]
                if cached:
                    ids.add(str(cached))
            if ids:
                out[sp_id] = ids
        return out

    def fetch_track(self, target_id):
        """Optional live metadata lookup for one catalog id.

        Returns a dict with track metadata, or None when unknown.
        """
        client, err = self._make_client()
        if err:
            return None
        ids = str(target_id).split(_CANONICAL_ID_SEP, maxsplit=1)
        tracks = client.tracks([":".join(ids)])
        return _track_to_dict(tracks[0]) if tracks else None

    def validate_link(self, sp_track, target_id, cache):
        """Return (target_id, method) or None.

        Most provider ids are durable; yandex ids are durable when album known.
        We accept the target_id as-is; the engine will treat it as a valid link.
        """
        # Yandex canonical ids are durable when album is known.
        # If the target_id contains album info, it's durable.
        if _CANONICAL_ID_SEP in str(target_id):
            return target_id, "link"
        # Bare track id: still accept as link; the engine may resolve later
        return target_id, "link"
