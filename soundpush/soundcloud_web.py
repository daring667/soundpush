"""SoundCloud metadata transport using a user-supplied web session."""

import json
import os
import re
import time
from pathlib import Path
from threading import RLock
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .browser_session import selected_headers, urls_in
from .engine.config import REQUEST_TIMEOUT
from .soundcloud import (
    SoundCloud, SoundCloudAuthError, SoundCloudError, SoundCloudTransient, api_result, read_private, write_private,
)
from .soundcloud_renewal import cookies_from_header, renew_on_site

WEB_API = "https://api-v2.soundcloud.com"
WEB_SESSION_FILENAME = "soundcloud_browser.json"
BROWSER_SESSION_LOCK = RLock()
_renewal_failure = {}
_proactive_attempt = {}
_RENEW_AFTER = 50 * 60
_PROACTIVE_RETRY = 15 * 60
BROWSER_VERIFICATION_MESSAGE = (
    "SoundCloud requested browser verification. Complete it on soundcloud.com "
    "and paste a fresh SoundCloud library request."
)


class BrowserVerificationRequired(SoundCloudAuthError):
    pass


class SoundCloudRequestError(ValueError):
    """A pasted SoundCloud request failed validation with a stable UI code."""

    def __init__(self, message, error_code="request_invalid"):
        super().__init__(message)
        self.error_code = error_code


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_WEB_OPENER = build_opener(_NoRedirect())


def _browser_verification_required(response):
    if response.code != 403:
        return False
    try:
        body = json.loads(response.read(16_384))
        challenge_url = body.get("url") if isinstance(body, dict) else None
        if not isinstance(challenge_url, str):
            return False
        url = urlsplit(challenge_url)
    except (OSError, TypeError, ValueError):
        return False
    return (url.scheme == "https" and url.netloc == "geo.captcha-delivery.com"
            and (url.path == "/captcha" or url.path.startswith("/captcha/")))


_BROWSER_HEADER_LIMITS = {
    "accept-language": 512,
    "origin": 256,
    "referer": 1024,
    "user-agent": 1024,
    "x-datadome-clientid": 4096,
}


def _browser_headers(raw):
    """Keep only the non-secret browser context needed to replay API calls."""
    headers = selected_headers(raw, set(_BROWSER_HEADER_LIMITS))
    safe = {}
    for name, value in headers.items():
        if not value or len(value) > _BROWSER_HEADER_LIMITS[name]:
            continue
        if name == "origin" and value.rstrip("/") != "https://soundcloud.com":
            continue
        if name == "referer":
            url = urlsplit(value)
            if url.scheme != "https" or url.netloc != "soundcloud.com":
                continue
        if name == "x-datadome-clientid" and not re.fullmatch(r"[!-~]{1,4096}", value):
            continue
        safe[name] = value
    return safe


def _stored_browser_headers(value):
    if not isinstance(value, dict):
        return {}
    safe = {}
    for name, candidate in value.items():
        key = str(name).strip().casefold()
        if key not in _BROWSER_HEADER_LIMITS or not isinstance(candidate, str):
            continue
        normalized = candidate.strip()
        if not normalized or len(normalized) > _BROWSER_HEADER_LIMITS[key]:
            continue
        if any(char in normalized for char in "\r\n"):
            continue
        if key == "origin" and normalized.rstrip("/") != "https://soundcloud.com":
            continue
        if key == "referer":
            url = urlsplit(normalized)
            if url.scheme != "https" or url.netloc != "soundcloud.com":
                continue
        if key == "x-datadome-clientid" and not re.fullmatch(r"[!-~]{1,4096}", normalized):
            continue
        safe[key] = normalized
    return safe


def _request(method, url, *, authorization, body=None, browser_headers=None):
    headers = {"Authorization": authorization, "Accept": "application/json",
               **(browser_headers or {})}
    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = Request(url, data=payload, headers=headers, method=method)
    try:
        with _WEB_OPENER.open(request, timeout=REQUEST_TIMEOUT) as response:
            return api_result(response.status, response.headers, lambda: json.load(response))
    except HTTPError as exc:
        with exc:
            if _browser_verification_required(exc):
                raise BrowserVerificationRequired(BROWSER_VERIFICATION_MESSAGE) from None
            return api_result(exc.code, exc.headers, lambda: json.load(exc))
    except (OSError, URLError) as exc:
        raise SoundCloudTransient("Could not reach SoundCloud's web API") from exc


