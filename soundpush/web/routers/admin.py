"""Owner/admin management endpoints for multi-user SoundPush."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Body, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool

from ...diagnostics import redact_text
from ...services.accounts import CONNECTORS
from ...services.alerts import AlertSendError
from ...services.users import LastAdminError, UserNotFoundError, UserStoreError
from ..security_audit import record_security_event

router = APIRouter(prefix="/api/admin", tags=["Admin"])


def _require_admin(request: Request) -> dict:
    auth = getattr(request.app.state, "user_auth", None)
    user = auth.current_user(request) if auth is not None else None
    if user is None:
        raise HTTPException(status_code=401, detail="Sign in to SoundPush to continue.")
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Administrator access required.")
    return user


def _account_has_credentials(profiles, profile) -> bool:
    """Check the provider's own local credential presence without network calls."""
    connector_cls = CONNECTORS.get(profile.provider)
    if connector_cls is None:
        return False
    try:
        with profiles.activate(profile.id):
            connector = connector_cls(profiles.settings_for(profile.id))
            return bool(connector.has_credentials())
    except Exception:
        return False


def _account_summaries(ws) -> list[dict]:
    """Return only account labels/metadata and a boolean configured flag — never secrets."""
    out = []
    profiles = ws.account_profiles
    for profile in profiles.list():
        configured = _account_has_credentials(profiles, profile)
        visible = profile.show_in_accounts
        if visible is None:
            visible = (not profile.is_default) or configured
        if not visible and not configured:
            continue
        out.append({
            "id": profile.id,
            "provider": profile.provider,
            "label": profile.label,
            "is_default": profile.is_default,
            "configured": configured,
        })
    return out


async def _user_summary_stats(workspaces, user: dict) -> dict:
    ws = await workspaces.get_workspace(user["id"], start=False)
    accounts = await run_in_threadpool(_account_summaries, ws)
    sync_jobs = await run_in_threadpool(ws.syncs.list)
    links = await run_in_threadpool(ws.links.list)
    transfers_page = await run_in_threadpool(ws.transfers.history.list, limit=1, offset=0)
    return {
        **user,
        "accounts_count": len(accounts),
        "sync_jobs_count": len(sync_jobs),
        "links_count": len(links),
        "transfers_count": int(transfers_page.get("total") or 0),
    }


@router.get("/users")
async def list_users(request: Request):
    _require_admin(request)
    store = request.app.state.user_store
    workspaces = request.app.state.workspaces
    users = await run_in_threadpool(store.list_users)
    enriched = [await _user_summary_stats(workspaces, u) for u in users]
    total_tracks = await run_in_threadpool(store.total_tracks_count)
    return {
        "summary": {
            "total_users": len(enriched),
            "active_users": sum(1 for u in enriched if not u["disabled"]),
            "disabled_users": sum(1 for u in enriched if u["disabled"]),
            "admins": sum(1 for u in enriched if u["role"] == "admin"),
            "total_saved_tracks": total_tracks,
        },
        "users": enriched,
    }


