"""FastAPI application for the web GUI (Phase 1).

Thin HTTP/SSE layer over the platform services (settings, events, sync,
accounts). Drives services, which drive the engine — it never reaches into the
engine directly.
"""

import asyncio
import os
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from ..services.account_profiles import AccountProfileStore
from ..services.events import EventBus
from ..services.features import FeatureFlags
from ..services.folders import FolderBrowser
from ..services.imports import ImportService
from ..services.playlist_backups import PlaylistBackupService, PlaylistBackupStore
from ..services.playlists import LinkStore
from ..services.resolve_cache import ResolveCacheStore
from ..services.settings import SettingsStore
from ..services.activity_history import RETENTION_KEY, ActivityHistory
from ..services.alerts import AlertService
from ..services.observability import ObservabilityService, configure_json_logging
from ..services.sync_service import SyncService
from ..services.syncs import SyncStore
from ..services.transfers import TransferService
from .access_log import install_oauth_access_log_filter
from .audit import AuditMutations
from .connection_attempts import ConnectionAttempts
from .profile_auth import ProfileAuth, router as profile_auth_router
from .request_context import RequestContext
from .security import RequestSecurity
from .user_auth import UserAuth, router as user_auth_router
from .workspaces import WorkspaceManager, WorkspaceProxy
from ..services.users import UserStore
from .routers import (
    accounts, admin as admin_router, events, folders, imports as imports_router,
    library as library_router,
    playlist_backups as playlist_backups_router, playlists,
    resolve_cache as resolve_cache_router, settings as settings_router, sync,
    syncs as syncs_router,
    transfers as transfers_router,
)

# Built React SPA (Vite output), served in production; in dev the vite server
# proxies /api and /events to this app instead.
_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"


