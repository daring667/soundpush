"""Connector protocol — how the UI connects each service.

The engine knows how to *use* a service once tokens exist; connectors know how
to *obtain* them. One connector per service, keyed to the targets registry, so
"connect any service" is uniform in the wizard regardless of auth style.
"""

from dataclasses import dataclass
from typing import Literal

AuthKind = Literal["oauth_redirect", "oauth_device", "token_paste", "api_key", "public_link"]
# `library_write` is playlist writing. `favorites_write` is the provider's own
# liked/loved collection, which is a separate grant because a service can have
# one without the other: Last.fm can love a track but has no playlists at all.
AccountCapability = Literal[
    "library_read", "library_write", "public_playlist_read", "favorites_write",
]

FULL_PEER_CAPABILITIES = frozenset({
    "library_read",
    "library_write",
    "public_playlist_read",
    "favorites_write",
})


@dataclass
class Field:
    """One input the wizard renders for a connector's app config."""

    key: str
    label: str
    secret: bool = False
    help: str = ""
    required: bool = True


@dataclass
class ConnStatus:
    state: Literal["connected", "expired", "unconfigured", "error"]
    detail: str = ""
    # None means the connector uses the normal full peer capability set. A
    # connector with narrower credentials supplies the exact granted subset.
    capabilities: frozenset[AccountCapability] | None = None
    # Classified connection error for the UI and structured logs. Technical
    # text stays in ``detail`` (redacted by the web layer).
    error_code: str | None = None
    error_id: str | None = None


class ConnectorError(ValueError):
    """A connector failure with a stable, UI-translatable error code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.error_code = code


@dataclass
class DeviceCode:
    """What the browser shows during an OAuth device flow."""

    user_code: str
    verification_url: str
    device_code: str
    interval: int = 5


class Connector:
    """Base class. Each service implements status() plus the methods for its
    auth_kind. Takes a SettingsStore so every connector reads/writes config the
    same way."""

    id: str = ""
    name: str = ""
    auth_kind: AuthKind = "api_key"
    redirect_pkce = False
    config_fields: list[Field] = []

    def __init__(self, store):
        self._store = store

    authorization_pending = False

    @property
    def setup_fields(self):
        return self.config_fields

    @property
    def setup_auth_kind(self):
        return self.auth_kind

    def status(self) -> ConnStatus:
        raise NotImplementedError

    # oauth_redirect
    def begin_redirect(self, redirect_uri: str) -> str:
        raise NotImplementedError

    def complete_redirect(self, params: dict) -> ConnStatus:
        raise NotImplementedError

    # oauth_device
    def begin_device(self) -> DeviceCode:
        raise NotImplementedError

    def poll_device(self, dc: DeviceCode) -> ConnStatus:
        raise NotImplementedError

    # token_paste / api_key
    def submit(self, values: dict) -> ConnStatus:
        raise NotImplementedError

    def normalize_config(self, values: dict) -> dict:
        """Clean a field's raw input before it is stored.

        The wizard saves config directly for an oauth_redirect connector, whose
        `submit` is never reached, so a connector that reduces a pasted browser
        request to the few values it actually needs has to do it here or the
        whole paste is persisted. Raise ValueError to reject the input.
        """
        return values

    def disconnect(self) -> None:
        """Clear connector-managed settings; providers may override for extras."""

        self._store.save({field.key: "" for field in self.config_fields})

    def _configured(self, *keys) -> bool:
        return all(self._store.get(k) for k in keys)

    def has_credentials(self) -> bool:
        """Whether saved account credentials exist, checked locally without
        network calls. Connectors that keep credentials in files or only after
        an OAuth grant override this; the fallback treats populated config
        fields as the account's credentials."""
        return any(
            bool(str(self._store.get(field.key) or "").strip())
            for field in self.config_fields
        )
