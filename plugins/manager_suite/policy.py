from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

from nonebot import get_driver, logger, on_type
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import (
    GroupInvitedJoinRequestEvent,
    GroupJoinRequestEvent,
    GroupMemberDecreaseEvent,
    GroupMemberIncreaseEvent,
    GroupMessageEvent,
)
from nonebot.adapters.milky.message import Message, MessageSegment

from plugins.bot_core.database import DEFAULT_MANAGEMENT_GROUP_ID, plugin_config, store
from .detection import (
    AdRiskMatch,
    BehaviorRiskTracker,
    ScopedWordMatcher,
    assess_member_risk,
    detect_ad_risk,
    extract_domains,
    normalize_forbidden_text,
)
from plugins.bot_core.interaction import new_operation_id
from plugins.bot_core.notifications import send_admin_alert
from plugins.bot_core.permissions import permissions, target_group_ids
from plugins.bot_core.utils import mark_ai_response_suppressed

MAX_FORWARD_DEPTH = 2
MAX_FORWARD_NODES = 100
MAX_FORWARD_TEXT_CHARS = 20_000
FORWARD_FETCH_TIMEOUT_SECONDS = 5.0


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
class GroupRiskPolicy:
    strength: str = "loose"
    mute_minutes: int = 10
    action_min_score: int = 7
    punish_forbidden_words: bool = True
    kick_reject_add_request: bool = False


