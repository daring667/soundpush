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
    SHA-256 session-token hashes, `soundpush_session` cookie). The first
    registered account becomes the administrator; later accounts are regular
    users.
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
