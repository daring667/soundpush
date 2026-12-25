"""Account-profile wizard endpoints.

Provider ids describe connector types; profile ids describe selectable signed-in
accounts. Legacy provider-id routes remain aliases for each provider's default
profile so existing clients and OAuth callbacks keep working.
"""

import html
import logging
import os
import re
import secrets
import time
from dataclasses import asdict, replace
from urllib.parse import urlsplit, urlunsplit

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from ...engine.logs import Event
from ...engine.targets import is_peer, target_class
from ...engine.targets import supports_playlists as targets_supports_playlists
from ...services.accounts import CONNECTORS
from ...services.accounts.base import FULL_PEER_CAPABILITIES, ConnStatus, ConnectorError, DeviceCode
from ...services.account_profiles import ProfileLabelConflict
from ...diagnostics import redact_text
from ...soundcloud_web import BROWSER_VERIFICATION_MESSAGE
from ..connection_attempts import COOKIE, TTL, PollTooSoon, with_query
from ..profile_auth import COOKIE as OWNER_COOKIE
from ..qr import qr_svg
from ..request_context import record_failure

router = APIRouter()
logger = logging.getLogger(__name__)

_NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
_ERROR_STATUS = {
    "config_missing": 503,
    "config_invalid": 422,
    "access_denied": 403,
    "expired_token": 410,
    "attempt_expired": 410,
    "provider_verification_required": 409,
    "rate_limited": 429,
    "provider_unavailable": 502,
    "internal": 500,
}
# Deployment-configured OAuth applications are not user-editable wizard inputs;
# the server environment is their source of truth.
_SERVER_MANAGED_FIELDS = {
    "ytmusic": {"YTMUSIC_OAUTH_CLIENT_ID", "YTMUSIC_OAUTH_CLIENT_SECRET"},
    "soundcloud": {"SOUNDCLOUD_CLIENT_ID", "SOUNDCLOUD_CLIENT_SECRET"},
    "spotify": {"SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET"},
}
_UNSET = object()

_CAPABILITY_KEYS = ("library_read", "library_write", "public_playlist_read",
                    "favorites_write")


def _profile(request: Request, identity: str):
    profile = request.app.state.account_profiles.resolve(identity)
    if profile is None:
        raise HTTPException(status_code=404, detail="account profile not found")
    return profile


def _owner_session(request: Request) -> str | None:
    return request.cookies.get(OWNER_COOKIE, "") if request.app.state.profile_auth.enabled else None


def _conn(request: Request, identity: str):
    profile = _profile(request, identity)
    profiles = request.app.state.account_profiles
    store = profiles.settings_for(profile.id)
    # Spotify chooses its auth flow during construction. Build every connector
    # under the selected profile so no constructor can inherit another
    # account's process environment.
    with profiles.activate(profile.id):
        return CONNECTORS[profile.provider](store)


def _preserves_order(provider):
    cls = target_class(provider)
    return cls is not None and callable(getattr(cls, "replay_chronology", None))


def _public_playlists(provider):
    """Whether create() can publish a playlist. Call it under the profile's
    activation: Spotify and Deezer decide it by the account's backend."""
    cls = target_class(provider)
    return cls is not None and cls.creates_public_playlists()


def _editable_details(provider):
    """Existing-playlist fields the account can edit, under its activation."""
    cls = target_class(provider)
    return sorted(cls.editable_details()) if cls is not None else []


def _capabilities(provider, status):
    """Current operations the connected credentials can perform.

    Most peer connectors grant the target's full read/write contract. A
    connector can narrow that set in ConnStatus when the credentials are valid
    for only part of the provider, as with Apple's catalog-only accounts.
    """

    granted = set()
    if status.state == "connected":
        if status.capabilities is not None:
            granted = set(status.capabilities)
        elif is_peer(provider):
            granted = set(FULL_PEER_CAPABILITIES)
        else:
            # Browse-only connectors still expose their own playlist directory,
            # but cannot participate in track-level syncs or transfers.
            granted = {"library_read"}
    return {key: key in granted for key in _CAPABILITY_KEYS}


def _supports_playlists(provider):
    """Whether the provider supports playlist writes. Last.fm remains usable
    as a history source and a Loved Tracks destination without this capability.
    """
    return targets_supports_playlists(provider)


def _source_capable(provider):
    """Whether the provider can supply tracks to a sync. Ask it under the
    account's activated profile.

    True for a target with playlists, and for Last.fm, which declares that it
    never has playlists but still supplies read-only collections. A target
    whose playlist support depends on the account (Jellyfin without a User
    ID) cannot read tracks until that account is completed.
    """
    cls = target_class(provider)
    return cls is not None and cls.supports_playlist_library and (
        targets_supports_playlists(provider) or cls.supports_playlists is False
    )


def _status_values(provider, status):
    values = {
        "state": status.state,
        "detail": redact_text(status.detail),
        "capabilities": _capabilities(provider, status),
    }
    if status.error_code:
        values["error_code"] = status.error_code
    if status.error_id:
        values["error_id"] = status.error_id
    return values


_EXPECTED_CONNECTION_CODES = {"attempt_expired", "rate_limited", "config_invalid"}


def _status_with_error_id(provider, status, *, profile_id=None):
    """Attach a searchable error id to a failed connector status."""
    if status.state not in {"error", "expired"}:
        return status
    code = status.error_code or ("expired_token" if status.state == "expired" else "internal")
    detail = redact_text(status.detail)
    error_id = status.error_id
    recorded = record_failure(
        error_code=code,
        message=detail,
        detail=detail,
        error_type="connector_status",
        level="warning" if code in {"access_denied", "provider_verification_required"} else "error",
        provider=provider,
        profile_id=profile_id,
        status_code=_ERROR_STATUS.get(code, 500),
        error_id=error_id,
        metadata={"state": status.state},
        dedupe_seconds=0 if error_id else 300,
        store=error_id is not None or code not in _EXPECTED_CONNECTION_CODES,
    )
    error_id = (recorded or {}).get("error_id") or error_id or secrets.token_hex(6)
    return replace(status, error_code=code, error_id=error_id, detail=detail)


