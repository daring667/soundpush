"""Yandex Music connector — OAuth device flow with an optional token-paste fallback.

Auth is the Russian-style equivalent of YouTube Music's: show a short user code
and wait for approval on another device, then persist the resulting access +
refresh token in a private settings file. Nothing (password included) is ever
typed into SoundPush, and tokens are never logged or echoed back.

The pasted fallback exists for accounts where device flow is blocked by Yandex
(for example older subscriptions or regions). Paste only an access token you
obtained yourself (for instance through the official OAuth device flow on
music.yandex.ru); never paste anything you do not fully understand, and never
commit the settings file it lands in.
"""

from yandex_music import Client
from yandex_music.exceptions import DeviceAuthError, UnauthorizedError

from .base import ConnStatus, Connector, ConnectorError, DeviceCode, Field

# The access token is stored by SettingsStore in this account's private profile.
CONFIG_KEYS = {
    "YANDEX_OAUTH_CLIENT_ID",
    "YANDEX_OAUTH_CLIENT_SECRET",
    "YANDEX_OAUTH_TOKEN",
}


class YandexConnector(Connector):
    id = "yandex"
    name = "Яндекс Музыка"
    auth_kind = "oauth_device"
    config_fields = [
        Field(
            "YANDEX_OAUTH_CLIENT_ID",
            "OAuth client ID (optional)",
            required=False,
            help="Yandex OAuth client ID; leave empty to use SoundPush's built-in client.",
        ),
        Field(
            "YANDEX_OAUTH_CLIENT_SECRET",
            "OAuth client secret (optional)",
            secret=True,
            required=False,
            help="OAuth client secret for the client ID above.",
        ),
        Field(
            "YANDEX_OAUTH_TOKEN",
            "Access token paste (fallback)",
            secret=True,
            required=False,
            help="If device flow is blocked, paste your own Yandex Music OAuth "
            "access token here. Obtained by you only — never paste someone "
            "else's token and never commit this file.",
        ),
    ]

    def __init__(self, store):
        super().__init__(store)
        self._device_clients = {}

    def _client(self, client_id=None, client_secret=None):
        """A client for Yandex's OAuth device flow."""
        key = (client_id or "", client_secret or "")
        if key not in self._device_clients:
            self._device_clients[key] = Client(
                base_url="https://api.music.yandex.net",
                request=None,
            )
        return self._device_clients[key]

    def _stored_token(self):
        return self._store.get("YANDEX_OAUTH_TOKEN")

    def has_credentials(self) -> bool:
        return bool(self._stored_token())

    # -- status ---------------------------------------------------------------

    def status(self) -> ConnStatus:
        token = self._stored_token()
        if token:
            return ConnStatus("connected", "token present")
        if self._configured("YANDEX_OAUTH_CLIENT_ID", "YANDEX_OAUTH_CLIENT_SECRET"):
            return ConnStatus("unconfigured", "not authorized yet")
        return ConnStatus("unconfigured", "run the device flow or paste a token")

    def disconnect(self) -> None:
        self._store.save({field.key: "" for field in type(self).config_fields})

    def _validate_token(self, token: str) -> None:
        try:
            account = Client(token=token).init()
        except UnauthorizedError as exc:
            raise ConnectorError("expired_token", "Yandex rejected the access token") from exc
        except Exception as exc:
            code = self._classify_exception(exc)
            raise ConnectorError(
                code, f"could not validate Yandex token ({type(exc).__name__})"
            ) from exc
        if not account.account_uid:
            raise ConnectorError("access_denied", "Yandex did not confirm an authenticated account")

    @staticmethod
    def _classify_exception(exc) -> str:
        import requests

        if isinstance(exc, ConnectorError):
            return exc.error_code
        if isinstance(exc, requests.RequestException):
            return "provider_unavailable"
        text = str(exc).lower()
        if "429" in text or "rate limit" in text or "too many requests" in text:
            return "rate_limited"
        if "unauthorized" in text or "invalid_client" in text or "invalid client" in text:
            return "config_invalid"
        return "provider_unavailable"

    def normalize_config(self, values: dict) -> dict:
        normalized = dict(values)
        if "YANDEX_OAUTH_TOKEN" in normalized:
            token = str(normalized["YANDEX_OAUTH_TOKEN"] or "").strip()
            if token and (len(token) < 8 or any(char.isspace() for char in token)):
                raise ValueError("that does not look like a Yandex access token")
            if token:
                self._validate_token(token)
            normalized["YANDEX_OAUTH_TOKEN"] = token
        return normalized

    # -- oauth_device ---------------------------------------------------------

    def begin_device(self) -> DeviceCode:
        client = self._client(
            self._store.get("YANDEX_OAUTH_CLIENT_ID"),
            self._store.get("YANDEX_OAUTH_CLIENT_SECRET"),
        )
        try:
            code = client.request_device_code(
                device_id="soundpush",
                device_name="SoundPush",
                client_id=self._store.get("YANDEX_OAUTH_CLIENT_ID") or None,
            )
        except Exception as exc:
            raise ConnectorError(
                self._classify_exception(exc),
                f"Yandex device authorization could not be started ({type(exc).__name__})",
            ) from exc
        return DeviceCode(
            user_code=code.user_code,
            verification_url=code.verification_url,
            device_code=code.device_code,
            interval=max(1, int(code.interval or 5)),
        )

    def poll_device(self, dc: DeviceCode) -> ConnStatus:
        client = self._client(
            self._store.get("YANDEX_OAUTH_CLIENT_ID"),
            self._store.get("YANDEX_OAUTH_CLIENT_SECRET"),
        )
        try:
            result = client.poll_device_token(
                dc.device_code,
                client_id=self._store.get("YANDEX_OAUTH_CLIENT_ID") or None,
                client_secret=self._store.get("YANDEX_OAUTH_CLIENT_SECRET") or None,
            )
        except DeviceAuthError as exc:
            text = str(exc).lower()
            if "expired" in text:
                code = "expired_token"
            elif "denied" in text or "access" in text or "cancel" in text:
                code = "access_denied"
            elif "limit" in text or "429" in text:
                code = "rate_limited"
            else:
                code = "provider_unavailable"
            return ConnStatus(
                "error", f"Yandex device authorization failed ({type(exc).__name__})", error_code=code
            )
        except Exception as exc:
            return ConnStatus(
                "error", f"device flow poll failed ({type(exc).__name__})",
                error_code=self._classify_exception(exc),
            )
        if result is None:
            return ConnStatus("unconfigured", "waiting for authorization (authorization_pending)")
        status = self.submit({"YANDEX_OAUTH_TOKEN": result.access_token})
        if status.state == "connected":
            return ConnStatus("connected", "authorized")
        return status

    # -- token_paste fallback --------------------------------------------------

    def submit(self, values: dict) -> ConnStatus:
        raw = str(values.get("YANDEX_OAUTH_TOKEN") or "").strip()
        if not raw:
            return ConnStatus("error", "paste a Yandex Music access token")
        try:
            normalized = self.normalize_config({"YANDEX_OAUTH_TOKEN": raw})
        except ValueError as exc:
            return ConnStatus(
                "error", str(exc), error_code=getattr(exc, "error_code", "config_invalid")
            )
        try:
            self._store.save(normalized)
        except OSError as exc:
            return ConnStatus(
                "error", f"could not save token ({type(exc).__name__})", error_code="internal"
            )
        return ConnStatus("connected", "authorized")
