# AGENTS.md — SoundPush (форк SongMirror)

Репозиторий: `soundpush/` (Python-пакет и корень репозитория; upstream = `ahnafnafee/songmirror`).
Это форк MIT-проекта **SongMirror** (`https://github.com/ahnafnafee/songmirror`), ребрендированный в **SoundPush**, с адаптером **Яндекс Музыки** и **русской локалью** по плану
`../docs/PLAN_SOUNDPUSH_YANDEX.md` (этапы Y1–Y7). Продуктовый контекст — в `../SOUNDPUSH_BUILD_PROMPT.md`
и `../docs/PLAN_REVIEW.md` (не тащить оттуда Celery/SSE/PostgreSQL — см. план §6, §9).

## Карта репозитория

```text
soundpush/                    Python-пакет (корень репозитория — тоже soundpush/)
  engine/                      Ядро синхронизации/переносов
    targets/                   Адаптеры провайдеров (MirrorTarget), в т.ч. yandex.py, ytmusic.py, spotify_target.py
    matching.py                Нормализация и скоринг треков (романизация anyascii)
    resolve_cache.py           Кэш сопоставлений
    runner.py                  Прогон синхронизации
    archive.py, download*, ... архивы, скачивание для Jellyfin, прочее
  services/
    accounts/                  Коннекторы авторизации (Connector), в т.ч. yandex.py, ytmusic.py, spotify.py
    account_profiles.py        Реестр профилей провайдеров (PROVIDER_KEYS, _FILE_DEFAULTS, _provider_label)
    settings.py, playlists.py, transfers.py, sync_service.py, resolve_cache.py, ...
  web/
    routers/                   FastAPI-роутеры (/api/...)
    profile_auth.py            Owner sign-in (username + scrypt-хеш, cookie-сессия)
    security.py, audit.py, ...
frontend/                      React 19 + Vite 8 + TypeScript 6 + Tailwind 4 + i18next, SWR
  src/pages/                   Accounts, Playlists, Transfers, Sync, Settings, ...
  src/components/              UI-компоненты (включая ServiceLogo, AccountCard)
  src/lib/constants.ts         SERVICE_STYLES, serviceLogoId и пр.
  src/lib/likedTracks.ts       Контракт «любимых треков»
  src/i18n/locales/*.json      Каталоги переводов (en + 14 других локалей + ru.json)
  scripts/check-i18n.mjs, check-readmes.mjs, extract-i18n.mjs
  e2e/                         Playwright-сценарии с моками (без реальных аккаунтов)
tests/                         pytest-сьют (fakes, fixture-транспорты, без живых аккаунтов)
docs/                          Документация и гайды
  adding-a-provider.md         Главный чек-лист добавления провайдера (6 точек)
  providers/yandex-music.md    Разведка API Яндекса (обновлять по фактам)
  plans/, i18n/, design/       Планы и локализованные README
scripts/live_confidence.py     Живые проверки провайдеров (запускаются вручную, не в CI)
promo/, site/                  Маркетинговый сайт/промо — обычно вне задачи
```

**Важно про пути:** сам репозиторий лежит в `../soundpush/` относительно этого файла (или `soundpush/` от корня
рабочего пространства), а внутри него Python-пакет `soundpush/` и `frontend/`.

## Термины (из `CONTEXT.md`)

- **Authoritative group** — 2+ сервиса, чьи подтверждённые изменения вместе определяют логический плейлист.
- **Order authority** — член группы, задающий канонический порядок треков.
- **Mirror** — сервис, который только принимает изменения, но не влияет на состав/порядок.
- **Authority baseline** — последний доверенный снимок состава для различения добавлений/удалений.
  Не использовать слова «two-way mode», «master», «primary provider» в UI и документации.

## Команды

Бэкенд (Python ≥3.13, в репо есть `.venv` с Python 3.14; в CI — `uv`):

```bash
uv sync                                   # установка зависимостей
uv run pytest                             # весь сьют (в CI: uv run pytest)
.venv/bin/python -m pytest tests/ -q      # локальный запуск
.venv/bin/python -m pytest tests/test_connectors.py -q   # точечно
```

Фронтенд (pnpm, Node 22 в CI; локально подходит свежий Node):

```bash
pnpm -C frontend lint          # oxlint
pnpm -C frontend build         # tsc -b && vite build (typecheck + бандл)
pnpm -C frontend test:unit     # node --test
pnpm -C frontend i18n:check    # check-i18n.mjs + check-readmes.mjs
pnpm -C frontend i18n:extract  # пересобрать en-каталог из исходников
pnpm -C frontend test:e2e      # Playwright, моки; требует сборки/браузеров
pnpm -C frontend exec playwright install chromium   # если браузеров нет
```

Запуск приложения и живые проверки: `docker compose up` / `uvicorn` (см. `README.md`), `scripts/live_confidence.py`
(только вручную, с реальными аккаунтами; в CI не запускается).

## Архитектурные правила

- Ядро (`mirror_pair`, `reconcile`, `browse`, `transfer`, `runner`, роутеры) — провайдер-агностично. Поведение
  провайдера описывается его `MirrorTarget` и `Connector`, а не `if provider == ...` в ядре.
