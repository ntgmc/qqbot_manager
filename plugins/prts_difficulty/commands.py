from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from nonebot import logger, on_message
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import (
    FriendMessageEvent,
    GroupMessageEvent,
    MessageEvent,
)
from nonebot.rule import Rule
from nonebot.typing import T_State

from plugins.bot_core.database import plugin_config as manager_config
from plugins.bot_core.messages import render_text_panel
from plugins.bot_core.permissions import permissions
from plugins.bot_core.plugin_settings import plugin_settings
from plugins.bot_core.response_blocks import response_blocks

from .models import OperatorScore, StageScore, SyncStatus
from .runtime import get_service, plugin_config
from .scoring import difficulty_label


COMMANDS = (
    "关卡难度",
    "活动难度排行",
    "难度排行",
    "低配排行",
    "干员排行",
    "干员统计",
    "作业数据状态",
    "刷新作业数据",
)
COMMANDS_WITH_ARGUMENTS = frozenset(COMMANDS) - {
    "作业数据状态",
    "刷新作业数据",
}

PHASE_LABELS = {
    "starting": "准备数据",
    "fetching_summaries": "抓取摘要",
    "scoring_summaries": "解析摘要",
    "fetching_details": "补全详情",
    "aggregating": "汇总关卡",
    "writing_snapshot": "写入快照",
}

STATUS_LABELS = {
    "success": "成功",
    "failed": "失败",
    "cancelled": "已取消",
    "fresh": "数据有效",
}


def _segment_user_id(segment: object) -> int | None:
    """Read mention IDs across Milky message model versions."""

    data = (
        segment.get("data")
        if isinstance(segment, dict)
        else getattr(segment, "data", None)
    )
    if not isinstance(data, dict):
        return None
    for key in ("user_id", "qq", "id"):
        value = data.get(key)
        if value is None:
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def _mentions_bot(bot: Bot, event: GroupMessageEvent) -> bool:
    bot_id = int(bot.self_id)
    # Some adapters expose only ``message`` while others retain the original
    # segments. Check both collections so a real mention is not lost during
    # event conversion.
    seen: set[int] = set()
    for attribute in ("original_message", "message"):
        for segment in getattr(event, attribute, ()) or ():
            segment_type = (
                segment.get("type")
                if isinstance(segment, dict)
                else getattr(segment, "type", None)
            )
            if segment_type != "mention":
                continue
            user_id = _segment_user_id(segment)
            if user_id is not None:
                seen.add(user_id)
    if bot_id in seen:
        return True

    reply = getattr(event, "reply", None)
    if reply is not None:
        try:
            sender_id = (
                reply.get("sender_id")
                if isinstance(reply, dict)
                else reply.sender_id
            )
            if int(sender_id) == bot_id:
                return True
        except (AttributeError, TypeError, ValueError):
            pass

    # ``to_me`` is populated by some NoneBot adapters instead of preserving
    # the mention segment. It is safe to accept here because command matching
    # still requires an explicit PRTS command below.
    return bool(getattr(event, "to_me", False))


def _recognized_command(text: str) -> str | None:
    normalized = text.strip()
    for command in COMMANDS:
        if normalized == command:
            return normalized
        if command not in COMMANDS_WITH_ARGUMENTS:
            continue
        remainder = normalized[len(command) :] if normalized.startswith(command) else ""
        if remainder[:1].isspace() or (
            remainder
            and not (command.endswith("排行") and remainder.startswith("榜"))
        ):
            return normalized
    return None


async def prts_command_rule(
    bot: Bot,
    event: MessageEvent,
    state: T_State,
) -> bool:
    if not isinstance(event, (GroupMessageEvent, FriendMessageEvent)):
        return False
    if not await response_blocks.allows_response(bot, event):
        return False

    plaintext = event.get_plaintext()
    command = _recognized_command(plaintext)
    enabled = bool(plugin_settings.group_ids("prts_difficulty"))
    if isinstance(event, FriendMessageEvent):
        actor_id = int(event.get_user_id())
        owner_allowed = actor_id == int(manager_config.owner_user_id)
        if not enabled or not owner_allowed:
            if command is not None:
                logger.debug(
                    "PRTS 私聊命令未触发：enabled={} actor_id={} "
                    "owner_allowed={} command={!r}",
                    enabled,
                    actor_id,
                    owner_allowed,
                    command,
                )
            return False
    else:
        group_id = int(event.data.peer_id)
        group_allowed = plugin_settings.is_enabled("prts_difficulty", group_id)
        bot_mentioned = _mentions_bot(bot, event)
        if not enabled or not group_allowed or not bot_mentioned:
            if command is not None:
                logger.debug(
                    "PRTS 群命令未触发：enabled={} group_id={} "
                    "group_allowed={} bot_mentioned={} to_me={} command={!r}",
                    enabled,
                    group_id,
                    group_allowed,
                    bot_mentioned,
                    bool(getattr(event, "to_me", False)),
                    command,
                )
            return False
    if command is None:
        return False
    state["prts_command"] = command
    return True


