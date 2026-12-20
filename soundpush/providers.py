"""Canonical list of user-facing music service providers for SoundPush."""

SUPPORTED_PROVIDERS = ("spotify", "yandex", "ytmusic", "soundcloud")
SUPPORTED_PROVIDER_SET = frozenset(SUPPORTED_PROVIDERS)


def is_supported_provider(provider: str | None, allowed: frozenset[str] | None = None) -> bool:
    pool = SUPPORTED_PROVIDER_SET if allowed is None else allowed
    return str(provider or "").strip().lower() in pool