def _error_response(code, message, *, status_code=None, retry_after=None, error_id=None, extra=None,
                    provider=None, profile_id=None):
    error_id = error_id or secrets.token_hex(6)
    clean = redact_text(str(message or ""))
    resolved_status = status_code if status_code is not None else _ERROR_STATUS.get(code, 400)
    record_failure(
        error_code=code,
        message=clean,
        detail=clean,
        error_type="connection_error",
        level="warning" if resolved_status < 500 else "error",
        provider=provider,
        profile_id=profile_id,
        status_code=resolved_status,
        error_id=error_id,
        store=code not in _EXPECTED_CONNECTION_CODES,
    )
    headers = dict(_NO_STORE)
    headers["X-Error-Id"] = error_id
    if retry_after is not None:
        headers["Retry-After"] = str(max(1, int(retry_after)))
    payload = {
        "detail": clean,
        "error_code": code,
        "error_detail": clean,
        "error_id": error_id,
    }
    if extra:
        payload.update(extra)
    return JSONResponse(payload, status_code=resolved_status, headers=headers)


def _failure_from_exception(exc, *, default_code="internal", provider=None, profile_id=None):
    code = getattr(exc, "error_code", None)
    if not code:
        import requests

        if isinstance(exc, requests.RequestException):
            code = "provider_unavailable"
        elif isinstance(exc, ValueError):
            code = "config_invalid"
        else:
            code = default_code
    detail = str(exc)
    if code == "internal" and not detail:
        detail = f"Unexpected connection error ({type(exc).__name__})"
    return _error_response(code, detail, provider=provider, profile_id=profile_id)


def _publish_connection(request, profile, view, event):
    """Notify same-user tabs (SSE) about a connection state transition."""
    data = {
        "event": event,
        "attempt_id": view.get("attempt_id"),
        "profile_id": profile.id,
        "provider": profile.provider,
        "kind": view.get("kind"),
        "state": view.get("state"),
        "expires_at": view.get("expires_at"),
        "remaining_seconds": view.get("remaining_seconds"),
    }
    for key in ("user_code", "verification_url", "error_code", "error_detail", "error_id", "detail"):
        value = view.get(key)
        if value is not None:
            data[key] = redact_text(value) if isinstance(value, str) else value
    connector = CONNECTORS.get(profile.provider)
    name = connector.name if connector else profile.provider
    message = f"{name}: connection {view.get('state')}"
    try:
        request.app.state.bus.publish(
            Event(time.time(), "account_connection", "account", message, data)
        )
    except Exception:
        # Event delivery is best-effort; it must never break a connection call.
        pass


def _publish_attempt(request, profile, nonce, event):
    try:
        view = request.app.state.connection_attempts.get_status(
            nonce, profile=profile.id, owner_session=_owner_session(request)
        )
    except Exception:
        return
    _publish_connection(request, profile, view, event)


def _attempt_view(request, profile, nonce, *, owner_session, browser=None):
    view = request.app.state.connection_attempts.get_status(
        nonce, profile=profile.id, owner_session=owner_session, browser=browser
    )
    if isinstance(view.get("capabilities"), list):
        view["capabilities"] = _capabilities(
            profile.provider,
            ConnStatus("connected", capabilities=frozenset(view["capabilities"])),
        )
    return view


def _attempt_to_conn_status(profile, view):
    state = view.get("state")
    payload_detail = view.get("detail") or ""
    if state == "connected":
        caps = view.get("capabilities")
        status = ConnStatus(
            "connected", payload_detail or "authorized",
            frozenset(caps) if isinstance(caps, (list, tuple, set, frozenset)) else None,
        )
    elif state == "failed":
        status = ConnStatus(
            "error", view.get("error_detail") or payload_detail or "Connection failed.",
            error_code=view.get("error_code"), error_id=view.get("error_id"),
        )
    elif state == "expired":
        status = ConnStatus(
            "expired", view.get("error_detail") or "The connection attempt expired. Start again.",
            error_code=view.get("error_code") or "attempt_expired", error_id=view.get("error_id"),
        )
    elif state == "cancelled":
        status = ConnStatus(
            "error", view.get("error_detail") or "The connection attempt was cancelled.",
            error_code=view.get("error_code") or "attempt_expired", error_id=view.get("error_id"),
        )
    else:
        status = ConnStatus("unconfigured", "waiting for authorization")
    return _status_with_error_id(profile.provider, status, profile_id=profile.id)


def _attempt_status_values(profile, view):
    status = _attempt_to_conn_status(profile, view)
    values = _status_values(profile.provider, status)
    state = view.get("state")
    values.update({
        "attempt_id": view.get("attempt_id"),
        "attempt_state": state,
        "expires_at": view.get("expires_at"),
        "remaining_seconds": view.get("remaining_seconds"),
    })
    return values


def _redirect_uri(request: Request, account_id: str) -> str:
    configured = (
        request.app.state.settings.get("SOUNDPUSH_PUBLIC_URL")
        or os.getenv("SOUNDPUSH_PUBLIC_URL")
        or ""
    )
    base = str(configured).strip() or str(request.base_url)

    if configured:
        parts = urlsplit(base)
        try:
            parts.port
        except ValueError as exc:
            raise HTTPException(
                status_code=500,
                detail=f"invalid SOUNDPUSH_PUBLIC_URL ({exc})",
            ) from exc
        if (
            parts.scheme.lower() not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
        ):
            raise HTTPException(
                status_code=500,
                detail=(
                    "SOUNDPUSH_PUBLIC_URL must be an absolute http(s) URL "
                    "without credentials, a query, or a fragment"
                ),
            )
        base = urlunsplit((parts.scheme.lower(), parts.netloc, parts.path.rstrip("/"), "", ""))

    base = re.sub(r"://localhost(?=[:/]|$)", "://127.0.0.1", base.rstrip("/"), count=1)
    return base + f"/oauth/{account_id}/callback"


