"""YouTube Music connector (oauth_device) — Google's limited-input device flow.

Cleanest of the three: show a code + URL, poll until the user authorizes on
another device, then persist the refresh token where the engine reads it.
"""

import inspect
import json
import os
import tempfile

from ...ytmusic_auth import browser_session_alive, oauth_token_path
from .base import ConnStatus, Connector, ConnectorError, DeviceCode, Field


class YTMusicConnector(Connector):
    id = "ytmusic"
    name = "YouTube Music"
    auth_kind = "oauth_device"
    config_fields = [
        Field("YTMUSIC_OAUTH_CLIENT_ID", "OAuth client ID",
              help="Google Cloud OAuth client, type 'TVs and Limited Input devices'"),
        Field("YTMUSIC_OAUTH_CLIENT_SECRET", "OAuth client secret", secret=True,
              help="Same OAuth client's secret"),
    ]

    def _auth_file(self):
        return oauth_token_path(self._store.get("YTMUSIC_AUTH_FILE"))

    def _creds(self):
        client_id = self._store.get("YTMUSIC_OAUTH_CLIENT_ID")
        client_secret = self._store.get("YTMUSIC_OAUTH_CLIENT_SECRET")
        if not (client_id and client_secret):
            raise ConnectorError(
                "config_missing",
                "YouTube Music OAuth client is not configured on the server. "
                "Ask the administrator to set YTMUSIC_OAUTH_CLIENT_ID and YTMUSIC_OAUTH_CLIENT_SECRET.",
            )
        from ytmusicapi.auth.oauth import OAuthCredentials

        return OAuthCredentials(client_id=client_id, client_secret=client_secret)

    @staticmethod
    def _classify_exception(exc):
        import requests
        from ytmusicapi.auth.oauth.exceptions import BadOAuthClient, UnauthorizedOAuthClient

        if isinstance(exc, ConnectorError):
            return exc.error_code
        if isinstance(exc, (BadOAuthClient, UnauthorizedOAuthClient)):
            return "config_invalid"
        if isinstance(exc, requests.RequestException):
            return "provider_unavailable"
        text = str(exc).lower()
        if "429" in text or "rate limit" in text or "too many requests" in text:
            return "rate_limited"
        return "provider_unavailable"

    @staticmethod
    def _preflight(access_token):
        """Verify the new grant with a minimal Data API read before storing it."""
        import requests

        try:
            response = requests.get(
                "https://www.googleapis.com/youtube/v3/playlists",
                params={"part": "snippet", "mine": "true", "maxResults": 1},
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=20,
            )
        except requests.RequestException:
            return "provider_unavailable", "Could not reach Google to verify YouTube Music access."
        status = response.status_code
        if 200 <= status < 300:
            return None
        if status == 401:
            return "expired_token", "Google rejected the new YouTube Music token (401). Connect again."
        if status == 403:
            return ("access_denied", "Google denied YouTube Music access (403). If the OAuth app is in "
                    "Testing mode, add this account under Test users and make sure YouTube Data API v3 is enabled.")
        if status == 429:
            return "rate_limited", "Google rate-limited the YouTube Music check. Wait a moment and try again."
        if status >= 500:
            return "provider_unavailable", f"Google returned HTTP {status} while verifying YouTube Music."
        return "provider_unavailable", f"YouTube Music verification failed with HTTP {status}."

    def _browser_path(self):
        return (os.getenv("YTMUSIC_BROWSER_AUTH") or self._store.get("YTMUSIC_BROWSER_AUTH")
                or "data/ytmusic_browser.json")

    def _browser_active(self):
        pref = str(self._store.get("YTMUSIC_PREFER_BROWSER") or os.getenv("YTMUSIC_PREFER_BROWSER") or "")
        return pref.lower() in ("1", "on", "true", "yes") and os.path.exists(self._browser_path())

    def _browser_alive(self):
        """Whether the stored cookies still authenticate. The file existing proves
        nothing — an expired session still parses fine, it just answers every call
        logged-out, which reads downstream as an empty library rather than an
        error. Only a real call can tell the two apart."""
        try:
            from ytmusicapi import YTMusic

            return browser_session_alive(YTMusic(self._browser_path()))
        except Exception:
            return False

    def has_credentials(self) -> bool:
        if self._browser_active():
            return True
        return self._configured("YTMUSIC_OAUTH_CLIENT_ID", "YTMUSIC_OAUTH_CLIENT_SECRET") and os.path.exists(self._auth_file())

    def status(self) -> ConnStatus:
        if self._browser_active():
            if not self._browser_alive():
                return ConnStatus("expired", "browser cookies expired - paste fresh request headers")
            return ConnStatus("connected", "no-quota (browser cookies) mode")
        if not self._configured("YTMUSIC_OAUTH_CLIENT_ID", "YTMUSIC_OAUTH_CLIENT_SECRET"):
            return ConnStatus("unconfigured")
        if os.path.exists(self._auth_file()):
            return ConnStatus("connected", "token present")
        return ConnStatus("unconfigured", "not authorized yet")

    def enable_browser(self, headers_raw: str) -> ConnStatus:
        """Turn on the no-quota (youtubei) backend from pasted music.youtube.com
        request headers. Validate the candidate session before replacing the
        saved credentials or enabling YTMUSIC_PREFER_BROWSER."""
        import ytmusicapi
        from ytmusicapi import YTMusic

        if not (headers_raw or "").strip():
            return ConnStatus("error", "paste the request headers from music.youtube.com first")
        path = self._browser_path()
        try:
            auth = json.loads(ytmusicapi.setup(headers_raw=headers_raw))
        except Exception as e:
            return ConnStatus("error", f"couldn't parse those headers ({type(e).__name__})")
        try:
            api = YTMusic(auth)
            if not browser_session_alive(api):
                return ConnStatus("error", "YouTube Music did not confirm access to the library or account. "
                                  "Paste fresh request headers from a signed-in music.youtube.com /browse request. "
                                  "For Docker or a remote server, make sure the browser and SoundPush use the "
                                  "same public IP (check VPN/proxy routing), then copy the headers again.")
        except Exception as e:
            # Parser exceptions may include an entire account response. Keep
            # those details out of the browser-facing connection error.
            return ConnStatus("error", f"couldn't validate the YouTube Music cookies ({type(e).__name__}); "
                              "paste fresh request headers and retry")
        try:
            parent = os.path.dirname(path) or "."
            os.makedirs(parent, exist_ok=True)
            # Close before replacing on Windows; the context manager removes
            # the private temporary file if serialization or replacement fails.
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=parent,
                                             prefix=".ytmusic-browser-", delete_on_close=False) as candidate:
                json.dump(auth, candidate, indent=2)
                candidate.close()
                os.replace(candidate.name, path)
        except OSError as e:
            return ConnStatus("error", f"couldn't save the YouTube Music cookies ({type(e).__name__})")
        self._store.save({"YTMUSIC_PREFER_BROWSER": "1"})
        return ConnStatus("connected", "no-quota (browser cookies) mode")

    def disable_browser(self) -> ConnStatus:
        """Revert to the durable OAuth Data API; the cookie file is left in place
        so re-enabling doesn't need another paste."""
        self._store.save({"YTMUSIC_PREFER_BROWSER": "0"})
        return self.status()

    def begin_device(self) -> DeviceCode:
        creds = self._creds()
        try:
            code = creds.get_code()
        except ConnectorError:
            raise
        except Exception as exc:
            from ytmusicapi.auth.oauth.exceptions import BadOAuthClient, UnauthorizedOAuthClient

            if isinstance(exc, (BadOAuthClient, UnauthorizedOAuthClient)):
                raise ConnectorError(
                    "config_invalid",
                    "Google rejected this OAuth client. Check that the client ID and secret belong "
                    "to the same 'TVs and Limited Input devices' OAuth client and that YouTube Data "
                    "API v3 is enabled in the project.",
                ) from exc
            code = self._classify_exception(exc)
            if code == "rate_limited":
                raise ConnectorError(code, "Google rate-limited YouTube Music authorization. Wait a moment and try again.") from exc
            raise ConnectorError(
                code, f"Could not start YouTube Music authorization ({type(exc).__name__})."
            ) from exc
        return DeviceCode(
            user_code=code["user_code"],
            verification_url=code["verification_url"],
            device_code=code["device_code"],
            interval=code.get("interval", 5),
        )

    def poll_device(self, dc: DeviceCode) -> ConnStatus:
        from ytmusicapi.auth.oauth import RefreshingToken

        try:
            creds = self._creds()
        except ConnectorError as exc:
            return ConnStatus("error", str(exc), error_code=exc.error_code)
        try:
            raw = creds.token_from_code(dc.device_code)
        except Exception as e:
            code = self._classify_exception(e)
            if code == "config_invalid":
                return ConnStatus(
                    "error",
                    "Google rejected this OAuth client. Check the client ID, secret and that "
                    "YouTube Data API v3 is enabled.",
                    error_code=code,
                )
            if code == "rate_limited":
                return ConnStatus(
                    "error", "Google rate-limited authorization polling. Wait a moment and try again.",
                    error_code=code,
                )
            return ConnStatus(
                "error", f"YouTube Music authorization failed ({type(e).__name__})", error_code=code
            )
        # Before the user authorizes, token_from_code returns an error dict
        # (e.g. {"error": "authorization_pending"}) instead of raising. Building a
        # RefreshingToken from that 500s the poll — which stops the UI's poll loop
        # even though auth later succeeds. Treat a non-token response as "keep waiting".
        if not isinstance(raw, dict) or "access_token" not in raw:
            detail = raw.get("error", "pending") if isinstance(raw, dict) else "pending"
            if detail in {"authorization_pending", "slow_down"}:
                return ConnStatus("unconfigured", f"waiting for authorization ({detail})")
            if detail == "access_denied":
                return ConnStatus(
                    "error",
                    "Google denied access (access_denied). If the OAuth app is in Testing mode, "
                    "add this Google account under Test users on the OAuth consent screen, then try again.",
                    error_code="access_denied",
                )
            if detail == "expired_token":
                return ConnStatus(
                    "error",
                    f"YouTube Music authorization failed ({detail})",
                    error_code="expired_token",
                )
            if detail in {"invalid_client", "unauthorized_client"}:
                return ConnStatus(
                    "error",
                    f"YouTube Music authorization failed ({detail})",
                    error_code="config_invalid",
                )
            if detail in {"rate_limit_exceeded", "too_many_requests"}:
                return ConnStatus(
                    "error",
                    f"YouTube Music authorization failed ({detail})",
                    error_code="rate_limited",
                )
            return ConnStatus(
                "error", f"YouTube Music authorization failed ({detail})",
                error_code="provider_unavailable",
            )
        preflight = self._preflight(raw.get("access_token") or "")
        if preflight is not None:
            code, detail = preflight
            return ConnStatus("error", detail, error_code=code)
        params = set(inspect.signature(RefreshingToken.__init__).parameters) - {"self", "credentials", "_local_cache"}
        token = RefreshingToken(credentials=creds, **{k: v for k, v in raw.items() if k in params})
        path = self._auth_file()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        token.store_token(path)
        return ConnStatus("connected", "authorized")
