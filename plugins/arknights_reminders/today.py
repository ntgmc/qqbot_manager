from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from .models import ReminderEvent


SECTION_LIMIT = 8


@dataclass(frozen=True, slots=True)
class TodaySection:
    title: str
    items: tuple[ReminderEvent, ...]
    empty_text: str
    note: str = ""


@dataclass(frozen=True, slots=True)
class TodayOverview:
    now: int
    timezone_name: str
    sections: tuple[TodaySection, ...]
    entries: tuple[tuple[str, str], ...]


def format_remaining(deadline_at: int, now: int) -> str:
    hours = (deadline_at - now) // 3_600
    if hours >= 24:
        return f"{hours // 24}天{hours % 24}小时"
    if hours > 0:
        return f"{hours}小时"
    return "不足1小时"


def build_today_overview(
    events: list[ReminderEvent],
    *,
    now: int,
    timezone_name: str,
    enabled_plugins: set[str],
) -> TodayOverview:
    upcoming = tuple(
        item
        for item in events
        if item.category not in {"黄票商店", "周常", "月常"}
        and item.deadline_at <= now + 7 * 86_400
    )
    shops: dict[str, ReminderEvent] = {}
    for item in events:
        if item.category == "黄票商店":
            key = item.canonical_key
            if key.startswith("recurring:yellow-shop:"):
                key = key.rsplit(":", 1)[0]
            shops.setdefault(key, item)
        elif item.category == "月常":
            shops.setdefault("monthly", item)
    shop_items = tuple(sorted(shops.values(), key=lambda item: (item.deadline_at, item.id)))
    monthly = shops.get("monthly")
    weekly = next((item for item in events if item.category == "周常"), None)
    sections = (
        TodaySection("近期截止（未来7天）", upcoming, "暂无已收录的截止事项。"),
        TodaySection(
            "商店轮换 / 月常", shop_items, "暂无已收录的商店轮换。",
            monthly.body if monthly else "",
        ),
        TodaySection(
            "周常提醒", (weekly,) if weekly else (), "暂无已收录的周常重置。",
            weekly.body if weekly else "",
        ),
    )
    entries = [
        ("提醒 列表 [分类] [页码]", "查看全部截止事项"),
        ("提醒 订阅 <分类...|全部> [档位...]", "持续订阅提醒"),
    ]
    if "prts_difficulty" in enabled_plugins:
        entries.extend(
            (
                ("关卡难度 <关卡代号或名称>", "查询难度与低配要求"),
                ("干员统计 <干员名>", "查看作业出场统计"),
                ("帮助 PRTS作业", "更多作业查询"),
            )
        )
    if "maa_download" in enabled_plugins:
        entries.extend(
            (
                ("MAA版本", "查看最新稳定版"),
                ("MAA下载 [稳定|公测|资源]", "获取下载链接"),
            )
        )
    return TodayOverview(now, timezone_name, sections, tuple(entries))


def build_today_text(overview: TodayOverview) -> str:
    zone = ZoneInfo(overview.timezone_name)
    current = datetime.fromtimestamp(overview.now, zone)
    lines = [f"📅 【今日方舟｜{current:%Y-%m-%d}】"]
    for section in overview.sections:
        lines.append(f"\n{section.title}")
        if not section.items:
            lines.append(section.empty_text)
        for item in section.items[:SECTION_LIMIT]:
            deadline = datetime.fromtimestamp(item.deadline_at, zone)
            lines.append(
                f"#{item.id}｜{item.category}｜{item.title}\n"
                f"{deadline:%m-%d %H:%M}（剩余{format_remaining(item.deadline_at, overview.now)}）"
            )
        if len(section.items) > SECTION_LIMIT:
            lines.append(
                f"另有 {len(section.items) - SECTION_LIMIT} 项，发送“提醒 列表”查看。"
            )
        if section.note:
            lines.append(section.note)
    lines.append("\n常用查询（提及或回复 Bot）")
    lines.extend(f"{command}｜{description}" for command, description in overview.entries)
    lines.append(f"\n事项来自已同步数据；时间均为 {overview.timezone_name}。")
    return "\n".join(lines)
