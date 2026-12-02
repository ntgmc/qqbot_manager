from __future__ import annotations

import asyncio
import time
from typing import Any

from nonebot.adapters.milky import Bot

from plugins.bot_core.database import DEFAULT_MANAGEMENT_GROUP_ID, plugin_config, store
from plugins.bot_core.interaction import InputError, PermissionDenied, role_allows, role_is_above
from plugins.bot_core.plugin_settings import plugin_settings


ROLE_HINT_CACHE_TTL_SECONDS = 30.0


def map_group_role(role: Any) -> str:
    value = str(role)
    if value == "owner":
        return "group_owner"
    if value == "admin":
        return "admin"
    return "member"


class PermissionService:
    def __init__(self) -> None:
        self._super_admins: frozenset[int] = frozenset(
            int(user_id) for user_id in plugin_config.super_admin_user_ids
        )
        self._aliases: dict[str, int] = {}
        self._management_group_assignments: dict[int, int] = {}
        self._hint_cache: dict[
            tuple[int | None, int, bool], tuple[float, bool]
        ] = {}
        self._primary_management_group_id = DEFAULT_MANAGEMENT_GROUP_ID
        self._refresh_lock = asyncio.Lock()
        self._initialized = False

    async def initialize(self) -> None:
        async with self._refresh_lock:
            database_admins = {
                int(row["user_id"]) for row in await store.list_super_admins()
            }
            self._super_admins = frozenset(
                {int(user_id) for user_id in plugin_config.super_admin_user_ids}
                | database_admins
            )
            self._aliases = {
                str(row["alias"]): int(row["group_id"])
                for row in await store.list_group_aliases()
            }
            self._management_group_assignments = (
                await store.list_management_group_assignments()
            )
            primary = await store.get_primary_management_group()
            self._primary_management_group_id = int(primary["id"])
            self._hint_cache.clear()
            self._initialized = True

    async def ensure_initialized(self) -> None:
        if not self._initialized:
            await self.initialize()

    async def refresh_super_admins(self) -> None:
        await self.initialize()

    async def refresh_aliases(self) -> None:
        await self.initialize()

    async def refresh_management_groups(self) -> None:
        await self.initialize()

    def management_group_id_for(self, group_id: int) -> int:
        return self._management_group_assignments.get(
            group_id,
            DEFAULT_MANAGEMENT_GROUP_ID,
        )

    def is_primary_management_group_target(self, group_id: int) -> bool:
        return (
            self.management_group_id_for(group_id)
            == self._primary_management_group_id
        )

    async def role_for_management_entry(
        self,
        bot: Bot,
        user_id: int,
        *,
        target_group_id: int | None,
        known_role: str | None = None,
    ) -> str:
        role = (
            known_role
            if known_role is not None
            else await self.role_for_group(
                bot,
                user_id,
                int(plugin_config.management_group_id),
            )
        )
        if (
            role == "member"
            and (
                target_group_id is None
                or self.is_primary_management_group_target(target_group_id)
            )
        ):
            return "admin"
        return role

    async def effective_super_admin_ids(self) -> frozenset[int]:
        await self.ensure_initialized()
        return self._super_admins

    def cached_super_admin_ids(self) -> frozenset[int]:
        return self._super_admins

    async def alias_map(self) -> dict[str, int]:
        await self.ensure_initialized()
        return dict(self._aliases)

    async def role_for_group(
        self,
        bot: Bot,
        user_id: int,
        group_id: int,
        *,
        missing_as_member: bool = False,
        no_cache: bool = False,
    ) -> str:
        if user_id == int(plugin_config.owner_user_id):
            return "owner"
        if user_id in await self.effective_super_admin_ids():
            return "super_admin"
        try:
            member = await bot.get_group_member_info(
                group_id=group_id,
                user_id=user_id,
                no_cache=no_cache,
            )
        except Exception as error:
            try:
                members = await bot.get_group_member_list(
                    group_id=group_id,
                    no_cache=no_cache,
                )
            except Exception:
                raise PermissionDenied("无法确认你在目标群的角色。") from error
            for member in members:
                if int(getattr(member, "user_id", -1)) == user_id:
                    return map_group_role(getattr(member, "role", "member"))
            if missing_as_member:
                return "member"
            raise PermissionDenied("无法确认你在目标群的角色。") from error
        return map_group_role(getattr(member, "role", "member"))

    async def role_for_global(self, bot: Bot, user_id: int) -> str:
        if user_id == int(plugin_config.owner_user_id):
            return "owner"
        if user_id in await self.effective_super_admin_ids():
            return "super_admin"
        best = "member"
        for group_id in sorted(target_group_ids()):
            try:
                role = await self.role_for_group(bot, user_id, group_id)
            except PermissionDenied:
                continue
            if role == "group_owner":
                return role
            if role == "admin":
                best = role
        return best

    async def roles_for_group(
        self,
        bot: Bot,
        user_ids: tuple[int, ...],
        group_id: int,
        *,
        missing_as_member: bool = False,
        no_cache: bool = False,
    ) -> dict[int, str]:
        roles: dict[int, str] = {}
        pending: list[int] = []
        super_admins = await self.effective_super_admin_ids()
        for user_id in user_ids:
            if user_id == int(plugin_config.owner_user_id):
                roles[user_id] = "owner"
            elif user_id in super_admins:
                roles[user_id] = "super_admin"
            else:
                pending.append(user_id)
        if not pending:
            return roles
        try:
            members = await bot.get_group_member_list(
                group_id=group_id,
                no_cache=no_cache,
            )
        except Exception:
            for user_id in pending:
                roles[user_id] = await self.role_for_group(
                    bot,
                    user_id,
                    group_id,
                    missing_as_member=missing_as_member,
                    no_cache=no_cache,
                )
            return roles
        member_roles = {
            int(getattr(member, "user_id", -1)): map_group_role(
                getattr(member, "role", "member")
            )
            for member in members
        }
        for user_id in pending:
            if user_id in member_roles:
                roles[user_id] = member_roles[user_id]
            elif missing_as_member:
                roles[user_id] = "member"
        return roles

    async def can_use_help_hint(
        self,
        bot: Bot,
        *,
        user_id: int,
        group_id: int | None,
        management_entry: bool = False,
    ) -> bool:
        if user_id == int(plugin_config.owner_user_id):
            return True
        if user_id in await self.effective_super_admin_ids():
            return True
        cache_key = (group_id, user_id, management_entry)
        now = time.monotonic()
        cached = self._hint_cache.get(cache_key)
        if cached is not None and now - cached[0] < ROLE_HINT_CACHE_TTL_SECONDS:
            return cached[1]
        if group_id is None:
            role = await self.role_for_global(bot, user_id)
        else:
            try:
                role = await self.role_for_group(bot, user_id, group_id)
            except PermissionDenied:
                role = "member"
            if management_entry and group_id == int(plugin_config.management_group_id):
                role = await self.role_for_management_entry(
                    bot,
                    user_id,
                    target_group_id=None,
                    known_role=role,
                )
        allowed = role in ("admin", "group_owner")
        self._hint_cache[cache_key] = (now, allowed)
        return allowed

    async def require_role(
        self,
        bot: Bot,
        *,
        user_id: int,
        minimum_role: str,
        group_id: int | None,
        known_role: str | None = None,
        no_cache: bool = False,
    ) -> str:
        if user_id == int(plugin_config.owner_user_id):
            role = "owner"
        elif user_id in await self.effective_super_admin_ids():
            role = "super_admin"
        elif known_role is not None:
            role = known_role
        elif minimum_role in {"super_admin", "owner"}:
            role = "member"
        elif group_id is not None:
            role = await self.role_for_group(bot, user_id, group_id, no_cache=no_cache)
        else:
            role = await self.role_for_global(bot, user_id)
        if not role_allows(role, minimum_role):
            labels = {
                "admin": "管理",
                "group_owner": "群主",
                "super_admin": "超管",
                "owner": "所有者",
            }
            raise PermissionDenied(f"此命令需要{labels[minimum_role]}权限。")
        return role

    async def require_lower_target(
        self,
        bot: Bot,
        *,
        actor_id: int,
        actor_role: str,
        target_user_id: int,
        group_id: int,
        missing_as_member: bool = False,
        known_role: str | None = None,
    ) -> str:
        if target_user_id == int(bot.self_id):
            raise InputError("不能操作 Bot 自身。")
        if target_user_id == actor_id:
            raise InputError("不能操作自己。")
        try:
            target_role = (
                known_role
                if known_role is not None
                else await self.role_for_group(
                    bot,
                    target_user_id,
                    group_id,
                    missing_as_member=missing_as_member,
                )
            )
        except PermissionDenied as error:
            raise PermissionDenied(
                f"无法确认目标成员 {target_user_id} 在目标群的角色。"
            ) from error
        if not role_is_above(actor_role, target_role):
            raise PermissionDenied("只能操作权限低于自己的成员。")
        return target_role


def target_group_ids(management_group_id: int | None = None) -> set[int]:
    group_ids = plugin_settings.group_ids("manager_suite")
    if management_group_id is None:
        return group_ids
    return {
        group_id
        for group_id in group_ids
        if permissions.management_group_id_for(group_id) == management_group_id
    }


permissions = PermissionService()
