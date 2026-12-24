# Architecture decisions

Short records of decisions that change SoundPush's architecture.

## ADR-001: Multi-user mode with per-user workspaces

- **Status:** accepted (2026-12-20)
- **Context:** SoundPush should run as one website for friends. Every person needs
  private settings, connected-service credentials, sync jobs, caches, history and
  a saved-track library, while one administrator manages access.
- **Decision:**
  - `SOUNDPUSH_MULTIUSER=1` enables the hosted multi-user mode. Without it the
    legacy single-owner deployment stays byte-for-byte compatible.
  - Accounts and sessions live in SQLite (`users.db`, scrypt password hashes,
    SHA-256 session-token hashes, `soundpush_session` cookie). Public
    registration always creates regular users; the owner bootstraps
    administrators with the local CLI (`python -m soundpush admin create`).
  - Each user owns a `UserWorkspace` under `data/users/<id>/` with its own
    `SettingsStore`, `AccountProfileStore`, `FolderBrowser`, `EventBus`,
    `ActivityHistory`, `SyncStore`, `SyncService`, `LinkStore`,
    `TransferService`, `ResolveCacheStore`, `PlaylistBackupService`,
    `ImportService` and `ConnectionAttempts`.
  - Requests are routed to a workspace through context variables installed by
    the security middleware; `app.state` exposes transparent proxies, so routers
    keep their existing interface.
  - Engine work is serialized across workspaces by a global engine lock, because
    provider adapters still read credentials from `os.environ`. A workspace
    settings store projects only that workspace's values while the lock is held.
- **Consequences:** background schedulers must be started inside their user's
  context, and any new service that touches the engine must go through
  `SyncService.engine_slot`/`run_exclusive`.

## ADR-002: Four supported services

- **Status:** accepted (2026-12-20)
- **Context:** The hosted product should offer a focused set of services.
- **Decision:** Multi-user deployments expose only `spotify`, `yandex`,
  `ytmusic` and `soundcloud` in the UI, account lists and API validation.
  Legacy adapters stay in the engine so existing installations and unit tests
  keep working; they are not offered to new users.
- **Consequences:** sync jobs, transfers, playlist browsing and backup
  schedules are validated against the supported set in multi-user mode.

## ADR-003: Operational hardening for hosted multi-user mode

- **Status:** accepted (2026-12-22)
- **Context:** Open registration on a friend-facing instance needs bounded
  resources, crash-safe local state and an investigation trail for account and
  role changes.
- **Decision:**
  - Public registration never grants `admin`; `python -m soundpush admin create`
    creates administrators explicitly. Per-user limits are environment-tunable
    (`SOUNDPUSH_MAX_USERS`, `SOUNDPUSH_MAX_SYNC_JOBS`,
    `SOUNDPUSH_MAX_ACTIVE_TRANSFERS`, `SOUNDPUSH_MAX_IMPORT_JOBS`,
    `SOUNDPUSH_MAX_ACTIVE_IMPORTS`, `SOUNDPUSH_MAX_SAVED_TRACKS`,
    `SOUNDPUSH_WORKSPACE_QUOTA_MB`/`_BYTES`). Auth rate limits apply to both
    client and username/account keys.
  - `SettingsStore` writes are atomic (`tempfile` + `fsync` + `os.replace`),
    serialized read-modify-write, keep `settings.json.bak`, and quarantine a
    corrupted file as `settings.json.corrupt` before recovering from backup.
  - Transfer jobs drop terminal entries from memory after a TTL/LRU bound; large
    source snapshots live only in a compressed, redacted history side table and
    are removed once no conflict remains applicable. `resolve`/`apply_resolved`
    rehydrate from history after a restart.
  - Auth and admin mutations append identifier-only events to `security_audit`
    in `users.db` (`timestamp`, `actor_id`, `target_user_id`, `action`,
    `outcome`, `request_id`), retained for `SOUNDPUSH_SECURITY_AUDIT_DAYS`
    (default 90). `RequestSecurity` generates `X-Request-ID` for correlation.
    Administrators read events through `GET /api/admin/security-audit`.
- **Consequences:** secrets and request payloads never enter the security audit;
  existing databases gain the audit table on startup without migration steps.

## ADR-004: Resumable Connection Center (Stage 1)