@dataclass(frozen=True, slots=True)
class PolicySnapshot:
    blacklists: dict[int, frozenset[int]]
    words: tuple[tuple[int, int, int | None, str], ...]
    whitelist: frozenset[tuple[int, int]]
    settings: dict[int, ManagementGroupPolicy]
    assignments: dict[int, int]
    welcome_overrides: dict[int, GroupWelcomePolicy]
    risk_settings: dict[int, GroupRiskPolicy] = field(default_factory=dict)
    word_matcher: ScopedWordMatcher = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "word_matcher", ScopedWordMatcher(self.words))

    def management_group_id_for(self, group_id: int) -> int:
        return self.assignments.get(group_id, DEFAULT_MANAGEMENT_GROUP_ID)

    def blacklist_for(self, group_id: int) -> frozenset[int]:
        return self.blacklists.get(self.management_group_id_for(group_id), frozenset())

    def risk_policy_for(self, group_id: int) -> GroupRiskPolicy:
        return self.risk_settings.get(group_id, GroupRiskPolicy())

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
                risk_settings,
            ) = await asyncio.gather(
                store.list_blacklist_ids_by_management_group(),
                store.list_forbidden_words(),
                store.get_whitelist_pairs(),
                store.list_global_settings(),
                store.list_management_group_assignments(),
                store.list_group_welcome_settings(),
                store.list_risk_moderation_settings(),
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
                risk_settings={
                    group_id: GroupRiskPolicy(
                        strength=(
                            str(value["risk_strength"])
                            if value["risk_strength"]
                            in {"loose", "standard", "strict"}
                            else "loose"
                        ),
                        mute_minutes=max(
                            1, min(43_200, int(value["risk_mute_minutes"]))
                        ),
                        action_min_score=max(
                            7, min(100, int(value["risk_action_min_score"]))
                        ),
                        punish_forbidden_words=bool(
                            value["risk_punish_forbidden_words"]
                        ),
                        kick_reject_add_request=bool(
                            value["risk_kick_reject_add_request"]
                        ),
                    )
                    for group_id, value in risk_settings.items()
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
        return self.snapshot.word_matcher.match(
            normalized,
            group_id=group_id,
            management_group_id=management_group_id,
        )


policy_cache = PolicyCache()
behavior_risk_tracker = BehaviorRiskTracker()
_last_storage_alert_at = 0.0
driver = get_driver()
forbidden_detector = on_type(GroupMessageEvent, priority=2, block=False)
join_request_guard = on_type(GroupJoinRequestEvent, priority=2, block=False)
invited_request_guard = on_type(
    GroupInvitedJoinRequestEvent, priority=2, block=False
)
member_increase = on_type(GroupMemberIncreaseEvent, priority=2, block=False)
member_decrease_risk = on_type(GroupMemberDecreaseEvent, priority=2, block=False)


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


@dataclass(slots=True)
class _ForwardTextCollector:
    bot: Bot
    parts: list[str] = field(default_factory=list)
    char_count: int = 0
    node_count: int = 0
    found: bool = False
    seen_ids: set[str] = field(default_factory=set)

    def append(self, value: Any) -> None:
        if (
            not isinstance(value, str)
            or not value
            or self.char_count >= MAX_FORWARD_TEXT_CHARS
        ):
            return
        value = value[: MAX_FORWARD_TEXT_CHARS - self.char_count]
        self.parts.append(value)
        self.char_count += len(value)

    async def collect(self, message: Message, depth: int = 0) -> None:
        for segment in message:
            if self.char_count >= MAX_FORWARD_TEXT_CHARS:
                return
            if segment.is_text():
                self.append(segment.data.get("text"))
                continue
            if segment.type != "forward":
                continue

            self.found = True
            data = segment.data
            self.append(data.get("title"))
            for preview in data.get("preview", []):
                self.append(preview)
            self.append(data.get("summary"))

            forward_id = data.get("forward_id")
            if (
                not isinstance(forward_id, str)
                or not forward_id
                or forward_id in self.seen_ids
                or depth >= MAX_FORWARD_DEPTH
                or self.node_count >= MAX_FORWARD_NODES
            ):
                continue
            self.seen_ids.add(forward_id)
            try:
                nodes = await asyncio.wait_for(
                    self.bot.get_forwarded_messages(forward_id=forward_id),
                    timeout=FORWARD_FETCH_TIMEOUT_SECONDS,
                )
            except Exception as error:
                logger.warning(
                    "读取合并转发消息失败：forward_id={}, error={}",
                    forward_id,
                    type(error).__name__,
                )
                continue
            for node in nodes:
                if self.node_count >= MAX_FORWARD_NODES:
                    return
                self.node_count += 1
                try:
                    node_message = node.message
                except Exception as error:
                    logger.warning(
                        "解析合并转发节点失败：forward_id={}, error={}",
                        forward_id,
                        type(error).__name__,
                    )
                    continue
                await self.collect(node_message, depth + 1)

    @property
    def text(self) -> str:
        return "\n".join(self.parts)


async def _forward_text(bot: Bot, event: GroupMessageEvent) -> str | None:
    message = getattr(event, "original_message", None)
    if message is None:
        get_message = getattr(event, "get_message", None)
        message = get_message() if callable(get_message) else None
    if message is None:
        return None
    collector = _ForwardTextCollector(bot)
    await collector.collect(message)
    return collector.text if collector.found else None


@forbidden_detector.handle()
async def handle_forbidden_message(bot: Bot, event: GroupMessageEvent) -> None:
    group_id = int(event.data.peer_id)
    sender_id = int(event.data.sender_id)
    if group_id not in target_group_ids() or sender_id == int(bot.self_id):
        return
    first_message, rejoined = behavior_risk_tracker.consume_first_message(
        group_id, sender_id
    )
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

    plaintext = event.get_plaintext()
    matched_ids = policy_cache.matching_rule_ids(group_id, plaintext)
    forwarded_text = await _forward_text(bot, event)
    ad_match: AdRiskMatch | None = None
    if forwarded_text is not None:
        for rule_id in policy_cache.matching_rule_ids(group_id, forwarded_text):
            if rule_id not in matched_ids:
                matched_ids.append(rule_id)
    candidate_text = forwarded_text if forwarded_text is not None else plaintext
    if forwarded_text is not None or extract_domains(candidate_text):
        member_risk = assess_member_risk(member)
        history = behavior_risk_tracker.observe(
            group_id,
            sender_id,
            candidate_text,
            new_member=first_message
            or any(
                signal.startswith("new_member_") for signal in member_risk.signals
            ),
            first_message=first_message,
            rejoined=rejoined,
        )
        ad_match = detect_ad_risk(
            candidate_text,
            history,
            member_risk,
            forwarded=forwarded_text is not None,
        )
    if not matched_ids and ad_match is None:
        return

    mark_ai_response_suppressed(event)

    operation_id = new_operation_id()
    outcome = "success"
    detail_parts = [
        f"rule_ids={matched_ids[:10]}",
        f"message_seq={event.data.message_seq}",
    ]
    if ad_match is not None:
        detail_parts.extend(
            (
                f"ad_risk_score={ad_match.score}",
                f"signals={','.join(ad_match.signals)}",
            )
        )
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
        detail_parts.append(f"error={type(error).__name__}")
    else:
        behavior_risk_tracker.mark_recalled(group_id, sender_id)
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
        risk_policy = policy_cache.snapshot.risk_policy_for(group_id)
        should_punish = risk_policy.strength != "loose" and (
            (ad_match is not None and ad_match.score >= risk_policy.action_min_score)
            or (bool(matched_ids) and risk_policy.punish_forbidden_words)
        )
        if should_punish:
            detail_parts.append(f"risk_strength={risk_policy.strength}")
            if risk_policy.strength == "standard":
                detail_parts.extend(
                    (
                        "moderation_action=mute",
                        f"mute_minutes={risk_policy.mute_minutes}",
                    )
                )
            else:
                detail_parts.extend(
                    (
                        "moderation_action=kick",
                        "reject_add_request="
                        f"{str(risk_policy.kick_reject_add_request).lower()}",
                    )
                )
            try:
                if risk_policy.strength == "standard":
                    await bot.set_group_member_mute(
                        group_id=group_id,
                        user_id=sender_id,
                        duration=risk_policy.mute_minutes * 60,
                    )
                else:
                    await bot.kick_group_member(
                        group_id=group_id,
                        user_id=sender_id,
                        reject_add_request=risk_policy.kick_reject_add_request,
                    )
            except Exception as error:
                outcome = "platform_failure"
                detail_parts.append(f"moderation_error={type(error).__name__}")
                logger.exception(
                    "自动追加处罚失败：group_id={}, user_id={}, strength={}",
                    group_id,
                    sender_id,
                    risk_policy.strength,
                )
    await _safe_auto_audit(
        bot,
        operation_id=operation_id,
        actor_id=int(bot.self_id),
        actor_role="bot",
        action=(
            "forbidden_word_recall"
            if matched_ids
            else (
                "forward_ad_recall"
                if forwarded_text is not None
                else "behavior_ad_recall"
            )
        ),
        target_group_id=group_id,
        target_user_id=sender_id,
        outcome=outcome,
        detail=";".join(detail_parts),
    )


@join_request_guard.handle()
async def handle_join_request(bot: Bot, event: GroupJoinRequestEvent) -> None:
    group_id = int(event.data.group_id)
    user_id = int(event.data.initiator_id)
    if group_id not in target_group_ids():
        return
    await policy_cache.ensure_initialized()
    if user_id in policy_cache.snapshot.blacklist_for(group_id):
        await _reject_blacklisted_request(bot, event, group_id, user_id, "join_request")
        return
    from .join_requests import review_join_request

    await review_join_request(bot, event)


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


async def _alert_blacklist_failure(
    bot: Bot, group_id: int, user_id: int, action: str
) -> None:
    try:
        await send_admin_alert(
            bot,
            f"黑名单告警\n群号：{group_id}\n黑名单账号：{user_id}\n"
            f"自动{action}失败，请群管理员手动处理，并检查 Bot 的群管理权限。",
            mention_admins=False,
        )
    except Exception:
        logger.exception("发送黑名单告警失败：group_id={}, user_id={}", group_id, user_id)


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
        await _alert_blacklist_failure(bot, group_id, user_id, "拒绝入群申请")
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


async def cleanup_rejoin_notice(bot: Bot, group_id: int, user_id: int) -> str:
    try:
        reason = await store.get_member_cleanup_reason(group_id, user_id)
    except Exception:
        logger.exception("读取成员清理原因失败：group_id={}, user_id={}", group_id, user_id)
        await _alert_storage_failure(bot)
        return ""
    return f"\n上次被清理原因：{reason}。" if reason else ""


async def send_welcome(bot: Bot, group_id: int, user_id: int) -> None:
    await policy_cache.ensure_initialized()
    settings = policy_cache.snapshot.settings_for(group_id)
    if not settings.welcome_enabled or not settings.welcome_text:
        return
    notice = await cleanup_rejoin_notice(bot, group_id, user_id)
    try:
        await bot.send_group_message(
            group_id=group_id,
            message=[
                MessageSegment.mention(user_id),
                MessageSegment.text(f" {settings.welcome_text}{notice}"),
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
    behavior_risk_tracker.mark_joined(group_id, user_id)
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
            await _alert_blacklist_failure(bot, group_id, user_id, "踢出成员")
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


@member_decrease_risk.handle()
async def handle_member_decrease_risk(event: GroupMemberDecreaseEvent) -> None:
    group_id = int(event.data.group_id)
    if group_id in target_group_ids():
        behavior_risk_tracker.mark_left(group_id, int(event.data.user_id))
