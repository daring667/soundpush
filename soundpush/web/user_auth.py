"""Multi-user authentication (registration, sign-in, sign-out, session check)."""

from __future__ import annotations

from math import ceil
from time import monotonic

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from ..providers import SUPPORTED_PROVIDERS
from ..services.users import (
    SESSION_TTL_SECONDS,
    UserStore,
    UserStoreError,
    UsernameConflictError,
)
from .profile_auth import COOKIE, MAX_CREDENTIAL_BODY

LOGIN_ATTEMPTS = 8
LOGIN_WINDOW = 60
REGISTER_ATTEMPTS = 10
REGISTER_WINDOW = 300
MAX_CLIENTS = 1024

MULTIUSER_PUBLIC_ROUTES = {
    ("GET", "/api/auth/session"),
    ("POST", "/api/auth/login"),
    ("POST", "/api/auth/logout"),
    ("POST", "/api/auth/register"),
}

router = APIRouter(prefix="/api/auth", tags=["Auth"])


def _client_key(request: Request) -> str:
    return request.client.host if request.client else ""


def _set_session_cookie(request: Request, response: Response, token: str) -> None:
    response.set_cookie(
        COOKIE,
        token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
    )


class UserAuth:
    """Multi-user session manager backed by UserStore."""

    enabled = True
    multiuser = True

    def __init__(self, store: UserStore):
        self.store = store
        self._login_attempts: dict[str, tuple[float, int]] = {}
        self._register_attempts: dict[str, tuple[float, int]] = {}
        self._verifying = 0

    def _check_rate_limit(
        self, bucket: dict[str, tuple[float, int]], client: str, limit: int, window: int
    ) -> None:
        now = monotonic()
        stale = [k for k, (until, _) in bucket.items() if until <= now]
        for k in stale:
            del bucket[k]
        until, count = bucket.get(client, (now + window, 0))
        if count >= limit:
            retry_after = max(1, ceil(until - now))
            raise HTTPException(
                429,
                "Too many attempts. Please wait a moment and try again.",
                headers={"Retry-After": str(retry_after)},
            )
        if self._verifying >= 4 or (not count and len(bucket) >= MAX_CLIENTS):
            raise HTTPException(
                429,
                "Too many concurrent authentication requests.",
                headers={"Retry-After": "1"},
            )
        bucket[client] = (until, count + 1)

    async def register(
        self, client: str, username: object, password: object, display_name: object = None
    ) -> tuple[dict, str]:
        self._check_rate_limit(
            self._register_attempts, client, REGISTER_ATTEMPTS, REGISTER_WINDOW
        )
        self._verifying += 1
        try:
            user = await run_in_threadpool(
                self.store.create_user,
                username,
                password,
                display_name=display_name,
            )
        except UsernameConflictError as exc:
            raise HTTPException(409, str(exc)) from None
        except UserStoreError as exc:
            raise HTTPException(422, str(exc)) from None
        finally:
            self._verifying -= 1
        token = await run_in_threadpool(self.store.create_session, user["id"])
        return user, token

    async def login(self, client: str, username: object, password: object) -> tuple[dict, str]:
        self._check_rate_limit(
            self._login_attempts, client, LOGIN_ATTEMPTS, LOGIN_WINDOW
        )
        self._verifying += 1
        try:
            user, err = await run_in_threadpool(self.store.authenticate, username, password)
        finally:
            self._verifying -= 1
        if user is None:
            if err == "disabled":
                raise HTTPException(403, "This account has been disabled by an administrator.")
            raise HTTPException(401, "Incorrect username or password.")
        self._login_attempts.pop(client, None)
        token = await run_in_threadpool(self.store.create_session, user["id"])
        return user, token

    def authenticate(self, request: Request) -> dict | None:
        token = request.cookies.get(COOKIE)
        if not token:
            return None
        return self.store.get_session_user(token)

    def signed_in(self, request: Request) -> bool:
        return self.authenticate(request) is not None

    def current_user(self, request: Request) -> dict | None:
        state_user = request.scope.get("state", {}).get("user")
        if state_user is not None:
            return state_user
        return self.authenticate(request)

    def logout(self, request: Request) -> None:
        token = request.cookies.get(COOKIE)
        if token:
            self.store.delete_session(token)


async def _read_json_body(request: Request) -> dict:
    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise ValueError
    except (TypeError, ValueError, RecursionError):
        raise HTTPException(400, "Invalid JSON payload.") from None
    return payload


@router.get("/session")
async def session(request: Request, response: Response):
    auth: UserAuth = request.app.state.user_auth
    user = auth.current_user(request)
    response.headers["Cache-Control"] = "no-store"
    return {
        "enabled": True,
        "authenticated": user is not None,
        "multiuser": True,
        "user": user,
        "providers": list(SUPPORTED_PROVIDERS),
    }


@router.post("/register", status_code=201)
async def register(request: Request):
    auth: UserAuth = request.app.state.user_auth
    body = await _read_json_body(request)
    user, token = await auth.register(
        _client_key(request),
        body.get("username"),
        body.get("password"),
        body.get("display_name"),
    )
    await request.app.state.workspaces.get_workspace(user["id"], start=True)
    response = JSONResponse({"user": user}, status_code=201)
    response.headers["Cache-Control"] = "no-store"
    _set_session_cookie(request, response, token)
    return response


@router.post("/login")
async def login(request: Request):
    auth: UserAuth = request.app.state.user_auth
    body = await _read_json_body(request)
    user, token = await auth.login(
        _client_key(request),
        body.get("username"),
        body.get("password"),
    )
    auth.logout(request)
    await request.app.state.workspaces.get_workspace(user["id"], start=True)
    response = JSONResponse({"user": user}, status_code=200)
    response.headers["Cache-Control"] = "no-store"
    _set_session_cookie(request, response, token)
    return response


@router.post("/logout", status_code=204)
async def logout(request: Request, response: Response):
    auth: UserAuth = request.app.state.user_auth
    auth.logout(request)
    response.delete_cookie(
        COOKIE, httponly=True, samesite="lax", secure=request.url.scheme == "https"
    )
