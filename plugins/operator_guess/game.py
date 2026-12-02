from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime
from itertools import groupby
from zoneinfo import ZoneInfo

from nonebot import logger
from nonebot.adapters.milky import Bot, Message, MessageSegment

from plugins.bot_core.messages import render_text_panel

from .catalog import CatalogError, OperatorCatalog, normalize_answer
from .config import Config
from .database import GuessDatabase
from .media import (
    ImageCropper,
    JigsawPortrait,
    NightmarePortrait,
    PixelatedPortrait,
)
from .models import (
    GuessMode,
    OperatorAlias,
    PlayerScore,
    PreparedQuestion,
    SeasonIdentity,
)


MODE_LABELS: dict[GuessMode, str] = {
    "portrait": "立绘",
    "portrait_hard": "困难立绘",
    "portrait_extreme": "极难立绘",
    "portrait_nightmare": "噩梦立绘",
    "portrait_pixel": "像素立绘",
    "skill": "技能",
}
MODE_RATES: dict[GuessMode, int] = {
    "portrait": 1,
    "portrait_hard": 2,
    "portrait_extreme": 3,
    "portrait_nightmare": 4,
    "portrait_pixel": 2,
    "skill": 2,
}
MODE_CHOICES: dict[str, GuessMode] = {
    "初级": "portrait",
    "立绘": "portrait",
    "困难": "portrait_hard",
    "困难立绘": "portrait_hard",
    "立绘困难": "portrait_hard",
    "极难": "portrait_extreme",
    "极难立绘": "portrait_extreme",
    "立绘极难": "portrait_extreme",
    "噩梦": "portrait_nightmare",
    "噩梦立绘": "portrait_nightmare",
    "立绘噩梦": "portrait_nightmare",
    "中级": "skill",
    "技能": "skill",
}
DISABLED_CHOICES = {
    "像素",
    "像素化",
    "像素立绘",
    "像素化立绘",
    "立绘像素",
}
UNAVAILABLE_CHOICES = {"高级", "语音", "资深", "档案"}
SKIP_WORDS = {"下一题", "放弃", "跳过"}
HINT_WORDS = {"不知道", "提示"}
END_WORDS = {"不玩了", "结束"}
MEMBER_START_COOLDOWN_SECONDS = 30 * 60
ALIAS_RESERVED_WORDS = {
    *MODE_CHOICES,
    *DISABLED_CHOICES,
    *UNAVAILABLE_CHOICES,
    *SKIP_WORDS,
    *HINT_WORDS,
    *END_WORDS,
    "猜干员",
    "猜干员排行",
    "猜干员积分",
    "猜干员状态",
    "猜干员别名",
    "猜干员成员开始",
    "排行",
    "积分",
    "状态",
    "别名",
    "添加",
    "设置",
    "删除",
    "查看",
}
ALIAS_MAX_LENGTH = 20
ALIAS_RESERVED_KEYS = {
    normalize_answer(word) for word in ALIAS_RESERVED_WORDS
}


@dataclass(frozen=True, slots=True)
class GameInput:
    message_seq: int
    timestamp: int
    user_id: int
    nickname: str
    text: str
    can_end: bool = False
    round_token: int = -1
    received_at: float = field(default_factory=time.monotonic)

    @property
    def key(self) -> int:
        return self.message_seq


@dataclass(slots=True)
class PendingChoice:
    starter_id: int
    expires_at: float


@dataclass(slots=True)
class GameSession:
    game_id: str
    group_id: int
    mode: GuessMode
    started_at: float
    queue: asyncio.Queue[GameInput] = field(default_factory=asyncio.Queue)
    task: asyncio.Task[None] | None = None
    question: PreparedQuestion | None = None
    completed_questions: int = 0
    attempts: int = 0
    round_penalty: int = 0
    total_penalty: int = 0
    final_hint_used: bool = False
    used_operator_ids: set[str] = field(default_factory=set)
    guessed_answers: set[tuple[int, str]] = field(default_factory=set)
    players: dict[int, PlayerScore] = field(default_factory=dict)
    combo_user_id: int | None = None
    combo_count: int = 0
    deadline: float = 0.0
    warned_30: bool = False
    warned_10: bool = False
    seen_keys: set[int] = field(default_factory=set)
    seen_order: deque[int] = field(default_factory=deque)
    enqueue_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    settled: bool = False
    accepting_answers: bool = False
    question_started_at: float | None = None
    hint_pending: bool = False
    prefetch_task: asyncio.Task[PreparedQuestion] | None = None
    prefetch_started_at: float = 0.0


def _message(text: str, image: bytes | None = None) -> Message:
    message = Message()
    if text:
        message.append(MessageSegment.text(text))
    if image:
        message.append(MessageSegment.image(raw=image))
    return message


