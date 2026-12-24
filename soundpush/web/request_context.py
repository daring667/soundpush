"""Per-request observability context: request_id, error_id, duration and logs.

``RequestContext`` sits inside :class:`RequestSecurity` (so it sees the
authenticated user and the request_id that middleware already created) and
outside the route handlers. It never logs request/response bodies, query
strings or headers. Only a route template, method, status, duration and safe
identifiers are emitted to the structured JSON log.
"""

from __future__ import annotations

import json
import secrets
import time
import traceback
from contextvars import ContextVar

from starlette.responses import JSONResponse

from ..diagnostics import redact_text
from ..providers import SUPPORTED_PROVIDERS
from ..services.observability import log_structured

_http_context: ContextVar[dict | None] = ContextVar("soundpush_http_context", default=None)

_STATUS_CODES = {
    500: "internal_error",
    502: "provider_unavailable",
    503: "service_unavailable",
    504: "gateway_timeout",
}


def current_http_context() -> dict:
    return _http_context.get() or {}


def current_request_id() -> str | None:
    return current_http_context().get("request_id")


def _route_of(ctx: dict) -> str:
    scope = ctx.get("scope") or {}
    route = scope.get("route")
    path = getattr(route, "path", None)
    if path:
        return str(path)
    raw = str(scope.get("path") or "")
    # Avoid persisting path-parameter values in the fallback when possible.
    return redact_text(raw)[:256]


def _context_user(ctx: dict) -> tuple[str | None, str | None]:
    scope = ctx.get("scope") or {}
    state = scope.get("state") or {}
    user = state.get("user") if isinstance(state, dict) else None
    user_id = user.get("id") if isinstance(user, dict) else None
    login = user.get("username") if isinstance(user, dict) else None
    if not user_id:
        try:
            from .workspaces import current_workspace

            ws = current_workspace()
            if ws is not None:
                user_id = getattr(ws, "user_id", None)
                login = login or getattr(ws, "user_login", None)
        except Exception:
            pass
    return user_id, login


def _provider_from_scope(scope: dict) -> str | None:
    params = scope.get("path_params") or {}
    for key in ("provider", "service"):
        value = params.get(key)
        if isinstance(value, str) and value in SUPPORTED_PROVIDERS:
            return value
    for value in params.values():
        if isinstance(value, str) and value in SUPPORTED_PROVIDERS:
            return value
    return None


def record_failure(
    *,
    error_code: str,
    message: str,
    detail: str | None = None,
    error_type: str = "",
    level: str = "error",
    provider: str | None = None,
    profile_id: str | None = None,
    status_code: int | None = None,
    metadata=None,
    error_id: str | None = None,
    store: bool = True,
    dedupe_seconds: float = 0,
    **log_fields,
) -> dict:
    """Record one classified failure in the current request context.

    Returns the stored event (or a minimal ``{"error_id": ...}`` dict when no
    journal is attached). Never raises: observability must not break handlers.
    """
    ctx = current_http_context()
    observability = ctx.get("observability")
    request_id = ctx.get("request_id")
    route = _route_of(ctx) if ctx else None
    method = ctx.get("method")
    user_id, user_login = _context_user(ctx) if ctx else (None, None)
    event_id = error_id or secrets.token_hex(6)
    clean_message = redact_text(str(message or ""))[:4000]
    meta = dict(metadata) if isinstance(metadata, dict) else {}
    if request_id and "request_id" not in meta:
        meta["request_id"] = request_id
    if store and observability is not None:
        try:
            return observability.record(
                error_code=error_code,
                message=clean_message,
                detail=detail,
                error_type=error_type,
                level=level,
                error_id=event_id,
                provider=provider,
                profile_id=profile_id,
                user_id=user_id,
                user_login=user_login,
                route=route,
                method=method,
                status_code=status_code,
                metadata=meta,
                dedupe_seconds=dedupe_seconds,
                log=False,
                **log_fields,
            )
        except Exception:
            pass
    try:
        log_structured(
            level, "request_error", logger_name="soundpush.errors",
            message=clean_message, detail=detail, error_id=event_id,
            error_type=error_type or None, error_code=error_code,
            request_id=request_id, user_id=user_id, profile_id=profile_id,
            provider=provider, route=route, method=method,
            status_code=status_code, **log_fields,
        )
    except Exception:
        pass
    return {"error_id": event_id, "error_code": error_code, "message": clean_message}


