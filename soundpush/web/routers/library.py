"""Personal saved-tracks library endpoints for multi-user mode."""

from __future__ import annotations

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from ...services.imports import ImportServiceError
from ...services.playlists import PlaylistService, PlaylistServiceError
from ...services.users import UserNotFoundError, UserStoreError

router = APIRouter()


def _require_user(request: Request) -> dict:
    auth = getattr(request.app.state, "user_auth", None)
    user = auth.current_user(request) if auth is not None else None
    if user is None:
        raise HTTPException(status_code=401, detail="Sign in to SoundPush to continue.")
    return user


@router.get("/api/library")
async def list_library(
    request: Request,
    q: str = "",
    provider: str = "",
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
):
    user = _require_user(request)
    store = request.app.state.user_store
    return await run_in_threadpool(
        store.list_tracks, user["id"], query=q, provider=provider, offset=offset, limit=limit
    )


@router.post("/api/library", status_code=201)
async def add_to_library(request: Request, body: dict = Body(...)):
    user = _require_user(request)
    store = request.app.state.user_store
    items = body.get("tracks") if isinstance(body, dict) and "tracks" in body else [body]
    if not isinstance(items, list) or not items or len(items) > 1000:
        raise HTTPException(
            status_code=422, detail="Provide between 1 and 1000 tracks to save."
        )
    try:
        result = await run_in_threadpool(store.add_tracks, user["id"], items)
    except UserStoreError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse(result, status_code=201)


@router.post("/api/library/import-playlist", status_code=201)
async def import_playlist_to_library(request: Request, body: dict = Body(...)):
    user = _require_user(request)
    account = str(body.get("account") or "").strip()
    playlist_id = str(body.get("playlist_id") or "").strip()
    if not account or not playlist_id:
        raise HTTPException(
            status_code=422, detail="Both account and playlist_id are required."
        )
    service = PlaylistService(
        request.app.state.settings, request.app.state.account_profiles
    )
    try:
        detail = await request.app.state.sync.run_exclusive(
            lambda: service.detail(account, playlist_id)
        )
    except PlaylistServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    provider = request.app.state.account_profiles.provider_of(account) or detail.get("provider") or ""
    items = []
    for tr in detail.get("tracks") or []:
        if tr.get("unavailable"):
            continue
        title = str(tr.get("name") or tr.get("title") or "").strip()
        if not title:
            continue
        items.append({
            "provider": provider,
            "track_id": str(tr.get("id") or ""),
            "title": title,
            "artist": str(tr.get("artist") or ""),
            "album": str(tr.get("album") or ""),
            "album_art": str(tr.get("image") or ""),
            "isrc": str(tr.get("isrc") or ""),
            "duration_ms": tr.get("duration_ms"),
            "source_url": str(tr.get("external_url") or ""),
        })
    if not items:
        raise HTTPException(status_code=422, detail="This playlist has no tracks to save.")
    store = request.app.state.user_store
    try:
        result = await run_in_threadpool(store.add_tracks, user["id"], items)
    except UserStoreError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse(
        {
            "added": result["added"],
            "skipped": result["skipped"],
            "playlist_name": detail.get("name") or "",
        },
        status_code=201,
    )


@router.patch("/api/library/{item_id}")
async def update_library_track(item_id: str, request: Request, body: dict = Body(...)):
    user = _require_user(request)
    store = request.app.state.user_store
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="Request body must be an object.")
    try:
        updated = await run_in_threadpool(store.update_track, user["id"], item_id, body)
    except UserNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except UserStoreError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return updated


@router.delete("/api/library/{item_id}")
async def delete_library_track(item_id: str, request: Request):
    user = _require_user(request)
    store = request.app.state.user_store
    deleted = await run_in_threadpool(store.delete_track, user["id"], item_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Saved track not found.")
    return {"ok": True}


@router.post("/api/library/export", status_code=201)
async def export_library_to_playlist(request: Request, body: dict = Body(...)):
    user = _require_user(request)
    store = request.app.state.user_store
    destination_account = str(body.get("destination_account") or "").strip()
    if not destination_account:
        raise HTTPException(status_code=422, detail="destination_account is required.")
    destination_mode = str(body.get("destination_mode") or "create").strip()
    destination_playlist_id = body.get("destination_playlist_id")
    name = body.get("name")
    description = str(body.get("description") or "")
    public = body.get("public", False)
    if not isinstance(public, bool):
        raise HTTPException(status_code=422, detail="public must be a boolean.")
    track_ids = body.get("track_ids")
    if track_ids is not None and (
        not isinstance(track_ids, list)
        or not all(isinstance(t, str) and t for t in track_ids)
    ):
        raise HTTPException(status_code=422, detail="track_ids must be a list of track IDs.")
    if track_ids == []:
        raise HTTPException(status_code=422, detail="track_ids must contain at least one track ID.")
    tracks = await run_in_threadpool(store.get_tracks_by_ids, user["id"], track_ids)
    if not tracks:
        raise HTTPException(status_code=422, detail="No tracks found to export.")
    try:
        job = await request.app.state.imports.create_library_import(
            tracks,
            destination_account=destination_account,
            destination_mode=destination_mode,
            destination_playlist_id=destination_playlist_id,
            name=name,
            description=description,
            public=public,
        )
    except ImportServiceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse(job.model_dump(mode="json"), status_code=201)
