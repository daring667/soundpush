# AGENTS.md — SoundPush

Репозиторий: `soundpush/` (корень git-репозитория; origin = `daring667/soundpush`, ветка `main`).
**SoundPush** — самостоятельный проект (MIT): многопользовательский сайт для друзей с личной
библиотекой сохранённых треков, подключением музыкальных сервисов, синхронизацией плейлистов и
переносами. Рабочее пространство и деплой описаны в `../AGENTS.md`.

Продуктовый контекст и стоп-правила — в `../SOUNDPUSH_BUILD_PROMPT.md` и `../docs/PLAN_REVIEW.md`,
план интеграции Яндекса — `../docs/PLAN_SOUNDPUSH_YANDEX.md`. Архитектуру Celery/SSE/PostgreSQL
из этих документов не тащить: фактическая архитектура ниже и в `docs/DECISIONS.md` (ADR-001…ADR-007).

## Задачи и ветки

- **У каждой задачи есть название.** Это короткая человекочитаемая фраза (2–6 слов), например
  «Правила задач и веток» или «Общий OAuth-конфиг». Название указывается в задаче/плане, заголовке
  PR и итоговом сообщении. Один номер тикета без названия не считается названием задачи.
- **Постоянные ветки только `main` и `dev`.** `main` — Production, `dev` — интеграция. Для каждой
  задачи создаётся отдельная временная ветка от актуального `origin/dev`. Документационное
  изменение, которое нельзя смешивать с незавершёнными коммитами `dev`, можно сделать от
  `origin/main` и после merge перенести в `dev`.
- **Имя ветки: `<type>/<task-slug>`**, где:
  - `type` — один из `feat`, `fix`, `chore`, `docs`, `refactor`, `test`;
  - `task-slug` — 2–5 латинских слов в kebab-case, описывающих задачу;
  - примеры: `feat/connect-flow-ux`, `fix/shared-oauth-config`, `docs/feature-registry`,
    `docs/task-branch-rules`;
  - запрещены имена только из номера/ключа (`123`, `task-123`, `fix/42`). Если есть ключ тикета,
    он добавляется вместе с названием: `fix/ABC-123-shared-oauth-config`, но не только `ABC-123`.
- **Одна ветка — одна задача.** Не смешивай несвязанные изменения. Не переименовывай и не
  перезаписывай ветку, которая уже используется другой активной задачей.
- **Коммиты и PR.** Заголовок PR — название задачи (допустим conventional-префикс), в описании —
  название и ссылка на тикет, если он есть. `dev → main` — только после проверки на Development;
  в `main` не коммитить напрямую.
- **Убирай ветку после merge.** После слияния PR удали задачу-ветку локально и в `origin`, если
  она больше не нужна. Перед началом задачи выполни `git fetch origin --prune` и проверь, нет ли
  уже подходящей ветки, чтобы не плодить дубли.
- **Старт задачи:** `git fetch origin && git switch -c <type>/<task-slug> origin/dev`.

## Карта репозитория