@router.get("/users/{user_id}")
async def get_user_detail(user_id: str, request: Request):
    _require_admin(request)
    store = request.app.state.user_store
    workspaces = request.app.state.workspaces
    user = await run_in_threadpool(store.get_user, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found.")
    ws = await workspaces.get_workspace(user_id, start=False)
    accounts = await run_in_threadpool(_account_summaries, ws)
    sync_jobs = await run_in_threadpool(ws.syncs.list)
    links = await run_in_threadpool(ws.links.list)
    transfers_page = await run_in_threadpool(ws.transfers.history.list, limit=20, offset=0)
    library_page = await run_in_threadpool(store.list_tracks, user_id, limit=50, offset=0)
    return {
        "user": {
            **user,
            "saved_tracks_count": library_page["total"],
            "accounts_count": len(accounts),
            "sync_jobs_count": len(sync_jobs),
            "links_count": len(links),
            "transfers_count": int(transfers_page.get("total") or 0),
        },
        "accounts": accounts,
        "sync_jobs": [
            {
                "id": j.id,
                "name": j.name,
                "mode": j.mode,
                "enabled": j.enabled,
                "providers": j.providers,
            }
            for j in sync_jobs
        ],
        "recent_transfers": [
            {
                "id": row.get("id"),
                "status": row.get("status"),
                "source": (row.get("source") or {}).get("playlist_name") or (row.get("source") or {}).get("provider"),
                "dest": (row.get("dest") or {}).get("playlist_name") or (row.get("dest") or {}).get("provider"),
                "created_at": row.get("created_at"),
            }
            for row in (transfers_page.get("items") or [])
        ],
        "library": library_page,
    }


@router.get("/users/{user_id}/library")
async def get_user_library(
    user_id: str,
    request: Request,
    q: str = "",
    provider: str = "",
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
):
    _require_admin(request)
    store = request.app.state.user_store
    user = await run_in_threadpool(store.get_user, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found.")
    return await run_in_threadpool(
        store.list_tracks, user_id, query=q, provider=provider, offset=offset, limit=limit
    )


@router.get("/security-audit")
async def security_audit(
    request: Request,
    action: str = "",
    outcome: str = "",
    actor_id: str = "",
    target_user_id: str = "",
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    _require_admin(request)
    store = request.app.state.user_store
    return await run_in_threadpool(
        store.list_security_audit,
        limit=limit,
        offset=offset,
        action=action,
        outcome=outcome,
        actor_id=actor_id,
        target_user_id=target_user_id,
    )


@router.patch("/users/{user_id}")
async def update_user(user_id: str, request: Request, body: dict = Body(...)):
    admin = _require_admin(request)
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="Request body must be an object.")
    unknown = set(body) - {"role", "disabled", "display_name"}
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown field: {sorted(unknown)[0]}")
    if "role" in body and (
        not isinstance(body["role"], str) or body["role"] not in {"admin", "user"}
    ):
        raise HTTPException(status_code=422, detail="Role must be 'admin' or 'user'.")
    if "disabled" in body and not isinstance(body["disabled"], bool):
        raise HTTPException(status_code=422, detail="disabled must be a boolean.")
    if "display_name" in body and not isinstance(body["display_name"], str):
        raise HTTPException(status_code=422, detail="Display name must be text.")
    if user_id == admin["id"]:
        if body.get("disabled") is True:
            raise HTTPException(status_code=400, detail="You cannot disable your own account.")
        if "role" in body and body["role"] != "admin":
            raise HTTPException(status_code=400, detail="You cannot demote your own administrator role.")
    store = request.app.state.user_store
    before = await run_in_threadpool(store.get_user, user_id)
    try:
        updated = await run_in_threadpool(
            store.update_user,
            user_id,
            role=body.get("role"),
            disabled=body.get("disabled"),
            display_name=body.get("display_name"),
        )
    except UserNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except LastAdminError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except UserStoreError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    events = []
    if before is not None:
        if updated["role"] != before["role"]:
            events.append("user.role_granted" if updated["role"] == "admin" else "user.role_revoked")
        if updated["disabled"] != before["disabled"]:
            events.append("user.disabled" if updated["disabled"] else "user.enabled")
        if updated["display_name"] != before["display_name"]:
            events.append("user.renamed")
    for event in events:
        await record_security_event(
            request, event, "success",
            actor_id=admin["id"], target_user_id=user_id,
        )

    if updated["disabled"]:
        ws = request.app.state.workspaces._workspaces.get(user_id)
        if ws is not None:
            await ws.shutdown()
    elif request.app.state.workspaces._running:
        await request.app.state.workspaces.get_workspace(user_id, start=True)

    updated["saved_tracks_count"] = await run_in_threadpool(
        request.app.state.user_store.count_tracks, user_id
    )
    return await _user_summary_stats(request.app.state.workspaces, updated)


@router.delete("/users/{user_id}")
async def delete_user(user_id: str, request: Request):
    admin = _require_admin(request)
    if user_id == admin["id"]:
        raise HTTPException(status_code=400, detail="You cannot delete your own account.")
    store = request.app.state.user_store
    workspaces = request.app.state.workspaces
    try:
        await run_in_threadpool(store.delete_user, user_id)
    except UserNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except LastAdminError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await record_security_event(
        request, "user.deleted", "success",
        actor_id=admin["id"], target_user_id=user_id,
    )
    await workspaces.delete_user_workspace(user_id)
    return {"ok": True}


def _observability(request: Request):
    service = getattr(request.app.state, "observability", None)
    if service is None:
        raise HTTPException(status_code=503, detail="Observability service unavailable.")
    return service


def _parse_time(value: str | None) -> float | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        pass
    candidate = raw
    if candidate.endswith(("Z", "z")):
        candidate = candidate[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"Invalid timestamp: {raw}")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _alerts(request: Request):
    service = getattr(request.app.state, "alerts", None)
    if service is None:
        raise HTTPException(status_code=503, detail="Alert service unavailable.")
    return service


@router.get("/alerts/status")
async def alerts_status(request: Request):
    _require_admin(request)
    return await run_in_threadpool(_alerts(request).status)


@router.post("/alerts/test")
async def test_telegram_alert(request: Request):
    admin = _require_admin(request)
    service = _alerts(request)
    try:
        result = await run_in_threadpool(service.send_test)
    except AlertSendError as exc:
        await record_security_event(
            request, "alerts.test", "failure", actor_id=admin["id"],
        )
        status = 409 if not service.config.configured else 502
        raise HTTPException(status_code=status, detail=redact_text(str(exc))[:300]) from exc
    except Exception as exc:
        await record_security_event(
            request, "alerts.test", "failure", actor_id=admin["id"],
        )
        raise HTTPException(
            status_code=502, detail=redact_text(f"Telegram test failed: {exc}")[:300],
        ) from exc
    await record_security_event(request, "alerts.test", "success", actor_id=admin["id"])
    return result


@router.get("/errors/summary")
async def errors_summary(request: Request, hours: float = Query(24, gt=0, le=24 * 365)):
    _require_admin(request)
    service = _observability(request)
    return await run_in_threadpool(service.summary, hours)


@router.get("/errors")
async def list_errors(
    request: Request,
    level: str = "",
    error_code: str = "",
    user_id: str = "",
    provider: str = "",
    q: str = "",
    from_: str = Query("", alias="from"),
    to: str = "",
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    fingerprint: str = "",
    acknowledged: bool | None = None,
    route: str = "",
    error_id: str = "",
    profile_id: str = "",
):
    _require_admin(request)
    service = _observability(request)
    from_ts = _parse_time(from_)
    to_ts = _parse_time(to)
    if from_ts is not None and to_ts is not None and from_ts > to_ts:
        raise HTTPException(status_code=422, detail="'from' must not be later than 'to'.")
    return await run_in_threadpool(
        service.list_events,
        level=level,
        error_code=error_code,
        user_id=user_id,
        provider=provider,
        q=q,
        from_ts=from_ts,
        to_ts=to_ts,
        page=page,
        limit=limit,
        fingerprint_value=fingerprint,
        acknowledged=acknowledged,
        route=route,
        error_id=error_id,
        profile_id=profile_id,
    )


@router.post("/errors/acknowledge")
async def acknowledge_errors(request: Request, body: dict = Body(...)):
    _require_admin(request)
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="Request body must be an object.")
    service = _observability(request)
    fingerprints = body.get("fingerprints")
    fingerprint = body.get("fingerprint")
    targets: list[str] = []
    if isinstance(fingerprint, str) and fingerprint.strip():
        targets.append(fingerprint.strip())
    if isinstance(fingerprints, list):
        targets.extend(str(item).strip() for item in fingerprints if str(item).strip())
    if not targets:
        raise HTTPException(status_code=422, detail="fingerprint is required.")
    updated = 0
    for target in dict.fromkeys(targets):
        updated += await run_in_threadpool(service.acknowledge_by_fingerprint, target)
    return {"updated": updated}


@router.get("/errors/{identifier}")
async def get_error(identifier: str, request: Request):
    _require_admin(request)
    service = _observability(request)
    event = await run_in_threadpool(service.get_event, identifier)
    if event is None:
        raise HTTPException(status_code=404, detail="Error event not found.")
    return event


@router.post("/errors/{identifier}/acknowledge")
async def acknowledge_error(identifier: str, request: Request):
    _require_admin(request)
    service = _observability(request)
    event = await run_in_threadpool(service.acknowledge, identifier)
    if event is None:
        raise HTTPException(status_code=404, detail="Error event not found.")
    return event