- Провайдер подключается через **6 точек** (детали — `docs/adding-a-provider.md`):
  1. `soundpush/engine/targets/<svc>.py` — `MirrorTarget` (+ resolve-cache path, native favorite hooks при необходимости);
  2. `soundpush/engine/targets/__init__.py` — `_REGISTRY`, `_CLASSES`, `_SOURCE_ORDER` (ISRC-богатые — первыми);
  3. `soundpush/services/accounts/<svc>.py` — `Connector` (`oauth_redirect` | `oauth_device` | `token_paste` | `api_key`);
  4. `soundpush/services/accounts/__init__.py` — `CONNECTORS`;
  5. `soundpush/services/account_profiles.py` — `PROVIDER_KEYS`, `_FILE_DEFAULTS`, `_provider_label` (без этого провайдер невидим в UI);
  6. брендинг фронта: `frontend/src/lib/constants.ts`, `ServiceLogo`, `AccountCard` (`SERVICE_BLURBS`), `Accounts.tsx` (`PROVIDERS`), `likedTracks.ts`, CSS-переменные.
- Чтение/запись плейлистов — постранично/по одному треку там, где это нужно для сохранения порядка (см. комментарии в `base.py`, `spotify_target.py`).
- Секреты хранятся в owner-private `SettingsStore` (`0600`), не логируются и не возвращаются в API.
- Тесты не должны ходить в реальные сервисы: используйте fakes/fixtures; живые проверки — только `scripts/live_confidence.py`.
- При добавлении провайдера следите за реестрами и тестами-паритетами: `tests/test_targets_accessors.py`,
  `tests/test_connectors.py`, `tests/test_shared_resolve_cache.py`, `tests/test_track_references.py`,
  `tests/test_favorite_tracks.py`, `tests/test_playlist_pages.py`.

## Яндекс Музыка — текущее состояние

- План: `../docs/PLAN_SOUNDPUSH_YANDEX.md` (этапы Y0–Y7). Факты об API: `docs/providers/yandex-music.md`.
- Файлы: `soundpush/engine/targets/yandex.py`, `soundpush/services/accounts/yandex.py`, `tests/test_yandex.py`,
  регистрации в `targets/__init__.py`, `accounts/__init__.py`, `account_profiles.py`, фронтовые `constants.ts`,
  `likedTracks.ts`, `Accounts.tsx`, `ServiceLogo.tsx`, `types.ts`, `api.ts`, `languages.ts`, `ru.json`.
- Авторизация: `auth_kind = "oauth_device"` (device flow через `yandex-music`), запасной путь — вставка токена
  `YANDEX_OAUTH_TOKEN`; пароль у пользователя не спрашивать.
- Идентификатор трека для записи: `track_id:album_id` (см. `yandex.py`); плейлисты — по `kind` (+ `user_id`).
- Запись в плейлист требует актуальной `revision`: при конфликте — перечитать плейлист и повторить.
  `replay_chronology = None` (исторические даты не выставляются).
- ISRC у Яндекса может отсутствовать/быть неполным — матчинг опирается на `track_key` + `anyascii`-романизацию
  по образцу `ytmusic.py`. Перед использованием `native_isrc_map()` проверь наличие ISRC на реальных данных.
- Русская локаль: `frontend/src/i18n/locales/ru.json`; `ru` добавлен в `languages.ts`.
- Изменения в общих файлах держи минимальными (1–3 строки), чтобы не конфликтовать с будущими обновлениями
  (план §8). Не трогай `engine/matching.py`, `runner.py`, `base.py` без необходимости; калибруй `resolve()` своего адаптера.

## Правила фронтенда и i18n

- Все строки UI — через i18next-ключи; новые подписи `Field(...)` и `SERVICE_BLURBS` экстрактор `i18n:extract`
  берёт из Python-коннекторов. После новых строк прогони `pnpm -C frontend i18n:extract` и добавь переводы
  во **все** локали (`en` + 15 остальных, включая `ru`), иначе `i18n:check` упадёт.
- `check-readmes.mjs` сверяет `README.md` с 14 локализованными копиями (`docs/i18n/README.*.md`) и резолвит
  локальные ссылки. Не правь `README.md` без синхронного обновления всех копий; ссылки — только на пути из `git ls-files`.
- После изменений фронта: `pnpm -C frontend lint`, `i18n:check`, `build`; для e2e — `test:e2e`.

## Состояние проверок (2026-12-20)

Зелёные: `.venv/bin/python -m pytest tests/ -q` — 2597 passed, 1 skipped;
`pnpm -C frontend lint`, `pnpm -C frontend i18n:check`, `pnpm -C frontend build`.

Что было починено после первичной интеграции Яндекса:
- в `engine/track_references.py` добавлены `yandex` (хост `music.yandex.*`, ссылки `/album/<album>/track/<track>` и `/track/<track>`,
  канонический id `track:album`) и покрытие в `tests/test_track_references.py`;
- тест `tests/test_shared_resolve_cache.py` теперь делает `monkeypatch.chdir(tmp_path)`, чтобы легаси-профили
  не подхватывали реальные `*_resolve_cache.json` из рабочего каталога разработчика;
- 6 новых ключей `YandexConnector` переведены во все 16 локалей (en + 15).

Остаётся из плана Y1–Y7: живая проверка ISRC/лимитов Яндекса (`docs/providers/yandex-music.md`),
`SERVICE_BLURBS` для Яндекса в `AccountCard.tsx` и прогон `live_confidence.py` с реальным аккаунтом.
Не подгоняй тесты удалением проверок; новые факты об API фиксируй в `docs/providers/yandex-music.md`.
