from __future__ import annotations

import asyncio
import re
import time
import unicodedata
from dataclasses import dataclass

from nonebot import get_driver, logger, on_type
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import (
    GroupInvitedJoinRequestEvent,
    GroupJoinRequestEvent,
    GroupMemberIncreaseEvent,
    GroupMessageEvent,
)
from nonebot.adapters.milky.message import MessageSegment

from .database import DEFAULT_MANAGEMENT_GROUP_ID, plugin_config, store
from .interaction import new_operation_id
from .permissions import permissions, target_group_ids


ZERO_WIDTH = re.compile("[\u200b-\u200f\u2060\ufeff]")
SEPARATORS = re.compile(r"[\s\-_.·•,，。!！?？:：;；/\\|、]+")


def normalize_forbidden_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).lower()
    normalized = ZERO_WIDTH.sub("", normalized)
    return SEPARATORS.sub("", normalized)


@dataclass(frozen=True, slots=True)
class ManagementGroupPolicy:
    forbidden_sync_enabled: bool
    welcome_text: str
    welcome_enabled: bool


@dataclass(frozen=True, slots=True)
class GroupWelcomePolicy:
    welcome_text: str | None
    welcome_enabled: bool | None


@dataclass(frozen=True, slots=True)
class PolicySnapshot:
    blacklists: dict[int, frozenset[int]]
    words: tuple[tuple[int, int, int | None, str], ...]
    whitelist: frozenset[tuple[int, int]]
    settings: dict[int, ManagementGroupPolicy]
    assignments: dict[int, int]
    welcome_overrides: dict[int, GroupWelcomePolicy]

    def management_group_id_for(self, group_id: int) -> int:
        return self.assignments.get(group_id, DEFAULT_MANAGEMENT_GROUP_ID)

    def blacklist_for(self, group_id: int) -> frozenset[int]:
        return self.blacklists.get(self.management_group_id_for(group_id), frozenset())

    def settings_for(self, group_id: int) -> ManagementGroupPolicy:
        settings = self.settings.get(
            self.management_group_id_for(group_id),
            ManagementGroupPolicy(False, "", False),
        )
        override = self.welcome_overrides.get(group_id)
        if override is None:
            return settings
        return ManagementGroupPolicy(
            forbidden_sync_enabled=settings.forbidden_sync_enabled,
            welcome_text=(
                override.welcome_text
                if override.welcome_text is not None
                else settings.welcome_text
            ),
            welcome_enabled=(
                override.welcome_enabled
                if override.welcome_enabled is not None
                else settings.welcome_enabled
            ),
        )


class PolicyCache:
    def __init__(self) -> None:
        self.snapshot = PolicySnapshot(
            {}, (), frozenset(), {}, {}, {}
        )
        self._lock = asyncio.Lock()
        self._initialized = False

    async def refresh(self) -> None:
        async with self._lock:
            (
                blacklists,
                words,
                whitelist,
                settings,
                assignments,
                welcome_overrides,
            ) = await asyncio.gather(
                store.list_blacklist_ids_by_management_group(),
                store.list_forbidden_words(),
                store.get_whitelist_pairs(),
                store.list_global_settings(),
                store.list_management_group_assignments(),
                store.list_group_welcome_settings(),
            )
            self.snapshot = PolicySnapshot(
                blacklists=blacklists,
                words=tuple(
                    (
                        int(row["id"]),
                        int(row["group_id"]),
                        (
                            int(row["management_group_id"])
                            if row["management_group_id"] is not None
                            else None
                        ),
                        str(row["normalized_word"]),
                    )
                    for row in words
                ),
                whitelist=frozenset(whitelist),
                settings={
                    management_group_id: ManagementGroupPolicy(
                        forbidden_sync_enabled=bool(value["forbidden_sync_enabled"]),
                        welcome_text=str(value["welcome_text"]),
                        welcome_enabled=bool(value["welcome_enabled"]),
                    )
                    for management_group_id, value in settings.items()
                },
                assignments=assignments,
                welcome_overrides={
                    group_id: GroupWelcomePolicy(
                        welcome_text=(
                            str(value["welcome_text"])
                            if value["welcome_text"] is not None
                            else None
                        ),
                        welcome_enabled=(
                            bool(value["welcome_enabled"])
                            if value["welcome_enabled"] is not None
                            else None
                        ),
                    )
                    for group_id, value in welcome_overrides.items()
                },
            )
            self._initialized = True

    async def ensure_initialized(self) -> None:
        if not self._initialized:
            await self.refresh()

    async def safe_refresh(self, bot: Bot | None = None) -> None:
        try:
            await self.refresh()
        except Exception:
            logger.exception("刷新群管策略缓存失败，继续使用最近成功快照")
            if bot is not None:
                await _alert_storage_failure(bot)

    def matching_rule_ids(self, group_id: int, plaintext: str) -> list[int]:
        normalized = normalize_forbidden_text(plaintext)
        if not normalized:
            return []
        management_group_id = self.snapshot.management_group_id_for(group_id)
        return [
            rule_id
            for rule_id, scope, rule_management_group_id, word in self.snapshot.words
            if (
                scope == group_id
                or (
                    scope == 0
                    and rule_management_group_id == management_group_id
                )
            )
            and word
            and word in normalized
        ]


