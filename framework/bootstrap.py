from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, SecretStr

from .configuration import CommandManager
from .dispatcher import CommandRegistry, Dispatcher
from .events import EventBus
from .limits import SQLiteRateLimiter
from .milky import (
    MilkyBotService,
    MilkyNoneBotBridge,
    MilkyRoleResolver,
    install_nonebot_entrypoint,
)
from .models import Role, StandardEvent
from .storage import SQLiteStateStore
from .timers import TimerScheduler
from .web import FrameworkWebAPI, NoneBotWebMount, bearer_token_authorizer


class _NoneBotFrameworkConfig(BaseModel):
    framework_owner_token: SecretStr | None = None
    framework_runtime_mode: str | None = None
    owner_user_id: int | None = None
    super_admin_user_ids: set[int] = Field(default_factory=set)
    framework_database_path: Path = Path("data/custom_framework.sqlite3")
    framework_web_host: str = "127.0.0.1"
    framework_web_port: int = 8081


@dataclass(frozen=True, slots=True)
class FrameworkSettings:
    owner_token: str = field(repr=False)
    owner_user_id: int
    database_path: Path = Path("data/custom_framework.sqlite3")
    web_host: str = "127.0.0.1"
    web_port: int = 8081
    super_admin_user_ids: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        token = _secret_text(self.owner_token, "FRAMEWORK_OWNER_TOKEN")
        if len(token.encode("utf-8")) < 32:
            raise ValueError("FRAMEWORK_OWNER_TOKEN must be at least 32 bytes")
        host = str(self.web_host).strip()
        if not host:
            raise ValueError("FRAMEWORK_WEB_HOST cannot be empty")
        port = _integer(self.web_port, "FRAMEWORK_WEB_PORT")
        if not 0 <= port <= 65_535:
            raise ValueError("FRAMEWORK_WEB_PORT must be between 0 and 65535")
        owner_id = _positive_id(self.owner_user_id, "OWNER_USER_ID")
        super_admin_ids = tuple(
            sorted(
                {
                    _positive_id(value, "SUPER_ADMIN_USER_IDS")
                    for value in self.super_admin_user_ids
                }
            )
        )
        database_path = Path(
            _text(self.database_path, "FRAMEWORK_DATABASE_PATH")
        )

        object.__setattr__(self, "owner_token", token)
        object.__setattr__(self, "owner_user_id", owner_id)
        object.__setattr__(self, "database_path", database_path)
        object.__setattr__(self, "web_host", host)
        object.__setattr__(self, "web_port", port)
        object.__setattr__(self, "super_admin_user_ids", super_admin_ids)

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any] | object) -> FrameworkSettings:
        return cls(
            owner_token=_setting(values, "FRAMEWORK_OWNER_TOKEN"),
            owner_user_id=_setting(values, "OWNER_USER_ID"),
            database_path=Path(
                _text(
                    _setting(
                        values,
                        "FRAMEWORK_DATABASE_PATH",
                        "data/custom_framework.sqlite3",
                    ),
                    "FRAMEWORK_DATABASE_PATH",
                )
            ),
            web_host=_text(
                _setting(values, "FRAMEWORK_WEB_HOST", "127.0.0.1"),
                "FRAMEWORK_WEB_HOST",
            ),
            web_port=_setting(values, "FRAMEWORK_WEB_PORT", 8081),
            super_admin_user_ids=_id_list(
                _setting(values, "SUPER_ADMIN_USER_IDS", ())
            ),
        )

    @classmethod
    def from_nonebot(cls, driver: Any | None = None) -> FrameworkSettings:
        if driver is not None and not _is_active_nonebot_driver(driver):
            return cls.from_mapping(driver.config)
        config = _nonebot_framework_config()
        return cls(
            owner_token=config.framework_owner_token,
            owner_user_id=config.owner_user_id,
            database_path=config.framework_database_path,
            web_host=config.framework_web_host,
            web_port=config.framework_web_port,
            super_admin_user_ids=tuple(config.super_admin_user_ids),
        )


def is_nonebot_framework_web_configured(driver: Any | None = None) -> bool:
    return nonebot_framework_runtime_mode(driver) == "web"