```text
soundpush/                        Python-пакет (корень репозитория — тоже soundpush/)
  diagnostics.py                  redact_text/redact_data: секреты, Bearer, Cookie, code=, query URL
  engine/                         Ядро синхронизации/переносов
    targets/                      MirrorTarget-адаптеры (spotify_target.py, yandex.py, ytmusic.py, soundcloud.py и legacy)
    matching.py                   Нормализация и скоринг треков (романизация anyascii)
    resolve_cache.py, runner.py   Кэш сопоставлений и прогон синхронизации
    spotify_cookie.py             Cookie-сессия Spotify (sp_dc / web-player) и `configured()`
    archive.py, download*, ...    Архивы, скачивание для Jellyfin и пр.
  services/
    accounts/                     Connector'ы (base.py, spotify.py, yandex.py, ytmusic.py, soundcloud.py + legacy)
    account_profiles.py           AccountProfileStore: профили, PROVIDER_KEYS, _FILE_DEFAULTS, activate(), environment()
    users.py                      UserStore: SQLite users/sessions/saved_tracks, scrypt, сессии, LastAdminError
    settings.py                   SettingsStore: settings.json/app.env, DEFAULT_SETTINGS, _ENV_LOCK
    private_files.py              owner_only() — приватные файлы/каталоги 0600/0700
    playlists.py, transfers.py, syncs.py, sync_service.py, resolve_cache.py, imports.py, activity_history.py, ...
    observability.py              ObservabilityService (error_events в observability.db), JSON-логи, fingerprint, retention
    alerts.py                     AlertService/AlertConfig: Telegram-алерты из error_events, cooldown/агрегация, alerts.db, ретраи
  web/
    __init__.py                   create_app(): multiuser-ветка и legacy single-owner ветка
    workspaces.py                 UserWorkspace, WorkspaceManager, WorkspaceProxy, ContextVar текущего workspace
    connection_attempts.py        ConnectionAttempts на SQLite: восстановление device/redirect после рестарта
    qr.py                         локальный dependency-free QR-энкодер и SVG (без сторонних сервисов)
    user_auth.py                  /api/auth/*: register/login/logout/session, cookie soundpush_session, rate-limit
    profile_auth.py               Legacy single-owner auth (не multiuser) и общие константы COOKIE/лимитов
    security.py                   RequestSecurity: Host/Origin/CSP/CSRF-заголовок/размер тела/привязка workspace
    request_context.py             RequestContext: request_id/error_id, длительность, 5xx в error_events, record_failure
    routers/
      admin.py                    /api/admin/*: пользователи, статистика, детали, библиотека, PATCH/DELETE, errors*, alerts/status|test
      library.py                  /api/library*: личная библиотека, импорт/экспорт
      accounts.py                 /api/accounts*: профили, подключения (Connection Center), статусы, видимость
      settings.py, sync.py, syncs.py, events.py, playlists.py, imports.py, transfers.py, ...
frontend/                         React 19 + Vite 8 + TypeScript 6 + Tailwind 4 + i18next + SWR
  src/pages/                      Dashboard, Accounts, Library, Sync, Playlists, Transfers, Settings, Admin, ...
  src/components/                 UI-компоненты, dashboard/*, layout/ProfileShell.tsx, layout/Sidebar.tsx, admin/AdminErrorsPanel.tsx
  src/lib/constants.ts            SERVICE_STYLES, serviceLogoId; только 4 сервиса в UI
  src/i18n/locales/*.json         16 локалей: en + ar tr es zh fr pt de ja hi bn id ko it vi ru
  scripts/                        extract-i18n.mjs, check-i18n.mjs, check-readmes.mjs
  e2e/                            Playwright-сценарии с моками (без реальных аккаунтов)
tests/                            pytest-сьют (fakes/fixtures, без живых аккаунтов)
  test_multiuser.py               auth, изоляция workspace, библиотека, админка, 4 сервиса
  test_release_notes.py           интеграционные тесты генератора релизных заметок на временных git-репо
  test_observability.py           JSON-логи/редакция, error_events, RequestContext, /api/admin/errors*
  test_alerts.py                  Telegram-алерты: конфиг, ретраи/формат, cooldown/агрегация, рестарт, /api/admin/alerts*
  test_site_redirect.py            GitHub Pages site/ — только редирект на основной сайт (meta refresh + JS)
docs/
  DECISIONS.md                    ADR-001 (мультиюзер), ADR-002 (четыре сервиса), ADR-003 (ops), ADR-004 (Connection Center), ADR-005 (observability B1), ADR-006 (Telegram-алерты), ADR-007 (Pages → основной сайт)
  providers/yandex-music.md       Проверенные факты об API Яндекса
  adding-a-provider.md, i18n/, plans/, design/, releases.md, ...
.github/
  workflows/ci.yml                test + frontend (lint/i18n/unit/build/e2e) + release; push в main и dev, PR
  workflows/docker-publish.yml    сборка/публикация образа в GHCR: main → latest/semver, dev → dev
  workflows/pages.yml             публикация site/ (минимальный редирект на основной сайт) на GitHub Pages
  release_notes.py                версия/теги/заметки релиза по first-parent истории main
  release-notes/*.md              курируемые фрагменты заметок (подхватываются при добавлении в коммит)
  publish-release.sh              аттестация архива и публикация GitHub Release
scripts/                          build/install/live_confidence.py (живые проверки — вручную), healthcheck_alert.py (внешний healthcheck → Telegram)
site/                             GitHub Pages: index.html/404.html — только редирект на основной сайт (без сборки)
promo/                            Remotion-исходники промо-видео (в Pages не собирается)
```

**Пути:** репозиторий лежит в `soundpush/` относительно `../AGENTS.md`; внутри него Python-пакет
`soundpush/` и `frontend/`. Локальные каталоги `engine/`, `services/` в корне репо и файлы
`data/`, `soundpush/data/`, `sound_cache.db`/`song_cache.db`, `.venv/`, `node_modules/`, `dist/`
не коммитить.

## Команды

Бэкенд (Python ≥3.13; локально `.venv` с Python 3.14, в CI — `uv`):

```bash
uv sync                                                     # установка зависимостей
uv run pytest                                               # весь сьют (в CI)
.venv/bin/python -m pytest tests/ -q                        # локальный полный прогон (~40 с)
.venv/bin/python -m pytest tests/test_multiuser.py -q       # мультиюзер/админка
.venv/bin/python -m pytest tests/test_release_notes.py -q   # релизный генератор
```

Фронтенд (pnpm, Node 22 в CI; локально подходит свежий Node):

```bash
pnpm -C frontend lint          # oxlint
pnpm -C frontend i18n:check    # check-i18n.mjs + check-readmes.mjs
pnpm -C frontend test:unit     # node --test (23 теста)
pnpm -C frontend build         # tsc -b && vite build
pnpm -C frontend i18n:extract  # пересобрать en.json из исходников (и Python Field/SERVICE_BLURBS)
pnpm -C frontend test:e2e      # Playwright с моками; требует build и браузеров
pnpm -C frontend exec playwright install chromium
```

Запуск приложения: `SOUNDPUSH_MULTIUSER=1` + `uvicorn soundpush.web:app` или Docker Compose
(см. `README.md`). Живые проверки провайдеров — только `scripts/live_confidence.py` вручную.

## Термины (из `CONTEXT.md`)

- **Authoritative group** — 2+ сервиса, чьи подтверждённые изменения вместе определяют логический плейлист.
- **Order authority** — член группы, задающий канонический порядок треков.
- **Mirror** — сервис, который только принимает изменения, но не влияет на состав/порядок.
- **Authority baseline** — последний доверенный снимок состава для различения добавлений/удалений.
  Не использовать слова «two-way mode», «master», «primary provider» в UI и документации.