- **Status:** accepted (2026-12-23)
- **Context:** Connection attempts lived in process memory, so a page reload,
  second device, or container restart lost an in-progress OAuth/device flow.
  Errors surfaced as generic 500s, and YouTube Music/SoundCloud required each
  user to supply OAuth app credentials. The authentication/observability plan
  (`../docs/PLAN_AUTH_AND_OBSERVABILITY.md`, Stage 1) asks for resumable,
  typed, privacy-preserving connections.
- **Decision:**
  - `ConnectionAttempts` persists attempts in per-user SQLite
    (`data/users/<id>/connection_attempts.db`, legacy `data/connection_attempts.db`)
    with WAL enabled before transactions, a 15-minute TTL, 24-hour retention,
    one active attempt per profile, and at most 16 active attempts per user.
    Duplicate callbacks/polls are idempotent and return the current state
    without re-exchanging tokens.
  - Existing `/api/accounts/{id}/connect|poll` routes keep working and gain
    `attempt_id`, `state`, `expires_at`, `qr_svg` and `connection` summary on
    `GET /api/accounts`. New routes:
    `GET /api/accounts/{id}/connections/{attempt_id}`,
    `POST .../cancel`, `GET .../qr` (locally generated SVG, no third-party QR
    service). Connection responses send `Cache-Control: no-store` and
    `Referrer-Policy: no-referrer`; secrets and server-managed fields stay out
    of responses.
  - YTMusic and SoundCloud OAuth app credentials come from the server
    environment (`YTMUSIC_OAUTH_CLIENT_ID/SECRET`, `SOUNDCLOUD_CLIENT_ID/SECRET`)
    and are injected into every profile (default and custom) without being
    written to user settings. Missing credentials yield `config_missing`, not
    500.
  - YTMusic runs a Data API v3 preflight before storing tokens, so a provider
    rejection cannot leave an account marked connected. SoundCloud validates
    its session and reports browser verification as
    `provider_verification_required`; Spotify validates cookies immediately.
  - Typed error codes (`config_missing`, `config_invalid`, `access_denied`,
    `expired_token`, `attempt_expired`, `provider_verification_required`,
    `rate_limited`, `provider_unavailable`, `internal`) map to explicit HTTP
    statuses and an `error_id` for support. `EventBus` publishes
    `account_connection` events for SSE (`/events`).
  - The frontend restores active attempts from `account.connection`, polls by
    `attempt_id` (with `visibilitychange` resume), shows QR/code/timer/cancel/
    retry and typed errors, and warns on `needs_reauth`. All new copy is
    translated into 16 locales.
- **Consequences:** All provider connect failures are surfaced as typed
  responses rather than unhandled 500s. Tokens/device codes remain server-side
  and are redacted from details; rate limits guard poll frequency. Stage 2
  (structured error log and admin UI) can build on the `error_id` and event
  correlation already emitted here.

## ADR-005: Structured logs and in-app error journal (observability B1)

- **Status:** accepted (2026-12-24)
- **Context:** Stage 2 of `../docs/PLAN_AUTH_AND_OBSERVABILITY.md` needs failures
  to be traceable by `error_id` without SSH access to the host, while logs and
  the journal must never contain tokens, cookies or OAuth callback codes.
  Telegram alerting (Stage 3) is deferred until a bot and `chat_id` exist.
