"""Named sync jobs: list / create / update / delete / run-now.

The scheduler (SyncService) is reconciled after every mutation so per-job timers
stay in step with the store.
"""

import asyncio
from dataclasses import asdict

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import JSONResponse

from ...providers import SUPPORTED_PROVIDER_SET
from ...services.syncs import SyncJobLimitError, sync_job_from_dict, validate_sync_job

router = APIRouter()

_FIELDS = {"name", "enabled", "mode", "source", "authorities", "providers", "playlists", "sync_playlists",
           "liked_tracks", "liked_routes", "saved_albums",
           "interval", "max_adds", "max_removals", "apply_large_removals", "match_originals", "download",
           "sources", "destination", "removal_strategy", "id"}


def _check_supported_providers(job, profiles):
    def check_identity(identity):
        if not identity:
            return
        prov = profiles.provider_of(identity) if profiles is not None else identity
        if prov not in SUPPORTED_PROVIDER_SET:
            raise HTTPException(status_code=422, detail=f"Unsupported service provider: {identity}")

    if job.source:
        check_identity(job.source)
    for part in str(job.providers or "").split(","):
        if part.strip():
            check_identity(part.strip())
    for part in str(job.authorities or "").split(","):
        if part.strip():
            check_identity(part.strip())
    for k in (job.liked_routes or {}):
        check_identity(k)
    for src in (job.sources or []):
        check_identity(src.provider)
    if job.destination is not None:
        check_identity(job.destination.provider)


def _job_from(values, profiles=None, *, multiuser=False):
    """SyncJob from a request dict — unknown keys dropped, types coerced."""
    data = {k: v for k, v in values.items() if k in _FIELDS}
    for k in ("max_adds", "max_removals"):
        if k in data:
            data[k] = int(data[k])
    for k in ("enabled", "download", "apply_large_removals", "match_originals", "sync_playlists", "liked_tracks", "saved_albums"):
        if k in data:
            data[k] = bool(data[k])
    try:
        job = validate_sync_job(sync_job_from_dict(data, profiles), profiles)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if multiuser:
        _check_supported_providers(job, profiles)
    return job


@router.get("/api/syncs")
def list_syncs(request: Request):
    return [asdict(j) for j in request.app.state.syncs.list()]


@router.post("/api/syncs")
async def create_sync(request: Request, values: dict = Body(...)):
    job_values = _job_from(
        values,
        request.app.state.syncs.profiles,
        multiuser=getattr(request.app.state, "multiuser", False),
    )
    try:
        job = request.app.state.syncs.upsert(job_values)
    except SyncJobLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    await request.app.state.sync.reconcile()
    return asdict(job)


@router.put("/api/syncs/{job_id}")
async def update_sync(job_id: str, request: Request, values: dict = Body(...)):
    existing = request.app.state.syncs.get(job_id)
    if existing is None:
        return JSONResponse({"detail": "not found"}, status_code=404)
    job_values = _job_from(
        {**asdict(existing), **values, "id": job_id},
        request.app.state.syncs.profiles,
        multiuser=getattr(request.app.state, "multiuser", False),
    )
    try:
        job = request.app.state.syncs.upsert(job_values)
    except SyncJobLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    await request.app.state.sync.reconcile()
    return asdict(job)


@router.delete("/api/syncs/{job_id}")
async def delete_sync(job_id: str, request: Request):
    request.app.state.syncs.delete(job_id)
    await request.app.state.sync.reconcile()
    return {"ok": True}


@router.post("/api/syncs/{job_id}/run")
async def run_sync(job_id: str, request: Request, execute: bool = False):
    # Fire-and-forget onto SyncService's single queue; returns immediately.
    asyncio.create_task(request.app.state.sync.run_job(job_id, execute=execute))
    return JSONResponse({"queued": True}, status_code=202)


@router.post("/api/syncs/{job_id}/{action}")
async def control_sync(job_id: str, action: str, request: Request):
    """Pause / stop the running pass, or resume a paused one. Returns {ok} — False
    when the action doesn't apply (e.g. that job isn't the one currently running).
    Declared after /run so the literal 'run' route isn't shadowed."""
    svc = request.app.state.sync
    fn = {"pause": svc.pause, "stop": svc.stop, "resume": svc.resume}.get(action)
    if fn is None:
        return JSONResponse({"detail": "unknown action"}, status_code=404)
    return {"ok": fn(job_id)}