## Мультипользовательский режим (актуальная архитектура)

- Включается `SOUNDPUSH_MULTIUSER=1` (или `create_app(multiuser=True)`). При выключенном флаге
  сохраняется legacy single-owner режим (`ProfileAuth`); legacy 26 провайдеров внутренне остаются
  для старых тестов и установок, но в мультиюзере UI/API предлагает **только 4 сервиса**:
  `spotify`, `yandex`, `ytmusic`, `soundcloud` (`soundpush/providers.py: SUPPORTED_PROVIDERS`).
- **Пользователи и сессии** (`services/users.py`):
  - SQLite `users.db` в `data/` (WAL): таблицы `users`, `sessions`, `saved_tracks`,
    `security_audit`.
  - Пароли — `scrypt` со случайной солью; токен сессии отдаётся в cookie `soundpush_session`
    (`HttpOnly`, `SameSite=Lax`, `Secure` при https), в БД хранится только SHA-256 хэш токена.
  - TTL сессии 30 дней, максимум 32 активные сессии на пользователя; scrypt выполняется в threadpool.
  - Публичная регистрация всегда создаёт `user` (в той же `BEGIN IMMEDIATE` транзакции),
    лимит `SOUNDPUSH_MAX_USERS` (дефолт 50). Администратор создаётся только локально:
    `python -m soundpush admin create --username owner` (пароль из prompt/stdin/
    `SOUNDPUSH_ADMIN_PASSWORD`; `--data-dir` или `SOUNDPUSH_DATA_DIR`; в контейнере
    `/app/.venv/bin/python -m soundpush admin create --username owner --data-dir /data`).
    `UserStore.create_admin()` минует лимит регистрации.
  - `update_user()`/`delete_user()` защищают последнего активного администратора (`LastAdminError`),
    при блокировке удаляют все сессии; `get_session_user()` не пускает disabled-пользователей.
  - Rate-limit в `UserAuth` по нескольким ключам: client IP (login 8/60с, register
    10/300с), username/account (login 10/300с, register 5/300с), лимит параллельных scrypt.
  - `security_audit` (`timestamp`, `actor_id`, `target_user_id`, `action`, `outcome`,
    `request_id`) пишет успешные/неуспешные login/register/logout и admin-изменения
    (`user.role_granted|role_revoked|disabled|enabled|renamed|deleted`), без payload/секретов;
    retention `SOUNDPUSH_SECURITY_AUDIT_DAYS` (дефолт 90). `RequestSecurity` генерирует
    `X-Request-ID`; `GET /api/admin/security-audit` (только admin) с фильтрами и пагинацией.
  - **WAL включается отдельным соединением до `BEGIN IMMEDIATE`** в `_init_schema()`: старый
    SQLite в production (Python 3.13) не даёт менять `journal_mode` внутри транзакции.
- **Изоляция** (`web/workspaces.py`):
  - У каждого пользователя свой `UserWorkspace` в `data/users/<user_id>/` (права 0700):
    `SettingsStore`, `AccountProfileStore`, `FolderBrowser`, `EventBus`, `ActivityHistory`,
    `SyncStore`, `SyncService`, `LinkStore`, `TransferService`, `ResolveCacheStore`,
    `PlaylistBackupService`, `ImportService`, `ConnectionAttempts`.
  - `RequestSecurity` после аутентификации кладёт `user` в scope и открывает workspace;
    `app.state.<service>` в мультиюзере — `WorkspaceProxy` поверх ContextVar `_current_workspace`.
  - Движок сериализуется глобальным `engine_lock`; `AccountProfileStore.activate()` под `_ENV_LOCK`
    временно выставляет env одного профиля и сбрасывает `spotify_cookie` при смене профиля.
  - Фоновые планировщики пользователя стартуют внутри его workspace-контекста; при блокировке
    workspace останавливается (`shutdown`), при удалении — останавливается и каталог удаляется.
- **Лимиты и квоты** (`services/limits.py`, env на момент вызова):
  - `SOUNDPUSH_MAX_USERS` (50), `SOUNDPUSH_MAX_SYNC_JOBS` (50),
    `SOUNDPUSH_MAX_ACTIVE_TRANSFERS` (5), `SOUNDPUSH_MAX_IMPORT_JOBS` (100),
    `SOUNDPUSH_MAX_ACTIVE_IMPORTS` (10), `SOUNDPUSH_MAX_SAVED_TRACKS` (20000),
    `SOUNDPUSH_WORKSPACE_QUOTA_MB` (512) / `SOUNDPUSH_WORKSPACE_QUOTA_BYTES`.
  - Превышение: регистрация → 403, sync/transfer/import jobs → 429/422, квота storage →
    507/ошибка сервиса; лимит треков библиотеки → 422.
- **Устойчивость локальных данных** (`services/settings.py`, `services/private_files.py`,
  `services/transfers.py`, `services/transfer_history.py`):
  - `write_private_text`: tempfile + `fsync` + `os.replace` + fsync каталога, права `0600`.
  - `SettingsStore`: read-modify-write под `_lock`/`_ENV_LOCK`, бэкап `settings.json.bak`,
    карантин `settings.json.corrupt`, восстановление из бэкапа при повреждении JSON.
  - `TransferService._jobs`: terminal jobs вычищаются по TTL (30 мин) и LRU (100), большие
    `_source_tracks` снимаются с RAM-записи и лежат сжато/редактированно в `transfer_payloads`
    до закрытия конфликтов; `resolve`/`apply_resolved` восстанавливаются из истории после
    рестарта.
