from __future__ import annotations

import asyncio
import inspect
from typing import Awaitable, Callable

from nonebot import logger

from .database import plugin_config, store


PLUGIN_LABELS = {
    "manager_suite": "管理套件",
    "call_admin": "管理召唤",
    "operator_guess": "猜干员",
    "prts_difficulty": "PRTS 难度",
    "arknights_reminders": "截止提醒",
    "maa_download": "MAA 下载",
    "maibot_bridge": "MaiBot群聊",
}
PLUGIN_DEFAULTS = {
    "manager_suite": True,
    "call_admin": True,
    "operator_guess": False,
    "prts_difficulty": False,
    "arknights_reminders": False,
    "maa_download": False,
    "maibot_bridge": False,
}
PLUGIN_ALIASES = {
    **{name: name for name in PLUGIN_LABELS},
    **{label: name for name, label in PLUGIN_LABELS.items()},
    "prts": "prts_difficulty",
    "arknights": "arknights_reminders",
    "maa": "maa_download",
}

ReloadCallback = Callable[[], Awaitable[None] | None]


class PluginSettings:
    def __init__(self) -> None:
        allowed = self._environment_group_ids()
        self._allowed = allowed
        self._enabled = {
            plugin: set(allowed) if enabled else set()
            for plugin, enabled in PLUGIN_DEFAULTS.items()
        }
        self._reload_callbacks: dict[str, ReloadCallback] = {}
        self._load_lock = asyncio.Lock()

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
        if group_id <= 0:
            raise ValueError("群号必须是正整数。")
        if group_id == int(plugin_config.management_group_id):
            raise ValueError("专用管理群不能作为受管群。")
        await store.set_group_chat_enabled(
            group_id=group_id,
            enabled=enabled,
            actor_id=actor_id,
        )
        await self.load()
        await self._reload_all()

    async def set_enabled(
        self,
        *,
        plugin: str,
        group_id: int,
        enabled: bool,
        actor_id: int,
    ) -> None:
        if plugin not in PLUGIN_LABELS:
            raise ValueError("插件不存在。")
        if group_id not in self.allowed_group_ids():
            raise ValueError("群聊尚未启用。先使用“配置 群聊”开启。")
        await store.set_plugin_group_enabled(
            plugin=plugin,
            group_id=group_id,
            enabled=enabled,
            actor_id=actor_id,
        )
        groups = self._enabled.setdefault(plugin, set())
        if enabled:
            groups.add(group_id)
        else:
            groups.discard(group_id)
        await self._reload(plugin)

    async def _reload_all(self) -> None:
        for plugin in self._reload_callbacks:
            await self._reload(plugin)

    async def _reload(self, plugin: str) -> None:
        callback = self._reload_callbacks.get(plugin)
        if callback is None:
            return
        try:
            result = callback()
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception(
                "应用群插件配置失败：plugin={}",
                plugin,
            )


plugin_settings = PluginSettings()