def _status_payload(request, profile, connection=_UNSET):
    profiles = request.app.state.account_profiles
    connector = _conn(request, profile.id)
    store = profiles.settings_for(profile.id)
    with profiles.activate(profile.id):
        status = _status_with_error_id(profile.provider, connector.status(), profile_id=profile.id)
        status_values = _status_values(profile.provider, status)
        supports_playlists = _supports_playlists(profile.provider)
        source_capable = _source_capable(profile.provider)
        playlist_browser = getattr(connector, "playlist_browser", None)
        if playlist_browser:
            source_capable = status_values["capabilities"]["library_read"]
        transferable = is_peer(profile.provider)
        public_playlists = _public_playlists(profile.provider)
        editable_details = _editable_details(profile.provider)
        authorization_pending = connector.authorization_pending
        fields = []
        hidden = _SERVER_MANAGED_FIELDS.get(profile.provider, set())
        for field in connector.setup_fields:
            if field.key in hidden:
                continue
            data = asdict(field)
            current = store.get(field.key) or ""
            data["value"] = "" if field.secret else current
            data["configured"] = bool(current)
            fields.append(data)
    provider_name = connector.name
    browser_metadata = {}
    if profile.provider == "soundcloud":
        browser_metadata = connector.browser_session_metadata
        if (connector.browser_active and status.state == "connected"
                and request.app.state.activity_history.verification_needed(
                    profile.id, browser_metadata.get("browser_session_updated_at"),
                )):
            browser_metadata["browser_verification_warning"] = BROWSER_VERIFICATION_MESSAGE
    hidden = _SERVER_MANAGED_FIELDS.get(profile.provider, set())
    server_configured = any(store.get(key) for key in hidden)
    visible = profile.show_in_accounts
    if visible is None:
        visible = (not profile.is_default or profile.label != provider_name or status.state != "unconfigured"
                   or authorization_pending or server_configured
                   or any(field["configured"] for field in fields))
    if connection is _UNSET:
        try:
            summary = request.app.state.connection_attempts.summary_for_profiles([profile.id])
        except Exception:
            summary = {}
        connection = summary.get(profile.id)
    return {
        "id": profile.id,
        "provider": profile.provider,
        "provider_name": provider_name,
        "label": profile.label,
        "name": profiles.display_name(profile.id, provider_name),
        "is_default": profile.is_default,
        "removable": not profile.is_default,
        "show_in_accounts": visible,
        "auth_kind": connector.setup_auth_kind,
        "fields": fields,
        **status_values,
        "transferable": transferable,
        "supports_playlists": supports_playlists,
        "source_capable": source_capable,
        "supports_favorites": bool(target_class(profile.provider) and target_class(profile.provider).supports_favorites),
        "preserves_order": _preserves_order(profile.provider),
        "public_playlists": public_playlists,
        "editable_details": editable_details,
        "callback_url": _callback_url(request, profile, connector),
        "authorization_pending": authorization_pending,
        "connection": connection,
        **({"needs_reauth": True} if status.state == "expired" else {}),
        **({"browser_mode": connector.browser_active} if profile.provider in {"soundcloud", "lastfm", "qqmusic"} else {}),
        **browser_metadata,
        **({"playlist_browser": playlist_browser} if playlist_browser else {}),
    }


def _same_public_origin(callback, frontend):
    """Whether the browser-facing UI origin matches the OAuth callback origin.

    A TLS-terminating proxy (Tailscale Funnel, nginx, ...) may forward plain
    HTTP to uvicorn, so ``request.base_url`` can report ``http`` for a browser
    that connected over HTTPS. Compare host and port instead, treating an
    omitted Host port as the public default port.
    """
    if (callback.hostname or "").lower() != (frontend.hostname or "").lower():
        return False
    callback_port = callback.port or (443 if callback.scheme == "https" else 80)
    if frontend.port is not None:
        return frontend.port == callback_port
    return callback_port in {80, 443}


def _callback_id(profile):
    # SoundCloud and Spotify register one redirect URI per application. The
    # signed-in profile is selected by the OAuth state and verified by the
    # connection attempt and the connector.
    return profile.provider if profile.is_default or profile.provider in {"soundcloud", "spotify"} else profile.id


def _callback_url(request, profile, connector):
    """Where the provider must redirect back to, for a connector whose provider
    asks for the callback while the API application is being registered (as
    Last.fm does). Reported by the server because the path rule and the
    public-URL handling live here, so the browser never restates them.

    Best-effort: a misconfigured SOUNDPUSH_PUBLIC_URL must not take down the
    whole accounts list, so the field is simply absent.
    """
    if connector.setup_auth_kind != "oauth_redirect":
        return None
    try:
        return _redirect_uri(request, _callback_id(profile))
    except HTTPException:
        return None


@router.get("/api/accounts")
def list_accounts(request: Request):
    profiles = request.app.state.account_profiles
    rows = profiles.list()
    try:
        summary = request.app.state.connection_attempts.summary_for_profiles(
            [profile.id for profile in rows]
        )
    except Exception:
        summary = {}
    return [
        _status_payload(request, profile, connection=summary.get(profile.id))
        for profile in rows
    ]


@router.post("/api/accounts")
def add_account(request: Request, body: dict = Body(...)):
    profiles = request.app.state.account_profiles
    provider, label = str(body.get("provider") or ""), body.get("label")
    try:
        default = profiles.resolve(provider)
        if body.get("reuse_default") is True and default and default.is_default and default.provider == provider:
            with profiles.activate(default.id):
                default = profiles.get(default.id)
                if not _status_payload(request, default)["show_in_accounts"]:
                    return _status_payload(request, profiles.set_accounts_visibility(default, True, label=label))
        profile = profiles.create(provider, label)
    except ProfileLabelConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _status_payload(request, profile)


@router.patch("/api/accounts/{account_id}")
def rename_account(account_id: str, request: Request, body: dict = Body(...)):
    try:
        profile = request.app.state.account_profiles.rename(account_id, body.get("label"))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="account profile not found") from exc
    except ProfileLabelConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _status_payload(request, profile)


@router.post("/api/accounts/{account_id}/config")
def save_config(account_id: str, request: Request, values: dict = Body(...)):
    profile = _profile(request, account_id)
    allowed = {field.key for field in CONNECTORS[profile.provider].config_fields}
    if profile.provider == "spotify":
        allowed.add("SPOTIFY_AUTH_MODE")
    if set(values) - allowed or any(not isinstance(value, str) for value in values.values()):
        raise HTTPException(status_code=422, detail="Only this provider's connection fields can be updated.")
    if "SPOTIFY_AUTH_MODE" in values and values["SPOTIFY_AUTH_MODE"] not in {"oauth", "cookie"}:
        raise HTTPException(status_code=422, detail="Unsupported Spotify authentication mode.")
    request.app.state.connection_attempts.invalidate(profile.id)
    profiles = request.app.state.account_profiles
    with profiles.activate(profile.id):
        try:
            values = _conn(request, profile.id).normalize_config(values)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        profiles.settings_for(profile.id).save(values)
    return {"ok": True}