- **Личная библиотека** (`routers/library.py`, `UserStore`):
  - `saved_tracks` с дедупликацией (`provider:track_id`, иначе `isrc`, иначе `title|artist`),
    провайдер только из 4 поддерживаемых или `manual`; поиск `q` через SQLite-функцию `CF`
    (casefold), фильтр `provider`, пагинация.
  - API: `GET/POST /api/library`, `PATCH/DELETE /api/library/{id}`,
    `POST /api/library/import-playlist`, `POST /api/library/export` (импорт/экспорт через сервисы).
- **Аккаунты и профили** (`routers/accounts.py`, `services/account_profiles.py`, `services/accounts/`):
  - Профили провайдеров (`profiles.json` + `data/profiles/<profile_id>/`) с собственными файлами
    токенов/кэшей (`_FILE_DEFAULTS`); `create()` материализует пути в локальные настройки профиля.
  - `AccountProfileStore(providers=SUPPORTED_PROVIDERS)` в мультиюзере; legacy single-owner
    использует все провайдеры.
  - `Connector.has_credentials()` — локальная проверка наличия реальных учётных данных **без сети**;
    реализована в `base.py` (fallback), `spotify.py` (cookie/OAuth/token cache),
    `yandex.py` (токен), `ytmusic.py` (OAuth-токен или браузерная сессия), `soundcloud.py`
    (refresh-токен или браузерная сессия). Используется админкой для флага `configured`.
  - Видимость в списке аккаунтов: `show_in_accounts` (`None` — по умолчанию legacy-правило
    `accounts.py`; custom-профиль виден; default скрыт, если не настроен). При disconnect default
    профиль сохраняет видимость как «Empty» для переподключения.
