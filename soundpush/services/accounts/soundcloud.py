"""Connect an individual SoundCloud account to the deployment's API app."""

import base64
import hashlib
import os
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from ...soundcloud import (
    AUTHORIZE, TOKEN_FILENAME, SoundCloud, SoundCloudAuthError, SoundCloudError, SoundCloudTransient,
    read_private, write_private,
)
from ...soundcloud_renewal import parse_page_request
from ...soundcloud_web import (
    BROWSER_SESSION_LOCK, WEB_SESSION_FILENAME, BrowserVerificationRequired, SoundCloudRequestError,
    SoundCloudWeb, browser_mode, parse_browser_request,
)
from .base import ConnStatus, Connector, ConnectorError

CAPABILITIES = frozenset({"library_read", "library_write"})
_PENDING_LIFETIME = 600


class SoundCloudConnector(Connector):
    id = "soundcloud"
    name = "SoundCloud"
    auth_kind = "oauth_redirect"

    @property
    def _token_file(self):
        return Path(self._store.get("SOUNDCLOUD_TOKEN_FILE") or self._store.data_dir / TOKEN_FILENAME)

    @property
    def _pending_file(self):
        return self._token_file.with_suffix(".pending.json")

    @property
    def authorization_pending(self):
        try:
            pending = read_private(self._pending_file)
            return pending.get("expires_at", 0) > time.time()
        except SoundCloudError:
            return False

    def normalize_config(self, values):
        # Application credentials and token paths are set by the deployment.
        return {}

    @property
    def browser_active(self):
        return browser_mode(self._store.get)

    @property
    def _web_file(self):
        return Path(self._store.get("SOUNDCLOUD_WEB_SESSION_FILE") or self._store.data_dir / WEB_SESSION_FILENAME)

    @property
    def browser_session_metadata(self):
        try:
            session = read_private(self._web_file) if self.browser_active else {}
        except SoundCloudError:
            session = {}
        captured_at = session.get("captured_at")
        return {
            "browser_renewable": bool(session.get("renewal_cookies")),
            "browser_session_updated_at": captured_at if type(captured_at) in (int, float) and 0 < captured_at < 1e12 else None,
        }

    @staticmethod
    def _parse_browser_session(raw, page_request=""):
        try:
            session = parse_browser_request(raw)
        except SoundCloudRequestError:
            raise
        except ValueError as exc:
            raise SoundCloudRequestError(str(exc), "request_invalid") from None
        renewal = session.pop("renewal_cookies", None)
        if page_request:
            try:
                session["renewal_cookies"] = parse_page_request(page_request)
            except SoundCloudRequestError:
                raise
            except ValueError as exc:
                raise SoundCloudRequestError(str(exc), "page_missing") from None
        elif renewal:
            session["renewal_cookies"] = renewal
        else:
            try:
                session["renewal_cookies"] = parse_page_request("")
            except SoundCloudRequestError:
                raise
            except ValueError as exc:
                raise SoundCloudRequestError(
                    "The SoundCloud request has no cookies for https://soundcloud.com/you/sets. "
                    "Copy both SoundCloud requests together (library and playlist page) "
                    "or paste the playlist page request separately.",
                    "page_missing",
                ) from None
        return session

    def enable_browser(self, raw, page_request=""):
        try:
            session = self._parse_browser_session(raw, page_request)
            profile = SoundCloudWeb(session).profile()
            user_id = str(profile["id"])
            with BROWSER_SESSION_LOCK:
                current_id = read_private(self._web_file).get("user_id") if self.browser_active else None
                if current_id and current_id != user_id:
                    return ConnStatus(
                        "error", "That browser request belongs to a different SoundCloud account",
                        error_code="access_denied",
                    )
                write_private(self._web_file, {**session, "user_id": user_id, "captured_at": time.time()})
                self._store.save({"SOUNDCLOUD_PREFER_BROWSER": "1"})
        except BrowserVerificationRequired as exc:
            return ConnStatus("error", str(exc), error_code="provider_verification_required")
        except SoundCloudTransient as exc:
            return ConnStatus("error", str(exc), error_code=self._transient_code(exc))
        except SoundCloudRequestError as exc:
            return ConnStatus("error", str(exc), error_code=exc.error_code)
        except (SoundCloudError, ValueError) as exc:
            return ConnStatus("error", str(exc), error_code="access_denied")
        except OSError:
            return ConnStatus("error", "Could not save the SoundCloud browser session", error_code="internal")
        return self._web_status(profile)

    def validate_browser(self, raw, page_request=""):
        try:
            session = self._parse_browser_session(raw, page_request)
            profile = SoundCloudWeb(session).profile()
        except BrowserVerificationRequired as exc:
            return ConnStatus("error", str(exc), error_code="provider_verification_required")
        except SoundCloudTransient as exc:
            return ConnStatus("error", str(exc), error_code=self._transient_code(exc))
        except SoundCloudRequestError as exc:
            return ConnStatus("error", str(exc), error_code=exc.error_code)
        except SoundCloudAuthError as exc:
            return ConnStatus("error", str(exc), error_code="access_denied")
        except SoundCloudError as exc:
            return ConnStatus("error", str(exc), error_code="access_denied")
        except ValueError as exc:
            return ConnStatus("error", str(exc), error_code="request_invalid")
        except OSError:
            return ConnStatus("error", "Could not validate the SoundCloud browser session", error_code="internal")
        username = profile.get("username") if isinstance(profile, dict) else None
        if not username:
            return ConnStatus("error", "SoundCloud returned no account profile",
                              error_code="provider_unavailable")
        return ConnStatus("connected", str(username))

    def _clear_browser(self):
        with BROWSER_SESSION_LOCK:
            self._web_file.unlink(missing_ok=True)
            if self.browser_active:
                self._store.save({"SOUNDCLOUD_PREFER_BROWSER": "0"})

    def disable_browser(self):
        self._clear_browser()
        return self.status()

    def has_credentials(self) -> bool:
        try:
            if self.browser_active:
                return bool(read_private(self._web_file))
            return bool(read_private(self._token_file).get("refresh_token"))
        except SoundCloudError:
            return False

    @staticmethod
    def _web_status(profile):
        return ConnStatus("connected", profile["username"], capabilities=CAPABILITIES)

    @staticmethod
    def _transient_code(exc):
        return "rate_limited" if getattr(exc, "retry_after", None) else "provider_unavailable"

    def status(self):
        if self.browser_active:
            try:
                return self._web_status(SoundCloudWeb(session_file=self._web_file).profile())
            except BrowserVerificationRequired as exc:
                return ConnStatus(
                    "error", str(exc), error_code="provider_verification_required"
                )
            except SoundCloudAuthError as exc:
                return ConnStatus("expired", str(exc), error_code="expired_token")
            except SoundCloudTransient as exc:
                return ConnStatus("error", str(exc), error_code=self._transient_code(exc))
            except SoundCloudError as exc:
                return ConnStatus("error", str(exc), error_code="internal")
        if not (os.getenv("SOUNDCLOUD_CLIENT_ID") and os.getenv("SOUNDCLOUD_CLIENT_SECRET")):
            return ConnStatus(
                "unconfigured", "Configure the SoundCloud application on the server",
                error_code="config_missing",
            )
        try:
            api = SoundCloud(self._token_file)
            if not api.configured():
                return ConnStatus("unconfigured", "Connect with SoundCloud to sync playlists")
            profile = api.request("GET", "/me")
            username = profile.get("username") if isinstance(profile, dict) else None
            if not username:
                return ConnStatus("error", "SoundCloud returned no account profile", error_code="provider_unavailable")
        except BrowserVerificationRequired as exc:
            return ConnStatus("error", str(exc), error_code="provider_verification_required")
        except SoundCloudAuthError as exc:
            return ConnStatus("expired", str(exc), error_code="expired_token")
        except SoundCloudTransient as exc:
            return ConnStatus("error", str(exc), error_code=self._transient_code(exc))
        except SoundCloudError as exc:
            return ConnStatus("error", str(exc), error_code="internal")
        return ConnStatus("connected", username, capabilities=CAPABILITIES)

    def begin_redirect(self, redirect_uri, *, state=None):
        try:
            api = SoundCloud(self._token_file)
        except RuntimeError as exc:
            raise ConnectorError(
                "config_missing", "Configure the SoundCloud application on the server first"
            ) from exc
        state = state or f"{self._store.profile.id}.{secrets.token_urlsafe(32)}"
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        write_private(self._pending_file, {
            "state": state, "verifier": verifier, "uri": redirect_uri,
            "expires_at": time.time() + _PENDING_LIFETIME, "app_key": api.app_key,
        })
        return f"{AUTHORIZE}?" + urlencode({
            "client_id": api.client_id, "redirect_uri": redirect_uri, "response_type": "code",
            "state": state, "code_challenge": challenge.decode().rstrip("="),
            "code_challenge_method": "S256",
        })

    def complete_redirect(self, params):
        query = parse_qs(urlsplit(params["url"]).query)
        state = query.get("state", [""])[0]
        pending = read_private(self._pending_file)
        if (not state.isascii() or not secrets.compare_digest(state, pending.get("state", ""))
                or pending.get("expires_at", 0) <= time.time()):
            return ConnStatus(
                "error", "SoundCloud authorization is invalid or expired", error_code="attempt_expired"
            )
        # Consume the state before exchanging the one-time code. Keep the
        # attempt pending on failure so UI polling cannot accept an old session.
        write_private(self._pending_file, {"expires_at": pending["expires_at"]})
        error = query.get("error", [""])[0]
        if error:
            code = "access_denied" if error in {"access_denied", "user_denied"} else "provider_unavailable"
            return ConnStatus("error", f"SoundCloud returned '{error}' — nothing was authorized.", error_code=code)
        code = query.get("code", [""])[0]
        if not code:
            return ConnStatus("error", "SoundCloud authorization was not completed", error_code="access_denied")
        try:
            api = SoundCloud(self._token_file)
            if api.app_key != pending["app_key"]:
                return ConnStatus(
                    "error", "The SoundCloud application changed. Connect again.",
                    error_code="config_invalid",
                )
            profile = api.authorize(code, pending["verifier"], pending["uri"])
        except BrowserVerificationRequired as exc:
            return ConnStatus("error", str(exc), error_code="provider_verification_required")
        except SoundCloudTransient as exc:
            return ConnStatus("error", str(exc), error_code=self._transient_code(exc))
        except SoundCloudAuthError as exc:
            return ConnStatus("error", str(exc), error_code="expired_token")
        except SoundCloudError as exc:
            return ConnStatus("error", str(exc), error_code="provider_unavailable")
        except RuntimeError as exc:
            return ConnStatus("error", str(exc), error_code="config_missing")
        self._pending_file.unlink(missing_ok=True)
        if self.browser_active:
            self._clear_browser()
        return ConnStatus("connected", profile["username"], capabilities=CAPABILITIES)

    def disconnect(self):
        self._pending_file.unlink(missing_ok=True)
        self._clear_browser()
        if os.getenv("SOUNDCLOUD_CLIENT_ID") and os.getenv("SOUNDCLOUD_CLIENT_SECRET"):
            SoundCloud(self._token_file).disconnect()
        else:
            self._token_file.unlink(missing_ok=True)