def create_app(settings=None, bus=None, sync_service=None, links=None, transfers=None,
               syncs=None, resolve_cache=None, account_profiles=None,
               playlist_backups=None, imports=None, multiuser: bool | None = None) -> FastAPI:
    install_oauth_access_log_filter()
    configure_json_logging()
    # Read trusted host configuration before freezing filesystem policy.
    load_dotenv()
    if multiuser is None:
        multiuser = os.getenv("SOUNDPUSH_MULTIUSER", "").strip().lower() in {"1", "true", "yes", "on"}
    settings = settings or SettingsStore()
    settings.restrict_to(settings_router.MANAGED_KEYS)
    features = FeatureFlags.from_env()

    if multiuser:
        observability = ObservabilityService(settings.data_dir)
        alerts = AlertService(observability, settings.data_dir)
        user_store = UserStore(settings.data_dir)
        user_auth = UserAuth(user_store)
        workspaces = WorkspaceManager(
            settings.data_dir, user_store, observability=observability, features=features,
        )

        async def prune_observability():
            while True:
                await asyncio.to_thread(observability.prune)
                await asyncio.sleep(3600)

        @asynccontextmanager
        async def multiuser_lifespan(app: FastAPI):
            await workspaces.start_all()
            await alerts.start()
            observability_cleanup = asyncio.create_task(prune_observability())
            try:
                yield
            finally:
                observability_cleanup.cancel()
                with suppress(asyncio.CancelledError):
                    await observability_cleanup
                await alerts.stop()
                await workspaces.shutdown_all()

        app = FastAPI(title="SoundPush", lifespan=multiuser_lifespan)
        app.add_middleware(AuditMutations, history=WorkspaceProxy("activity_history"))
        app.add_middleware(RequestContext, observability=observability)
        app.add_middleware(
            RequestSecurity,
            settings=settings,
            profile_auth=user_auth,
            workspace_manager=workspaces,
            features=features,
        )
        app.state.multiuser = True
        app.state.features = features
        app.state.observability = observability
        app.state.alerts = alerts
        app.state.root_settings = settings
        app.state.user_store = user_store
        app.state.user_auth = user_auth
        app.state.profile_auth = user_auth
        app.state.workspaces = workspaces
        app.state.connection_attempts = WorkspaceProxy("connection_attempts")
        app.state.settings = WorkspaceProxy("settings")
        app.state.folders = WorkspaceProxy("folders")
        app.state.account_profiles = WorkspaceProxy("account_profiles")
        app.state.bus = WorkspaceProxy("bus")
        app.state.sync = WorkspaceProxy("sync")
        app.state.activity_history = WorkspaceProxy("activity_history")
        app.state.syncs = WorkspaceProxy("syncs")
        app.state.links = WorkspaceProxy("links")
        app.state.transfers = WorkspaceProxy("transfers")
        app.state.resolve_cache = WorkspaceProxy("resolve_cache")
        app.state.playlist_backups = WorkspaceProxy("playlist_backups")
        app.state.imports = WorkspaceProxy("imports")

        app.include_router(user_auth_router)
        app.include_router(library_router.router)
        app.include_router(admin_router.router)
        app.include_router(accounts.router)
        app.include_router(settings_router.router)
        app.include_router(folders.router)
        app.include_router(sync.router)
        app.include_router(syncs_router.router)
        app.include_router(events.router)
        app.include_router(playlists.router)
        app.include_router(playlist_backups_router.router)
        app.include_router(transfers_router.router)
        app.include_router(resolve_cache_router.router)
        app.include_router(imports_router.router)

        @app.get("/health")
        def health():
            return {"ok": True}

        if (_DIST / "assets").is_dir():
            app.mount("/assets", StaticFiles(directory=str(_DIST / "assets")), name="assets")

        @app.get("/{full_path:path}")
        def spa(full_path: str):
            if full_path.startswith(("api/", "events", "oauth/")):
                return JSONResponse({"detail": "not found"}, status_code=404)
            dist = _DIST.resolve()
            index = dist / "index.html"
            if full_path:
                candidate = (dist / full_path).resolve()
                if candidate != index.resolve() and dist in candidate.parents and candidate.is_file():
                    return FileResponse(str(candidate))
            if index.is_file() and dist in index.resolve().parents:
                html = index.read_text(encoding="utf-8").replace(
                    "</head>", '<meta name="soundpush-auth" content="required">\n</head>', 1,
                )
                return HTMLResponse(html, headers={"Cache-Control": "no-store"})
            return JSONResponse(
                {"detail": "frontend not built — run: pnpm -C frontend install && pnpm -C frontend build"},
                status_code=503,
            )

        return app

    configured_owner = ProfileAuth.owner_from_environment()
    observability = ObservabilityService(settings.data_dir)
    alerts = AlertService(observability, settings.data_dir)
    folder_browser = FolderBrowser(settings)
    profile_auth = ProfileAuth(settings.data_dir, configured_owner)
    bus = bus or EventBus()
    account_profiles = account_profiles or AccountProfileStore(settings)
    syncs = syncs or SyncStore(dir=Path(settings.env_path).parent, profiles=account_profiles)
    activity_history = ActivityHistory(settings.data_dir, retention=lambda: settings.get(RETENTION_KEY))
    sync_service = sync_service or SyncService(
        settings, bus, syncs, profiles=account_profiles, folders=folder_browser, history=activity_history,
        observability=observability, features=features,
    )
    links = links or LinkStore(dir=Path(settings.env_path).parent, profiles=account_profiles)
    transfers = transfers or TransferService(
        settings, bus, sync_service, profiles=account_profiles, observability=observability,
        features=features,
    )
    resolve_cache = resolve_cache or ResolveCacheStore(
        settings, sync_service, profiles=account_profiles
    )
    playlist_backups = playlist_backups or PlaylistBackupService(
        settings,
        sync_service,
        bus,
        PlaylistBackupStore(settings.data_dir, profiles=account_profiles, folders=folder_browser),
        profiles=account_profiles,
        observability=observability,
        features=features,
    )
    imports = imports or ImportService(
        bus=bus,
        settings=settings,
        sync=sync_service,
        profiles=account_profiles,
        observability=observability,
        features=features,
    )

    async def prune_history():
        while True:
            await asyncio.to_thread(activity_history.prune)
            await asyncio.to_thread(observability.prune)
            await asyncio.to_thread(app.state.connection_attempts.expire_stale)
            await asyncio.sleep(3600)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        profile_auth.announce_setup()
        bus.bind_loop(asyncio.get_running_loop())
        bus.attach_to_logs()
        # Surface the gitignored config (.env / docker env_file) to os.getenv so
        # the settings API shows the actual running defaults; the managed env
        # file + settings.json then take precedence.
        os.environ["SOUNDPUSH_ENV_FILE"] = settings.env_path
        settings.apply_to_env()
        account_profiles.capture_environment()
        app.state.connection_attempts.expire_stale()
        transfers.recover_history()
        await sync_service.start()
        await alerts.start()
        await playlist_backups.start()
        # Recover orphaned import jobs and prune stale terminal history.
        imports_service = getattr(app.state, "imports", None) or imports
        if imports_service is not None:
            await imports_service.recover_orphaned_jobs()
            await imports_service.cleanup_old_jobs()
        history_cleanup = asyncio.create_task(prune_history())
        try:
            yield
        finally:
            history_cleanup.cancel()
            with suppress(asyncio.CancelledError):
                await history_cleanup
            await alerts.stop()
            await playlist_backups.shutdown()
            await sync_service.shutdown()

    app = FastAPI(title="SoundPush", lifespan=lifespan)
    app.add_middleware(AuditMutations, history=activity_history)
    app.add_middleware(RequestContext, observability=observability)
    app.add_middleware(
        RequestSecurity, settings=settings, profile_auth=profile_auth, features=features,
    )
    app.state.multiuser = False
    app.state.features = features
    app.state.observability = observability
    app.state.alerts = alerts
    app.state.connection_attempts = ConnectionAttempts(settings.data_dir)
    app.state.profile_auth = profile_auth
    app.state.settings = settings
    app.state.folders = folder_browser
    app.state.account_profiles = account_profiles
    app.state.bus = bus
    app.state.sync = sync_service
    app.state.activity_history = activity_history
    app.state.syncs = syncs
    app.state.links = links
    app.state.transfers = transfers
    app.state.resolve_cache = resolve_cache
    app.state.playlist_backups = playlist_backups
    app.state.imports = imports

    app.include_router(profile_auth_router)
    app.include_router(accounts.router)
    app.include_router(settings_router.router)
    app.include_router(folders.router)
    app.include_router(sync.router)
    app.include_router(syncs_router.router)
    app.include_router(events.router)
    app.include_router(playlists.router)
    app.include_router(playlist_backups_router.router)
    app.include_router(transfers_router.router)
    app.include_router(resolve_cache_router.router)
    app.include_router(imports_router.router)

    @app.get("/health")
    def health():
        return {"ok": True}

    if (_DIST / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=str(_DIST / "assets")), name="assets")

    @app.get("/{full_path:path}")
    def spa(full_path: str):
        # Serve the SPA shell for any non-API path (client-side routing).
        if full_path.startswith(("api/", "events", "oauth/")):
            return JSONResponse({"detail": "not found"}, status_code=404)
        # Serve real files sitting at the dist root (favicons, etc.) before the SPA
        # shell. The containment check blocks path traversal out of the dist dir.
        dist = _DIST.resolve()
        index = dist / "index.html"
        if full_path:
            candidate = (dist / full_path).resolve()
            if candidate != index.resolve() and dist in candidate.parents and candidate.is_file():
                return FileResponse(str(candidate))
        if index.is_file() and dist in index.resolve().parents:
            if profile_auth.enabled:
                html = index.read_text(encoding="utf-8").replace(
                    "</head>", '<meta name="soundpush-auth" content="required">\n</head>', 1,
                )
                return HTMLResponse(html, headers={"Cache-Control": "no-store"})
            return FileResponse(str(index), headers={"Cache-Control": "no-cache"})
        return JSONResponse(
            {"detail": "frontend not built — run: pnpm -C frontend install && pnpm -C frontend build"},
            status_code=503,
        )

    return app


app = create_app()