@router.post("/api/accounts/{account_id}/connect")
def connect(account_id: str, request: Request, body: dict | None = Body(default=None)):
    profile = _profile(request, account_id)
    attempts = request.app.state.connection_attempts
    attempts.invalidate(profile.id)
    profiles = request.app.state.account_profiles
    connector = _conn(request, profile.id)
    owner_session = _owner_session(request)
    with profiles.activate(profile.id):
        # These wizards can submit a direct connection over an older OAuth setup.
        if profile.provider in {"lastfm", "anghami"} and body is not None:
            status = _status_with_error_id(profile.provider, connector.submit(body), profile_id=profile.id)
            return {"kind": "token_paste", **_status_values(profile.provider, status)}
        if connector.auth_kind == "oauth_redirect":
            # Deterministic defaults keep the provider callback registered by
            # existing installations even when the new UI addresses them by
            # profile id. SoundCloud uses its shared registered callback path.
            uri = _redirect_uri(request, _callback_id(profile))
            callback = urlsplit(uri)
            frontend = urlsplit(str(request.base_url))
            if owner_session is not None and not _same_public_origin(callback, frontend):
                raise HTTPException(
                    status_code=400,
                    detail=f"Open SoundPush at {callback.scheme}://{callback.netloc} and sign in there before connecting this account.",
                )
            nonce = attempts.begin(
                profile.id, "redirect", include_profile=profile.provider in {"soundcloud", "spotify"},
                provider=profile.provider, redirect_uri=uri, owner_session=owner_session,
                state="pending",
            )
            try:
                if profile.provider == "soundcloud":
                    url = connector.begin_redirect(uri, state=nonce)
                elif profile.provider == "lastfm":
                    url = connector.begin_redirect(with_query(uri, state=nonce))
                elif connector.redirect_pkce:
                    verifier = secrets.token_urlsafe(48)
                    url = with_query(connector.begin_redirect(uri, code_verifier=verifier), state=nonce)
                    attempts.configure(nonce, code_verifier=verifier)
                else:
                    url = with_query(connector.begin_redirect(uri), state=nonce)
                attempts.configure(nonce, url=url, state="awaiting_user")
            except Exception as exc:
                code = getattr(exc, "error_code", None)
                if not code:
                    code = ("config_missing" if isinstance(exc, RuntimeError)
                            else "config_invalid" if isinstance(exc, ValueError)
                            else "internal")
                error_id = secrets.token_hex(6)
                clean = redact_text(str(exc))
                try:
                    attempts.finish(
                        nonce, "failed", error_code=code, error_detail=clean, error_id=error_id
                    )
                except Exception:
                    pass
                _publish_attempt(request, profile, nonce, "failed")
                return _error_response(
                    code, str(exc), error_id=error_id,
                    provider=profile.provider, profile_id=profile.id,
                )
            view = _attempt_view(request, profile, nonce, owner_session=owner_session)
            _publish_connection(request, profile, view, "awaiting_user")
            # The start bridge sets the browser cookie on the callback origin,
            # including when localhost UI callbacks use 127.0.0.1.
            start_uri = uri.rsplit("/callback", 1)[0] + "/start"
            return JSONResponse({
                "kind": "redirect",
                "url": with_query(start_uri, attempt=nonce),
                "redirect_uri": uri,
                "attempt_id": nonce,
                "state": "awaiting_user",
                "expires_at": view.get("expires_at"),
                "remaining_seconds": view.get("remaining_seconds"),
            }, headers=_NO_STORE)
        if connector.auth_kind == "oauth_device":
            try:
                code = connector.begin_device()
            except Exception as exc:
                return _failure_from_exception(
                    exc, provider=profile.provider, profile_id=profile.id
                )
            browser = request.cookies.get(COOKIE) or secrets.token_urlsafe(32)
            nonce = attempts.begin(
                profile.id, "device", provider=profile.provider, state="awaiting_user",
                browser=browser, owner_session=owner_session, **asdict(code),
            )
            view = _attempt_view(request, profile, nonce, owner_session=owner_session, browser=browser)
            _publish_connection(request, profile, view, "awaiting_user")
            response = JSONResponse({
                "kind": "device",
                **asdict(code),
                "attempt_id": nonce,
                "state": "awaiting_user",
                "expires_at": view.get("expires_at"),
                "remaining_seconds": view.get("remaining_seconds"),
                "qr_svg": qr_svg(code.verification_url),
            }, headers=_NO_STORE)
            _browser_cookie(response, browser, request.url.scheme == "https")
            return response
        status = connector.submit(body or {})
    status = _status_with_error_id(profile.provider, status, profile_id=profile.id)
    return {"kind": connector.auth_kind, **_status_values(profile.provider, status)}


def _browser_cookie(response, browser, secure):
    response.set_cookie(COOKIE, browser, max_age=TTL, httponly=True,
                        secure=secure, samesite="lax", path="/")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"


def _redirect_profile(request: Request, account_id: str, state: str):
    if account_id in {"soundcloud", "spotify"}:
        profile_id, _, _ = state.partition(".")
        candidate = request.app.state.account_profiles.get(profile_id)
        if candidate is not None and candidate.provider == account_id:
            return candidate
    return _profile(request, account_id)


def _attempt_error_code(message):
    low = str(message or "").lower()
    if "different" in low or "belongs to another" in low:
        return "access_denied"
    return "attempt_expired"


_OAUTH_STATUS_MESSAGES = {
    "access_denied": "Доступ не предоставлен. Если приложение работает в тестовом режиме, добавьте аккаунт в список тестовых пользователей и попробуйте снова.",
    "attempt_expired": "Попытка подключения истекла. Вернитесь в SoundPush и начните подключение заново.",
    "expired_token": "Провайдер отклонил авторизацию. Попробуйте подключить аккаунт ещё раз.",
    "config_missing": "Приложение провайдера не настроено на сервере. Обратитесь к администратору SoundPush.",
    "config_invalid": "Серверные ключи приложения отклонены провайдером. Обратитесь к администратору SoundPush.",
    "rate_limited": "Слишком много попыток. Подождите немного и попробуйте снова.",
    "provider_unavailable": "Сервис временно недоступен. Попробуйте ещё раз через минуту.",
    "internal": "Внутренняя ошибка SoundPush. Попробуйте ещё раз; если повторится — передайте код ошибки администратору.",
}