- **Админка** (`web/routers/admin.py`, `frontend/src/pages/Admin.tsx`, только роль `admin`):
  - `GET /api/admin/users` — сводка (total/active/disabled/admins/сохранённые треки) и
    пользователи с `saved_tracks_count`, `accounts_count`, `sync_jobs_count`, `links_count`,
    `transfers_count`; `GET /api/admin/users/{id}` — детали без секретов (аккаунты, sync jobs,
    последние переносы, первые 50 треков); `GET /api/admin/users/{id}/library` — поиск/фильтр/пагинация.
  - `PATCH /api/admin/users/{id}` — только поля `role` (`admin`/`user`), `disabled` (bool),
    `display_name` (строка; не-null проверяется до self/last-admin проверок). Нельзя заблокировать
    или разжаловать себя (400), последнего активного админа (409), неизвестные поля/типы — 422.
    Ответ — полный `AdminUserSummary` с `saved_tracks_count`. При блокировке сессии удаляются и
    workspace останавливается; при разблокировке при запущенном менеджере workspace стартует снова.
  - `DELETE /api/admin/users/{id}` — нельзя удалить себя (400); удаляет запись каскадом (sessions,
    saved_tracks) и удаляет workspace-каталог.
  - `GET /api/admin/security-audit` — журнал безопасности (admin-only): фильтры `action`,
    `outcome`, `actor_id`, `target_user_id`, `limit`/`offset`; записи без секретов.
  - `_account_summaries()`: `configured` определяется **только** через `Connector.has_credentials()`
    под `profiles.activate()`, не через `SettingsStore.load()` (он подмешивает `DEFAULT_SETTINGS`)
    и не по сырым `PROVIDER_KEYS` (там есть пути `_FILE_DEFAULTS` и несекретные режимы). Секреты в
    ответы не попадают. Кастомные добавленные, но не подключённые профили показываются как
    `configured: false` («Empty»), несохранённые default-профили — скрыты.
  - На мультиюзер-API действуют `RequestSecurity`: без сессии 401, без заголовка
    `X-SoundPush-Request: 1` для мутаций 403, неверный Origin — 403.
  - **Наблюдаемость** (`services/observability.py`, `web/request_context.py`,
    `diagnostics.py`, `frontend/src/components/admin/AdminErrorsPanel.tsx`):
    - `ObservabilityService` ведёт `data/observability.db` (SQLite WAL вне транзакции, `RLock`,
      `BEGIN IMMEDIATE`, `0600`): таблица `error_events` (`id, ts, level, error_code, error_id,
      fingerprint, user_id, user_login, profile_id, provider, route, method, status_code, message,
      detail, metadata_json, acknowledged_at, alerted_at`). `fingerprint` = sha256[:32] от
      `error_type|route|error_code|provider`; ретеншн `SOUNDPUSH_ERROR_RETENTION_DAYS` (дефолт 30
      дней), очистка при старте и раз в час. `error_id` — 12 hex-символов.
    - `RequestSecurity` принимает валидный `X-Request-ID` (`^[A-Za-z0-9._:-]{8,64}$`), иначе
      генерирует 24 hex, и возвращает его в ответе. `RequestContext` (внутри `RequestSecurity`,
      снаружи роутеров) пишет JSON-лог `http_request` с шаблоном маршрута, методом, статусом и
      `duration_ms`, не логируя тела/query/заголовки. Для 5xx без `X-Error-Id` добавляет
      `X-Error-Id` и `error_id` в JSON-ответ и сохраняет запись в `error_events`; необработанные
      исключения → 500 `{"detail":"Internal server error","error_id":...}` и запись
      `unhandled_exception`. `record_failure` классифицирует ошибки в роутерах/сервисах.
    - Ожидаемые 4xx подключения (`attempt_expired`, `rate_limited`, `config_invalid`) логируются,
      но не сохраняются в `error_events`; реальные ошибки подключений (`access_denied`,
      `config_missing`, `needs_reauth` и т. п.) сохраняются. Фоновые сервисы (`ImportService`,
      `SyncService`, `TransferService`, `PlaylistBackupService`) записывают `import_interrupted`,
      `sync_failed`, `transfer_failed`, `backup_failed` с `job_id`/`import_id`/`sync_run_id`.
      `ImportJob`/`playlist_import` хранит `error_id`, UI показывает его пользователю.
    - JSON-логи: `log_structured`/`JsonLogFormatter`/`configure_json_logging` (вызывается в
      `create_app`, обработчики uvicorn при наличии тоже переводятся на JSON). Все сообщения
      проходят `redact_text`/`redact_data` из `diagnostics.py` (URL query, `Bearer`, `Cookie`,
      `code=`, секретные ключи metadata; `error_code=`/`status_code=` не трогаются).
    - Admin API (только admin): `GET /api/admin/errors` (фильтры `level`, `error_code`, `user_id`,
      `provider`, `q`, `from`, `to`, `route`, `error_id`, `profile_id`, `fingerprint`,
      `acknowledged`; `page`/`limit`; `groups`/`counts`), `GET /api/admin/errors/{id|error_id}`,
      `POST /api/admin/errors/{id|error_id}/acknowledge`,
      `POST /api/admin/errors/acknowledge` (`{"fingerprint": ...}` или `{"fingerprints": [...]}`),
      `GET /api/admin/errors/summary?hours=24`.
    - UI админки: вкладка «Ошибки» (`AdminErrorsPanel`): сводка, фильтры пользователь/сервис/
      уровень/период, поиск, группы по fingerprint, раскрытие деталей/metadata, копирование
      `error_id`, подтверждение одиночное/группой, переход к карточке пользователя.
    - **Telegram-алерты** (`services/alerts.py`, `data/alerts.db`): env только на сервере:
      `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ADMIN_CHAT_ID` (можно несколько через запятую),
      `SOUNDPUSH_ALERTS_ENABLED=1` (по умолчанию выключено), `TELEGRAM_ALERTS_MIN_LEVEL=error`,
      `SOUNDPUSH_ALERTS_COOLDOWN_SECONDS=900`. `AlertService` стартует в обоих режимах, читает новые
      `error_events` по курсору, шлёт первый алерт по fingerprint сразу, повторы в окне cooldown
      копит в `alert_pending` и отправляет одним сообщением «ещё N раз» после окна; состояние и
      курсор переживают рестарт. Текст и ошибки редактируются (`redact_text`, включая
      `/bot<id>:<token>`), лимит 4096 символов, ретраи/backoff, 429 `retry_after`, 4xx кроме 429 —
      без повтора. Токен не попадает в API/логи/сообщения. Секреты на homeserver — в отдельном
      `EnvironmentFile` (0600), не в git и не в `app.env`.
    - Admin API алертов: `GET /api/admin/alerts/status` (только флаги/время/редактированный
      `last_error`/счётчики, без токена и chat id), `POST /api/admin/alerts/test` (тестовое
      сообщение; 409 если не настроено, 502 с безопасной деталью при отказе Telegram;
      `alerts.test` в security_audit). В UI админки на вкладке «Ошибки» — карточка Telegram-
      алертов со статусом, окном агрегации, pending и кнопкой тестового сообщения.
    - Внешний healthcheck: `scripts/healthcheck_alert.py` (stdlib) проверяет `/health`, шлёт
      Telegram при недоступности, ограничивает повторы state-файлом и уведомляет о
      восстановлении; запускается systemd timer на homeserver. Внешние Loki/Grafana/OpenObserve
      (Этап 4) не входят.
- **Безопасность** (`web/security.py`):
  - Проверка единственного `Host` по allow-list (`localhost`, hostname, `SOUNDPUSH_ALLOWED_HOSTS`,
    host из `SOUNDPUSH_PUBLIC_URL`, приватные/loopback IP); ошибка 400 с подсказкой.
  - Мутации требуют `X-SoundPush-Request: 1` и разрешённый `Origin`; проверка `Sec-Fetch-Site`;
    лимит тела 10 MiB (auth — маленький); CSP/`nosniff`/`DENY`/`no-referrer`; для private/auth
    ответов `Cache-Control: no-store`.
  - Публичные auth-маршруты в мультиюзере: `GET /api/auth/session`,
    `POST /api/auth/login|logout|register`.
  - UI-кэш браузера отключается при включённой авторизации (`disableBrowserDataCache`).

## Провайдеры и коннекторы