- **Decision:**
  - `diagnostics.py` redaction now also strips standalone `Bearer <token>`,
    `Cookie:`/`Set-Cookie` headers and OAuth callback `code=` values, and
    redacts secret-named metadata keys (`redact_data`). Structured field names
    such as `error_code=` and `status_code=` are preserved.
  - `services/observability.py` provides one-line JSON logging through
    `log_structured`/`JsonLogFormatter`/`configure_json_logging`, wired in
    `create_app` for both multiuser and legacy modes. Records carry
    `ts` (ISO-8601 UTC), `level`, `logger`, `event`, safe identifiers
    (`request_id`, `error_id`, `user_id`, `profile_id`, `provider`, `route`,
    `method`, `status_code`, `duration_ms`, `job_id`, `error_type`,
    `error_code`) plus redacted `message`/`detail`; request/response bodies,
    query strings and `Authorization`/`Cookie` headers are never logged.
  - `RequestContext` ASGI middleware sits between `AuditMutations` and
    `RequestSecurity` (`AuditMutations` → `RequestContext` → `RequestSecurity`).
    `RequestSecurity` accepts a valid incoming `X-Request-ID`
    (`[A-Za-z0-9._:-]{8,64}`) or generates 24 hex characters and returns it on
    the response. `RequestContext` measures duration, logs one `http_request`
    line per request, and for any response `>= 500` without `X-Error-Id`
    creates a 12-hex `error_id`, adds `X-Error-Id` and `error_id` to the JSON
    body, and records it in `error_events`. Unhandled exceptions return a JSON
    500 with `detail: "Internal server error"` and `error_id`, and are stored
    once as `unhandled_exception`. Routers/services use `record_failure` to
    classify and store connection/background failures.
  - `ObservabilityService` owns `data/observability.db` (SQLite, WAL enabled
    before transactions, `RLock`, `BEGIN IMMEDIATE`, owner-only `0600`). Table
    `error_events` stores `id, ts, level, error_code, error_id, fingerprint,
    user_id, user_login, profile_id, provider, route, method, status_code,
    message, detail, metadata_json, acknowledged_at, alerted_at`. Fingerprint
    is `sha256(error_type|route|error_code|provider)[:32]`; repeated writes
    with the same `error_id` are idempotent; optional dedupe prevents spam.
    Retention is `SOUNDPUSH_ERROR_RETENTION_DAYS` (default 30 days), pruned on
    startup and hourly in both modes.
  - Expected 4xx connection outcomes (`attempt_expired`, `rate_limited`,
    `config_invalid`) are logged but not stored in `error_events`; real
    connection failures (`access_denied`, config/provider errors, `needs_reauth`)
    are stored with user/provider/profile fields.
  - `ImportService`, `SyncService`, `TransferService` and
    `PlaylistBackupService` accept observability and user context from the
    workspace (or legacy app) and record failed imports (`import_interrupted`),
    syncs (`sync_failed`), transfers (`transfer_failed`) and backups
    (`backup_failed`) with `job_id`/`import_id`/`sync_run_id` metadata.
    `ImportJob`/`playlist_import` gained an `error_id` column (migrated on
    startup) and the UI shows it to the affected user.
  - Admin-only API: `GET /api/admin/errors` (filters `level`, `error_code`,
    `user_id`, `provider`, `q`, `from`, `to`, `route`, `error_id`,
    `profile_id`, `fingerprint`, `acknowledged`; pagination; grouped issues and
    counts), `GET /api/admin/errors/{id_or_error_id}`,
    `POST /api/admin/errors/{id_or_error_id}/acknowledge`,
    `POST /api/admin/errors/acknowledge` (bulk by `fingerprint` or
    `fingerprints`), and `GET /api/admin/errors/summary?hours=24`.
  - Admin UI (`pages/Admin.tsx` + `components/admin/AdminErrorsPanel.tsx`)
    adds a "Users / Errors" segmented tab with summary cards, user/service/
    level/period filters, debounced search, fingerprint groups, expandable
    details/metadata, copy `error_id`, single/group acknowledge and a link to
    the user details modal. New strings are translated in all 16 locales.
    Connection wizard and import views already display `Error ID`.
- **Consequences:** support can locate any failure by error ID, user, service
  or time window without host access, and the redaction path is covered by
  unit/API/e2e tests. Uvicorn's own handlers, when present, reuse the JSON
  formatter so container logs stay one JSON object per line. Telegram alerts
  and external log stacks (Loki/Grafana/OpenObserve) remain separate future
  stages.

## ADR-006: Telegram alerting and health checks (observability Stage 3)

- **Status:** accepted (2026-12-24)
- **Context:** Stage 2 stored failures in the admin journal, but the owner had
  to open the admin UI to notice critical errors. Stage 3 adds opt-in Telegram
  notifications with per-fingerprint anti-spam while keeping bot credentials
  out of git, API responses and logs.