def nonebot_framework_runtime_mode(driver: Any | None = None) -> str:
    if driver is not None and not _is_active_nonebot_driver(driver):
        return _framework_runtime_mode(
            _setting(driver.config, "FRAMEWORK_RUNTIME_MODE", None),
            _setting(driver.config, "FRAMEWORK_OWNER_TOKEN", None),
        )
    config = _nonebot_framework_config()
    return _framework_runtime_mode(
        config.framework_runtime_mode,
        config.framework_owner_token,
    )


@dataclass(slots=True)
class FrameworkRuntime:
    settings: FrameworkSettings
    state_store: SQLiteStateStore
    limiter: SQLiteRateLimiter
    dispatcher: Dispatcher
    event_bus: EventBus
    manager: CommandManager
    scheduler: TimerScheduler
    bridge: MilkyNoneBotBridge
    web_mount: NoneBotWebMount
    _started: bool = field(default=False, init=False)
    _closed: bool = field(default=False, init=False)

    @property
    def active(self) -> bool:
        return self._started and not self._closed

    @property
    def closed(self) -> bool:
        return self._closed

    async def start(self) -> None:
        if self._closed:
            raise RuntimeError("framework runtime is closed")
        if self._started:
            return
        await self.web_mount.start()
        try:
            await self.event_bus.startup()
            await self.scheduler.start()
        except Exception:
            await self.scheduler.stop()
            await self.web_mount.stop()
            raise
        self._started = True

    async def stop(self) -> None:
        if self._closed:
            return
        try:
            if self._started:
                await self.scheduler.stop()
                await self.event_bus.shutdown()
        finally:
            self._started = False
            try:
                await self.web_mount.stop()
            finally:
                try:
                    await self.limiter.close()
                finally:
                    await self.state_store.close()
                    self._closed = True


@dataclass(slots=True)
class FrameworkWebRuntime:
    settings: FrameworkSettings
    state_store: SQLiteStateStore
    manager: CommandManager
    web_mount: NoneBotWebMount
    _closed: bool = field(default=False, init=False)

    @property
    def active(self) -> bool:
        return self.web_mount.active and not self._closed

    @property
    def closed(self) -> bool:
        return self._closed

    async def start(self) -> None:
        if self._closed:
            raise RuntimeError("framework web runtime is closed")
        await self.web_mount.start()

    async def stop(self) -> None:
        if self._closed:
            return
        try:
            await self.web_mount.stop()
        finally:
            await self.state_store.close()
            self._closed = True


def _create_web_mount(
    settings: FrameworkSettings,
    dispatcher: Dispatcher,
) -> tuple[CommandManager, NoneBotWebMount]:
    manager = CommandManager(dispatcher)
    return manager, NoneBotWebMount(
        FrameworkWebAPI(
            manager,
            bearer_token_authorizer(settings.owner_token),
        ),
        host=settings.web_host,
        port=settings.web_port,
    )


def install_nonebot_framework_web(
    settings: FrameworkSettings | None = None,
    *,
    driver: Any | None = None,
) -> FrameworkWebRuntime:
    if driver is None:
        from nonebot import get_driver

        driver = get_driver()
    settings = settings or FrameworkSettings.from_nonebot(driver)
    state_store = SQLiteStateStore(settings.database_path)
    manager, web_mount = _create_web_mount(
        settings,
        Dispatcher(CommandRegistry(), state_store=state_store),
    )
    runtime = FrameworkWebRuntime(
        settings=settings,
        state_store=state_store,
        manager=manager,
        web_mount=web_mount,
    )
    driver.on_startup(runtime.start)
    driver.on_shutdown(runtime.stop)
    return runtime


