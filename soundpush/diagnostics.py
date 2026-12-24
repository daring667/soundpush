"""Credential-safe text for logs, browser diagnostics and persisted failures."""

import re
from dataclasses import replace

_URL = re.compile(r"(?:https?://|/)[^\s'\"()<>]+", re.I)
_HEADER = re.compile(r"(?i)(\b(?:authorization|cookie|set-cookie)\b[\"']?\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\r\n,}]+)")
_CREDENTIAL = re.compile(
    r"(?i)(\b(?:[a-z0-9]+_)*(?:access_token|refresh_token|user_auth_token|api_key|api_sig|sk|sp_dc|arl|client_secret|session_key|api_secret|bearer_token|user_token|password|token|secret)\b[\"']?\s*[:=]\s*[\"']?)([^\s,;&\"'}]+)"
)
# Standalone bearer headers / OAuth callback `code=` values. The word
# boundaries deliberately skip structured field names such as `error_code=`
# or `status_code=` so diagnostics keep their machine-readable codes.
_BEARER = re.compile(r"(?i)(\bbearer\s+)([A-Za-z0-9._~+/=-]+)")
_AUTH_CODE = re.compile(r"(?i)(\bcode=)([^&\s\"']+)")
_COOKIE_HEADER = re.compile(r"(?i)(\bcookie\s*:\s*)([^\r\n]+)")
# Telegram bot tokens are embedded in the request path (`/bot<id>:<token>/...`).
_TELEGRAM_BOT = re.compile(r"(?i)(/bot)\d+:[A-Za-z0-9_-]{20,}")


def redact_text(value):
    def safe_url(match):
        url = match.group()
        return url.split("?", 1)[0] + "?[redacted]" if "?" in url else url

    text = _URL.sub(safe_url, str(value))
    text = _HEADER.sub(r"\1[redacted]", text)
    text = _COOKIE_HEADER.sub(r"\1[redacted]", text)
    text = _BEARER.sub(r"\1[redacted]", text)
    text = _CREDENTIAL.sub(r"\1[redacted]", text)
    text = _TELEGRAM_BOT.sub(r"\1[redacted]", text)
    return _AUTH_CODE.sub(r"\1[redacted]", text)


def _is_secret_key(key):
    probe = str(key) + "=value"
    return bool(_CREDENTIAL.match(probe) or _HEADER.match(probe) or _COOKIE_HEADER.match(probe))


def redact_data(value):
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {key: ("[redacted]" if _is_secret_key(key) else redact_data(item))
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_data(item) for item in value]
    return value


def redact_event(event):
    return replace(event, message=redact_text(event.message), data=redact_data(event.data))