policy_cache = PolicyCache()
_last_storage_alert_at = 0.0
driver = get_driver()
forbidden_detector = on_type(GroupMessageEvent, priority=2, block=False)
join_request_guard = on_type(GroupJoinRequestEvent, priority=2, block=False)
invited_request_guard = on_type(
    GroupInvitedJoinRequestEvent, priority=2, block=False
)
member_increase = on_type(GroupMemberIncreaseEvent, priority=2, block=False)


@driver.on_startup
async def initialize_policy_cache() -> None:
    await store.initialize()
    await permissions.initialize()
    await policy_cache.refresh()


async def _alert_storage_failure(bot: Bot) -> None:
    global _last_storage_alert_at

    now = time.monotonic()
    if now - _last_storage_alert_at < 300:
        return
    _last_storage_alert_at = now
    try:
        await bot.send_group_message(
            group_id=plugin_config.management_group_id,
            message="群管策略数据库暂时不可用，自动检测继续使用最近成功缓存。",
        )
    except Exception:
        logger.exception("发送策略数据库故障告警失败")


async def _safe_auto_audit(bot: Bot, **values: object) -> None:
    try:
        await store.record_audit(**values)  # type: ignore[arg-type]
    except Exception:
        logger.exception(
            "记录自动策略审计失败：operation_id={}",
            values.get("operation_id"),
        )
        await _alert_storage_failure(bot)


@forbidden_detector.handle()
async def handle_forbidden_message(bot: Bot, event: GroupMessageEvent) -> None:
    group_id = int(event.data.peer_id)
    sender_id = int(event.data.sender_id)
    if group_id not in target_group_ids() or sender_id == int(bot.self_id):
        return
    await policy_cache.ensure_initialized()
    if sender_id == int(plugin_config.owner_user_id):
        return
    if sender_id in await permissions.effective_super_admin_ids():
        return
    member = event.data.group_member
    if member is not None and str(member.role) in {"owner", "admin"}:
        return
    if (group_id, sender_id) in policy_cache.snapshot.whitelist:
        return
    matched_ids = policy_cache.matching_rule_ids(group_id, event.get_plaintext())
    if not matched_ids:
        return

    operation_id = new_operation_id()
    outcome = "success"
    try:
        await bot.recall_group_message(
            group_id=group_id,
            message_seq=int(event.data.message_seq),
        )
    except Exception as error:
        outcome = "platform_failure"
        logger.exception(
            "违禁词消息撤回失败：group_id={}, message_seq={}",
            group_id,
            event.data.message_seq,
        )
        detail = f"rule_ids={matched_ids[:10]};message_seq={event.data.message_seq};error={type(error).__name__}"
    else:
        detail = f"rule_ids={matched_ids[:10]};message_seq={event.data.message_seq}"
        try:
            await store.mark_recalled(
                group_id=group_id,
                message_seq=int(event.data.message_seq),
                operator_id=int(bot.self_id),
            )
        except Exception:
            logger.exception(
                "更新违禁词撤回归档失败：group_id={}, message_seq={}",
                group_id,
                event.data.message_seq,
            )
            await _alert_storage_failure(bot)
    await _safe_auto_audit(
        bot,
        operation_id=operation_id,
        actor_id=int(bot.self_id),
        actor_role="bot",
        action="forbidden_word_recall",
        target_group_id=group_id,
        target_user_id=sender_id,
        outcome=outcome,
        detail=detail,
    )


