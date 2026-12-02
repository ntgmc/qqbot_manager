from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
import secrets
import time
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from nonebot import get_bots, get_driver, logger, on_type
from nonebot.typing import T_State
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import (
    GroupMemberDecreaseEvent,
    GroupMessageEvent,
    MessageEvent,
)
from nonebot.adapters.milky.exception import NetworkError
from nonebot.adapters.milky.message import MessageSegment

from plugins.bot_core.database import plugin_config, store
from plugins.bot_core.interaction import InputError, ManagementError, new_operation_id
from plugins.bot_core.notifications import send_owner_alert
from plugins.bot_core.permissions import permissions, target_group_ids
from .policy import cleanup_rejoin_notice
from plugins.bot_core.response_blocks import response_blocks
from plugins.bot_core.utils import mark_ai_response_suppressed


VerificationMode = Literal["off", "group", "private"]
ACTIVE_STATES = ("initializing", "pending", "passing", "timing_out", "cancelling")
EASTER_EGG_ROLL_SCALE = 1_000_000
EASTER_EGG_BASE_THRESHOLD = 32_500
EASTER_EGG_SPECIAL_MULTIPLIER = 10
MAX_WRONG_VERIFICATION_ATTEMPTS = 3
MEMBER_INFO_RETRY_DELAYS = (0.25, 0.75, 1.5)
PLATFORM_RETRY_DELAYS = (1, 2, 4)
_last_alert_at = 0.0


@dataclass(frozen=True, slots=True)
class VerificationQuestion:
    prompt: str
    answer_hashes: tuple[str, ...]