class RequestContext:
    """ASGI middleware for request ids, durations, 5xx error ids and JSON logs."""

    def __init__(self, app, observability=None):
        self.app = app
        self.observability = observability

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        state = scope.setdefault("state", {})
        request_id = state.get("request_id") or secrets.token_hex(12)
        state["request_id"] = request_id
        method = scope.get("method")
        ctx = {
            "observability": self.observability,
            "request_id": request_id,
            "method": method,
            "route": None,
            "scope": scope,
        }
        token = _http_context.set(ctx)
        started = time.perf_counter()
        status_code = None
        created_error_id = None
        existing_error_id = None
        recorded = False
        body_chunks: list[bytes] = []
        parsed_payload = None

        async def wrapped_send(message):
            nonlocal status_code, created_error_id, existing_error_id, parsed_payload
            message_type = message["type"]
            if message_type == "http.response.start":
                status_code = int(message["status"])
                headers = list(message.get("headers") or [])
                for key, value in headers:
                    if key.lower() == b"x-error-id":
                        existing_error_id = value.decode("latin-1").strip() or None
                        break
                if status_code >= 500 and not existing_error_id:
                    created_error_id = secrets.token_hex(6)
                    state["error_id"] = created_error_id
                    headers.append((b"x-error-id", created_error_id.encode("ascii")))
                    message = {**message, "headers": headers}
                elif existing_error_id:
                    state["error_id"] = existing_error_id
                await send(message)
                return
            if message_type == "http.response.body":
                body = message.get("body") or b""
                more_body = bool(message.get("more_body", False))
                if created_error_id:
                    if body:
                        body_chunks.append(body)
                    if not more_body:
                        raw = b"".join(body_chunks)
                        try:
                            payload = json.loads(raw.decode("utf-8"))
                        except (UnicodeDecodeError, ValueError):
                            payload = None
                        if isinstance(payload, dict):
                            parsed_payload = payload
                            if not payload.get("error_id"):
                                payload["error_id"] = created_error_id
                            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                            headers = [
                                (key, value) for key, value in (message.get("headers") or [])
                                if key.lower() != b"content-length"
                            ]
                            headers.append((b"content-length", str(len(raw)).encode("ascii")))
                            message = {**message, "body": raw, "headers": headers}
                        elif raw != body:
                            message = {**message, "body": raw}
                await send(message)
                return
            await send(message)

        try:
            await self.app(scope, receive, wrapped_send)
        except Exception as exc:
            if status_code is None:
                created_error_id = secrets.token_hex(6)
                state["error_id"] = created_error_id
                route = _route_of(ctx)
                user_id, user_login = _context_user(ctx)
                provider = _provider_from_scope(scope)
                detail = redact_text(traceback.format_exc())
                message = redact_text(str(exc)) or type(exc).__name__
                if self.observability is not None:
                    try:
                        meta = {"request_id": request_id, "exception": type(exc).__name__}
                        self.observability.record(
                            level="error",
                            error_type=type(exc).__name__,
                            error_code="unhandled_exception",
                            message=message,
                            detail=detail,
                            error_id=created_error_id,
                            provider=provider,
                            user_id=user_id,
                            user_login=user_login,
                            route=route,
                            method=method,
                            status_code=500,
                            metadata=meta,
                        )
                        recorded = True
                    except Exception:
                        pass
                response = JSONResponse(
                    {"detail": "Internal server error", "error_id": created_error_id},
                    status_code=500,
                    headers={"X-Error-Id": created_error_id},
                )
                try:
                    await response(scope, receive, wrapped_send)
                except Exception:
                    pass
            else:
                try:
                    log_structured(
                        "error", "request_stream_error", logger_name="soundpush.request",
                        message=redact_text(str(exc)) or type(exc).__name__,
                        request_id=request_id, route=_route_of(ctx), method=method,
                        status_code=status_code, error_type=type(exc).__name__,
                    )
                except Exception:
                    pass
        finally:
            route = _route_of(ctx)
            ctx["route"] = route
            user_id, _user_login = _context_user(ctx)
            provider = _provider_from_scope(scope)
            error_id = created_error_id or existing_error_id or state.get("error_id")
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            if created_error_id and not recorded and self.observability is not None:
                payload = parsed_payload if isinstance(parsed_payload, dict) else {}
                detail = payload.get("detail") if isinstance(payload.get("detail"), str) else None
                message = detail or f"HTTP {status_code} on {method} {route}"
                code = payload.get("error_code") or _STATUS_CODES.get(status_code or 500, "http_error")
                try:
                    self.observability.record(
                        level="error",
                        error_type="http_error",
                        error_code=str(code),
                        message=message,
                        detail=detail,
                        error_id=created_error_id,
                        provider=provider,
                        user_id=user_id,
                        route=route,
                        method=method,
                        status_code=status_code,
                        metadata={"request_id": request_id},
                    )
                except Exception:
                    pass
            level = "error" if (status_code or 0) >= 500 else (
                "warning" if (status_code or 0) >= 400 else "info"
            )
            try:
                log_structured(
                    level, "http_request", logger_name="soundpush.request",
                    message=f"{method} {route} -> {status_code}",
                    request_id=request_id,
                    error_id=error_id,
                    user_id=user_id,
                    provider=provider,
                    route=route,
                    method=method,
                    status_code=status_code,
                    duration_ms=duration_ms,
                )
            except Exception:
                pass
            _http_context.reset(token)
