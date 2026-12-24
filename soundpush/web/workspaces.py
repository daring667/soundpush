"""Per-user isolated service workspaces and ContextVar proxies for multi-user mode."""

from __future__ import annotations

import asyncio
import os
import shutil
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from ..engine.logs import Event, set_sink
from ..providers import SUPPORTED_PROVIDERS
from ..services.account_profiles import (
    PROVIDER_KEYS,
    SHARED_DEPLOYMENT_KEYS,
    AccountProfileStore,
)
from ..services.activity_history import RETENTION_KEY, ActivityHistory
from ..services.events import EventBus
from ..services.features import FeatureFlags
from ..services.folders import FolderBrowser
from ..services.imports import ImportService
from ..services.playlist_backups import PlaylistBackupService, PlaylistBackupStore
from ..services.playlists import LinkStore
from ..services.private_files import owner_only
from ..services.resolve_cache import ResolveCacheStore
from ..services.settings import SettingsStore
from ..services.sync_service import SyncService
from ..services.syncs import SyncStore
from ..services.transfers import TransferService
from .connection_attempts import ConnectionAttempts
from .routers import settings as settings_router

_current_workspace: ContextVar["UserWorkspace | None"] = ContextVar(
    "soundpush_workspace", default=None
)


def current_workspace() -> "UserWorkspace | None":
    return _current_workspace.get()


class WorkspaceProxy:
    """Delegate attribute access on app.state.<service> to the active user's workspace."""

    def __init__(self, attr: str):
        self._attr = attr

    def _target(self):
        ws = _current_workspace.get()
        if ws is None:
            raise RuntimeError(f"No active user workspace for '{self._attr}'")
        return getattr(ws, self._attr)

    def __getattr__(self, name: str):
        return getattr(self._target(), name)

    def __repr__(self) -> str:
        ws = _current_workspace.get()
        uid = ws.user_id if ws is not None else "none"
        return f"<WorkspaceProxy {self._attr} user={uid}>"


class UserWorkspace:
    """Complete isolated runtime state for a single authenticated user."""

    def __init__(self, user_id: str, root_dir: Path, manager: "WorkspaceManager"):
        self.user_id = user_id
        try:
            user = manager.user_store.get_user(user_id) if getattr(manager, "user_store", None) else None
        except Exception:
            user = None
        self.user_login = user.get("username") if isinstance(user, dict) else None
        self.observability = getattr(manager, "observability", None)
        self.data_dir = (root_dir / "users" / user_id).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        owner_only(self.data_dir, directory=True)
        downloads_dir = self.data_dir / "downloads"
        downloads_dir.mkdir(parents=True, exist_ok=True)
        owner_only(downloads_dir, directory=True)

        self.settings = SettingsStore(
            dir=self.data_dir,
            project_env=False,
            base_env=manager.base_env,
            managed_env_keys=manager.managed_env_keys,
        )
        self.settings.restrict_to(settings_router.MANAGED_KEYS)
        self.folders = FolderBrowser(self.settings, roots=[self.data_dir, downloads_dir])
        self.account_profiles = AccountProfileStore(
            self.settings,
            providers=SUPPORTED_PROVIDERS,
            base_environment=manager.base_env,
        )
        self.bus = EventBus()
        self.syncs = SyncStore(dir=self.data_dir, profiles=self.account_profiles)
        self.activity_history = ActivityHistory(
            self.data_dir, retention=lambda: self.settings.get(RETENTION_KEY)
        )
        self.sync = SyncService(
            self.settings,
            self.bus,
            self.syncs,
            profiles=self.account_profiles,
            folders=self.folders,
            history=self.activity_history,
            engine_lock=manager.engine_lock,
            engine_scope=lambda: manager.active_engine_scope(self),
            observability=self.observability,
            user_id=self.user_id,
            user_login=self.user_login,
            features=manager.features,
        )
        self.links = LinkStore(dir=self.data_dir, profiles=self.account_profiles)
        self.transfers = TransferService(
            self.settings, self.bus, self.sync, profiles=self.account_profiles,
            observability=self.observability, user_id=self.user_id, user_login=self.user_login,
            features=manager.features,
        )
        self.resolve_cache = ResolveCacheStore(
            self.settings, self.sync, profiles=self.account_profiles
        )
        self.playlist_backups = PlaylistBackupService(
            self.settings,
            self.sync,
            self.bus,
            PlaylistBackupStore(
                self.data_dir, profiles=self.account_profiles, folders=self.folders
            ),
            profiles=self.account_profiles,
            observability=self.observability,
            user_id=self.user_id,
            user_login=self.user_login,
            features=manager.features,
        )
        self.imports = ImportService(
            bus=self.bus,
            settings=self.settings,
            sync=self.sync,
            profiles=self.account_profiles,
            observability=self.observability,
            user_id=self.user_id,
            user_login=self.user_login,
            features=manager.features,
        )
        self.connection_attempts = ConnectionAttempts(self.data_dir)
        self._started = False
        self._history_task: asyncio.Task | None = None

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        self.bus.bind_loop(asyncio.get_running_loop())
        await asyncio.to_thread(self.connection_attempts.expire_stale)
        self.transfers.recover_history()
        await self.sync.start()
        await self.playlist_backups.start()
        await self.imports.recover_orphaned_jobs()
        await self.imports.cleanup_old_jobs()

        async def prune_loop() -> None:
            while True:
                await asyncio.to_thread(self.activity_history.prune)
                await asyncio.to_thread(self.connection_attempts.expire_stale)
                await asyncio.sleep(3600)

        self._history_task = asyncio.create_task(prune_loop())

    async def shutdown(self) -> None:
        if not self._started:
            return
        self._started = False
        loop = asyncio.get_running_loop()
        if self._history_task is not None:
            self._history_task.cancel()
            if self._history_task.get_loop() is loop:
                try:
                    await self._history_task
                except asyncio.CancelledError:
                    pass
            self._history_task = None
        await self.imports.shutdown()
        await self.transfers.shutdown()
        await self.playlist_backups.shutdown()
        await self.sync.shutdown()