def normalize_verification_answer(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold().strip()
    return re.sub(r"\s+", " ", value)


def hash_verification_answer(value: str) -> str:
    normalized = normalize_verification_answer(value)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def generate_arithmetic_question() -> VerificationQuestion:
    left = secrets.randbelow(50) + 1
    right = secrets.randbelow(50) + 1
    if secrets.randbelow(2) == 0:
        prompt = f"计算：{left} + {right} = ?"
        answer = left + right
    else:
        larger, smaller = max(left, right), min(left, right)
        prompt = f"计算：{larger} - {smaller} = ?"
        answer = larger - smaller
    return VerificationQuestion(prompt, (hash_verification_answer(str(answer)),))


def generate_325_easter_egg_question() -> VerificationQuestion:
    prompt = (
        "判断题：社群语境中的“325”，可指魔法 ZC 在第五届仙术杯"
        "某局集成战略录像中结算 325 分的典故。\n"
        "回答：是"
    )
    answers = ("是", "是的", "对", "没错", "yes", "325")
    return VerificationQuestion(
        prompt,
        tuple(hash_verification_answer(answer) for answer in answers),
    )


def calculate_325_easter_egg_threshold(
    trigger_count: int,
    current: datetime,
) -> int:
    threshold = EASTER_EGG_BASE_THRESHOLD // (max(0, trigger_count) + 1)
    if (current.month, current.day) == (3, 25):
        threshold *= EASTER_EGG_SPECIAL_MULTIPLIER
    if (current.hour, current.minute) == (3, 25):
        threshold *= EASTER_EGG_SPECIAL_MULTIPLIER
    return min(threshold, EASTER_EGG_ROLL_SCALE)


async def choose_verification_question(
    group_id: int,
    *,
    now: datetime | None = None,
) -> VerificationQuestion:
    trigger_count = await store.get_verification_easter_egg_trigger_count(group_id)
    current = now or datetime.now(ZoneInfo(plugin_config.timezone))
    threshold = calculate_325_easter_egg_threshold(trigger_count, current)
    if secrets.randbelow(EASTER_EGG_ROLL_SCALE) < threshold:
        await store.increment_verification_easter_egg_trigger_count(group_id)
        return generate_325_easter_egg_question()
    rows = await store.list_verification_questions(group_id)
    if not rows:
        return generate_arithmetic_question()
    row = secrets.choice(rows)
    hashes = tuple(str(value) for value in json.loads(row["answer_hashes_json"]))
    return VerificationQuestion(str(row["prompt"]), hashes)


async def _safe_alert(bot: Bot, body: str) -> None:
    global _last_alert_at

    now = time.monotonic()
    if now - _last_alert_at < 300:
        return
    _last_alert_at = now
    try:
        await send_owner_alert(bot, body)
    except Exception:
        logger.exception("私聊主人发送入群验证告警失败")


async def _finish_audit(
    challenge: dict[str, object],
    *,
    outcome: str,
    detail: str,
) -> None:
    try:
        await store.update_audit(
            str(challenge["operation_id"]), outcome=outcome, detail=detail
        )
    except Exception:
        logger.exception(
            "更新入群验证审计失败：operation_id={}",
            challenge["operation_id"],
        )


async def _record_failure_audit(
    challenge: dict[str, object],
    *,
    action: str,
    phase: str,
    error_types: set[str],
    failure_count: int = 1,
) -> None:
    try:
        await store.record_audit(
            operation_id=new_operation_id(),
            actor_id=int(challenge["bot_id"]),
            actor_role="bot",
            action=action,
            target_group_id=int(challenge["group_id"]),
            target_user_id=int(challenge["user_id"]),
            outcome="platform_failure",
            detail=(
                f"challenge_operation_id={challenge['operation_id']};"
                f"mode={challenge['mode']};phase={phase};"
                f"error_types={','.join(sorted(error_types))};count={failure_count}"
            ),
        )
    except Exception:
        logger.exception(
            "记录入群验证失败审计失败：operation_id={}",
            challenge["operation_id"],
        )


async def _retry_verification_action(
    bot: Bot,
    challenge: dict[str, object],
    *,
    action: Callable[[], Awaitable[object]],
    phase: str,
    failure_message: str,
) -> bool:
    for attempt in range(len(PLATFORM_RETRY_DELAYS) + 1):
        try:
            await action()
            return True
        except Exception as error:
            logger.exception(
                "入群验证操作失败：challenge_id={}, phase={}, attempt={}",
                challenge["id"],
                phase,
                attempt + 1,
            )
            await _record_failure_audit(
                challenge,
                action="join_verification_platform_failure",
                phase=phase,
                error_types={type(error).__name__},
            )
            if attempt == len(PLATFORM_RETRY_DELAYS):
                await _safe_alert(
                    bot,
                    f"{failure_message}：群 {challenge['group_id']}，"
                    f"QQ {challenge['user_id']}，已重试 {attempt} 次仍失败，"
                    f"错误 {type(error).__name__}。将继续自动重试。",
                )
                return False
            await asyncio.sleep(PLATFORM_RETRY_DELAYS[attempt])
    return False


async def _record_challenge_audit(challenge: dict[str, object]) -> None:
    await store.record_audit(
        operation_id=str(challenge["operation_id"]),
        actor_id=int(challenge["bot_id"]),
        actor_role="bot",
        action="join_verification",
        target_group_id=int(challenge["group_id"]),
        target_user_id=int(challenge["user_id"]),
        outcome="pending",
        detail=(
            f"mode={challenge['mode']};expires_at={challenge['expires_at']};"
            f"reject_add_request={bool(challenge['reject_add_request'])}"
        ),
    )


async def _recall_group_messages(bot: Bot, challenge_id: int) -> int:
    failures = 0
    error_types: set[str] = set()
    rows = await store.list_verification_messages(
        challenge_id, unrecalled_only=True
    )
    for row in rows:
        try:
            await bot.recall_group_message(
                group_id=int(row["group_id"]),
                message_seq=int(row["message_seq"]),
            )
        except Exception as error:
            failures += 1
            error_types.add(type(error).__name__)
            logger.exception(
                "撤回入群验证消息失败：challenge_id={}, message_seq={}",
                challenge_id,
                row["message_seq"],
            )
            continue
        await store.mark_verification_message_recalled(int(row["id"]))
        with contextlib.suppress(Exception):
            await store.mark_recalled(
                group_id=int(row["group_id"]),
                message_seq=int(row["message_seq"]),
                operator_id=int(bot.self_id),
            )
    if failures:
        challenge = await store.get_verification_challenge(challenge_id)
        if challenge is not None:
            await _record_failure_audit(
                challenge,
                action="join_verification_platform_failure",
                phase="recall_group_message",
                error_types=error_types,
                failure_count=failures,
            )
    return failures


async def _send_welcome(bot: Bot, group_id: int, user_id: int) -> None:
    from .policy import send_welcome

    await send_welcome(bot, group_id, user_id)


async def finalize_passing(bot: Bot, challenge_id: int) -> bool:
    challenge = await store.get_verification_challenge(challenge_id)
    if challenge is None:
        return True
    if str(challenge["state"]) != "passing":
        return False

    if bool(challenge["muted"]):
        if not await _retry_verification_action(
            bot,
            challenge,
            action=lambda: bot.set_group_member_mute(
                group_id=int(challenge["group_id"]),
                user_id=int(challenge["user_id"]),
                duration=0,
            ),
            phase="unmute_after_pass",
            failure_message="入群验证已通过但解除禁言失败",
        ):
            return False
        await store.update_verification_challenge(challenge_id, muted=False)

    recall_failures = await _recall_group_messages(bot, challenge_id)
    challenge = await store.get_verification_challenge(challenge_id)
    if challenge is None:
        return True
    if str(challenge["state"]) != "passing":
        return False
    if not bool(challenge["welcome_sent"]):
        await store.update_verification_challenge(challenge_id, welcome_sent=True)
        await _send_welcome(
            bot, int(challenge["group_id"]), int(challenge["user_id"])
        )

    elapsed = max(0, int(time.time()) - int(challenge["created_at"]))
    await _finish_audit(
        challenge,
        outcome="passed",
        detail=(
            f"mode={challenge['mode']};elapsed={elapsed};"
            f"wrong_attempts={challenge['wrong_attempts']};"
            f"recall_failures={recall_failures}"
        ),
    )
    await store.delete_verification_challenge(challenge_id)
    return True


async def finalize_timeout(
    bot: Bot,
    challenge_id: int,
    *,
    reason: str = "timeout",
) -> bool:
    challenge = await store.get_verification_challenge(challenge_id)
    if challenge is None:
        return True
    if str(challenge["state"]) != "timing_out":
        return False

    recall_failures = await _recall_group_messages(bot, challenge_id)
    challenge = await store.get_verification_challenge(challenge_id)
    if challenge is None:
        return True
    if str(challenge["state"]) != "timing_out":
        return False
    if not bool(challenge["kick_done"]):
        if not await _retry_verification_action(
            bot,
            challenge,
            action=lambda: bot.kick_group_member(
                group_id=int(challenge["group_id"]),
                user_id=int(challenge["user_id"]),
                reject_add_request=bool(challenge["reject_add_request"]),
            ),
            phase="kick_after_timeout",
            failure_message="入群验证踢出失败",
        ):
            return False
        await store.update_verification_challenge(challenge_id, kick_done=True)

    elapsed = max(0, int(time.time()) - int(challenge["created_at"]))
    await _finish_audit(
        challenge,
        outcome="timed_out",
        detail=(
            f"reason={reason};mode={challenge['mode']};elapsed={elapsed};"
            f"wrong_attempts={challenge['wrong_attempts']};"
            f"reject_add_request={bool(challenge['reject_add_request'])};"
            f"recall_failures={recall_failures}"
        ),
    )
    await store.delete_verification_challenge(challenge_id)
    return True


async def finalize_cancelling(
    bot: Bot,
    challenge_id: int,
    *,
    reason: str = "cancelled",
    member_left: bool = False,
) -> bool:
    challenge = await store.get_verification_challenge(challenge_id)
    if challenge is None:
        return True
    if str(challenge["state"]) != "cancelling" and not member_left:
        return False

    recall_failures = await _recall_group_messages(bot, challenge_id)
    if bool(challenge["muted"]) and not member_left:
        if not await _retry_verification_action(
            bot,
            challenge,
            action=lambda: bot.set_group_member_mute(
                group_id=int(challenge["group_id"]),
                user_id=int(challenge["user_id"]),
                duration=0,
            ),
            phase="unmute_after_cancel",
            failure_message="取消入群验证时解除禁言失败",
        ):
            return False

    elapsed = max(0, int(time.time()) - int(challenge["created_at"]))
    await _finish_audit(
        challenge,
        outcome="cancelled",
        detail=(
            f"reason={reason};mode={challenge['mode']};elapsed={elapsed};"
            f"wrong_attempts={challenge['wrong_attempts']};"
            f"recall_failures={recall_failures}"
        ),
    )
    await store.delete_verification_challenge(challenge_id)
    return True


async def _fail_initialization(
    bot: Bot,
    challenge_id: int,
    *,
    error: Exception,
    sent_message_seq: int | None = None,
) -> None:
    challenge = await store.get_verification_challenge(challenge_id)
    if challenge is None:
        return
    if sent_message_seq is not None:
        with contextlib.suppress(Exception):
            await bot.recall_group_message(
                group_id=int(challenge["group_id"]),
                message_seq=sent_message_seq,
            )
    await store.transition_verification_challenge(
        challenge_id=challenge_id,
        from_states=("initializing", "pending"),
        to_state="cancelling",
    )
    await _record_failure_audit(
        challenge,
        action="join_verification_initialization_failure",
        phase="initialize_challenge",
        error_types={type(error).__name__},
    )
    await _safe_alert(
        bot,
        f"入群验证初始化失败并已放行：群 {challenge['group_id']}，"
        f"QQ {challenge['user_id']}，错误 {type(error).__name__}。",
    )
    await finalize_cancelling(
        bot, challenge_id, reason=f"initialization_failure:{type(error).__name__}"
    )


async def _get_group_member_info_with_retry(
    bot: Bot,
    *,
    group_id: int,
    user_id: int,
) -> object:
    attempts = len(MEMBER_INFO_RETRY_DELAYS) + 1
    for attempt in range(attempts):
        try:
            return await bot.get_group_member_info(
                group_id=group_id,
                user_id=user_id,
                no_cache=attempt == 0,
            )
        except NetworkError as error:
            if attempt >= len(MEMBER_INFO_RETRY_DELAYS):
                raise
            delay = MEMBER_INFO_RETRY_DELAYS[attempt]
            logger.warning(
                "查询群成员信息发生网络错误，准备重试：group_id={};user_id={};"
                "attempt={}/{};delay={};error={}",
                group_id,
                user_id,
                attempt + 1,
                attempts,
                delay,
                type(error).__name__,
            )
            await asyncio.sleep(delay)
    raise RuntimeError("group member lookup retry loop exited unexpectedly")


async def start_join_verification(bot: Bot, group_id: int, user_id: int) -> bool:
    """Start a challenge and return whether welcome must be deferred."""

    try:
        setting = await store.get_verification_setting(group_id)
    except Exception as error:
        logger.exception(
            "读取入群验证设置失败并放行：group_id={}, user_id={}", group_id, user_id
        )
        await _safe_alert(
            bot,
            f"无法读取入群验证设置，已放行：群 {group_id}，QQ {user_id}，"
            f"错误 {type(error).__name__}。",
        )
        return False
    mode = str(setting["mode"])
    if mode == "group" and await store.is_group_whole_muted(group_id):
        try:
            changed = await store.downgrade_group_verification_to_private(
                group_id=group_id,
                updated_by=int(bot.self_id),
            )
            await store.set_group_whole_mute_state(
                group_id=group_id,
                is_mute=True,
                operator_id=int(bot.self_id),
                verification_mode_before_mute="group" if changed else None,
            )
        except Exception as error:
            logger.exception(
                "全群禁言期间切换入群验证模式失败并放行：group_id={}, user_id={}",
                group_id,
                user_id,
            )
            await _safe_alert(
                bot,
                f"全群禁言期间无法将入群验证切换为私聊，已放行：群 {group_id}，"
                f"QQ {user_id}，错误 {type(error).__name__}。",
            )
            return False
        mode = "private"
    if mode == "off":
        return False
    existing = await store.find_verification_challenge(
        bot_id=int(bot.self_id), group_id=group_id, user_id=user_id
    )
    if existing is not None:
        return True

    try:
        trusted = {int(plugin_config.owner_user_id)} | set(
            await permissions.effective_super_admin_ids()
        )
        if user_id == int(bot.self_id) or user_id in trusted:
            return False
        bot_member = await _get_group_member_info_with_retry(
            bot,
            group_id=group_id,
            user_id=int(bot.self_id),
        )
        if str(getattr(bot_member, "role", "member")) not in {"owner", "admin"}:
            raise RuntimeError("bot is not a group administrator")
        member = await _get_group_member_info_with_retry(
            bot,
            group_id=group_id,
            user_id=user_id,
        )
        if str(getattr(member, "role", "member")) in {"owner", "admin"}:
            return False
        question = await choose_verification_question(group_id)
    except Exception as error:
        logger.exception(
            "准备入群验证失败并放行：group_id={}, user_id={}", group_id, user_id
        )
        await _safe_alert(
            bot,
            f"无法准备入群验证，已放行：群 {group_id}，QQ {user_id}，"
            f"错误 {type(error).__name__}。",
        )
        return False

    now = int(time.time())
    timeout_seconds = int(setting["timeout_seconds"])
    operation_id = new_operation_id()
    try:
        challenge_id = await store.create_verification_challenge(
            bot_id=int(bot.self_id),
            group_id=group_id,
            user_id=user_id,
            mode=mode,
            prompt=question.prompt,
            answer_hashes_json=json.dumps(question.answer_hashes),
            created_at=now,
            expires_at=now + timeout_seconds,
            reject_add_request=bool(setting["reject_add_request"]),
            operation_id=operation_id,
        )
    except Exception as error:
        logger.exception("保存入群验证挑战失败并放行")
        await _safe_alert(
            bot,
            f"无法保存入群验证状态，已放行：群 {group_id}，QQ {user_id}，"
            f"错误 {type(error).__name__}。",
        )
        return False
    if challenge_id is None:
        return True

    sent_message_seq: int | None = None
    try:
        challenge = await store.get_verification_challenge(challenge_id)
        if challenge is None:
            raise RuntimeError("created challenge is missing")
        await _record_challenge_audit(challenge)
        if mode == "private":
            await store.update_verification_challenge(challenge_id, muted=True)
            await bot.set_group_member_mute(
                group_id=group_id,
                user_id=user_id,
                duration=timeout_seconds,
            )
            instruction = (
                f"\n入群验证：{question.prompt}\n请在 {timeout_seconds // 60} 分钟内"
                "打开 Bot 好友私聊或群临时会话，发送答案。"
            )
        else:
            instruction = (
                f"\n入群验证：{question.prompt}\n"
                f"请在 {timeout_seconds // 60} 分钟内在群里或私聊中发送答案。"
            )
        instruction += await cleanup_rejoin_notice(bot, group_id, user_id)
        response = await bot.send_group_message(
            group_id=group_id,
            message=[
                MessageSegment.mention(user_id),
                MessageSegment.text(instruction),
            ],
        )
        sent_message_seq = int(response.message_seq)
        await store.add_verification_message(
            challenge_id=challenge_id,
            group_id=group_id,
            message_seq=sent_message_seq,
            kind="question",
        )
        activated = await store.transition_verification_challenge(
            challenge_id=challenge_id,
            from_states=("initializing",),
            to_state="pending",
        )
        if not activated:
            raise RuntimeError("challenge activation lost")
    except Exception as error:
        logger.exception("启动入群验证失败：challenge_id={}", challenge_id)
        await _fail_initialization(
            bot,
            challenge_id,
            error=error,
            sent_message_seq=sent_message_seq,
        )
        return False
    return True


def _answer_matches(challenge: dict[str, object], plaintext: str) -> bool:
    candidate = hash_verification_answer(plaintext)
    hashes = {str(value) for value in json.loads(str(challenge["answer_hashes_json"]))}
    return candidate in hashes


async def _register_group_attempt(
    challenge: dict[str, object], event: GroupMessageEvent
) -> None:
    await store.add_verification_message(
        challenge_id=int(challenge["id"]),
        group_id=int(challenge["group_id"]),
        message_seq=int(event.data.message_seq),
        kind="answer",
    )


async def _timeout_if_expired(
    bot: Bot,
    challenge: dict[str, object],
    *,
    now: int,
) -> bool:
    if int(challenge["expires_at"]) > now:
        return False
    claimed = await store.claim_verification_timeout(
        int(challenge["id"]),
        now=now,
    )
    if claimed:
        await finalize_timeout(bot, int(challenge["id"]))
    return True


async def _kick_after_wrong_attempt_limit(
    bot: Bot,
    challenge: dict[str, object],
    attempts: int,
) -> bool:
    if attempts < MAX_WRONG_VERIFICATION_ATTEMPTS:
        return False
    claimed = await store.transition_verification_challenge(
        challenge_id=int(challenge["id"]),
        from_states=("pending",),
        to_state="timing_out",
    )
    if claimed:
        await finalize_timeout(
            bot,
            int(challenge["id"]),
            reason="wrong_attempts",
        )
    return True


def _is_private_message_event(event: MessageEvent) -> bool:
    """Match private and temporary messages even when the adapter keeps the base type."""

    return getattr(event.data, "message_scene", None) in {"friend", "temp"}


group_answers = on_type(GroupMessageEvent, priority=3, block=False)
private_answers = on_type(
    MessageEvent,
    rule=_is_private_message_event,
    priority=3,
    block=False,
)
member_decrease = on_type(GroupMemberDecreaseEvent, priority=2, block=False)


@group_answers.handle()
async def handle_group_verification_answer(
    bot: Bot, event: GroupMessageEvent, state: T_State
) -> None:
    if not await response_blocks.allows_response(bot, event):
        return
    group_id = int(event.data.peer_id)
    if group_id not in target_group_ids():
        return
    user_id = int(event.data.sender_id)
    challenge = await store.find_verification_challenge(
        bot_id=int(bot.self_id), group_id=group_id, user_id=user_id
    )
    if challenge is None or challenge["state"] != "pending":
        return
    if challenge["mode"] != "group":
        return
    state["verification_answer_handled"] = True
    setattr(event, "_verification_answer_handled", True)
    mark_ai_response_suppressed(event)
    try:
        await _register_group_attempt(challenge, event)
    except Exception as error:
        logger.exception("记录群内验证答案失败，取消挑战")
        await store.transition_verification_challenge(
            challenge_id=int(challenge["id"]),
            from_states=("pending",),
            to_state="cancelling",
        )
        await _safe_alert(
            bot,
            f"无法可靠记录入群验证答案，已放行：群 {group_id}，QQ {user_id}，"
            f"错误 {type(error).__name__}。",
        )
        await finalize_cancelling(
            bot, int(challenge["id"]), reason="answer_storage_failure"
        )
        return

    now = int(time.time())
    if await _timeout_if_expired(bot, challenge, now=now):
        return

    if _answer_matches(challenge, event.get_plaintext()):
        claimed = await store.claim_verification_pass(
            int(challenge["id"]),
            now=now,
        )
        if claimed:
            await finalize_passing(bot, int(challenge["id"]))
        return

    attempts = await store.increment_verification_attempts(int(challenge["id"]))
    if attempts is None:
        return
    remaining_attempts = max(MAX_WRONG_VERIFICATION_ATTEMPTS - attempts, 0)
    try:
        response = await bot.send_group_message(
            group_id=group_id,
            message=[
                MessageSegment.mention(user_id),
                MessageSegment.text(
                    f" 回答错误。剩余机会 {remaining_attempts} 次。"
                    "\n只发送答案内容，不要重复题目或添加其他字符。"
                ),
            ],
        )
        await store.add_verification_message(
            challenge_id=int(challenge["id"]),
            group_id=group_id,
            message_seq=int(response.message_seq),
            kind="error",
        )
    except Exception:
        logger.exception(
            "发送群内验证错误提示失败：challenge_id={}", challenge["id"]
        )
    await _kick_after_wrong_attempt_limit(bot, challenge, attempts)


async def _resolve_question_group(token: str) -> int:
    aliases = await permissions.alias_map()
    group_id = int(token) if token.isdigit() else aliases.get(token)
    if group_id is None or group_id not in target_group_ids():
        raise InputError("群号或群别名不存在。")
    return group_id


async def _handle_question_command(
    bot: Bot,
    event: MessageEvent,
    text: str,
) -> bool:
    if not text.startswith("验证题"):
        return False
    actor_id = int(event.data.sender_id)
    match = re.match(r"^验证题\s+(\S+)(?:\s+(.*))?$", text, re.S)
    if match is None:
        await bot.send_private_message(
            user_id=actor_id,
            message="格式：验证题 <群号或别名> [+ 问题 => 答案1 | 答案2|- 题目ID]",
        )
        return True
    try:
        group_id = await _resolve_question_group(match.group(1))
        role = await permissions.require_role(
            bot,
            user_id=actor_id,
            minimum_role="group_owner",
            group_id=group_id,
        )
        operation = (match.group(2) or "").strip()
        if not operation:
            rows = await store.list_verification_questions(group_id)
            if not rows:
                result = f"群 {group_id} 没有自定义验证题，将使用随机算术题。"
            else:
                lines = [f"群 {group_id} 自定义验证题（{len(rows)} 条）："]
                for row in rows:
                    answer_count = len(json.loads(row["answer_hashes_json"]))
                    lines.append(f"#{row['id']} {row['prompt']}（{answer_count} 个答案）")
                result = "\n".join(lines)
        elif operation.startswith("+"):
            body = operation[1:].strip()
            prompt, separator, answer_text = body.partition("=>")
            prompt = prompt.strip()
            if not separator or not prompt or not answer_text.strip():
                raise InputError("添加格式无效，应为：+ 问题 => 答案1 | 答案2")
            if "|" in prompt or "=>" in answer_text:
                raise InputError("问题和答案不能包含保留分隔符 => 或 |。")
            if not 1 <= len(prompt) <= 200:
                raise InputError("验证问题长度必须为 1 至 200 字。")
            raw_answers = [value.strip() for value in answer_text.split("|")]
            if not 1 <= len(raw_answers) <= 10 or any(
                not value or len(value) > 100 for value in raw_answers
            ):
                raise InputError("每题需要 1 至 10 个非空答案，每个答案不超过 100 字。")
            answer_hashes = tuple(
                dict.fromkeys(hash_verification_answer(value) for value in raw_answers)
            )
            try:
                question_id = await store.add_verification_question(
                    group_id=group_id,
                    prompt=prompt,
                    answer_hashes_json=json.dumps(answer_hashes),
                    added_by=actor_id,
                )
            except ValueError as error:
                raise InputError("每群最多保存 100 道自定义验证题。") from error
            await store.record_audit(
                operation_id=new_operation_id(),
                actor_id=actor_id,
                actor_role=role,
                action="verification_question_add",
                target_group_id=group_id,
                outcome="success",
                detail=f"question_id={question_id};answer_count={len(answer_hashes)}",
            )
            result = f"已添加验证题 #{question_id}（{len(answer_hashes)} 个可接受答案）。"
        elif operation.startswith("-"):
            value = operation[1:].strip()
            if not value.isdigit() or int(value) <= 0:
                raise InputError("删除格式无效，应为：- 题目ID")
            question_id = int(value)
            deleted = await store.delete_verification_question(
                group_id=group_id, question_id=question_id
            )
            if not deleted:
                raise InputError("该群不存在此题目 ID。")
            await store.record_audit(
                operation_id=new_operation_id(),
                actor_id=actor_id,
                actor_role=role,
                action="verification_question_delete",
                target_group_id=group_id,
                outcome="success",
                detail=f"question_id={question_id}",
            )
            remaining = await store.count_verification_questions(group_id)
            suffix = "；题库已空，将使用随机算术题" if remaining == 0 else ""
            result = f"已删除验证题 #{question_id}{suffix}。"
        else:
            raise InputError("只支持查询、+ 添加或 - 删除验证题。")
    except ManagementError as error:
        result = str(error)
    except Exception:
        logger.exception("处理私聊验证题命令失败：actor_id={}", actor_id)
        result = "题库操作失败。联系维护者核查。"
    await bot.send_private_message(user_id=actor_id, message=result)
    return True


@private_answers.handle()
async def handle_private_verification_message(
    bot: Bot,
    event: MessageEvent,
    state: T_State,
) -> None:
    if not await response_blocks.allows_response(bot, event):
        return
    text = event.get_plaintext().strip()
    if await _handle_question_command(bot, event, text):
        return
    user_id = int(event.data.sender_id)
    candidates = await store.list_verification_challenges(
        bot_id=int(bot.self_id),
        user_id=user_id,
        states=("pending",),
    )
    enabled_group_ids = target_group_ids()
    candidates = [
        challenge
        for challenge in candidates
        if int(challenge["group_id"]) in enabled_group_ids
    ]
    if not candidates:
        return
    state["verification_answer_handled"] = True
    setattr(event, "_verification_answer_handled", True)
    mark_ai_response_suppressed(event)

    now = int(time.time())
    active_candidates: list[dict[str, object]] = []
    expired = False
    for challenge in candidates:
        if await _timeout_if_expired(bot, challenge, now=now):
            expired = True
        else:
            active_candidates.append(challenge)
    candidates = active_candidates
    if not candidates:
        if expired:
            await bot.send_private_message(
                user_id=user_id,
                message="验证已超时。重新申请入群后会生成新验证。",
            )
        return

    matched = [
        challenge for challenge in candidates if _answer_matches(challenge, text)
    ]
    if matched:
        passed_group_ids: list[str] = []
        for challenge in matched:
            claimed = await store.claim_verification_pass(
                int(challenge["id"]),
                now=now,
            )
            if claimed:
                await finalize_passing(bot, int(challenge["id"]))
                passed_group_ids.append(str(challenge["group_id"]))
        if passed_group_ids:
            await bot.send_private_message(
                user_id=user_id,
                message=f"验证通过：{'、'.join(passed_group_ids)}",
            )
        return

    attempts_by_challenge: list[tuple[dict[str, object], int]] = []
    for challenge in candidates:
        attempts = await store.increment_verification_attempts(int(challenge["id"]))
        if attempts is not None:
            attempts_by_challenge.append((challenge, attempts))
    if not attempts_by_challenge:
        return

    if len(attempts_by_challenge) == 1:
        message = (
            "回答错误。检查题目后再答；剩余机会 "
            f"{max(MAX_WRONG_VERIFICATION_ATTEMPTS - attempts_by_challenge[0][1], 0)} 次。"
        )
    else:
        remaining = "、".join(
            f"{challenge['group_id']} "
            f"{max(MAX_WRONG_VERIFICATION_ATTEMPTS - attempts, 0)} 次"
            for challenge, attempts in attempts_by_challenge
        )
        message = f"回答错误，所有待验证群均扣除 1 次机会；剩余机会：{remaining}。"
    message += "\n只发送答案内容，不要重复题目或添加其他字符。"
    try:
        await bot.send_private_message(user_id=user_id, message=message)
    finally:
        for challenge, attempts in attempts_by_challenge:
            await _kick_after_wrong_attempt_limit(bot, challenge, attempts)


@member_decrease.handle()
async def handle_verification_member_decrease(
    bot: Bot, event: GroupMemberDecreaseEvent
) -> None:
    challenge = await store.find_verification_challenge(
        bot_id=int(bot.self_id),
        group_id=int(event.data.group_id),
        user_id=int(event.data.user_id),
    )
    if challenge is None:
        return
    state = str(challenge["state"])
    if state != "cancelling":
        claimed = await store.transition_verification_challenge(
            challenge_id=int(challenge["id"]),
            from_states=(state,),
            to_state="cancelling",
        )
        if not claimed:
            return
    await finalize_cancelling(
        bot,
        int(challenge["id"]),
        reason="member_left",
        member_left=True,
    )


async def cancel_group_verifications(bot: Bot, group_id: int) -> int:
    challenges = await store.list_verification_challenges(
        bot_id=int(bot.self_id), group_id=group_id, states=ACTIVE_STATES
    )
    cancelled = 0
    for challenge in challenges:
        challenge_id = int(challenge["id"])
        if challenge["state"] != "cancelling":
            claimed = await store.transition_verification_challenge(
                challenge_id=challenge_id,
                from_states=(str(challenge["state"]),),
                to_state="cancelling",
            )
            if not claimed:
                continue
        current = await store.get_verification_challenge(challenge_id)
        if current is not None and current["state"] == "cancelling":
            if await finalize_cancelling(
                bot, challenge_id, reason="verification_disabled"
            ):
                cancelled += 1
    return cancelled


async def process_verification_challenges(
    bot: Bot,
    *,
    now: int | None = None,
) -> None:
    current_time = int(time.time()) if now is None else now
    challenges = await store.list_verification_challenges(bot_id=int(bot.self_id))
    enabled_group_ids = target_group_ids()
    for group_id in {
        int(challenge["group_id"])
        for challenge in challenges
        if int(challenge["group_id"]) not in enabled_group_ids
    }:
        await cancel_group_verifications(bot, group_id)
    for challenge in challenges:
        if int(challenge["group_id"]) not in enabled_group_ids:
            continue
        challenge_id = int(challenge["id"])
        state = str(challenge["state"])
        if state == "initializing":
            if current_time - int(challenge["created_at"]) < 30:
                continue
            await store.transition_verification_challenge(
                challenge_id=challenge_id,
                from_states=("initializing",),
                to_state="cancelling",
            )
            state = "cancelling"
        elif state == "pending" and int(challenge["expires_at"]) <= current_time:
            claimed = await store.claim_verification_timeout(
                challenge_id,
                now=current_time,
            )
            if not claimed:
                continue
            state = "timing_out"

        if state == "passing":
            await finalize_passing(bot, challenge_id)
        elif state == "timing_out":
            await finalize_timeout(bot, challenge_id)
        elif state == "cancelling":
            await finalize_cancelling(bot, challenge_id, reason="recovery")


driver = get_driver()
verification_task: asyncio.Task[None] | None = None


async def verification_monitor_loop() -> None:
    while True:
        for bot in get_bots().values():
            if not isinstance(bot, Bot):
                continue
            try:
                await process_verification_challenges(bot)
            except Exception:
                logger.exception("入群验证恢复任务失败：bot_id={}", bot.self_id)
        await asyncio.sleep(5)


@driver.on_startup
async def start_verification_monitor() -> None:
    global verification_task

    await store.initialize()
    verification_task = asyncio.create_task(
        verification_monitor_loop(), name="qqbot-join-verification-monitor"
    )


@driver.on_shutdown
async def stop_verification_monitor() -> None:
    if verification_task is None:
        return
    verification_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await verification_task