@join_request_guard.handle()
async def handle_join_request(bot: Bot, event: GroupJoinRequestEvent) -> None:
    group_id = int(event.data.group_id)
    user_id = int(event.data.initiator_id)
    if group_id not in target_group_ids():
        return
    await policy_cache.ensure_initialized()
    if user_id not in policy_cache.snapshot.blacklist_for(group_id):
        return
    await _reject_blacklisted_request(bot, event, group_id, user_id, "join_request")


@invited_request_guard.handle()
async def handle_invited_request(
    bot: Bot,
    event: GroupInvitedJoinRequestEvent,
) -> None:
    group_id = int(event.data.group_id)
    user_id = int(event.data.target_user_id)
    if group_id not in target_group_ids():
        return
    await policy_cache.ensure_initialized()
    if user_id not in policy_cache.snapshot.blacklist_for(group_id):
        return
    await _reject_blacklisted_request(
        bot, event, group_id, user_id, "invited_join_request"
    )


async def _reject_blacklisted_request(
    bot: Bot,
    event: GroupJoinRequestEvent | GroupInvitedJoinRequestEvent,
    group_id: int,
    user_id: int,
    request_type: str,
) -> None:
    operation_id = new_operation_id()
    outcome = "success"
    try:
        await event.reject("该账号在本项目分组黑名单中")
    except Exception as error:
        outcome = "platform_failure"
        detail = f"type={request_type};error={type(error).__name__}"
        logger.exception("自动拒绝黑名单入群请求失败：group_id={}, user_id={}", group_id, user_id)
    else:
        detail = f"type={request_type}"
    await _safe_auto_audit(
        bot,
        operation_id=operation_id,
        actor_id=int(bot.self_id),
        actor_role="bot",
        action="blacklist_join_rejected",
        target_group_id=group_id,
        target_user_id=user_id,
        outcome=outcome,
        detail=detail,
    )


async def send_welcome(bot: Bot, group_id: int, user_id: int) -> None:
    await policy_cache.ensure_initialized()
    settings = policy_cache.snapshot.settings_for(group_id)
    if not settings.welcome_enabled or not settings.welcome_text:
        return
    try:
        await bot.send_group_message(
            group_id=group_id,
            message=[
                MessageSegment.mention(user_id),
                MessageSegment.text(f" {settings.welcome_text}"),
            ],
        )
    except Exception as error:
        logger.exception("发送分组欢迎语失败：group_id={}, user_id={}", group_id, user_id)
        await _safe_auto_audit(
            bot,
            operation_id=new_operation_id(),
            actor_id=int(bot.self_id),
            actor_role="bot",
            action="welcome_failed",
            target_group_id=group_id,
            target_user_id=user_id,
            outcome="platform_failure",
            detail=f"error={type(error).__name__}",
        )


@member_increase.handle()
async def handle_member_increase(bot: Bot, event: GroupMemberIncreaseEvent) -> None:
    group_id = int(event.data.group_id)
    user_id = int(event.data.user_id)
    if group_id not in target_group_ids():
        return
    await policy_cache.ensure_initialized()
    if user_id in policy_cache.snapshot.blacklist_for(group_id):
        try:
            await bot.kick_group_member(
                group_id=group_id,
                user_id=user_id,
                reject_add_request=True,
            )
            outcome = "success"
            detail = "reject_add_request=true"
        except Exception as error:
            outcome = "platform_failure"
            detail = f"error={type(error).__name__}"
            logger.exception("踢出黑名单新成员失败：group_id={}, user_id={}", group_id, user_id)
        await _safe_auto_audit(
            bot,
            operation_id=new_operation_id(),
            actor_id=int(bot.self_id),
            actor_role="bot",
            action="blacklist_member_removed",
            target_group_id=group_id,
            target_user_id=user_id,
            outcome=outcome,
            detail=detail,
        )
        return

    from .verification import start_join_verification

    verification_started = await start_join_verification(bot, group_id, user_id)
    if not verification_started:
        await send_welcome(bot, group_id, user_id)
