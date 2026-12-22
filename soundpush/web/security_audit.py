"""Persist auth and administrative security events without request payloads."""

from __future__ import annotations

import logging

from starlette.concurrency import run_in_threadpool


async def record_security_event(
    request,
    action: str,
    outcome: str,
    *,
    actor_id: str | None = None,
    target_user_id: str | None = None,
) -> None:
    store = getattr(request.app.state, "user_store", None)
    if store is None:
        return
    state = request.scope.get("state") or {}
    request_id = str(state.get("request_id") or "")
    try:
        await run_in_threadpool(
            store.record_security_event,
            action,
            outcome,
            actor_id=actor_id,
            target_user_id=target_user_id,
            request_id=request_id,
        )
    except Exception:
        logging.getLogger(__name__).exception("Could not record security audit event")
