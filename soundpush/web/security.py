"""Browser-origin admission and request limits for the local control plane."""

import asyncio
import ipaddress
import logging
import os
import re
import secrets
import socket
from urllib.parse import urlsplit

from starlette._utils import get_route_path
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse

from ..services.features import FeatureFlags
from .profile_auth import MAX_CREDENTIAL_BODY, PUBLIC_AUTH_ROUTES

MAX_REQUEST_BYTES = 10 * 1024 * 1024 + 64 * 1024
_PRIVATE_NAMESPACES = {"api", "events", "oauth", "docs", "redoc", "openapi.json"}
_CREDENTIAL_PATHS = {"/api/auth/login", "/api/auth/setup", "/api/auth/register"}
_DOC_UI_PATHS = {"/docs", "/redoc", "/docs/oauth2-redirect"}
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{8,64}$")

RESPONSE_HEADERS = {
    b"x-content-type-options": b"nosniff",
    b"x-frame-options": b"DENY",
    b"referrer-policy": b"no-referrer",
    b"content-security-policy": (
        b"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        b"img-src 'self' https: http: data: blob:; font-src 'self'; connect-src 'self'; "
        b"object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'"
    ),
}


class RequestSecurity:
    def __init__(self, app, settings, profile_auth, workspace_manager=None, features=None):
        self.app, self.settings = app, settings
        self.profile_auth = profile_auth
        self.workspace_manager = workspace_manager
        self.features = features or FeatureFlags()

    def _public_url(self):
        return self.settings.get("SOUNDPUSH_PUBLIC_URL") or os.getenv("SOUNDPUSH_PUBLIC_URL", "")

    def _allowed_host(self, host):
        names = {"localhost", socket.gethostname().lower()}
        names.update(part.strip().lower().rstrip(".") for part in
                     os.getenv("SOUNDPUSH_ALLOWED_HOSTS", "").split(",") if part.strip())
        try:
            names.add(urlsplit(self._public_url()).hostname or "")
            parsed = urlsplit("//" + host)
            hostname = (parsed.hostname or "").lower().rstrip(".")
            parsed.port
            if parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
                return False
            if hostname in names:
                return True
            address = ipaddress.ip_address(hostname)
            return address.is_loopback or address in ipaddress.ip_network("10.0.0.0/8") or (
                address.version == 4 and any(address in net for net in (
                    ipaddress.ip_network("172.16.0.0/12"), ipaddress.ip_network("192.168.0.0/16")))) or (
                address.version == 6 and address in ipaddress.ip_network("fc00::/7"))
        except ValueError:
            return False

    def _canonical_redirect(self, method, path, host, scope):
        """Send browser navigation on an allowed alias host to the canonical origin.

        OAuth callbacks are bound to SOUNDPUSH_PUBLIC_URL, so continuing in the
        UI on an old hostname would show a confusing origin-mismatch error.
        API, auth, health and OAuth bridge routes keep serving directly."""
        if method not in {"GET", "HEAD"} or path.rstrip("/") == "/health":
            return None
        if path.lstrip("/").partition("/")[0] in _PRIVATE_NAMESPACES:
            return None
        try:
            public = urlsplit(self._public_url())
            public_port = public.port
        except ValueError:
            return None
        if public.scheme not in {"http", "https"} or not public.hostname or not public.netloc:
            return None
        try:
            request_host = urlsplit("//" + host)
            request_port = request_host.port
        except ValueError:
            return None
        default_public = 443 if public.scheme == "https" else 80
        if request_host.hostname and request_host.hostname.lower() == public.hostname.lower() \
                and (request_port or default_public) == (public_port or default_public):
            return None
        raw_path = scope.get("raw_path") or path.encode("utf-8")
        target_path = raw_path.decode("latin-1")
        prefix = public.path.rstrip("/")
        if prefix and not (target_path == prefix or target_path.startswith(prefix + "/")):
            target_path = prefix + (target_path if target_path.startswith("/") else "/" + target_path)
        query = scope.get("query_string", b"").decode("latin-1")
        return public._replace(path=target_path, query=query, fragment="").geturl()

    def _host_error(self, hosts):
        if len(hosts) != 1:
            return f"Unrecognized request host: expected one Host header, received {len(hosts)}."
        detail = f"Unrecognized request host {hosts[0]!r}."
        configured = str(self._public_url()).strip()
        try:
            public = urlsplit(configured)
            valid = public.scheme.lower() in {"http", "https"} and bool(public.hostname)
        except ValueError:
            valid = False
        if configured and not valid:
            return detail + " SOUNDPUSH_PUBLIC_URL must be an absolute http(s) URL, such as https://music.example.com."
        # Allowing only a proxy's upstream name would still fail the Origin check on browser mutations.
        return detail + (
            " If this is the browser-visible address, set SOUNDPUSH_PUBLIC_URL to it."
            " If a reverse proxy rewrote it, forward the original Host header, or add this hostname to"
            " SOUNDPUSH_ALLOWED_HOSTS and set SOUNDPUSH_PUBLIC_URL to the browser-visible URL."
        )

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = get_route_path(scope)
        private_path = path.lstrip("/").partition("/")[0] in _PRIVATE_NAMESPACES
        protected = False
        auth_request = path.startswith("/api/auth/")
        docs_ui = path.rstrip("/") in _DOC_UI_PATHS
        original_send = send
        incoming_id = next(
            (
                value.decode("latin-1").strip()
                for key, value in scope.get("headers", [])
                if key.lower() == b"x-request-id"
            ),
            "",
        )
        request_id = incoming_id if _REQUEST_ID_RE.fullmatch(incoming_id) else secrets.token_hex(12)
        scope.setdefault("state", {})["request_id"] = request_id

        async def secure_send(message):
            if message["type"] == "http.response.start":
                message = dict(message)
                policies = dict(RESPONSE_HEADERS)
                policies[b"x-request-id"] = request_id.encode("ascii")
                if protected or auth_request:
                    policies[b"cache-control"] = b"no-store"
                message["headers"] = [
                    (key, value) for key, value in message.get("headers", []) if key.lower() not in policies
                ] + list(policies.items())
            await original_send(message)

        send = secure_send
        headers = {}
        for key, value in scope["headers"]:
            headers.setdefault(key.lower(), []).append(value.decode("latin-1"))
        hosts = headers.get(b"host", [])
        if len(hosts) != 1 or not self._allowed_host(hosts[0]):
            detail = self._host_error(hosts)
            logging.getLogger("uvicorn.error").warning("%s", detail)
            return await JSONResponse({"detail": detail}, status_code=400)(scope, receive, send)
        method = scope["method"]
        canonical = self._canonical_redirect(method, path, hosts[0], scope)
        if canonical:
            return await RedirectResponse(canonical, status_code=308)(scope, receive, send)
        mutation = method not in {"GET", "HEAD", "OPTIONS"}

        current_user = None

        async def owner_admission_error():
            nonlocal protected, current_user
            protected = private_path and self.profile_auth.enabled
            request = Request(scope)
            if self.workspace_manager is not None:
                # UserAuth.authenticate reads sessions from SQLite and can wait
                # on its busy timeout; never do that in the event-loop thread.
                current_user = await run_in_threadpool(
                    self.profile_auth.authenticate, request
                )
                signed_in = current_user is not None
            else:
                signed_in = (
                    await run_in_threadpool(self.profile_auth.signed_in, request)
                    if protected else False
                )
            if protected and (method, path) not in PUBLIC_AUTH_ROUTES and not signed_in:
                return JSONResponse(
                    {"detail": "Sign in to SoundPush to continue."}, status_code=401,
                    headers={"X-SoundPush-Auth-Required": "1"},
                )
            # A docs tab opened before setup would keep running its CDN scripts
            # under the same origin even after that browser gets an owner cookie.
            if docs_ui:
                return JSONResponse({"detail": "Use the OpenAPI schema at /openapi.json."}, status_code=404)
            if mutation and (protected or path == "/api/auth/setup") and headers.get(b"x-soundpush-request") != ["1"]:
                return JSONResponse({"detail": "Missing SoundPush request header."}, status_code=403)
            return None

        async def call_app(app_receive):
            if self.workspace_manager is not None and current_user is not None:
                scope.setdefault("state", {})["user"] = current_user
                ws = await self.workspace_manager.get_workspace(current_user["id"], start=True)
                with self.workspace_manager.use_workspace(ws):
                    return await self.app(scope, app_receive, send)
            return await self.app(scope, app_receive, send)

        denied = await owner_admission_error()
        if denied is not None:
            return await denied(scope, receive, send)

        feature = self.features.feature_for_path(path)
        if feature is not None and not self.features.enabled(feature):
            return await JSONResponse(
                {
                    "detail": "This feature is temporarily unavailable.",
                    "code": "feature_disabled",
                    "feature": feature,
                },
                status_code=503,
                headers={"Cache-Control": "no-store", "Retry-After": "300"},
            )(scope, receive, send)

        if mutation:
            origins = headers.get(b"origin", [])
            expected = {f"{scope['scheme']}://{hosts[0]}".lower()}
            public = urlsplit(self._public_url())
            if public.scheme in {"http", "https"} and public.netloc:
                expected.add(f"{public.scheme}://{public.netloc}".lower())
            cross_site = any(site in {"cross-site", "same-site"} for site in headers.get(b"sec-fetch-site", []))
            if cross_site or (origins and (len(origins) != 1 or origins[0].lower() not in expected)):
                return await JSONResponse({"detail": "Cross-origin control requests are not allowed."}, status_code=403)(scope, receive, send)
            # Bound the body before resolving any FastAPI dependencies. Auth
            # endpoints only need a small JSON document.
            limit = MAX_CREDENTIAL_BODY if path.rstrip("/") in _CREDENTIAL_PATHS else MAX_REQUEST_BYTES
            try:
                lengths = headers.get(b"content-length", [])
                if len(lengths) > 1 or (lengths and not 0 <= int(lengths[0]) <= limit):
                    raise ValueError
                body = bytearray()
                async with asyncio.timeout(60):
                    while True:
                        message = await receive()
                        if message["type"] == "http.disconnect":
                            return
                        chunk = message.get("body", b"")
                        if len(body) + len(chunk) > limit:
                            raise ValueError
                        body.extend(chunk)
                        if not message.get("more_body", False):
                            break
            except (ValueError, TimeoutError):
                return await JSONResponse({"detail": "Request body too large or incomplete."}, status_code=413)(scope, receive, send)
            # Setup, sign-out or expiration may occur while a body is in transit.
            denied = await owner_admission_error()
            if denied is not None:
                return await denied(scope, receive, send)
            delivered = False

            async def bounded_receive():
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": bytes(body), "more_body": False}
                return await receive()

            return await call_app(bounded_receive)
        return await call_app(receive)