_OAUTH_STATUS_ICONS = {
    "success": '<svg viewBox="0 0 24 24" width="34" height="34" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6 9 17l-5-5"/></svg>',
    "error": '<svg viewBox="0 0 24 24" width="34" height="34" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 8v5"/><path d="M12 16.4h.01"/></svg>',
    "pending": '<svg viewBox="0 0 24 24" width="34" height="34" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.2 2"/></svg>',
}

_OAUTH_STATUS_CSS = """
:root { color-scheme: dark; }
* { box-sizing: border-box; }
body {
  margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 24px;
  background: radial-gradient(circle at 50% 0, #1b2434 0, #0b0e14 58%);
  color: #f2f4f8;
  font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
}
.card {
  width: min(440px, 100%); padding: 36px 30px 30px; text-align: center;
  background: rgba(20, 24, 33, .94); border: 1px solid #293041; border-radius: 24px;
  box-shadow: 0 24px 70px rgba(0, 0, 0, .45);
}
.badge {
  width: 72px; height: 72px; margin: 0 auto 20px; border-radius: 50%;
  display: grid; place-items: center;
}
.success .badge { background: #123322; color: #1ed760; box-shadow: 0 0 0 8px rgba(30, 215, 96, .08); }
.error .badge { background: #3a1a1c; color: #ff6b6b; box-shadow: 0 0 0 8px rgba(255, 107, 107, .08); }
.pending .badge { background: #1b2a44; color: #7fb3ff; box-shadow: 0 0 0 8px rgba(127, 179, 255, .08); }
.eyebrow {
  margin: 0 0 10px; font-size: 12px; font-weight: 700; letter-spacing: .14em;
  text-transform: uppercase; color: #8d97ab;
}
h1 { margin: 0 0 10px; font-size: 22px; line-height: 1.3; }
.message { margin: 0 0 24px; font-size: 14px; line-height: 1.55; color: #b8c0d0; }
.btn {
  display: inline-flex; align-items: center; justify-content: center; min-height: 44px;
  padding: 0 20px; border-radius: 12px; background: #f2f4f8; color: #11151f;
  font-size: 14px; font-weight: 650; text-decoration: none; transition: opacity .15s;
}
.btn:hover { opacity: .88; }
details {
  margin-top: 20px; padding-top: 16px; border-top: 1px solid #293041;
  text-align: left; font-size: 12px; color: #8d97ab;
}
summary { cursor: pointer; }
dl { margin: 12px 0 0; display: grid; gap: 8px; }
dt { font-size: 11px; color: #7c869b; }
dd {
  margin: 2px 0 0; color: #c5cddd; word-break: break-word;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11px; line-height: 1.5;
}
@media (prefers-reduced-motion: reduce) { .btn { transition: none; } }
"""

_OAUTH_STATUS_SCRIPT = r"""
(function () {
  var body = document.body;
  var state = body.getAttribute("data-state");
  var link = document.getElementById("status-continue");
  var target = (link && link.getAttribute("href")) || "../../accounts";

  function inPopup() {
    return Boolean(window.opener && !window.opener.closed);
  }

  function returnToApp() {
    if (inPopup()) {
      try {
        window.opener.postMessage({ type: "soundpush:oauth", state: state }, window.location.origin);
      } catch (error) {}
      window.close();
      window.setTimeout(function () {
        if (!window.closed) window.location.replace(target);
      }, 350);
      return;
    }
    window.location.replace(target);
  }

  if (state === "connected") {
    window.setTimeout(returnToApp, 1100);
  }

  if (link) {
    link.addEventListener("click", function (event) {
      if (inPopup()) {
        event.preventDefault();
        returnToApp();
      }
    });
  }
})();
"""


def _status_page(profile, status, *, status_code=200):
    connector = CONNECTORS.get(profile.provider)
    provider_name = connector.name if connector else profile.provider
    name = provider_name if profile.label == provider_name else f"{provider_name} · {profile.label}"
    detail = redact_text(status.detail or "")
    error_code = getattr(status, "error_code", None)
    error_id = getattr(status, "error_id", None)
    connected = status.state == "connected"
    pending = status.state == "unconfigured"

    if connected:
        tone = "success"
        heading = f"Аккаунт {name} подключён"
        message = "Вход подтверждён. Возвращаем вас в SoundPush — эта вкладка закроется автоматически."
    elif pending:
        tone = "pending"
        heading = f"Подтверждение {name}"
        message = "Вход ещё не завершён. Вернитесь в SoundPush и дождитесь окончания подключения."
    else:
        tone = "error"
        heading = (f"Подключение {name} истекло" if status.state == "expired"
                   else f"Не удалось подключить {name}")
        message = _OAUTH_STATUS_MESSAGES.get(
            error_code or "",
            "Провайдер не завершил подключение. Вернитесь в SoundPush и попробуйте снова.",
        )

    rows = []
    if not connected:
        if detail:
            rows.append(("Описание", detail))
        if error_code:
            rows.append(("Код ошибки", str(error_code)))
        if error_id:
            rows.append(("ID ошибки", str(error_id)))
    details_html = ""
    if rows:
        items = "".join(
            f"<dt>{html.escape(label)}</dt><dd>{html.escape(value)}</dd>" for label, value in rows
        )
        details_html = (
            "<details><summary>Подробности для поддержки</summary>"
            f"<dl>{items}</dl></details>"
        )

    page = (
        "<!doctype html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{html.escape(heading)} · SoundPush</title>"
        f"<style>{_OAUTH_STATUS_CSS}</style></head>"
        f"<body class=\"{tone}\" data-state=\"{html.escape(status.state)}\">"
        "<main class=\"card\">"
        f"<div class=\"badge\">{_OAUTH_STATUS_ICONS[tone]}</div>"
        "<p class=\"eyebrow\">SoundPush</p>"
        f"<h1>{html.escape(heading)}</h1>"
        f"<p class=\"message\">{html.escape(message)}</p>"
        f"<a class=\"btn\" id=\"status-continue\" href=\"../../accounts\">"
        f"{'Открыть SoundPush' if connected else 'Вернуться в SoundPush'}</a>"
        f"{details_html}"
        "</main>"
        "<script src=\"../../oauth/status.js\" defer></script>"
        "</body></html>"
    )
    return HTMLResponse(page, status_code=status_code, headers=_NO_STORE)


@router.get("/oauth/status.js")
def oauth_status_script():
    return Response(_OAUTH_STATUS_SCRIPT, media_type="application/javascript", headers=_NO_STORE)