def _rank_bands(players: list[PlayerScore]) -> list[list[PlayerScore]]:
    ordered = sorted(
        (player for player in players if player.round_score > 0),
        key=lambda item: (-item.round_score, item.user_id),
    )
    return [list(items) for _, items in groupby(ordered, key=lambda item: item.round_score)]


class GuessGameService:
    def __init__(
        self,
        config: Config,
        database: GuessDatabase,
        catalog: OperatorCatalog,
    ) -> None:
        self.config = config
        self.database = database
        self.catalog = catalog
        self.active: dict[int, GameSession] = {}
        self.pending: dict[int, PendingChoice] = {}
        self._state_lock = asyncio.Lock()
        self._alias_lock = asyncio.Lock()

    def is_active(self, group_id: int) -> bool:
        return group_id in self.active

    def is_engaged(self, group_id: int) -> bool:
        return group_id in self.active or self.pending_starter_id(group_id) is not None

    def pending_starter_id(self, group_id: int) -> int | None:
        pending = self.pending.get(group_id)
        if pending is not None and pending.expires_at <= time.monotonic():
            self.pending.pop(group_id, None)
            return None
        return pending.starter_id if pending is not None else None

    def season_identity(self, now: datetime | None = None) -> SeasonIdentity:
        timezone = ZoneInfo(self.config.timezone)
        current = now.astimezone(timezone) if now is not None else datetime.now(timezone)
        start = current.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if self.config.operator_guess_season_key:
            key = self.config.operator_guess_season_key
            name = self.config.operator_guess_season_name or key
        else:
            key = current.strftime("%Y-%m")
            name = f"{current.year}年{current.month}月赛季"
        return SeasonIdentity(key=key, name=name, starts_at=int(start.timestamp()))

    def operator_alias_text(self, operator_text: str) -> str:
        operator = self.catalog.resolve(operator_text)
        if operator is None:
            return f"未找到干员：{operator_text}。改用正式干员名查询。"
        builtin_aliases = self.catalog.builtin_aliases_for(operator)
        custom_aliases = self.catalog.custom_aliases_for(operator)
        lines = [f"📝 【{operator.name}的猜干员别名】"]
        lines.append(
            "内置：" + ("、".join(builtin_aliases) if builtin_aliases else "无")
        )
        lines.append(
            "自定义（全局）："
            + ("、".join(custom_aliases) if custom_aliases else "无")
        )
        return "\n".join(lines)

    @staticmethod
    def _validated_alias(
        alias: str,
        *,
        allow_reserved: bool = False,
    ) -> tuple[str, str]:
        display = alias.strip()
        alias_key = normalize_answer(display)
        if (
            not display
            or any(character.isspace() for character in display)
            or len(display) > ALIAS_MAX_LENGTH
            or not alias_key
        ):
            raise ValueError(
                f"别名须为 1-{ALIAS_MAX_LENGTH} 个不含空白的字符。"
            )
        if not allow_reserved and alias_key in ALIAS_RESERVED_KEYS:
            raise ValueError("该名称是猜干员局内操作词，不能设为别名。")
        return display, alias_key

    async def add_operator_alias(
        self,
        operator_text: str,
        alias_text: str,
        actor_id: int,
    ) -> str:
        return await self.add_operator_aliases(
            operator_text,
            (alias_text,),
            actor_id,
        )

    async def add_operator_aliases(
        self,
        operator_text: str,
        alias_texts: tuple[str, ...] | list[str],
        actor_id: int,
    ) -> str:
        if not alias_texts:
            return "至少提供一个别名。"
        async with self._alias_lock:
            operator = self.catalog.resolve(operator_text)
            if operator is None:
                return (
                    f"未找到干员：{operator_text}。"
                    "改用正式干员名或已有别名。"
                )
            candidates: list[OperatorAlias] = []
            requested_keys: set[str] = set()
            for alias_text in alias_texts:
                try:
                    alias, alias_key = self._validated_alias(alias_text)
                except ValueError as error:
                    return str(error)
                if alias_key in requested_keys:
                    continue
                requested_keys.add(alias_key)

                canonical_owner = self.catalog.operator_by_name(alias)
                if canonical_owner is not None:
                    return f"{alias} 是正式干员名，不能设为别名。"
                builtin_owner = self.catalog.builtin_alias_owner(alias)
                if builtin_owner is not None:
                    return f"{alias} 是 {builtin_owner.name} 的内置别名，不能覆盖。"
                existing = self.catalog.custom_alias(alias)
                if (
                    existing is not None
                    and existing.operator_id != operator.operator_id
                ):
                    return (
                        f"{alias} 已是 {existing.operator_name} 的自定义别名，"
                        "先删除原有别名。"
                    )
                candidates.append(
                    OperatorAlias(
                        alias=alias,
                        alias_key=alias_key,
                        operator_id=operator.operator_id,
                        operator_name=operator.name,
                        updated_by=actor_id,
                    )
                )

            await self.database.set_operator_aliases(candidates)
            custom_aliases = [
                item
                for item in self.catalog.custom_aliases.values()
                if item.alias_key not in requested_keys
            ]
            custom_aliases.extend(candidates)
            self.catalog.apply_custom_aliases(custom_aliases)
            alias_names = "、".join(item.alias for item in candidates)
            if len(candidates) == 1:
                return (
                    f"已将 {alias_names} 添加为 {operator.name} 的"
                    "全局猜干员别名。"
                )
            return f"已为 {operator.name} 添加全局猜干员别名：{alias_names}。"

    async def delete_operator_alias(self, alias_text: str) -> str:
        async with self._alias_lock:
            try:
                alias, alias_key = self._validated_alias(
                    alias_text,
                    allow_reserved=True,
                )
            except ValueError as error:
                return str(error)
            existing = self.catalog.custom_alias(alias)
            if existing is None:
                builtin_owner = self.catalog.builtin_alias_owner(alias)
                if builtin_owner is not None:
                    return (
                        f"{alias} 是 {builtin_owner.name} 的内置别名，"
                        "不能删除。"
                    )
                return f"未找到自定义别名：{alias}。"
            if not await self.database.delete_operator_alias(alias_key):
                return f"未找到自定义别名：{alias}。"
            self.catalog.apply_custom_aliases(
                [
                    item
                    for item in self.catalog.custom_aliases.values()
                    if item.alias_key != alias_key
                ]
            )
            return (
                f"已删除 {existing.operator_name} 的全局猜干员别名："
                f"{existing.alias}。"
            )

    async def set_member_start_enabled(self, group_id: int, enabled: bool) -> str:
        await self.database.set_member_start_enabled(group_id, enabled)
        if enabled:
            return "已允许本群普通成员发起猜干员，每 30 分钟可发起一次。"
        return "已禁止本群普通成员发起猜干员。"

    async def claim_member_start(self, group_id: int, started_at: int) -> str | None:
        enabled, remaining = await self.database.claim_member_start(
            group_id,
            started_at,
            MEMBER_START_COOLDOWN_SECONDS,
        )
        if not enabled:
            return "本群暂未允许普通成员发起猜干员，请联系群管理开启。"
        if remaining:
            minutes = max(1, (remaining + 59) // 60)
            return f"普通成员开局还在冷却中，请在 {minutes} 分钟后再试。"
        return None

    async def begin_selection(self, group_id: int, starter_id: int) -> str:
        async with self._state_lock:
            if group_id in self.active:
                return "本群已有一局猜干员正在进行。"
            self.pending[group_id] = PendingChoice(
                starter_id=starter_id,
                expires_at=time.monotonic()
                + self.config.operator_guess_selection_timeout_seconds,
            )
        return (
            "🎮 选择难度：\n\n"
            "【初级】立绘猜干员\n"
            "【困难】困难立绘猜干员\n"
            "【极难】碎片拼图立绘猜干员\n"
            "【噩梦】错色、勾线或无轮廓配色立绘猜干员\n"
            "【中级】技能猜干员\n\n"
            "回复【难度等级】开始。"
        )

    async def cancel_pending(self, group_id: int) -> None:
        async with self._state_lock:
            self.pending.pop(group_id, None)

    async def choose_pending(
        self,
        bot: Bot,
        group_id: int,
        text: str,
        *,
        user_id: int,
        can_end: bool = False,
    ) -> str | None:
        normalized = text.strip()
        pending = self.pending.get(group_id)
        if pending is None:
            return None
        if pending.expires_at <= time.monotonic():
            await self.cancel_pending(group_id)
            return "难度选择已超时，游戏取消。"
        if normalized in END_WORDS:
            if not can_end:
                return None
            await self.cancel_pending(group_id)
            return "管理已结束猜干员游戏。"
        if user_id != pending.starter_id:
            return None
        if normalized in DISABLED_CHOICES:
            return (
                "像素立绘模式已禁用。改选"
                "【初级】、【困难】、【极难】、【噩梦】或【中级】。"
            )
        if normalized in UNAVAILABLE_CHOICES:
            return (
                "语音和档案模式暂未开放。改选"
                "【初级】、【困难】、【极难】、【噩梦】或【中级】。"
            )
        mode = MODE_CHOICES.get(normalized)
        if mode is None:
            await self.cancel_pending(group_id)
            return "没有识别到难度，游戏取消。"
        return await self.start_game(bot, group_id, mode)

    async def start_game(self, bot: Bot, group_id: int, mode: GuessMode) -> str | None:
        async with self._state_lock:
            if group_id in self.active:
                return "本群已有一局猜干员正在进行。"
            if not self.catalog.ready:
                return self.catalog.status_text()
            self.pending.pop(group_id, None)
            session = GameSession(
                game_id=uuid.uuid4().hex,
                group_id=group_id,
                mode=mode,
                started_at=time.monotonic(),
            )
            self.active[group_id] = session
        try:
            await self._send(
                bot,
                group_id,
                f"已选择{MODE_LABELS[mode]}模式，难度倍率 {MODE_RATES[mode]}。题目准备中……",
            )
        except Exception:
            logger.exception("猜干员开局消息发送失败：group_id={}", group_id)
            async with self._state_lock:
                if self.active.get(group_id) is session:
                    self.active.pop(group_id, None)
            return "开局消息没有送达。稍后再试。"
        session.task = asyncio.create_task(
            self._run_session(bot, session),
            name=f"operator-guess-{group_id}",
        )
        return None

    async def enqueue(self, group_id: int, item: GameInput) -> bool:
        session = self.active.get(group_id)
        if session is None or not session.accepting_answers:
            return False
        is_hint = item.text.strip() in HINT_WORDS
        async with session.enqueue_lock:
            if not session.accepting_answers:
                return False
            if item.key in session.seen_keys:
                return False
            session.seen_keys.add(item.key)
            session.seen_order.append(item.key)
            while len(session.seen_order) > 4096:
                session.seen_keys.discard(session.seen_order.popleft())
            if is_hint and session.hint_pending:
                return False
            if is_hint:
                session.hint_pending = True
            session.queue.put_nowait(
                replace(item, round_token=session.completed_questions)
            )
        return True

    async def _send(
        self,
        bot: Bot,
        group_id: int,
        text: str,
        image: bytes | None = None,
    ) -> None:
        await bot.send_group_message(group_id=group_id, message=_message(text, image))

    def _reset_deadline(self, session: GameSession) -> None:
        session.deadline = time.monotonic() + self.config.operator_guess_question_timeout_seconds
        session.warned_30 = False
        session.warned_10 = False

    async def _prepare_question(self, session: GameSession) -> PreparedQuestion:
        task = session.prefetch_task
        started_at = session.prefetch_started_at
        session.prefetch_task = None
        session.prefetch_started_at = 0.0

        if task is not None:
            remaining = max(
                0.01,
                self.config.operator_guess_question_prepare_timeout_seconds
                - (time.monotonic() - started_at),
            )
            try:
                question = await asyncio.wait_for(task, timeout=remaining)
            except (CatalogError, TimeoutError) as error:
                logger.warning(
                    "猜干员预取失败，重新准备题目：group_id={};error_type={}",
                    session.group_id,
                    type(error).__name__,
                )
            else:
                return self._activate_question(session, question)

        task = asyncio.create_task(
            self.catalog.prepare_question(
                session.mode,
                set(session.used_operator_ids),
            ),
            name=f"operator-guess-prepare-{session.group_id}",
        )
        try:
            question = await asyncio.wait_for(
                task,
                timeout=self.config.operator_guess_question_prepare_timeout_seconds,
            )
        except TimeoutError as error:
            raise CatalogError("题目资源准备超时") from error
        return self._activate_question(session, question)

    def _activate_question(
        self,
        session: GameSession,
        question: PreparedQuestion,
    ) -> PreparedQuestion:
        if question.operator.operator_id in session.used_operator_ids:
            session.used_operator_ids.clear()
        session.used_operator_ids.add(question.operator.operator_id)
        session.question = question
        session.attempts = 0
        session.round_penalty = 0
        session.final_hint_used = False
        session.guessed_answers.clear()
        session.hint_pending = False
        self._reset_deadline(session)
        return question

    def _schedule_prefetch(self, session: GameSession) -> None:
        if (
            session.prefetch_task is not None
            or session.completed_questions + 1
            >= self.config.operator_guess_questions
        ):
            return
        session.prefetch_started_at = time.monotonic()
        session.prefetch_task = asyncio.create_task(
            self.catalog.prepare_question(
                session.mode,
                set(session.used_operator_ids),
            ),
            name=f"operator-guess-prefetch-{session.group_id}",
        )

    @staticmethod
    def _prefetch_ready(session: GameSession) -> bool:
        task = session.prefetch_task
        return (
            task is not None
            and task.done()
            and not task.cancelled()
            and task.exception() is None
        )

    @staticmethod
    async def _cancel_prefetch(session: GameSession) -> None:
        task = session.prefetch_task
        session.prefetch_task = None
        session.prefetch_started_at = 0.0
        if task is None:
            return
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    def _round_header(self, session: GameSession) -> str:
        portrait_modes = {
            "portrait",
            "portrait_hard",
            "portrait_extreme",
            "portrait_nightmare",
            "portrait_pixel",
        }
        title = "立绘" if session.mode in portrait_modes else MODE_LABELS[session.mode]
        return (
            f"第 {session.completed_questions + 1}/{self.config.operator_guess_questions} 题\n"
            f"这是哪位干员的{title}？直接发送干员名。"
        )

    async def _next_question(
        self,
        bot: Bot,
        session: GameSession,
        prefix: str = "",
    ) -> bool:
        try:
            question = await self._prepare_question(session)
        except CatalogError:
            logger.exception("猜干员题目资源准备失败：group_id={}", session.group_id)
            await self._finish_session(
                bot,
                session,
                "题目资源暂时不可用，本局提前结束。",
            )
            return False
        text = self._round_header(session)
        if prefix:
            text = f"{prefix}\n\n{text}"
        await self._send(bot, session.group_id, text, question.image)
        session.question_started_at = time.monotonic()
        session.accepting_answers = True
        self._schedule_prefetch(session)
        return True

    async def _run_session(self, bot: Bot, session: GameSession) -> None:
        try:
            if not await self._next_question(bot, session):
                return
            while self.active.get(session.group_id) is session:
                now = time.monotonic()
                remaining = max(0.0, session.deadline - now)
                warning_deadlines = []
                if not session.warned_30 and self.config.operator_guess_question_timeout_seconds > 30:
                    warning_deadlines.append(max(0.0, remaining - 30))
                if not session.warned_10:
                    warning_deadlines.append(max(0.0, remaining - 10))
                wait_for = min([remaining, *warning_deadlines]) if warning_deadlines else remaining
                try:
                    first = await asyncio.wait_for(session.queue.get(), timeout=wait_for)
                except TimeoutError:
                    remaining = session.deadline - time.monotonic()
                    if remaining <= 0:
                        session.accepting_answers = False
                        answer = session.question.operator.name if session.question else "未知"
                        await self._finish_session(
                            bot,
                            session,
                            f"答案是{answer}。本题超时，游戏结束。",
                        )
                        return
                    if remaining <= 10 and not session.warned_10:
                        session.warned_10 = True
                        await self._send(bot, session.group_id, "还剩 10 秒。")
                    elif remaining <= 30 and not session.warned_30:
                        session.warned_30 = True
                        await self._send(bot, session.group_id, "还剩 30 秒。")
                    continue
                batch = [first]
                await asyncio.sleep(self.config.operator_guess_burst_window_ms / 1000)
                while len(batch) < 100:
                    try:
                        batch.append(session.queue.get_nowait())
                    except asyncio.QueueEmpty:
                        break
                batch = [
                    item
                    for item in batch
                    if item.round_token == session.completed_questions
                ]
                if not batch:
                    continue
                batch.sort(key=lambda item: (item.timestamp, item.message_seq))
                if not await self._handle_batch(bot, session, batch):
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("猜干员会话异常：group_id={}", session.group_id)
            with contextlib.suppress(Exception):
                await self._finish_session(bot, session, "游戏发生异常，本局已结束。")

    def _player(self, session: GameSession, item: GameInput) -> PlayerScore:
        player = session.players.get(item.user_id)
        if player is None:
            player = PlayerScore(user_id=item.user_id, nickname=item.nickname)
            session.players[item.user_id] = player
        elif item.nickname:
            player.nickname = item.nickname
        return player

    def _award_correct(self, session: GameSession, item: GameInput) -> tuple[int, int, str]:
        player = self._player(session, item)
        player.correct_answers += 1
        if session.question_started_at is not None:
            elapsed_ms = max(
                0,
                round((item.received_at - session.question_started_at) * 1000),
            )
            if (
                player.fastest_correct_ms is None
                or elapsed_ms < player.fastest_correct_ms
            ):
                player.fastest_correct_ms = elapsed_ms
        round_score = 1
        combo_text = ""
        if session.combo_user_id != item.user_id:
            if session.combo_user_id is not None and session.combo_count >= 3:
                round_score += 1
                combo_text = "终结连击。"
            session.combo_user_id = item.user_id
            session.combo_count = 1
        else:
            session.combo_count += 1
            player.max_combo = max(player.max_combo, session.combo_count)
        if session.combo_count > 1:
            combo_level = session.combo_count // 3
            round_score += combo_level
            combo_text = f"{session.combo_count} 连击。"
        player.round_score += round_score
        modifier = max(50, 100 + session.round_penalty) / 100
        combo_modifier = 1 + (session.combo_count // 3) * 0.1
        season_points = max(
            1,
            round(3 * MODE_RATES[session.mode] * modifier * combo_modifier),
        )
        player.correct_points += season_points
        return round_score, season_points, combo_text

    def _skill_final_hint(self, question: PreparedQuestion) -> str:
        answer_name = normalize_answer(question.operator.name)
        others: list[str] = []
        seen_names = {answer_name}
        for operator in self.catalog.operators:
            normalized = normalize_answer(operator.name)
            if normalized in seen_names:
                continue
            seen_names.add(normalized)
            others.append(operator.name)
        self.catalog.rng.shuffle(others)
        options = others[:3] + [question.operator.name]
        self.catalog.rng.shuffle(options)
        return "TA 是以下干员中的一位：\n" + "、".join(options)

    async def _apply_hint(
        self,
        session: GameSession,
        item: GameInput,
    ) -> tuple[str, bytes | None, bool]:
        question = session.question
        if question is None:
            return "", None, False
        if session.mode in {"portrait", "portrait_hard"}:
            cropper = question.media_state
            if not isinstance(cropper, ImageCropper) or not cropper.expand():
                return "立绘已经不能继续放大了。", None, False
            session.round_penalty -= 2
            session.total_penalty -= 2
            return (
                f"{item.nickname} 使用了提示，本题与结算倍率 -2%。\n图片再放大一些：",
                await asyncio.to_thread(cropper.crop),
                True,
            )
        if session.mode == "portrait_nightmare":
            nightmare = question.media_state
            hint_level = (
                nightmare.hint_level
                if isinstance(nightmare, NightmarePortrait)
                else 0
            )
            if (
                not isinstance(nightmare, NightmarePortrait)
                or not nightmare.expand()
            ):
                return "噩梦立绘已经不能继续放大了。", None, False
            session.round_penalty -= 2
            session.total_penalty -= 2
            description = "视野扩大"
            if nightmare.hint_level > hint_level:
                if nightmare.effect == "color_bands":
                    description += "，色带分区更细，颜色位置更精确"
            return (
                f"{item.nickname} 使用了提示，本题与结算倍率 -2%。\n"
                f"噩梦立绘提示（{description}）：",
                await asyncio.to_thread(nightmare.render),
                True,
            )
        if session.mode == "portrait_extreme":
            jigsaw = question.media_state
            if not isinstance(jigsaw, JigsawPortrait) or not jigsaw.reveal():
                return "极难立绘的拼图已全部还原。", None, False
            session.round_penalty -= 2
            session.total_penalty -= 2
            return (
                f"{item.nickname} 使用了提示，本题与结算倍率 -2%。\n"
                "极难立绘恢复了部分拼图并扩大视野：",
                await asyncio.to_thread(jigsaw.render),
                True,
            )
        if session.mode == "portrait_pixel":
            pixelated = question.media_state
            image = (
                await asyncio.to_thread(pixelated.refine)
                if isinstance(pixelated, PixelatedPortrait)
                else None
            )
            if image is None:
                return "像素化立绘已经细化到最高等级了。", None, False
            session.round_penalty -= 2
            session.total_penalty -= 2
            return (
                f"{item.nickname} 使用了提示，本题与结算倍率 -2%。\n"
                "像素化立绘变得更清晰了：",
                image,
                True,
            )
        if question.hints:
            session.round_penalty -= 2
            session.total_penalty -= 2
            return (
                f"{item.nickname} 使用了提示，本题与结算倍率 -2%。\n{question.hints.pop()}",
                None,
                True,
            )
        if not session.final_hint_used:
            session.final_hint_used = True
            session.round_penalty -= 10
            session.total_penalty -= 10
            return (
                f"{item.nickname} 使用了终极提示，本题与结算倍率 -10%。\n"
                f"{self._skill_final_hint(question)}",
                None,
                True,
            )
        return "没有更多提示了。", None, False

    async def _handle_batch(
        self,
        bot: Bot,
        session: GameSession,
        batch: list[GameInput],
    ) -> bool:
        question = session.question
        if question is None:
            return False
        wrong_count = 0
        hint_texts: list[str] = []
        hint_image: bytes | None = None
        hint_consumed = False
        accepted_activity = False

        for item in batch:
            text = item.text.strip()
            if text in END_WORDS:
                if not item.can_end:
                    continue
                session.accepting_answers = False
                await self._finish_session(
                    bot,
                    session,
                    f"答案是{question.operator.name}。{item.nickname} 结束了游戏。",
                )
                return False
            if text in SKIP_WORDS:
                session.accepting_answers = False
                session.total_penalty -= 5
                session.completed_questions += 1
                prefix = (
                    f"答案是{question.operator.name}。{item.nickname} 跳过本题，"
                    "结算倍率 -5%。"
                )
                return await self._advance_or_finish(bot, session, prefix)
            if text in HINT_WORDS:
                if hint_consumed:
                    continue
                hint_consumed = True
                hint_text, image, changed = await self._apply_hint(session, item)
                if hint_text:
                    hint_texts.append(hint_text)
                if image is not None:
                    hint_image = image
                accepted_activity = accepted_activity or changed
                continue

            guessed = self.catalog.resolve(text)
            if guessed is None:
                continue
            guess_key = (item.user_id, guessed.operator_id)
            if guess_key in session.guessed_answers:
                continue
            session.guessed_answers.add(guess_key)
            accepted_activity = True
            if normalize_answer(guessed.name) == normalize_answer(question.operator.name):
                session.accepting_answers = False
                round_score, season_points, combo_text = self._award_correct(session, item)
                session.completed_questions += 1
                combo_prefix = f"{combo_text}" if combo_text else ""
                prefix = (
                    f"✅ {item.nickname} 回答正确。{combo_prefix}"
                    f"本局分数 +{round_score}，赛季积分 +{season_points}。"
                )
                return await self._advance_or_finish(bot, session, prefix)
            session.attempts += 1
            self._player(session, item).wrong_answers += 1
            wrong_count += 1
            if session.combo_user_id == item.user_id and session.combo_count:
                session.combo_count = 0
                hint_texts.append(f"{item.nickname} 的连击中断。")
            if session.attempts >= self.config.operator_guess_answer_limit:
                session.accepting_answers = False
                session.total_penalty -= 5
                session.completed_questions += 1
                prefix = (
                    f"机会耗尽，答案是{question.operator.name}，结算倍率 -5%。"
                )
                return await self._advance_or_finish(bot, session, prefix)

        if accepted_activity:
            self._reset_deadline(session)
        feedback = hint_texts
        if wrong_count:
            feedback.append(
                f"这批答案中有 {wrong_count} 次答错"
                f"（{session.attempts}/{self.config.operator_guess_answer_limit}）。"
            )
        if feedback:
            await self._send(bot, session.group_id, "\n".join(feedback), hint_image)
        if hint_consumed:
            session.hint_pending = False
        return True

    async def _advance_or_finish(
        self,
        bot: Bot,
        session: GameSession,
        prefix: str,
    ) -> bool:
        if session.completed_questions >= self.config.operator_guess_questions:
            await self._finish_session(bot, session, prefix)
            return False
        if self._prefetch_ready(session):
            return await self._next_question(bot, session, prefix)
        await self._send(bot, session.group_id, f"{prefix}\n\n下一题准备中……")
        return await self._next_question(bot, session)

    def _round_ranking_text(self, session: GameSession) -> str:
        bands = _rank_bands(list(session.players.values()))
        if not bands:
            return "本局无人得分。"
        labels = ("第一名", "第二名", "第三名")
        lines = ["🏆 本局排行榜："]
        for label, band in zip(labels, bands[: len(labels)]):
            lines.append(label + "：")
            for player in band:
                lines.append(
                    f"- {player.nickname}（{player.round_score} 分，"
                    f"最高 {player.max_combo} 连击）"
                )
        if len(bands) > len(labels):
            lines.append("未上榜：")
            for band in bands[len(labels) :]:
                for player in band:
                    lines.append(
                        f"- {player.nickname}（{player.round_score} 分，"
                        f"最高 {player.max_combo} 连击）"
                    )
        return "\n".join(lines)

    def _apply_podium(self, session: GameSession) -> set[int]:
        players = list(session.players.values())
        bands = _rank_bands(players)
        if session.completed_questions < self.config.operator_guess_finish_min:
            return set()
        progress = session.completed_questions / self.config.operator_guess_questions
        modifier = max(50, 100 + session.total_penalty) / 100
        base_points = (30, 20, 10)
        for index, band in enumerate(bands[:3]):
            points = max(
                1,
                round(base_points[index] * MODE_RATES[session.mode] * progress * modifier),
            )
            for player in band:
                player.podium_points += points
        return {player.user_id for player in bands[0]} if bands else set()

    async def _finish_session(
        self,
        bot: Bot,
        session: GameSession,
        prefix: str,
    ) -> None:
        if session.settled:
            return
        session.settled = True
        session.accepting_answers = False
        await self._cancel_prefetch(session)
        winner_ids = self._apply_podium(session)
        season = self.season_identity()
        players = list(session.players.values())
        settlement_error = False
        try:
            await self.database.settle_game(
                game_id=session.game_id,
                season=season,
                group_id=session.group_id,
                mode=session.mode,
                completed_questions=session.completed_questions,
                fully_completed=(
                    session.completed_questions >= self.config.operator_guess_questions
                ),
                players=players,
                winner_ids=winner_ids,
            )
        except Exception:
            settlement_error = True
            logger.exception("猜干员积分结算失败：game_id={}", session.game_id)
        elapsed = max(0, round(time.monotonic() - session.started_at))
        lines = [self._round_ranking_text(session)]
        lines.append(f"通关用时：{elapsed} 秒")
        lines.append(f"完成题数：{session.completed_questions}/{self.config.operator_guess_questions}")
        if session.completed_questions < self.config.operator_guess_finish_min:
            lines.append(
                f"不足 {self.config.operator_guess_finish_min} 题，不发放名次积分；"
                "答题积分已计入赛季。"
            )
        elif players:
            lines.append(f"结算倍率：{max(50, 100 + session.total_penalty)}%")
            lines.append("📊 本局赛季积分：")
            for player in sorted(players, key=lambda item: (-item.total_points, item.user_id)):
                lines.append(
                    f"- {player.nickname} +{player.total_points}"
                    f"（答题 {player.correct_points}，名次 {player.podium_points}）"
                )
        async with self._state_lock:
            if self.active.get(session.group_id) is session:
                self.active.pop(session.group_id, None)
        message = Message(prefix + "\n") + await render_text_panel("\n".join(lines))
        if settlement_error:
            message += "\n积分保存失败，请联系管理员检查数据库后再开新局。"
        await bot.send_group_message(group_id=session.group_id, message=message)

    async def leaderboard_text(self, group_id: int) -> str:
        season = self.season_identity()
        rows = await self.database.leaderboard(season.key, group_id)
        if not rows:
            return f"【{season.name}】\n本群还没有赛季积分记录。"
        lines = [f"🏆 【{season.name}猜干员排行榜】"]
        rank = 0
        previous_points: int | None = None
        for index, row in enumerate(rows, start=1):
            if row.points != previous_points:
                rank = index
                previous_points = row.points
            lines.append(
                f"{rank}. {row.nickname}：{row.points} 分｜"
                f"{row.games} 局｜{row.wins} 冠｜最高 {row.max_combo} 连击"
            )
        return "\n".join(lines)

    async def player_text(self, group_id: int, user_id: int) -> str:
        season = self.season_identity()
        row = await self.database.player_score(season.key, group_id, user_id)
        if row is None:
            return f"【{season.name}】你还没有赛季积分记录。"
        answers = row.correct_answers + row.wrong_answers
        accuracy = f"{row.correct_answers / answers:.1%}" if answers else "暂无"
        fastest = (
            f"{row.fastest_correct_ms / 1000:.3f} 秒"
            if row.fastest_correct_ms is not None
            else "暂无"
        )
        return (
            f"📊 【{season.name}】\n{row.nickname}：{row.points} 分｜"
            f"参与 {row.games} 局｜冠军 {row.wins} 次｜"
            f"最高 {row.max_combo} 连击\n"
            f"答对 {row.correct_answers} 题｜有效作答 {answers} 次｜"
            f"正确率 {accuracy}｜最快答对 {fastest}"
        )

    def status_text(self, group_id: int) -> str:
        session = self.active.get(group_id)
        if session is not None:
            return (
                f"本群正在进行{MODE_LABELS[session.mode]}猜干员："
                f"第 {session.completed_questions + 1}/"
                f"{self.config.operator_guess_questions} 题。"
            )
        if group_id in self.pending:
            return "本群正在等待选择猜干员难度。"
        return self.catalog.status_text()

    async def retain_groups(self, group_ids: set[int]) -> None:
        async with self._state_lock:
            sessions = [
                self.active.pop(group_id)
                for group_id in set(self.active) - group_ids
            ]
            for group_id in set(self.pending) - group_ids:
                self.pending.pop(group_id, None)
        for session in sessions:
            if session.task is not None:
                session.task.cancel()
            if session.prefetch_task is not None:
                session.prefetch_task.cancel()
        for session in sessions:
            if session.task is not None:
                with contextlib.suppress(asyncio.CancelledError):
                    await session.task
            await self._cancel_prefetch(session)

    async def shutdown(self) -> None:
        sessions = list(self.active.values())
        self.active.clear()
        self.pending.clear()
        for session in sessions:
            if session.task is not None:
                session.task.cancel()
            if session.prefetch_task is not None:
                session.prefetch_task.cancel()
        for session in sessions:
            if session.task is not None:
                with contextlib.suppress(asyncio.CancelledError):
                    await session.task
            await self._cancel_prefetch(session)
