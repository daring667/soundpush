"""One-off playlist transfers + conflict resolution."""

from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from ...providers import SUPPORTED_PROVIDER_SET
from ...services.playlists import MAX_PLAYLIST_DESCRIPTION
from ...services.transfers import TransferLimitError, TransferPreviewError

router = APIRouter()


def _require_supported_transfer_account(request: Request, identity: str | None) -> None:
    if not getattr(request.app.state, "multiuser", False) or not identity:
        return
    provider = request.app.state.account_profiles.provider_of(identity)
    if provider not in SUPPORTED_PROVIDER_SET:
        raise HTTPException(status_code=422, detail="Unsupported service provider.")


@router.post("/api/transfers/preview")
async def preview_transfer_source(request: Request, body: dict = Body(...)):
    """Turn a pasted playlist link into a source the transfer form can start.

    Declared above the /api/transfers/{job_id}/... routes so a literal path can
    never be shadowed by a job-id pattern (FastAPI matches in declaration order).
    """
    account_id = body.get("source_account")
    _require_supported_transfer_account(request, account_id)
    try:
        def run():
            if account_id:
                res = request.app.state.transfers.preview(body.get("url", ""), account_id)
            else:
                res = request.app.state.transfers.preview(body.get("url", ""))
            if getattr(request.app.state, "multiuser", False) and res.get("provider") not in SUPPORTED_PROVIDER_SET:
                raise TransferPreviewError("Unsupported service provider.")
            return res

        if getattr(request.app.state, "multiuser", False):
            return await request.app.state.sync.run_exclusive(run)
        return run()
    except TransferPreviewError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/api/transfers")
async def start_transfer(request: Request, body: dict = Body(...)):
    _require_supported_transfer_account(request, body.get("source_account") or body.get("source_provider"))
    _require_supported_transfer_account(request, body.get("dest_account") or body.get("dest_provider"))
    # async so submit()'s asyncio.create_task has a running loop (a sync endpoint
    # runs in a threadpool with no loop and would 500).
    description = body.get("dest_description")
    if description is not None and (
        not isinstance(description, str) or len(description) > MAX_PLAYLIST_DESCRIPTION
    ):
        raise HTTPException(
            status_code=422,
            detail=f"dest_description must be text of at most {MAX_PLAYLIST_DESCRIPTION} characters",
        )
    public = body.get("dest_public", False)
    if not isinstance(public, bool):
        raise HTTPException(status_code=422, detail="dest_public must be true or false")
    try:
        job = request.app.state.transfers.submit({
            "source_account": body.get("source_account") or body["source_provider"],
            "source_playlist_id": body["source_playlist_id"],
            "dest_account": body.get("dest_account") or body["dest_provider"],
            "dest_playlist_id": body.get("dest_playlist_id"),
            "dest_name": body.get("dest_name", ""),
            # None keeps the source playlist's own description.
            "dest_description": description,
            "dest_public": public,
            # Off unless asked for: the repair costs many extra writes and only
            # applies when a copied track predates tracks already on the destination.
            "preserve_order": bool(body.get("preserve_order")),
        })
    except TransferLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    return JSONResponse({"job_id": job["id"]}, status_code=202)


@router.get("/api/transfers")
def list_transfers(request: Request):
    """Active transfers (queued/running/paused) — the dashboard's ongoing list."""
    return request.app.state.transfers.list_active()


@router.get("/api/transfers/history")
def transfer_history(
    request: Request,
    status: Literal["queued", "busy", "running", "paused", "done", "stopped", "error"] | None = None,
    account: str | None = Query(None, max_length=200),
    provider: str | None = Query(None, max_length=100),
    search: str = Query("", max_length=300),
    after: datetime | None = None, before: datetime | None = None,
    limit: int = Query(25, ge=1, le=100), offset: int = Query(0, ge=0),
):
    def utc(value):
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()

    if after and before and utc(after) >= utc(before):
        raise HTTPException(status_code=422, detail="The end date must be after the start date.")
    return request.app.state.transfers.history.list(
        status=status, account=account, provider=provider, search=search,
        after=utc(after), before=utc(before), limit=limit, offset=offset,
    )


@router.get("/api/transfers/history/{job_id}")
def transfer_history_detail(job_id: str, request: Request):
    saved = request.app.state.transfers.history.get(job_id)
    if saved is None:
        raise HTTPException(status_code=404, detail="Transfer not found.")
    return saved


@router.get("/api/transfers/{job_id}")
def transfer_status(job_id: str, request: Request):
    job = request.app.state.transfers.get(job_id)
    if not job:
        return JSONResponse({"detail": "not found"}, status_code=404)
    return request.app.state.transfers.public(job)


@router.post("/api/transfers/{job_id}/resolve")
def resolve_conflict(job_id: str, request: Request, body: dict = Body(...)):
    # Declared before the generic /{action} route below so it isn't shadowed
    # (FastAPI matches routes in declaration order).
    try:
        resolved = request.app.state.transfers.resolve(job_id, body["key"], body["dest_id"])
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not resolved:
        raise HTTPException(status_code=409, detail="This conflict is unavailable. Refresh the transfer and try again.")
    return {"ok": resolved}


@router.post("/api/transfers/{job_id}/apply-resolved")
async def apply_resolved_tracks(job_id: str, request: Request):
    svc = request.app.state.transfers
    if svc.get(job_id) is None:
        raise HTTPException(status_code=404, detail="Transfer not found.")
    if not svc.apply_resolved(job_id):
        raise HTTPException(status_code=409, detail="No saved matches can be applied while this transfer is in its current state.")
    return JSONResponse({"ok": True}, status_code=202)


@router.post("/api/transfers/{job_id}/{action}")
async def control_transfer(job_id: str, action: str, request: Request):
    """Pause / resume / stop a transfer. Returns {ok} — ok is False when the
    action doesn't apply to the job's current state (e.g. resume on a done job)."""
    svc = request.app.state.transfers
    fn = {"pause": svc.pause, "resume": svc.resume, "stop": svc.stop}.get(action)
    if fn is None:
        return JSONResponse({"detail": "unknown action"}, status_code=404)
    return {"ok": fn(job_id)}