@router.get("/oauth/{account_id}/start")
def oauth_start(account_id: str, request: Request, attempt: str):
    profile = _redirect_profile(request, account_id, attempt)
    browser = request.cookies.get(COOKIE) or secrets.token_urlsafe(32)
    try:
        pending = request.app.state.connection_attempts.bind(
            attempt, profile.id, browser, owner_session=_owner_session(request))
        if pending["kind"] != "redirect":
            raise ValueError("Not a redirect authorization.")
    except ValueError as exc:
        return _error_response(
            "attempt_expired", str(exc), status_code=400,
            provider=profile.provider, profile_id=profile.id,
        )
    response = RedirectResponse(pending["url"], status_code=303)
    _browser_cookie(response, browser, urlsplit(pending["redirect_uri"]).scheme == "https")
    return response


@router.get("/oauth/{account_id}/callback")
def oauth_callback(account_id: str, request: Request):
    state = request.query_params.get("state", "")
    profile = _redirect_profile(request, account_id, state)
    profiles = request.app.state.account_profiles
    attempts = request.app.state.connection_attempts
    connector = _conn(request, profile.id)
    owner_session = _owner_session(request)
    browser = request.cookies.get(COOKIE, "")
    try:
        pending = attempts.get(
            state, profile.id,
            browser=browser, owner_session=owner_session, consume=True,
        )
    except ValueError as exc:
        return HTMLResponse(html.escape(str(exc)), status_code=400, headers=_NO_STORE)
    if not pending.get("claimed"):
        # Idempotent replay or concurrent completion: show the current state
        # without exchanging the provider code a second time.
        status = _attempt_to_conn_status(profile, pending)
        return _status_page(profile, status)
    error = request.query_params.get("error")
    if error and profile.provider != "soundcloud":
        code = "access_denied" if error in {"access_denied", "user_denied"} else "provider_unavailable"
        status = ConnStatus(
            "error", f"{connector.name} returned '{error}' — nothing was authorized.",
            error_code=code,
        )
    else:
        try:
            with profiles.activate(profile.id):
                params = {"url": str(request.url)}
                if connector.redirect_pkce:
                    params.update(code_verifier=pending["code_verifier"], redirect_uri=pending["redirect_uri"])
                status = connector.complete_redirect(params)
        except Exception as exc:
            code = getattr(exc, "error_code", None) or (
                "provider_unavailable" if "Request" in type(exc).__name__ else "internal"
            )
            status = ConnStatus(
                "error", f"could not finish authorization ({redact_text(exc)})", error_code=code
            )
    status = _status_with_error_id(profile.provider, status, profile_id=profile.id)
    if status.state == "connected":
        attempts.finish(
            pending["nonce"], "connected", detail=status.detail,
            capabilities=status.capabilities,
        )
    elif status.state == "expired":
        attempts.finish(
            pending["nonce"], "expired",
            error_code=status.error_code or "attempt_expired",
            error_detail=status.detail, error_id=status.error_id,
        )
    else:
        attempts.finish(
            pending["nonce"], "failed",
            error_code=status.error_code or "internal",
            error_detail=status.detail, detail=status.detail,
            error_id=status.error_id,
        )
    view = _attempt_view(request, profile, pending["nonce"], owner_session=owner_session)
    _publish_connection(request, profile, view, view.get("state") or "updated")
    return _status_page(profile, _attempt_to_conn_status(profile, view))


@router.post("/api/accounts/{account_id}/poll")
async def poll(account_id: str, request: Request, body: dict = Body(...)):
    profile = _profile(request, account_id)
    attempts = request.app.state.connection_attempts
    profiles = request.app.state.account_profiles
    owner_session = _owner_session(request)
    browser = request.cookies.get(COOKIE, "")
    device_code = str(body.get("device_code") or "")
    attempt_id = str(body.get("attempt_id") or "")
    try:
        if attempt_id:
            view = attempts.get_status(
                attempt_id, profile=profile.id, owner_session=owner_session,
                browser=browser or None,
            )
            if view.get("kind") != "device":
                raise ValueError("Device authorization is missing or belongs to another browser. Connect again.")
        elif device_code:
            nonce, _pending = attempts.device(
                profile.id, browser, device_code, owner_session=owner_session
            )
            view = attempts.get_status(
                nonce, profile=profile.id, owner_session=owner_session, browser=browser
            )
        else:
            raise ValueError("Device authorization is missing or belongs to another browser. Connect again.")
    except ValueError as exc:
        return _error_response(
            _attempt_error_code(str(exc)), str(exc), status_code=400,
            provider=profile.provider, profile_id=profile.id,
        )
    nonce = view["attempt_id"]
    if view["state"] not in {"pending", "awaiting_user", "exchanging"}:
        return JSONResponse(_attempt_status_values(profile, view), headers=_NO_STORE)
    if view["state"] == "exchanging":
        status = ConnStatus("unconfigured", "waiting for authorization (exchanging)")
        values = _status_values(profile.provider, status)
        values.update({
            "attempt_id": nonce, "attempt_state": view["state"],
            "expires_at": view["expires_at"], "remaining_seconds": view["remaining_seconds"],
        })
        return JSONResponse(values, headers=_NO_STORE)
    try:
        polled = attempts.begin_poll(nonce, interval=float(view.get("interval") or 5))
    except PollTooSoon as exc:
        return _error_response(
            "rate_limited", str(exc), status_code=429,
            retry_after=exc.retry_after, extra={"retry_after": exc.retry_after},
            provider=profile.provider, profile_id=profile.id,
        )
    if polled["state"] not in {"pending", "awaiting_user", "exchanging"}:
        return JSONResponse(_attempt_status_values(profile, polled), headers=_NO_STORE)
    attempts.configure(nonce, state="exchanging")
    code = DeviceCode(
        polled.get("user_code") or view.get("user_code") or "",
        polled.get("verification_url") or view.get("verification_url") or "",
        polled.get("device_code") or device_code,
        int(polled.get("interval") or view.get("interval") or 5),
    )

    def _poll_blocking():
        # Both profile activation (a threading RLock + process env switch) and
        # the provider's synchronous HTTP poll can block. Neither may run in
        # the event-loop thread: a slow provider would freeze every user.
        with profiles.activate(profile.id):
            return _conn(request, profile.id).poll_device(code)

    try:
        status = await run_in_threadpool(_poll_blocking)
    except Exception as exc:
        code_err = getattr(exc, "error_code", None)
        if not code_err:
            code_err = "provider_unavailable" if "Request" in type(exc).__name__ else "internal"
        status = ConnStatus(
            "error", f"could not poll authorization ({type(exc).__name__})", error_code=code_err
        )
    status = _status_with_error_id(profile.provider, status, profile_id=profile.id)
    if status.state == "connected":
        attempts.finish(
            nonce, "connected", detail=status.detail, capabilities=status.capabilities
        )
        view = attempts.get_status(
            nonce, profile=profile.id, owner_session=owner_session, browser=browser
        )
        _publish_connection(request, profile, view, "connected")
        return JSONResponse(_attempt_status_values(profile, view), headers=_NO_STORE)
    if status.state in {"error", "expired"}:
        attempts.finish(
            nonce, "expired" if status.state == "expired" else "failed",
            error_code=status.error_code or ("expired_token" if status.state == "expired" else "internal"),
            error_detail=status.detail, detail=status.detail, error_id=status.error_id,
        )
        view = attempts.get_status(
            nonce, profile=profile.id, owner_session=owner_session, browser=browser
        )
        _publish_connection(request, profile, view, view.get("state") or "failed")
        return JSONResponse(_attempt_status_values(profile, view), headers=_NO_STORE)
    attempts.configure(nonce, state="awaiting_user")
    view = attempts.get_status(
        nonce, profile=profile.id, owner_session=owner_session, browser=browser
    )
    values = _status_values(profile.provider, status)
    values.update({
        "attempt_id": nonce, "attempt_state": view.get("state"),
        "expires_at": view.get("expires_at"), "remaining_seconds": view.get("remaining_seconds"),
    })
    return JSONResponse(values, headers=_NO_STORE)


