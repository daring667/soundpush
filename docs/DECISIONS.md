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