def browser_mode(get=os.getenv):
    return str(get("SOUNDCLOUD_PREFER_BROWSER") or "").lower() in {"1", "true", "yes", "on"}


def browser_session_path():
    default = Path(os.getenv("SOUNDPUSH_DATA_DIR") or "data") / "profiles" / "profile_default_soundcloud"
    return Path(os.getenv("SOUNDCLOUD_WEB_SESSION_FILE") or default / WEB_SESSION_FILENAME)


def _credentials(authorization, client_id):
    if not isinstance(authorization, str) or not re.fullmatch(r"OAuth [!-~]{1,4096}", authorization):
        raise ValueError("The SoundCloud request needs an OAuth authorization header")
    if not isinstance(client_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", client_id):
        raise ValueError("The SoundCloud request needs a client_id in its URL")
    return {"authorization": authorization, "client_id": client_id}


_MAX_REQUEST_CHARS = 128_000
_API_HOST = "api-v2.soundcloud.com"
_PAGE_HOST = "soundcloud.com"
_PAGE_PATH = "/you/sets"
_HEADER_LINE = re.compile(r"^(:?[A-Za-z0-9_-]+)\s*:\s*(.+)$")
_REQUEST_LINE = re.compile(r"(?m)^\s*(?:GET|POST|PUT|DELETE|HEAD|OPTIONS|PATCH)\s+(\S+)")
_CURL_FLAGS_WITH_VALUE = {
    "-A", "--user-agent", "-X", "--request", "-d", "--data", "--data-raw",
    "--data-binary", "--data-urlencode", "-e", "--referer", "-u", "--user",
    "--connect-timeout", "-m", "--max-time", "-x", "--proxy", "--resolve",
    "--cacert", "--cert", "--key", "-o", "--output", "-w", "--write-out",
    "--retry", "--retry-delay", "-c", "--cookie-jar", "--max-redirs",
}


def _normalize_request_text(raw):
    text = raw.replace("\\u0026", "&")
    text = re.sub(r"\\[ \t]*\r?\n", " ", text)
    text = re.sub(r"\^[ \t]*\r?\n", " ", text)
    text = text.replace('^"', '"')
    return text


def _shell_tokens(text):
    tokens, buf, quote = [], [], None
    index = 0
    while index < len(text):
        char = text[index]
        if quote == "'":
            if char == "'":
                quote = None
            else:
                buf.append(char)
            index += 1
        elif quote == "ansi":
            if char == "'":
                quote = None
                index += 1
            elif char == "\\" and index + 1 < len(text):
                buf.append(text[index + 1])
                index += 2
            else:
                buf.append(char)
                index += 1
        elif quote == '"':
            if char == '"':
                quote = None
                index += 1
            elif char == "\\" and index + 1 < len(text) and text[index + 1] in '"\\$`':
                buf.append(text[index + 1])
                index += 2
            else:
                buf.append(char)
                index += 1
        elif char == "$" and index + 1 < len(text) and text[index + 1] == "'":
            quote = "ansi"
            index += 2
        elif char in "'\"":
            quote = char
            index += 1
        elif char == "\\" and index + 1 < len(text):
            buf.append(text[index + 1])
            index += 2
        elif char.isspace():
            if buf:
                tokens.append("".join(buf))
                buf = []
            index += 1
        else:
            buf.append(char)
            index += 1
    if buf:
        tokens.append("".join(buf))
    return tokens


def _is_curl_token(token):
    name = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name in {"curl", "curl.exe"}


def _split_header_value(value):
    value = str(value).strip()
    if value.startswith(":"):
        name, sep, rest = value[1:].partition(":")
        if sep:
            return ":" + name.strip(), rest.strip()
    name, sep, rest = value.partition(":")
    if sep and name.strip():
        return name.strip(), rest.strip()
    return None


def _url_from_token(token):
    if not re.match(r"^https?://", token, re.I):
        return None
    try:
        return urlsplit(token)
    except ValueError:
        return None


def _parse_chunk(chunk):
    pairs, urls, consumed = [], [], set()
    tokens = _shell_tokens(chunk)
    curl_index = next((i for i, token in enumerate(tokens) if _is_curl_token(token)), None)
    if curl_index is not None:
        index = curl_index + 1
        while index < len(tokens):
            token = tokens[index]
            if token in {"-H", "--header"}:
                if index + 1 < len(tokens):
                    pair = _split_header_value(tokens[index + 1])
                    if pair:
                        pairs.append(pair)
                index += 2
                continue
            if token.startswith("--header="):
                pair = _split_header_value(token.split("=", 1)[1])
                if pair:
                    pairs.append(pair)
                index += 1
                continue
            if token.startswith("-H") and len(token) > 2 and not token.startswith("--"):
                value = token[2:]
                pair = _split_header_value(value[1:] if value.startswith("=") else value)
                if pair:
                    pairs.append(pair)
                index += 1
                continue
            if token in {"-b", "--cookie"}:
                if index + 1 < len(tokens):
                    pairs.append(("cookie", tokens[index + 1]))
                index += 2
                continue
            if token.startswith("--cookie="):
                pairs.append(("cookie", token.split("=", 1)[1]))
                index += 1
                continue
            if token.startswith("-b") and len(token) > 2 and not token.startswith("--"):
                value = token[2:]
                pairs.append(("cookie", value[1:] if value.startswith("=") else value))
                index += 1
                continue
            if token == "--url":
                if index + 1 < len(tokens):
                    url = _url_from_token(tokens[index + 1])
                    if url is not None:
                        urls.append(url)
                index += 2
                continue
            if token.startswith("--url="):
                url = _url_from_token(token.split("=", 1)[1])
                if url is not None:
                    urls.append(url)
                index += 1
                continue
            if token in _CURL_FLAGS_WITH_VALUE:
                index += 2
                continue
            if token.startswith("--") and "=" in token and token.split("=", 1)[0] in _CURL_FLAGS_WITH_VALUE:
                index += 1
                continue
            if token.startswith("-"):
                index += 1
                continue
            url = _url_from_token(token)
            if url is not None:
                urls.append(url)
            index += 1

    lines = chunk.splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        match = _HEADER_LINE.match(stripped)
        if match and match.group(1).casefold() not in {"http", "https"}:
            pairs.append((match.group(1), match.group(2).strip()))
            consumed.add(index)
            continue
        if (re.fullmatch(r"[A-Za-z0-9_-]+", stripped)
                and index + 1 < len(lines) and index not in consumed):
            value = lines[index + 1].strip()
            if value and not _HEADER_LINE.match(value):
                pairs.append((stripped, value))
                consumed.update({index, index + 1})

    if not urls:
        pseudo = {}
        for name, value in pairs:
            key = name.strip().casefold()
            if key in {":authority", ":path", ":scheme", "host"}:
                pseudo[key] = str(value).strip()
        path = pseudo.get(":path")
        if not path:
            match = _REQUEST_LINE.search(chunk)
            if match:
                path = match.group(1)
        host = pseudo.get(":authority") or pseudo.get("host")
        if path and path.startswith(("http://", "https://")):
            url = _url_from_token(path)
            if url is not None:
                urls.append(url)
        elif path and host:
            scheme = pseudo.get(":scheme") or "https"
            url = _url_from_token(f"{scheme}://{host}{path}")
            if url is not None:
                urls.append(url)
        if not urls:
            for index, line in enumerate(lines):
                if index in consumed:
                    continue
                for candidate in urls_in(line):
                    url = _url_from_token(candidate)
                    if url is not None:
                        urls.append(url)

    return {"pairs": pairs, "urls": urls}


def _split_chunks(text):
    starts = [
        match.start() for match in re.finditer(r"(?i)(?<![\w./-])curl(?:\.exe)?(?=\s)", text)
    ]
    if starts:
        chunks = []
        if text[:starts[0]].strip():
            chunks.append(text[:starts[0]].strip())
        for index, start in enumerate(starts):
            end = starts[index + 1] if index + 1 < len(starts) else len(text)
            chunk = text[start:end].strip()
            if chunk:
                chunks.append(chunk)
        return chunks
    chunks = [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]
    return chunks or [text.strip()]


def _safe_browser_headers(pairs):
    headers = {}
    for name, value in pairs:
        key = str(name).strip().casefold()
        if key not in _BROWSER_HEADER_LIMITS or value is None:
            continue
        normalized = str(value).strip()
        if "\r" in normalized or "\n" in normalized:
            raise SoundCloudRequestError(f"{key} request header contains a line break")
        headers[key] = normalized
    safe = {}
    for name, value in headers.items():
        if not value or len(value) > _BROWSER_HEADER_LIMITS[name]:
            continue
        if name == "origin" and value.rstrip("/") != "https://soundcloud.com":
            continue
        if name == "referer":
            url = urlsplit(value)
            if url.scheme != "https" or url.netloc != "soundcloud.com":
                continue
        if name == "x-datadome-clientid" and not re.fullmatch(r"[!-~]{1,4096}", value):
            continue
        safe[name] = value
    return safe


def _cookie_values(pairs):
    return [str(value) for name, value in pairs if str(name).strip().casefold() == "cookie"]


def _api_renewal_cookies(pairs):
    cookies = cookies_from_header("; ".join(_cookie_values(pairs)))
    names = {cookie["name"] for cookie in cookies}
    if "oauth_token" in names and (names == {"oauth_token"}
                                   or any(name.startswith("sc_") for name in names)):
        return cookies
    return []


def parse_browser_request(raw):
    if not isinstance(raw, str) or not raw.strip():
        raise SoundCloudRequestError(
            "Paste the SoundCloud library request (/me/library/all) as cURL", "request_missing"
        )
    if len(raw) > _MAX_REQUEST_CHARS:
        raise SoundCloudRequestError("The SoundCloud request is too long", "request_invalid")
    text = _normalize_request_text(raw)
    chunks = [_parse_chunk(chunk) for chunk in _split_chunks(text)]
    api_matches = []
    page_matches = []
    for chunk in chunks:
        for url in chunk["urls"]:
            host = url.netloc.lower()
            if url.scheme == "https" and host == _API_HOST and url.path == "/me/library/all":
                api_matches.append((chunk, url))
            if (url.scheme == "https" and host == _PAGE_HOST
                    and url.path.rstrip("/") == _PAGE_PATH):
                page_matches.append(chunk)
    if not api_matches:
        raise SoundCloudRequestError(
            "SoundCloud library request (/me/library/all) was not found. "
            "Copy the signed-in SoundCloud library request as cURL.",
            "request_missing",
        )
    selected = next(
        (match for match in api_matches if "offset" not in parse_qs(match[1].query)),
        api_matches[-1],
    )
    api_chunk, request_url = selected
    values = parse_qs(request_url.query).get("client_id", [])
    auth_values = [
        str(value).strip() for name, value in api_chunk["pairs"]
        if str(name).strip().casefold() == "authorization"
    ]
    if not auth_values:
        auth_values = [
            str(value).strip() for chunk in chunks for name, value in chunk["pairs"]
            if str(name).strip().casefold() == "authorization"
        ]
    auth = auth_values[-1] if auth_values else None
    if auth and ("\r" in auth or "\n" in auth):
        raise SoundCloudRequestError(
            "authorization request header contains a line break", "request_invalid"
        )
    try:
        parsed = _credentials(auth, values[0] if len(values) == 1 else None)
    except ValueError as exc:
        raise SoundCloudRequestError(str(exc), "request_invalid") from None
    try:
        browser_headers = _safe_browser_headers(api_chunk["pairs"])
        if not browser_headers:
            browser_headers = _safe_browser_headers(
                [pair for chunk in chunks for pair in chunk["pairs"]]
            )
    except ValueError:
        raise
    if browser_headers:
        parsed["browser_headers"] = browser_headers
    renewal = []
    for chunk in page_matches:
        renewal = cookies_from_header("; ".join(_cookie_values(chunk["pairs"])))
        if renewal:
            break
    if not renewal:
        renewal = _api_renewal_cookies(api_chunk["pairs"])
    if renewal:
        parsed["renewal_cookies"] = renewal
    return parsed


class SoundCloudWeb:
    """Reuse the public API response handling with the web client's own origin."""

    collection = SoundCloud.collection
    _linked_partitioning = "1"

    def __init__(self, session=None, *, session_file=None):
        self._session_file = Path(session_file) if session_file is not None else None
        if session is None:
            self._session_file = self._session_file or browser_session_path()
            session = read_private(self._session_file)
        try:
            self.credentials = _credentials(session.get("authorization"), session.get("client_id"))
        except ValueError as exc:
            raise SoundCloudAuthError("Paste a fresh SoundCloud browser request") from exc
        self._browser_headers = _stored_browser_headers(session.get("browser_headers"))
        self._user_id = session.get("user_id")
        captured_at = session.get("captured_at")
        self._refresh_after = (captured_at + _RENEW_AFTER if self._session_file
                               and session.get("renewal_cookies")
                               and isinstance(captured_at, (int, float)) else None)

    def _send(self, method, path, credentials, *, params=None, json=None):
        url = WEB_API + path if path.startswith("/") and not path.startswith("//") else path
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc != "api-v2.soundcloud.com" or parts.fragment:
            raise SoundCloudTransient("Invalid SoundCloud web API page URL")
        # A pagination URL may carry its own client_id. Keep the one from the
        # selected browser session and preserve the provider's cursor.
        query = {**parse_qs(parts.query), **(params or {}), "client_id": credentials["client_id"]}
        extra = {"browser_headers": self._browser_headers} if self._browser_headers else {}
        return _request(method, parts._replace(query=urlencode(query, doseq=True)).geturl(),
                        authorization=credentials["authorization"], body=json, **extra)

    def _renew(self, rejected, *, ahead=False):
        with BROWSER_SESSION_LOCK:
            session = read_private(self._session_file)
            if self._user_id is None or session.get("user_id") != self._user_id:
                raise SoundCloudAuthError("Reconnect the selected SoundCloud browser account.")
            try:
                current = _credentials(session.get("authorization"), session.get("client_id"))
            except ValueError:
                raise SoundCloudAuthError("Paste fresh SoundCloud requests to reconnect.") from None
            if current["authorization"] != rejected:
                return current
            cookies = session.get("renewal_cookies")
            if not cookies:
                raise SoundCloudAuthError("Paste fresh SoundCloud requests to reconnect and enable automatic renewal.")
            key = (self._session_file, hash(rejected))
            delay_until = _renewal_failure.get(self._session_file)
            if ahead:
                previous = _proactive_attempt.get(self._session_file)
                if previous and previous[0] == key and time.monotonic() < previous[1]:
                    return current
                _proactive_attempt[self._session_file] = (key, time.monotonic() + _PROACTIVE_RETRY)
            elif delay_until and delay_until[0] == key and time.monotonic() < delay_until[1]:
                raise SoundCloudTransient("SoundCloud browser renewal recently failed. Try again shortly.")
            try:
                authorization, client_id, cookies = renew_on_site(cookies, rejected, current["client_id"])
                renewed = _credentials(authorization, client_id)
                if renewed["authorization"] == rejected:
                    raise SoundCloudAuthError("SoundCloud did not issue a new browser token.")
                profile = self._send("GET", "/me", renewed)
                if not isinstance(profile, dict) or str(profile.get("id")) != str(self._user_id):
                    raise SoundCloudAuthError("The renewed SoundCloud session belongs to a different account.")
                captured_at = time.time()
                write_private(self._session_file, {
                    **session, **renewed, "renewal_cookies": cookies, "captured_at": captured_at,
                })
                self._refresh_after = captured_at + _RENEW_AFTER
            except (SoundCloudAuthError, SoundCloudTransient):
                if not ahead:
                    _renewal_failure[self._session_file] = (key, time.monotonic() + 60)
                raise
            except (ValueError, OSError):
                if not ahead:
                    _renewal_failure[self._session_file] = (key, time.monotonic() + 60)
                raise SoundCloudTransient("Could not validate or save the renewed SoundCloud browser session.") from None
            _renewal_failure.pop(self._session_file, None)
            _proactive_attempt.pop(self._session_file, None)
            return renewed

    def request(self, method, path, *, params=None, json=None):
        if self._refresh_after is not None and time.time() >= self._refresh_after:
            self._refresh_after = time.time() + _PROACTIVE_RETRY
            try:
                self.credentials = self._renew(self.credentials["authorization"], ahead=True)
            except SoundCloudError:
                # A still-valid token can carry the call through a temporary
                # website failure. A later 401 still triggers the normal retry.
                pass
        credentials = self.credentials
        try:
            return self._send(method, path, credentials, params=params, json=json)
        except BrowserVerificationRequired:
            raise
        except SoundCloudAuthError:
            if self._session_file is None:
                raise
            self.credentials = self._renew(credentials["authorization"])
            return self._send(method, path, self.credentials, params=params, json=json)

    def profile(self):
        user = self.request("GET", "/me")
        if not isinstance(user, dict) or not user.get("id") or not user.get("username"):
            raise SoundCloudAuthError("SoundCloud did not confirm the browser account")
        return user