- В мультиюзере пользователю доступны только `spotify`, `yandex`, `ytmusic`, `soundcloud`
  (ADR-002). Регистрация нового провайдера в legacy-слое — через 6 точек
  (`docs/adding-a-provider.md`): target, `targets/__init__.py`, connector, `CONNECTORS`,
  `account_profiles.py` (`PROVIDER_KEYS`, `_FILE_DEFAULTS`, метка), брендинг фронта.
  Для добавления сервиса в мультиюзер дополнительно нужны его `has_credentials()`,
  переводы и проверка в `tests/test_multiuser.py`/`tests/test_connectors.py`.
- Секреты хранятся в owner-private `SettingsStore` (`0600`), не логируются и не возвращаются API;
  в админке — только метаданные аккаунтов и булев `configured`.
- Чтение/запись плейлистов — постранично/по одному треку там, где важен порядок (`base.py`,
  `spotify_target.py`). Тесты не ходят в реальные сервисы: только fakes/fixtures.
- **Яндекс Музыка**:
  - Авторизация: `auth_kind = "oauth_device"` (device flow `yandex-music`) + fallback-вставка
    `YANDEX_OAUTH_TOKEN`; пароль у пользователя не спрашивать.
  - ID трека для записи: `track_id:album_id`; плейлисты по `kind` (+ `user_id`).
  - Запись требует актуальной `revision`; при конфликте перечитать плейлист и повторить.
    `replay_chronology = None`.
  - ISRC может отсутствовать — матчинг через `track_key` + `anyascii`-романизацию по образцу
    `ytmusic.py`; перед `native_isrc_map()` проверять наличие ISRC на реальных данных.
  - Факты об API — в `docs/providers/yandex-music.md` (обновлять по проверенным данным,
    непроверенное помечать `TODO(verify)`).
- **Spotify** — общий OAuth-редирект (`SPOTIFY_CLIENT_ID/SECRET`, постоянный
  `/oauth/spotify/callback`, автостарт вкладки в стиле SoundCloud), cookie-режим
  (`sp_dc`, `SPOTIFY_WRITE_BACKEND=cookie`) как fallback при отсутствии общего приложения
  или явном `SPOTIFY_AUTH_MODE=cookie`.
- **YouTube Music** — OAuth device flow (`YTMUSIC_OAUTH_CLIENT_ID/SECRET` + файл токена) или
  браузерные cookies (`YTMUSIC_PREFER_BROWSER`, `YTMUSIC_BROWSER_AUTH`).
- **SoundCloud** — OAuth redirect (токен в `soundcloud_oauth.json`) или браузерная сессия
  (`SOUNDCLOUD_PREFER_BROWSER`, `SOUNDCLOUD_WEB_SESSION_FILE`); app credentials из env сервера.
  Браузерный вход принимает один combined-блоб с cURL/заголовками обоих запросов
  (`/me/library/all` и `soundcloud.com/you/sets`), поддерживает `Copy all as cURL` и live-валидацию
  через `POST /api/accounts/{id}/soundcloud/browser/validate` (`request_missing`, `page_missing`,
  `request_invalid`).
- Изменения в общих файлах engine держать минимальными; не трогать `engine/matching.py`,
  `runner.py`, `base.py` без необходимости.

## Правила фронтенда и i18n

- Все строки UI — через i18next-ключи. Новые подписи `Field(...)` из Python-коннекторов и
  `SERVICE_BLURBS` подхватывает `pnpm -C frontend i18n:extract` (обновляет только `en.json`).
- После удаления/добавления строк: `i18n:extract`, затем синхронно обновить **все 16 локалей**
  (`en` + 15 остальных, включая `ru`); `i18n:check` падает и на отсутствующих, и на устаревших
  ключах в любой локали, а также на непереведённых JSX-строках.
- `check-readmes.mjs` сверяет `README.md` с 14 локализованными копиями
  (`docs/i18n/README.*.md`) и локальные ссылки; не правь `README.md` без синхронизации копий.
- После изменений фронта: `lint`, `i18n:check`, `test:unit`, `build`; при изменении UI-сценариев
  обновлять соответствующие `frontend/e2e/*.cjs`.
- Кнопки «What's new» на главной странице больше нет: компонент `WhatsNew.tsx` и его ключи
  удалены (не возвращать старый список сервисов из апстрима). В мультиюзере в UI только 4 сервиса.

## CI, релизы и публикация

- `ci.yml`: на push в `main`/`dev` и PR — `test` (uv + pytest), `frontend` (issue-triage test, lint,
  i18n:check, test:unit, build, Playwright e2e) и `release` (только push в `main` в
  `daring667/soundpush`, после успешных `test` и `frontend`). Concurrency отменяет старые прогоны.
- `release`-job:
  - База — последний опубликованный тег `vX.Y.Z` перед коммитом, иначе `github.event.before`;
    `release_notes.py --check-since BASE` возвращает `false`, если изменения не затронули
    `RELEASE_PATHS` (пакет, Docker/install, frontend, deploy и т.п.) — тогда релиз пропускается.
  - `release_notes.py` считает версию по first-parent истории от коммита, добавившего скрипт:
    `feat` → minor, `feat!`/`Release-As: major` → major, иначе patch. Заметки берутся из
    `.github/release-notes/*.md`, добавленных после предыдущего релиза, иначе — из сообщений коммитов.
  - **Важно:** история этого репозитория начинается с root-коммита `3a6c623`, в котором уже есть
    `release_notes.py` (до этого коммита нет). `previous_release()` при отсутствии тегов и родителя
    возвращает пустую базу; для неё используются `git log --root` и все текущие файлы
    `.github/release-notes/*.md` (исправлено в `6cdd4e0`, покрыто `tests/test_release_notes.py`).
  - Архив `git archive`, provenance через `actions/attest`, `publish-release.sh` создаёт
    GitHub Release с тегом `vX.Y.Z`, ассетами `.tar.gz` и `.sigstore.json`. Не переписывать
    опубликованный тег. Изменения только в `.github/`/tests релиз не публикуют.