class WorkspaceManager:
    """Lifecycle and ContextVar routing for per-user workspaces."""

    def __init__(self, root_dir: Path | str, user_store, observability=None, features=None):
        self.root_dir = Path(root_dir).resolve()
        self.observability = observability
        self.features = features or FeatureFlags()
        self.users_root = (self.root_dir / "users").resolve()
        self.users_root.mkdir(parents=True, exist_ok=True)
        owner_only(self.users_root, directory=True)
        self.user_store = user_store
        # Only deployment-level config is shared by every workspace. Personal
        # provider grants (tokens, cookies, token-file paths) in the process
        # environment must not become another listener's defaults, and must
        # not be re-projected by SettingsStore.apply_to_env().
        shared_env_keys = set(settings_router.PUBLIC_KEYS)
        for keys in SHARED_DEPLOYMENT_KEYS.values():
            shared_env_keys.update(keys)
        self.base_env = {
            key: value for key, value in os.environ.items() if key in shared_env_keys
        }
        provider_keys = set().union(*PROVIDER_KEYS.values())
        self.managed_env_keys = (
            set(settings_router.MANAGED_KEYS)
            | set(settings_router.PUBLIC_KEYS)
            | provider_keys
            | {"SOUNDPUSH_DATA_DIR", "SOUNDPUSH_ENV_FILE"}
        )
        self.engine_lock = asyncio.Lock()
        self._active_engine_ws: UserWorkspace | None = None
        self._workspaces: dict[str, UserWorkspace] = {}
        self._lock = asyncio.Lock()
        self._running = False

    @contextmanager
    def use_workspace(self, ws: UserWorkspace):
        token = _current_workspace.set(ws)
        try:
            yield ws
        finally:
            _current_workspace.reset(token)

    @contextmanager
    def active_engine_scope(self, ws: UserWorkspace):
        previous = self._active_engine_ws
        self._active_engine_ws = ws
        try:
            yield
        finally:
            self._active_engine_ws = previous

    def dispatch_log_event(self, event: Event) -> None:
        ws = _current_workspace.get() or self._active_engine_ws
        if ws is not None:
            ws.bus.publish(event)

    def install_log_sink(self) -> None:
        set_sink(self.dispatch_log_event)

    async def get_workspace(self, user_id: str, *, start: bool = True) -> UserWorkspace:
        ws = self._workspaces.get(user_id)
        if ws is not None:
            if start and self._running and not ws._started:
                with self.use_workspace(ws):
                    await ws.start()
            return ws
        async with self._lock:
            ws = self._workspaces.get(user_id)
            if ws is None:
                ws = UserWorkspace(user_id, self.root_dir, self)
                self._workspaces[user_id] = ws
            if start and self._running and not ws._started:
                with self.use_workspace(ws):
                    await ws.start()
            return ws

    def peek_workspace(self, user_id: str) -> UserWorkspace:
        """Non-async read-only access for admin inspection (without starting schedulers)."""
        ws = self._workspaces.get(user_id)
        if ws is None:
            ws = UserWorkspace(user_id, self.root_dir, self)
            self._workspaces[user_id] = ws
        return ws

    async def start_all(self) -> None:
        self._running = True
        self.install_log_sink()
        for user in self.user_store.list_users():
            if not user.get("disabled"):
                await self.get_workspace(user["id"], start=True)

    async def shutdown_all(self) -> None:
        self._running = False
        for ws in list(self._workspaces.values()):
            await ws.shutdown()
        self._workspaces.clear()

    async def delete_user_workspace(self, user_id: str) -> None:
        async with self._lock:
            ws = self._workspaces.pop(user_id, None)
        if ws is not None:
            await ws.shutdown()
            ws.connection_attempts.close()
        target = (self.users_root / user_id).resolve()
        if target.parent == self.users_root and target.exists():
            await asyncio.to_thread(shutil.rmtree, target, True)