def install_nonebot_framework(
    settings: FrameworkSettings | None = None,
    *,
    driver: Any | None = None,
) -> FrameworkRuntime:
    if driver is None:
        from nonebot import get_driver

        driver = get_driver()
    settings = settings or FrameworkSettings.from_nonebot(driver)
    state_store = SQLiteStateStore(settings.database_path)
    limiter = SQLiteRateLimiter(settings.database_path)
    dispatcher = Dispatcher(
        CommandRegistry(),
        limiter=limiter,  # type: ignore[arg-type]
        state_store=state_store,
    )
    dispatcher.services.register("milky", MilkyBotService())
    event_bus = EventBus(dispatcher)
    manager, web_mount = _create_web_mount(settings, dispatcher)
    role_resolver = MilkyRoleResolver(
        owner_ids=(settings.owner_user_id,),
        super_admin_ids=settings.super_admin_user_ids,
    )

    async def resolve_timer_roles(
        event: StandardEvent,
    ) -> tuple[Role, Role | str]:
        from nonebot import get_bot

        bot = get_bot(str(event.bot_id))
        _, bot_role = await role_resolver(bot, event)  # type: ignore[arg-type]
        return Role.OWNER, bot_role

    scheduler = TimerScheduler(
        event_bus,
        manager.repository,
        role_resolver=resolve_timer_roles,
    )
    manager.on_publish = scheduler.reload
    bridge = install_nonebot_entrypoint(
        event_bus,
        role_resolver=role_resolver,
        lifecycle=False,
    )
    runtime = FrameworkRuntime(
        settings=settings,
        state_store=state_store,
        limiter=limiter,
        dispatcher=dispatcher,
        event_bus=event_bus,
        manager=manager,
        scheduler=scheduler,
        bridge=bridge,
        web_mount=web_mount,
    )
    driver.on_startup(runtime.start)
    driver.on_shutdown(runtime.stop)
    return runtime


_MISSING = object()


def _nonebot_framework_config() -> _NoneBotFrameworkConfig:
    from nonebot import get_plugin_config

    return get_plugin_config(_NoneBotFrameworkConfig)


def _is_active_nonebot_driver(driver: Any) -> bool:
    from nonebot import get_driver

    try:
        return driver is get_driver()
    except ValueError:
        return False


def _setting(
    values: Mapping[str, Any] | object,
    name: str,
    default: Any = _MISSING,
) -> Any:
    candidates = (name, name.lower())
    if isinstance(values, Mapping):
        for candidate in candidates:
            if candidate in values:
                return values[candidate]
    else:
        for candidate in candidates:
            if hasattr(values, candidate):
                return getattr(values, candidate)
    if default is _MISSING:
        raise ValueError(f"{name} is required")
    return default


def _secret_text(value: Any, name: str) -> str:
    getter = getattr(value, "get_secret_value", None)
    if callable(getter):
        value = getter()
    return _text(value, name)


def _optional_secret_text(value: Any) -> str:
    if value is None:
        return ""
    getter = getattr(value, "get_secret_value", None)
    if callable(getter):
        value = getter()
    return str(value).strip()


def _framework_runtime_mode(value: Any, token: Any) -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        return "web" if _optional_secret_text(token) else "off"
    mode = _text(value, "FRAMEWORK_RUNTIME_MODE").lower()
    if mode not in {"off", "web", "full"}:
        raise ValueError("FRAMEWORK_RUNTIME_MODE must be off, web, or full")
    if mode != "off" and not _optional_secret_text(token):
        raise ValueError(
            "FRAMEWORK_OWNER_TOKEN is required when FRAMEWORK_RUNTIME_MODE is enabled"
        )
    return mode


def _text(value: Any, name: str) -> str:
    if not isinstance(value, (str, Path)):
        raise ValueError(f"{name} must be a string")
    result = str(value).strip()
    if not result:
        raise ValueError(f"{name} cannot be empty")
    return result


def _integer(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    try:
        return int(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{name} must be an integer") from error


def _positive_id(value: Any, name: str) -> int:
    result = _integer(value, name)
    if result <= 0:
        raise ValueError(f"{name} must contain positive QQ numbers")
    return result


def _id_list(value: Any) -> tuple[int, ...]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as error:
            raise ValueError("SUPER_ADMIN_USER_IDS must be a JSON array") from error
    if value is None:
        return ()
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise ValueError("SUPER_ADMIN_USER_IDS must be a list")
    return tuple(_positive_id(item, "SUPER_ADMIN_USER_IDS") for item in value)