- `docker-publish.yml` публикует образ в `ghcr.io/daring667/soundpush`: из `main`/тегов —
  `latest`, `semver`, `sha`; из ветки `dev` — отдельный тег `dev` (+`sha`), который никогда не
  перезаписывает Production-теги.
- Разделение на Development/Production (ветка `dev`, dev-образ, feature flags, Tailscale-узлы,
  ручной Production-деплой) — план `../PLAN_DEV_PROD.md`. Production обновляется только вручную
  на выбранный ref/дайджест (`scripts/deploy-production.sh`, таймер `soundpush-deploy.timer`
  отключён); Development собирается из `dev` (`scripts/deploy-development.sh`) в отдельный
  контейнер/сервис. Отключаемые функции задаются `SOUNDPUSH_DISABLED_FEATURES`
  (`library`, `playlists`, `sync`, `transfers`, `imports`, `playlist_backups`, `mappings`), а
  `SOUNDPUSH_ENVIRONMENT=development` включает плашку «DEV — test version». Реестр функций
  и поведение при отключении — [`docs/feature-flags.md`](docs/feature-flags.md).
- `pages.yml` публикует `site/` на `https://daring667.github.io/soundpush/` — это минимальный
  клиентский редирект (`meta refresh` + `location.replace`) на основной сайт
  `https://soundpush.tail4f778c.ts.net:8443/` (`index.html`, `404.html`, `noindex`). GitHub Pages
  не умеет HTTP 301/308 и проксирование; старая витрина, её сборка и ассеты удалены (ADR-007).

## Connection Center (Этап 1 плана авторизации)

- **Хранилище попыток** (`web/connection_attempts.py`): SQLite у каждого пользователя
  (`data/users/<id>/connection_attempts.db`, legacy — `data/connection_attempts.db`), WAL вне
  транзакции, TTL 15 минут, retention 24 часа, одна активная попытка на профиль и максимум 16
  активных на пользователя. Состояния: `pending → awaiting_user → exchanging → connected`,
  а также `failed/expired/cancelled`. Повторный callback/poll идемпотентен и возвращает текущий
  статус без повторного обмена токена. Секреты/`device_code`/`code_verifier` не отдаются в API.
- **API** (`web/routers/accounts.py`):
  - `GET /api/accounts` — поле `connection` с активной попыткой (без секретов), `needs_reauth`
    при `expired`, `server_configured`.
  - `POST /api/accounts/{id}/connect` — device: `qr_svg` (генерируется локально `web/qr.py`),
    `attempt_id`, `state`, `expires_at`; redirect: `url`, `redirect_uri`, `attempt_id` (nonce).
  - `POST /api/accounts/{id}/poll` — работает по `attempt_id` или `device_code`, соблюдает
    интервал (`PollTooSoon` → 429 + `Retry-After`), идемпотентен после завершения.
  - `GET /api/accounts/{id}/connections/{attempt_id}` — статус; `POST .../cancel` — отмена;
    `GET .../qr` — SVG. Ответы подключения с `Cache-Control: no-store` и `Referrer-Policy:
    no-referrer`.
  - `EventBus` публикует `account_connection`, SSE `/events` доставляет его как JSON с
    `kind: "account_connection"` и `data.profile_id/attempt_id/state`.
- **Типизированные ошибки**: `config_missing` (503), `config_invalid` (422), `access_denied`
  (403), `expired_token`/`attempt_expired` (410), `provider_verification_required` (409),
  `rate_limited` (429), `provider_unavailable` (502), `internal` (500 с `error_id`); ошибки
  подключения не становятся необработанными 500. Подробности проходят `redact_text`.
- **YTMusic**: общие серверные `YTMUSIC_OAUTH_CLIENT_ID/SECRET` подмешиваются во все профили
  через `ProfileSettings` (без записи в пользовательские settings); перед сохранением токена —
  preflight (`playlists` YouTube Data API v3), отказ провайдера не оставляет `connected`.
- **SoundCloud**: общие `SOUNDCLOUD_CLIENT_ID/SECRET`, redirect OAuth через постоянный callback;
  ошибка проверки браузера → `provider_verification_required`. Бесплатный браузерный вход —
  основной экран при `config_missing`/`browser_mode`: один paste-бокс, автоподбор обоих запросов,
  live-валидация с именем аккаунта, мобильная подсказка; ошибки разбора →
  `request_missing`/`page_missing`/`request_invalid`.
- **Spotify**: общие `SPOTIFY_CLIENT_ID/SECRET` включают redirect OAuth по умолчанию для всех
  профилей (auto-start вкладки как у SoundCloud, callback всегда `/oauth/spotify/callback`);
  без серверного приложения или при `SPOTIFY_AUTH_MODE=cookie` остаётся cookie-режим
  (`sp_dc`, проверка сразу при подключении, пустой ввод → `config_invalid`, отклонённая
  cookie → `expired_token`).