@router.get("/api/accounts/{account_id}/connections/{attempt_id}")
def connection_status(account_id: str, request: Request, attempt_id: str):
    profile = _profile(request, account_id)
    try:
        view = _attempt_view(
            request, profile, attempt_id, owner_session=_owner_session(request), browser=None
        )
    except ValueError as exc:
        return _error_response(
            _attempt_error_code(str(exc)), str(exc), status_code=400,
            provider=profile.provider, profile_id=profile.id,
        )
    return JSONResponse(view, headers=_NO_STORE)


@router.post("/api/accounts/{account_id}/connections/{attempt_id}/cancel")
def cancel_connection(account_id: str, request: Request, attempt_id: str):
    profile = _profile(request, account_id)
    attempts = request.app.state.connection_attempts
    try:
        view = attempts.cancel(
            attempt_id, profile=profile.id, owner_session=_owner_session(request)
        )
    except ValueError as exc:
        return _error_response(
            _attempt_error_code(str(exc)), str(exc), status_code=400,
            provider=profile.provider, profile_id=profile.id,
        )
    if isinstance(view.get("capabilities"), list):
        view["capabilities"] = _capabilities(
            profile.provider,
            ConnStatus("connected", capabilities=frozenset(view["capabilities"])),
        )
    _publish_connection(request, profile, view, "cancelled")
    return JSONResponse(view, headers=_NO_STORE)


@router.get("/api/accounts/{account_id}/connections/{attempt_id}/qr")
def connection_qr(account_id: str, request: Request, attempt_id: str):
    profile = _profile(request, account_id)
    try:
        view = request.app.state.connection_attempts.get_status(
            attempt_id, profile=profile.id, owner_session=_owner_session(request)
        )
    except ValueError as exc:
        return _error_response(
            _attempt_error_code(str(exc)), str(exc), status_code=400,
            provider=profile.provider, profile_id=profile.id,
        )
    verification_url = view.get("verification_url")
    if view.get("kind") != "device" or not verification_url:
        return JSONResponse(
            {"detail": "QR code is not available for this connection attempt."},
            status_code=404, headers=_NO_STORE,
        )
    return Response(
        content=qr_svg(verification_url), media_type="image/svg+xml", headers=_NO_STORE
    )


@router.post("/api/accounts/{account_id}/disconnect")
def disconnect_account(account_id: str, request: Request):
    profiles = request.app.state.account_profiles
    profile = _profile(request, account_id)
    request.app.state.connection_attempts.invalidate(profile.id)
    with profiles.activate(profile.id):
        # Keep a linked legacy profile available to reconnect from Accounts.
        visible = profile.is_default and _status_payload(request, profile)["show_in_accounts"]
        _conn(request, profile.id).disconnect()
        if visible and profile.show_in_accounts is None:
            profiles.set_accounts_visibility(profile, True)
    return {"ok": True}


@router.delete("/api/accounts/{account_id}")
async def remove_account(account_id: str, request: Request):
    profiles = request.app.state.account_profiles

    def remove():
        profile = _profile(request, account_id)
        request.app.state.connection_attempts.invalidate(profile.id)
        with profiles.activate(profile.id):
            _conn(request, profile.id).disconnect()
            if profile.is_default:
                profiles.set_accounts_visibility(profile, False)
            else:
                profiles.remove(profile.id)
        return {"ok": True}

    # A running pass may still need this profile's credentials for later playlists.
    return await request.app.state.sync.run_exclusive(remove)


def _provider_connector(request, account_id, expected):
    profile = _profile(request, account_id)
    if profile.provider != expected:
        raise HTTPException(status_code=422, detail=f"that profile is not a {expected} account")
    request.app.state.connection_attempts.invalidate(profile.id)
    return profile, _conn(request, profile.id)


def _playlist_browser_controller(request, account_id, *, raw=None, signing_cookie=None, disconnect=False):
    profile = _profile(request, account_id)
    request.app.state.connection_attempts.invalidate(profile.id)
    with request.app.state.account_profiles.activate(profile.id):
        connector = _conn(request, profile.id)
        if not getattr(connector, "playlist_browser", None):
            raise HTTPException(status_code=422, detail="This provider does not support signed-in playlist access.")
        status = connector.disable_playlist_browser() if disconnect else connector.enable_playlist_browser(raw, signing_cookie=signing_cookie)
    return _status_values(profile.provider, status)


@router.post("/api/accounts/{account_id}/playlist-browser")
def enable_playlist_browser(account_id: str, request: Request, body: dict = Body(...)):
    return _playlist_browser_controller(request, account_id, raw=body.get("request", ""),
                                        signing_cookie=body.get("signing_cookie"))