prts_commands = on_message(
    rule=Rule(prts_command_rule),
    priority=7,
    block=True,
)


def _format_stage(score: StageScore) -> str:
    if score.variable_difficulty:
        return (
            f"{score.mode}：可变难度，暂不提供统一分数或排行\n"
            f"作业 {score.sample_count}｜详情 {score.enriched_count}/{score.sample_count}\n"
            "挑战条件待补充：赛季、词条组合、任务目标。"
        )
    title = (
        f"{score.mode}：难度暂定"
        if score.provisional else
        f"{score.mode}：难度 {score.typical_score:.1f} "
        f"{difficulty_label(score.typical_score)}（P{score.typical_percentile:.0f}）"
    )
    low_label = "暂定低配分" if score.low_score_fallback else "低配难度"
    cost_label = "已知养成成本" if score.missing_fields else "养成成本"
    lines = [
        title, f"{low_label}：{score.low_score:.1f}",
        f"作业 {score.sample_count}｜参考作业 {score.support_count}｜详情 {score.enriched_count}/{score.sample_count}",
        f"数据参考度 {score.confidence:.1f}/100",
        f"代表作业：{score.representative_homework_id}｜{cost_label} {score.training_cost_ap:.0f} 等效理智",
        f"代表解法：养成 {score.training_score:.1f}｜获取 {score.rarity_score:.1f}｜操作 {score.execution_score:.1f}",
        f"数据覆盖：养成要求 {score.training_coverage * 100:.0f}%｜持有率 {score.availability_coverage * 100:.0f}%",
    ]
    if score.cost_components_ap:
        parts = score.cost_components_ap
        lines.append(
            f"成本分项（等效理智）：升级 {parts.get('leveling', 0):.0f}｜"
            f"晋升 {parts.get('promotion', 0):.0f}｜技能 {parts.get('skill', 0):.0f}｜"
            f"模组 {parts.get('module', 0):.0f}"
        )
    if score.unused_operators:
        lines.append(
            "未部署成员：" + "、".join(score.unused_operators)
            + f"｜已知全编队成本 {score.squad_cost_ap:.0f} 等效理智；编队被动待确认"
        )
    if score.missing_fields:
        lines.append("待确认：" + "、".join(score.missing_fields))
    if score.support_count < 2:
        lines.append("参考作业不足，以上结果为暂定。")
    if score.map_context:
        context = score.map_context
        lines.append(
            f"底图：部署上限 {context.get('deployment_limit', '未知')}｜"
            f"初始费用 {context.get('initial_cost', '未知')}｜可部署格 {context.get('buildable_tiles', '未知')}｜"
            f"波次 {context.get('waves', '未知')}"
        )
    return "\n".join(lines)


def _format_stage_identity(score: StageScore) -> str:
    code = score.cat_three.strip() or score.stage_id
    name = score.stage_name.strip()
    hidden_names = {code.casefold(), score.stage_id.strip().casefold()}
    if not name or name.casefold() in hidden_names:
        return code
    return f"{code} {name}"