- **Frontend**: `ConnectWizardModal.tsx` восстанавливает активную попытку из `account.connection`,
  показывает QR/крупный код/таймер/отмену/повтор, поллит по `attempt_id` и возобновляет опрос по
  `visibilitychange`; `AccountCard.tsx` показывает баннер активной попытки и `needs_reauth`;
  `Accounts.tsx` слушает SSE `account_connection`, обновляет список и имеет fallback-poll.
  Гайды YTMusic/SoundCloud описывают общий серверный OAuth-клиент (без ввода client ID/secret).

## Текущее состояние (2026-12-24)

- Этапы плана авторизации/наблюдаемости завершены: Этап 1 (Connection Center, `18538a6`),
  Этап 2 (наблюдаемость B1, `cad265e`), Этап 3 (Telegram-алерты + health, `0b5aec9`). Отдельно —
  Pages-редирект на основной сайт (`2ded128`) и упрощение гайда Яндекса (`7c2a82c`).
- Релизы: `v0.6.0` (логи/журнал ошибок), `v0.7.0` (Telegram-алерты), `v0.8.0` (гайд Яндекса).
- Локальные проверки: `pytest tests/ -q` — **2669 passed, 1 skipped**;
  `pnpm -C frontend lint`, `i18n:check` (16 языков, 1722 сообщений), `test:unit` (23),
  `build`, `test:e2e` — зелёные.
- Production на `v0.10.1` (`3c5e33f`), контейнер `localhost/soundpush:prod-3c5e33fdc36f`, `https://soundpush.tail4f778c.ts.net:8443/`, `/health` → `{"ok":true}`; старый адрес `https://homeserver.tail4f778c.ts.net:8443/` временно разрешён и работает.
  Development — `https://soundpush-dev.tail4f778c.ts.net/` (только tailnet, ветка `dev`).
  `soundpush-deploy.timer` отключён, Production обновляется вручную на выбранный ref/digest;
  Telegram-алерты и healthcheck-таймер активны (healthcheck смотрит на новый Production-адрес).
- Открытые вопросы: закрытая регистрация/инвайты, git-история, живая проверка Яндекса.

## История состояния (2026-12-21)


- Последний коммит: `6cdd4e0` (fix release notes для root-истории); ранее — `42f2010` (убрана
  кнопка «Что нового»), `fe315c4` (WAL вне транзакции), `0b06961` (админка/has_credentials),
  `a4b8354`, `8dadf8a`, `db20a69` (мультиюзер).
- CI на `6cdd4e0` зелёный: `test`, `frontend`, `release` завершены успешно; release-шаг
  пропущен, потому что коммит не менял `RELEASE_PATHS`. Следующий push с изменениями app/frontend
  создаст первый GitHub Release (тег `v0.3.x` по истории).
- Локальные проверки: `pytest tests/ -q` — **2604 passed, 1 skipped**;
  `pnpm -C frontend lint`, `i18n:check` (16 языков, 1645 сообщений), `test:unit` (23),
  `build` — зелёные.
- Production-инстанс развёрнут на `homeserver` (см. `../AGENTS.md`), `/health` → `{"ok":true}`,
  публичный URL отвечает 200, `/api/auth/session` возвращает `multiuser: true` и 4 провайдера,
  админ-API без сессии — 401. В `users.db` production уже есть зарегистрированные пользователи,
  включая администратора; пароль/секреты в репозитории и документации не хранить.
- Регистрация в мультиюзере открыта; ссылку на инстанс не публиковать в открытом интернете.
  Возможное развитие — закрытая регистрация/инвайты (по решению пользователя).
- Открытые вопросы (ждут решения пользователя): переписывание git-истории для удаления старых
  файлов апстрима до `396a0db`; живая проверка Яндекса (`live_confidence.py`,
  `docs/providers/yandex-music.md`).

## Известные ловушки (проверено на багах)

- `SettingsStore.load()` всегда подмешивает `DEFAULT_SETTINGS` — не считать профиль настроенным
  по непустому словарю `load()`. Для админки/статуса использовать `Connector.has_credentials()`
  или статус коннектора (без сети для списков).
- `AccountProfileStore.create()` сохраняет в локальные настройки пути `_FILE_DEFAULTS`
  (`SPOTIFY_CACHE_FILE`, `YTMUSIC_AUTH_FILE`, `SOUNDCLOUD_TOKEN_FILE` и т.п.) — это не секреты
  и не признак подключения.
- `ProfileSettings.get()` для default-профиля подмешивает root settings/base env, локальные
  значения — нет; пути файлов профиля также приходят через `activate()` env.
- `PRAGMA journal_mode = WAL` — только вне транзакции; иначе на старом SQLite (production 3.13)
  падает запуск приложения в цикл рестартов.
- В `admin.py` валидация тела (`role`/`disabled`/`display_name`) должна идти до проверок
  self/last-admin; ответ `PATCH` обязан включать `saved_tracks_count`.
- `RequestSecurity` требует корректный `Host`/`Origin` и `X-SoundPush-Request`; в тестах
  `TestClient` без `base_url="http://127.0.0.1"` получает 400 из-за host `testserver`.
- Не подгоняй тесты удалением проверок; любые факты об API/лимитах — только проверенные,
  с датой в `docs/providers/<provider>.md`.