@router.delete("/api/accounts/{account_id}/playlist-browser")
def disable_playlist_browser(account_id: str, request: Request):
    return _playlist_browser_controller(request, account_id, disconnect=True)


@router.post("/api/accounts/{account_id}/soundcloud/browser")
def soundcloud_enable_browser(account_id: str, request: Request, body: dict = Body(...)):
    profile, connector = _provider_connector(request, account_id, "soundcloud")
    with request.app.state.account_profiles.activate(profile.id):
        status = connector.enable_browser(body.get("headers", ""), body.get("page_request", ""))
    return _status_values(profile.provider, status)


@router.post("/api/accounts/{account_id}/soundcloud/browser/validate")
def soundcloud_validate_browser(account_id: str, request: Request, body: dict = Body(...)):
    profile, connector = _provider_connector(request, account_id, "soundcloud")
    with request.app.state.account_profiles.activate(profile.id):
        status = connector.validate_browser(body.get("headers", ""), body.get("page_request", ""))
    if status.state == "connected":
        return {
            "state": "connected", "username": status.detail,
            "detail": status.detail, "error_code": None,
        }
    return {
        "state": "error", "username": None,
        "detail": redact_text(status.detail), "error_code": status.error_code,
    }


@router.post("/api/accounts/{account_id}/qqmusic/browser")
def qqmusic_enable_browser(account_id: str, request: Request, body: dict = Body(...)):
    profile, connector = _provider_connector(request, account_id, "qqmusic")
    with request.app.state.account_profiles.activate(profile.id):
        status = connector.enable_browser(body.get("url", ""))
    return _status_values(profile.provider, status)


@router.delete("/api/accounts/{account_id}/qqmusic/browser")
def qqmusic_disable_browser(account_id: str, request: Request):
    profile, connector = _provider_connector(request, account_id, "qqmusic")
    with request.app.state.account_profiles.activate(profile.id):
        status = connector.disable_browser()
    return _status_values(profile.provider, status)


@router.post("/api/accounts/{account_id}/lastfm/browser")
def lastfm_enable_browser(account_id: str, request: Request, body: dict = Body(...)):
    profile, connector = _provider_connector(request, account_id, "lastfm")
    with request.app.state.account_profiles.activate(profile.id):
        status = connector.enable_browser(body.get("headers", ""))
    return _status_values(profile.provider, status)


@router.delete("/api/accounts/{account_id}/lastfm/browser")
def lastfm_disable_browser(account_id: str, request: Request):
    profile, connector = _provider_connector(request, account_id, "lastfm")
    with request.app.state.account_profiles.activate(profile.id):
        status = connector.disable_browser()
    return _status_values(profile.provider, status)


@router.delete("/api/accounts/{account_id}/soundcloud/browser")
def soundcloud_disable_browser(account_id: str, request: Request):
    profile, connector = _provider_connector(request, account_id, "soundcloud")
    with request.app.state.account_profiles.activate(profile.id):
        status = connector.disable_browser()
    return _status_values(profile.provider, status)


@router.post("/api/accounts/{account_id}/ytmusic/browser")
async def ytmusic_enable_browser(account_id: str, request: Request, body: dict = Body(...)):
    profile, connector = _provider_connector(request, account_id, "ytmusic")
    with request.app.state.account_profiles.activate(profile.id):
        status = connector.enable_browser(body.get("headers", ""))
    return _status_values(profile.provider, status)


@router.delete("/api/accounts/{account_id}/ytmusic/browser")
def ytmusic_disable_browser(account_id: str, request: Request):
    profile, connector = _provider_connector(request, account_id, "ytmusic")
    with request.app.state.account_profiles.activate(profile.id):
        status = connector.disable_browser()
    return _status_values(profile.provider, status)


@router.post("/api/accounts/{account_id}/spotify/cookie")
async def spotify_enable_cookie(account_id: str, request: Request, body: dict = Body(...)):
    profile, connector = _provider_connector(request, account_id, "spotify")
    with request.app.state.account_profiles.activate(profile.id):
        status = connector.enable_cookie(body.get("sp_dc", ""))
    return _status_values(profile.provider, status)


@router.delete("/api/accounts/{account_id}/spotify/cookie")
def spotify_disable_cookie(account_id: str, request: Request):
    profile, connector = _provider_connector(request, account_id, "spotify")
    with request.app.state.account_profiles.activate(profile.id):
        status = connector.disable_cookie()
    return _status_values(profile.provider, status)


@router.post("/api/accounts/{account_id}/spotify/isrc-app")
async def spotify_set_isrc_app(account_id: str, request: Request, body: dict = Body(...)):
    profile, connector = _provider_connector(request, account_id, "spotify")
    with request.app.state.account_profiles.activate(profile.id):
        status = connector.set_isrc_app(
            body.get("client_id", ""), body.get("client_secret", "")
        )
    return _status_values(profile.provider, status)


@router.delete("/api/accounts/{account_id}/spotify/isrc-app")
def spotify_clear_isrc_app(account_id: str, request: Request):
    profile, connector = _provider_connector(request, account_id, "spotify")
    with request.app.state.account_profiles.activate(profile.id):
        status = connector.clear_isrc_app()
    return _status_values(profile.provider, status)


# Compatibility routes used by pre-profile frontends. Provider ids resolve to
# deterministic default profiles inside the shared handlers.
@router.post("/api/accounts/ytmusic/browser")
async def legacy_ytmusic_enable_browser(request: Request, body: dict = Body(...)):
    return await ytmusic_enable_browser("ytmusic", request, body)


@router.delete("/api/accounts/ytmusic/browser")
def legacy_ytmusic_disable_browser(request: Request):
    return ytmusic_disable_browser("ytmusic", request)


@router.post("/api/accounts/spotify/cookie")
async def legacy_spotify_enable_cookie(request: Request, body: dict = Body(...)):
    return await spotify_enable_cookie("spotify", request, body)


@router.delete("/api/accounts/spotify/cookie")
def legacy_spotify_disable_cookie(request: Request):
    return spotify_disable_cookie("spotify", request)


@router.post("/api/accounts/spotify/isrc-app")
async def legacy_spotify_set_isrc_app(request: Request, body: dict = Body(...)):
    return await spotify_set_isrc_app("spotify", request, body)


@router.delete("/api/accounts/spotify/isrc-app")
def legacy_spotify_clear_isrc_app(request: Request):
    return spotify_clear_isrc_app("spotify", request)