def _format_timestamp(value: int | None) -> str:
    if value is None:
        return "无"
    return datetime.fromtimestamp(value, ZoneInfo(plugin_config.timezone)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def _format_status(status: SyncStatus) -> str:
    if status.running:
        phase = PHASE_LABELS.get(status.phase)
        state = f"刷新中（{phase}）" if phase else "刷新中"
    elif status.last_status == "running":
        state = "异常中断"
    else:
        state = STATUS_LABELS.get(
            status.last_status or "",
            status.last_status or "未初始化",
        )
    lines = [
        "📊 【PRTS 作业数据状态】",
        f"状态：{state}",
        f"最近开始：{_format_timestamp(status.last_started_at)}",
        f"最近完成：{_format_timestamp(status.last_finished_at)}",
    ]
    if status.running:
        lines.append(f"最近进度：{_format_timestamp(status.updated_at)}")
    summary = f"摘要：{status.summaries}｜可评分：{status.eligible}"
    if status.running and status.phase == "fetching_summaries":
        if status.summary_total > 0:
            total_pages = max(
                1,
                (status.summary_total + plugin_config.prts_page_size - 1)
                // plugin_config.prts_page_size,
            )
            page_percent = min(100, status.summary_pages / total_pages * 100)
            summary += (
                f"｜分页：{status.summary_pages}/{total_pages}"
                f"（{page_percent:.1f}%）"
            )
        elif status.summary_pages:
            summary += f"｜分页：{status.summary_pages}"
    lines.append(summary)
    if status.details_total > 0 or status.phase == "fetching_details":
        detail_percent = (
            min(100, status.details_processed / status.details_total * 100)
            if status.details_total
            else 0
        )
        lines.append(
            f"详情进度：{status.details_processed}/{status.details_total}"
            f"（{detail_percent:.1f}%）｜本次新增：{status.details_fetched}"
        )
    else:
        lines.append(f"详情新增：{status.details_fetched}")
    lines.append(f"关卡分数：{status.stages}")
    if status.error:
        lines.append(f"最近错误：{status.error[:200]}")
    return "\n".join(lines)


def _parse_ranking_arguments(tail: str) -> tuple[str, str | None, int]:
    tokens = tail.split()
    mode = "综合"
    if tokens and tokens[0] in {"综合", "普通", "突袭"}:
        mode = tokens.pop(0)
    page = 1
    if tokens and tokens[-1].isdigit():
        page = max(1, int(tokens.pop()))
    category = " ".join(tokens).strip() or None
    return mode, category, page


async def _handle_stage_query(command: str) -> str:
    service = get_service()
    if service is None:
        return "PRTS 难度服务仍在启动。稍后再试。"
    tail = command[len("关卡难度") :].strip()
    if not tail:
        return "用法：@Bot 关卡难度 <关卡代号或名称> [综合|普通|突袭]"
    tokens = tail.split()
    mode: str | None = None
    if tokens and tokens[-1] in {"综合", "普通", "突袭"}:
        mode = tokens.pop()
    query = " ".join(tokens).strip()
    if not query:
        return "请填写关卡代号或名称。"
    try:
        rows = await service.get_stage_scores(query, mode)
    except Exception:
        logger.exception("PRTS 关卡查询失败：query={!r};mode={!r}", query, mode)
        return "暂时无法查询关卡，请稍后再试。"
    if not rows:
        return f"没有找到关卡或该模式暂无可评分作业：{query}"
    stage_ids = {row.stage_id for row in rows}
    if len(stage_ids) > 1:
        candidates: dict[str, StageScore] = {}
        for row in rows:
            candidates.setdefault(row.stage_id, row)
        lines = ["找到多个匹配的关卡，请改用关卡代号："]
        for row in list(candidates.values())[:5]:
            lines.append(
                f"- {_format_stage_identity(row)}"
                f"（{row.cat_one}/{row.cat_two}）"
            )
        return "\n".join(lines)
    first = rows[0]
    heading = (
        f"📊 【PRTS 关卡难度】{_format_stage_identity(first)}\n"
        f"分类：{first.cat_one}/{first.cat_two}"
    )
    try:
        operators = await service.get_stage_operator_stats(
            first.stage_id,
            mode or "综合",
            limit=5,
        )
    except Exception:
        logger.exception(
            "PRTS 关卡干员统计失败：stage_id={!r};mode={!r}",
            first.stage_id,
            mode or "综合",
        )
        operators = []
    operator_lines: list[str] = []
    if operators:
        operator_lines.append(
            "常用干员："
            + "｜".join(
                f"{operator.operator_name} {operator.appearance_rate:.1f}%"
                for operator in operators
            )
        )
        relation_lines = [
            f"{operator.operator_name} {operator.difficulty_delta:+.1f}"
            for operator in operators
            if not operator.low_sample
        ]
        if relation_lines:
            operator_lines.append("出场关联：" + "｜".join(relation_lines))
    sections = [heading]
    if operator_lines:
        sections.append("\n".join(operator_lines))
    sections.extend(_format_stage(row) for row in rows)
    return "\n\n".join(sections)


async def _handle_ranking(command: str, *, low: bool) -> str:
    service = get_service()
    if service is None:
        return "PRTS 难度服务仍在启动。稍后再试。"
    keyword = "低配排行" if low else "难度排行"
    mode, category, page = _parse_ranking_arguments(command[len(keyword) :].strip())
    result = await service.rank_stages(
        mode=mode,
        metric="low" if low else "typical",
        category=category,
        page=page,
    )
    if not result.items:
        return "没有符合筛选条件的关卡难度数据。"
    title = "低配排行" if low else "难度排行"
    lines = [
        f"🏆 【PRTS {title}】{mode}"
        + (f"｜{category}" if category else ""),
    ]
    offset = (result.page - 1) * 10
    for index, row in enumerate(result.items, start=offset + 1):
        value = row.low_score if low else row.typical_score
        lines.append(
            f"{index}. {_format_stage_identity(row)}｜{value:.1f} "
            f"{difficulty_label(value)}｜参考度 {row.confidence:.0f}"
        )
    lines.append(
        f"第 {result.page}/{result.page_count} 页，共 {result.total} 个关卡"
    )
    return "\n".join(lines)


def _parse_operator_ranking_arguments(tail: str) -> tuple[str, str, str | None, int]:
    tokens = tail.split()
    metric = "appearance"
    if tokens and tokens[0] in {"出场", "关联"}:
        metric = "relation" if tokens.pop(0) == "关联" else "appearance"
    mode = "综合"
    if tokens and tokens[0] in {"综合", "普通", "突袭"}:
        mode = tokens.pop(0)
    page = 1
    if tokens and tokens[-1].isdigit():
        page = max(1, int(tokens.pop()))
    category = " ".join(tokens).strip() or None
    return metric, mode, category, page


async def _handle_operator_ranking(command: str) -> str:
    service = get_service()
    if service is None:
        return "PRTS 难度服务仍在启动。稍后再试。"
    metric, mode, category, page = _parse_operator_ranking_arguments(
        command[len("干员排行") :].strip()
    )
    try:
        result = await service.rank_operators(
            mode=mode,
            metric=metric,
            category=category,
            page=page,
        )
    except Exception:
        logger.exception(
            "PRTS 干员排行失败：mode={!r};metric={!r};category={!r};page={}",
            mode,
            metric,
            category,
            page,
        )
        return "干员统计暂不可用。先刷新作业数据，再重试查询。"
    if not result.items:
        return "没有符合筛选条件的干员统计数据。"
    title = "干员关联排行" if metric == "relation" else "干员出场排行"
    lines = [
        f"🏆 【PRTS {title}】{mode}" + (f"｜{category}" if category else ""),
    ]
    offset = (result.page - 1) * 10
    for index, row in enumerate(result.items, start=offset + 1):
        unknown = "｜元数据缺失" if row.metadata_coverage < 1 else ""
        if metric == "relation":
            value = (
                "样本不足"
                if row.low_sample
                else f"{row.difficulty_delta:+.1f}"
            )
            lines.append(
                f"{index}. {row.operator_name}｜难度差 {value}"
                f"｜出场 {row.appearance_rate:.1f}%｜参考度 {row.confidence:.0f}"
                f"{unknown}"
            )
        else:
            lines.append(
                f"{index}. {row.operator_name}｜出场 {row.appearance_rate:.1f}%"
                f"｜固定 {row.fixed_rate:.1f}%｜关联 {row.difficulty_delta:+.1f}"
                f"｜参考度 {row.confidence:.0f}{unknown}"
            )
    lines.append(
        f"第 {result.page}/{result.page_count} 页，共 {result.total} 名干员"
    )
    return "\n".join(lines)


async def _handle_operator_query(command: str) -> str:
    service = get_service()
    if service is None:
        return "PRTS 难度服务仍在启动。稍后再试。"
    tail = command[len("干员统计") :].strip()
    if not tail:
        return "用法：@Bot 干员统计 <干员名> [综合|普通|突袭] [分类]"
    tokens = tail.split()
    mode = "综合"
    for index, token in enumerate(tokens):
        if token in {"综合", "普通", "突袭"}:
            mode = tokens.pop(index)
            break
    name = tokens.pop(0)
    category = " ".join(tokens).strip() or None
    try:
        rows = await service.get_operator_stats(
            name,
            mode=mode,
            category=category,
        )
    except Exception:
        logger.exception(
            "PRTS 干员查询失败：name={!r};mode={!r};category={!r}",
            name,
            mode,
            category,
        )
        return "干员统计暂不可用。先刷新作业数据，再重试查询。"
    if not rows:
        return f"没有找到干员统计数据：{name}"
    if len(rows) > 1:
        return "找到多个匹配的干员，请填写更完整的名称：\n" + "\n".join(
            f"- {row.operator_name}" for row in rows[:5]
        )
    row = rows[0]
    relation = "样本不足"
    if not row.low_sample:
        relation = f"{row.difficulty_delta:+.1f}"
    unknown = "｜元数据缺失" if row.metadata_coverage < 1 else ""
    training = (
        f"{row.training_score:.1f}（标注 {row.training_coverage * 100:.0f}%）"
        if row.training_coverage > 0
        else "未标注"
    )
    return "\n".join(
        [
            f"📊 【PRTS 干员统计】{row.operator_name}｜{mode}",
            f"出场率：{row.appearance_rate:.1f}%｜固定必选率：{row.fixed_rate:.1f}%｜"
            f"替代候选率：{max(0.0, row.appearance_rate - row.fixed_rate):.1f}%",
            f"难度：含 {row.with_difficulty:.1f}｜不含 {row.without_difficulty:.1f}｜"
            f"难度差 {relation}",
            f"样本：加权作业 {row.weighted_homework_count:.1f}｜关卡 {row.stage_count}｜"
            f"参考度 {row.confidence:.1f}｜完整度 {row.data_quality:.2f}{unknown}",
            f"平均门槛：获取 {row.rarity_score:.1f}"
            f"（覆盖 {row.availability_coverage * 100:.0f}%）｜培养 {training}｜"
            f"操作 {row.execution_score:.1f}",
        ]
    )


async def _handle_event_ranking(command: str) -> str:
    service = get_service()
    if service is None:
        return "PRTS 难度服务仍在启动。稍后再试。"
    tail = command[len("活动难度排行") :].strip()
    tokens = tail.split()
    if len(tokens) > 1 or (tokens and not tokens[0].isdigit()):
        return "用法：@Bot 活动难度排行 [页码]"
    page = max(1, int(tokens[0])) if tokens else 1
    result = await service.rank_events(page=page)
    if not result.items:
        return "当前没有可用的活动关卡难度数据。"
    lines = ["🏆 【PRTS 活动难度排行】"]
    offset = (result.page - 1) * 10
    for index, event in enumerate(result.items, start=offset + 1):
        note = "｜关卡不足" if event.insufficient_stages else ""
        lines.append(
            f"{index}. {event.event_name}｜难度 {event.typical_score:.1f} "
            f"{difficulty_label(event.typical_score)}｜低配 {event.low_score:.1f}｜"
            f"参考度 {event.confidence:.0f}｜关卡 {event.stage_count}｜"
            f"含突袭 {event.challenge_stage_count}{note}"
        )
    lines.append(
        f"第 {result.page}/{result.page_count} 页，共 {result.total} 个活动"
    )
    return "\n".join(lines)


@prts_commands.handle()
async def handle_prts_command(
    bot: Bot,
    event: MessageEvent,
    state: T_State,
) -> None:
    command = str(state["prts_command"])
    if command.startswith("关卡难度"):
        await prts_commands.finish(
            await render_text_panel(await _handle_stage_query(command))
        )
    if command.startswith("活动难度排行"):
        await prts_commands.finish(
            await render_text_panel(await _handle_event_ranking(command))
        )
    if command.startswith("难度排行"):
        await prts_commands.finish(
            await render_text_panel(await _handle_ranking(command, low=False))
        )
    if command.startswith("低配排行"):
        await prts_commands.finish(
            await render_text_panel(await _handle_ranking(command, low=True))
        )
    if command.startswith("干员排行"):
        await prts_commands.finish(
            await render_text_panel(await _handle_operator_ranking(command))
        )
    if command.startswith("干员统计"):
        await prts_commands.finish(
            await render_text_panel(await _handle_operator_query(command))
        )

    service = get_service()
    if command == "作业数据状态":
        if service is None:
            await prts_commands.finish("PRTS 难度服务仍在启动。稍后再试。")
        await prts_commands.finish(
            await render_text_panel(_format_status(await service.get_sync_status()))
        )

    if command == "刷新作业数据":
        actor_id = int(event.get_user_id())
        allowed = actor_id == int(manager_config.owner_user_id) or actor_id in (
            await permissions.effective_super_admin_ids()
        )
        if not allowed:
            await prts_commands.finish("此命令需要超管及以上权限。")
        if service is None:
            await prts_commands.finish("PRTS 难度服务仍在启动。稍后再试。")
        if not service.schedule_refresh(force=True):
            await prts_commands.finish("作业数据刷新已在运行。")
        await prts_commands.finish("已开始刷新 PRTS 作业数据，可用“作业数据状态”查看进度。")