- **Decision:**
  - Configuration is environment-only: `TELEGRAM_BOT_TOKEN`,
    `TELEGRAM_ADMIN_CHAT_ID` (comma-separated chats allowed),
    `SOUNDPUSH_ALERTS_ENABLED=1` (off by default),
    `TELEGRAM_ALERTS_MIN_LEVEL=error` (default), and
    `SOUNDPUSH_ALERTS_COOLDOWN_SECONDS=900`. `TELEGRAM_API_BASE_URL` may point
    at a mock in tests. `AlertConfig` never serializes or returns the token.
  - `services/alerts.py` defines `AlertService` and `deliver_telegram_text`.
    The service polls new `error_events` rows above a persisted cursor,
    ignores events below the minimum level, and delivers a redacted Telegram
    message for each new fingerprint immediately. Repeats within the cooldown
    are stored in `data/alerts.db` (`alert_pending`, `alert_state`,
    `alert_meta`, SQLite WAL, owner-only `0600`); after the cooldown they are
    sent as one message containing “ещё N раз”. Cursor and pending counts
    survive restarts, so messages are not duplicated. On first start the
    cursor is primed to the current maximum journal id (no backlog spam), and
    while disabled the cursor keeps skipping old rows.
  - Telegram delivery uses JSON `sendMessage` requests with timeout and
    bounded retries/backoff (`requests`), treats 4xx except 429 as permanent,
    respects `retry_after` on 429, caps text at 4096 characters, and stores
    only a redacted error in `alert_meta`/status. `diagnostics.redact_text`
    additionally strips `/bot<id>:<token>` paths; token values are replaced
    before errors are redacted. Message text is redacted once more before
    sending and contains only journal fields (user login, provider/profile,
    job id, route, time, redacted message, repeat count).
  - `AlertService` starts in both `create_app` branches (multiuser and legacy)
    and logs structured `alerts_lifecycle` status without secrets. Missing
    token/chat or `SOUNDPUSH_ALERTS_ENABLED=0` disables delivery without
    affecting the application or journal writes.
  - Admin-only API (multiuser): `GET /api/admin/alerts/status` returns
    enabled/configured/active flags, min level, cooldown, last sent/test time,
    redacted last error, pending counters and `test_available` (never the
    token or chat id); `POST /api/admin/alerts/test` sends a test message to
    the configured chats and records `alerts.test` in `security_audit` and
    `alerts.test` in the structured log. Test sending works when token+chat
    are configured even if automatic alerts are disabled; failures return a
    redacted detail (`409` when unconfigured, `502` when Telegram rejects).
  - Admin UI: the Errors tab (`AdminErrorsPanel.tsx`) renders a "Telegram
    alerts" card with an Active/Disabled/Not configured badge, min level,
    aggregation window, pending repeats, last sent/test times, last error and
    a "Send test Telegram message" button. Strings are translated in all 16
    locales and the `admin-errors.cjs` e2e scenario mocks the new endpoints.
  - `scripts/healthcheck_alert.py` is a standalone stdlib probe for the public
    `/health` (or local URL) intended for a systemd timer on the host. It
    sends a Telegram alert when the endpoint fails, rate-limits repeats via a
    local state file (default 30 min), and sends a recovery notice. It reads
    the same server-side env vars/secrets file and never logs the token.
- **Consequences:** the owner receives immediate Telegram notifications for
  new failures and one aggregated follow-up instead of spam, can verify
  delivery from the admin UI, and can detect a dead container/Funnel through
  the external healthcheck. Stage 4 external log stacks remain optional.

## ADR-007: GitHub Pages redirects to the main SoundPush site

- **Status:** accepted (2026-12-24)
- **Context:** the static showcase at `https://daring667.github.io/soundpush/`
  was an outdated upstream landing page (unsupported services, no entry point
  to the running multi-user app and no way to proxy requests on GitHub Pages).
- **Decision:** `site/` now contains only `index.html`, `404.html` and a short
  `README.md`. Both pages redirect to the main production site
  (`https://homeserver.tail4f778c.ts.net:8443/`) with `<meta http-equiv="refresh">`
  and a JavaScript `location.replace()` fallback, plus a visible link and
  `noindex`. GitHub Pages does not support server-side (HTTP 301/308) redirects
  or proxying, so this client-side redirect is the supported approach. The
  previous build script, generated `site/dist`, fonts, search/IndexNow scripts,
  Cloudflare Worker config and showcase source were removed. `pages.yml` now
  publishes `site/` directly without Node/pnpm and runs only when `site/` or the
  workflow changes. Installer/template links in the docs now point at
  `raw.githubusercontent.com` instead of the removed Pages assets.
- **Consequences:** the old public URL keeps working and sends visitors to the
  live app; no stale showcase content or unsupported-service claims remain on
  Pages. `site/README.md` documents how to update the target if the main URL
  changes.
