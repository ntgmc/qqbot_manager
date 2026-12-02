from __future__ import annotations

import asyncio
import inspect
from typing import Awaitable, Callable

from nonebot import logger

from plugins.bot_core.database import plugin_config, store
from plugins.bot_core.interaction import ConfigApplyError


PLUGIN_LABELS = {
    "manager_suite": "管理套件",
    "call_admin": "管理召唤",
    "operator_guess": "猜干员",
    "prts_difficulty": "PRTS 难度",
    "arknights_reminders": "截止提醒",
    "arknights_farming": "方舟刷图",
    "maa_download": "MAA 下载",
    "maibot_bridge": "MaiBot群聊",
    "codex_notify": "Codex通知",
}
PLUGIN_DEFAULTS = {
    "manager_suite": True,
    "call_admin": True,
    "operator_guess": False,
    "prts_difficulty": False,
    "arknights_reminders": False,
    "arknights_farming": False,
    "maa_download": False,
    "maibot_bridge": False,
    "codex_notify": False,
}
PLUGIN_ALIASES = {
    **{name: name for name in PLUGIN_LABELS},
    **{label: name for name, label in PLUGIN_LABELS.items()},
    "prts": "prts_difficulty",
    "arknights": "arknights_reminders",
    "刷图": "arknights_farming",
    "maa": "maa_download",
}

ReloadCallback = Callable[[], Awaitable[None] | None]
CacheCleanup = Callable[[], Awaitable[int]]


class PluginSettings:
    def __init__(self) -> None:
        allowed = self._environment_group_ids()
        self._allowed = allowed
        self._enabled = {
            plugin: set(allowed) if enabled else set()
            for plugin, enabled in PLUGIN_DEFAULTS.items()
        }
        self._reload_callbacks: dict[str, ReloadCallback] = {}
        self._cache_cleanups: dict[str, CacheCleanup] = {}
        self._load_lock = asyncio.Lock()
        self._save_lock = asyncio.Lock()

    @staticmethod
    def _environment_group_ids() -> set[int]:
        management_group_id = int(plugin_config.management_group_id)
        return {
            int(group_id)
            for group_id in plugin_config.managed_group_ids
            if int(group_id) != management_group_id
        }

    def allowed_group_ids(self) -> set[int]:
        return set(self._allowed)

    @staticmethod
    def resolve_plugin(value: str) -> str:
        plugin = PLUGIN_ALIASES.get(value.strip())
        if plugin is None:
            raise ValueError(
                "插件不存在。可用插件：" + "、".join(PLUGIN_LABELS.values())
            )
        return plugin

    def register_reload(self, plugin: str, callback: ReloadCallback) -> None:
        self._reload_callbacks[plugin] = callback

    def register_cache_cleanup(self, plugin: str, callback: CacheCleanup) -> None:
        self._cache_cleanups[plugin] = callback

    def can_clear_cache(self, plugin: str) -> bool:
        return plugin in self._cache_cleanups

    async def maintain(
        self, *, plugin: str, action: str, actor_id: int,
    ) -> int:
        async with self._save_lock:
            if plugin not in PLUGIN_LABELS:
                raise ValueError("插件不存在。")
            if action not in {"disable", "clear_cache", "disable_and_clear"}:
                raise ValueError("不支持的插件操作。")
            clear_cache = action != "disable"
            if clear_cache and not self.can_clear_cache(plugin):
                raise ValueError("此插件不支持清理缓存。")
            if action == "clear_cache" and self.group_ids(plugin):
                raise ValueError("请先在全部群停用插件，或选择“停用并清理”。")
            async with self._load_lock:
                await store.disable_plugin_groups(plugin=plugin, actor_id=actor_id)
                self._enabled[plugin] = set()
            await self._reload(plugin)
            return await self._cache_cleanups[plugin]() if clear_cache else 0

    async def load(self) -> None:
        async with self._load_lock:
            allowed = {
                int(row["group_id"])
                for row in await store.list_group_chat_settings()
                if bool(row["enabled"])
            }
            await store.ensure_plugin_group_settings(
                group_ids=allowed,
                defaults=PLUGIN_DEFAULTS,
                actor_id=int(plugin_config.owner_user_id),
            )
            enabled = {plugin: set() for plugin in PLUGIN_LABELS}
            for row in await store.list_plugin_group_settings():
                plugin = str(row["plugin"])
                group_id = int(row["group_id"])
                if (
                    plugin in enabled
                    and group_id in allowed
                    and bool(row["enabled"])
                ):
                    enabled[plugin].add(group_id)
            self._allowed = allowed
            self._enabled = enabled

    def group_ids(self, plugin: str) -> set[int]:
        return set(self._enabled.get(plugin, set())) & self.allowed_group_ids()

    def is_enabled(self, plugin: str, group_id: int) -> bool:
        return int(group_id) in self.group_ids(plugin)

    def is_group_enabled(self, group_id: int) -> bool:
        return int(group_id) in self._allowed

    async def set_group_enabled(
        self,
        *,
        group_id: int,
        enabled: bool,
        actor_id: int,
    ) -> None:
        await self.set_groups_enabled(group_ids={group_id}, enabled=enabled, actor_id=actor_id)

    async def set_groups_enabled(
        self, *, group_ids: set[int], enabled: bool, actor_id: int,
    ) -> None:
        async with self._save_lock:
            if not group_ids or any(group_id <= 0 for group_id in group_ids):
                raise ValueError("群号必须是正整数。")
            if int(plugin_config.management_group_id) in group_ids:
                raise ValueError("专用管理群不能作为受管群。")
            await store.set_group_chats_enabled(
                group_ids=sorted(group_ids), enabled=enabled, actor_id=actor_id,
            )
            try:
                await self.load()
                await self._reload_all()
            except Exception as error:
                raise ConfigApplyError() from error

    async def set_enabled(
        self,
        *,
        plugin: str,
        group_id: int,
        enabled: bool,
        actor_id: int,
    ) -> None:
        await self.set_many_enabled(
            plugin=plugin, group_ids={group_id}, enabled=enabled, actor_id=actor_id,
        )

    async def set_many_enabled(
        self, *, plugin: str, group_ids: set[int], enabled: bool, actor_id: int,
    ) -> None:
        async with self._save_lock:
            if plugin not in PLUGIN_LABELS:
                raise ValueError("插件不存在。")
            if not group_ids or not group_ids <= self.allowed_group_ids():
                raise ValueError("群聊尚未启用，请先使用“配置 群聊”开启。")
            async with self._load_lock:
                await store.set_plugin_groups_enabled(
                    plugin=plugin,
                    group_ids=sorted(group_ids),
                    enabled=enabled,
                    actor_id=actor_id,
                )
                groups = self._enabled.setdefault(plugin, set())
                if enabled:
                    groups.update(group_ids)
                else:
                    groups.difference_update(group_ids)
            await self._reload(plugin)

    async def _reload_all(self) -> None:
        failed = False
        for plugin in self._reload_callbacks:
            try:
                await self._reload(plugin)
            except ConfigApplyError:
                failed = True
        if failed:
            raise ConfigApplyError()

    async def _reload(self, plugin: str) -> None:
        callback = self._reload_callbacks.get(plugin)
        if callback is None:
            return
        try:
            result = callback()
            if inspect.isawaitable(result):
                await result
        except Exception as error:
            logger.exception(
                "应用群插件配置失败：plugin={}",
                plugin,
            )
            raise ConfigApplyError() from error


plugin_settings = PluginSettings()
