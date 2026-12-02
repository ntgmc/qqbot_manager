from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from nonebot.adapters.milky.message import Message, MessageSegment


RANGE_PATTERN = re.compile(
    r"^(?P<group_id>\d+)\s+(?P<start>.+?)\s+(?:至|到|~)\s+(?P<end>.+?)$"
)

TIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%d_%H:%M:%S",
    "%Y-%m-%d_%H:%M",
    "%Y-%m-%d",
)

_BOT_COMMAND_HANDLED_ATTR = "_bot_command_handled"
_AI_RESPONSE_SUPPRESSED_ATTR = "_ai_response_suppressed"


def mark_bot_command_handled(event: object) -> None:
    setattr(event, _BOT_COMMAND_HANDLED_ATTR, True)
    mark_ai_response_suppressed(event)


def bot_command_handled(event: object) -> bool:
    return bool(getattr(event, _BOT_COMMAND_HANDLED_ATTR, False))


def mark_ai_response_suppressed(event: object) -> None:
    """Prevent late conversational responders from handling this event."""

    setattr(event, _AI_RESPONSE_SUPPRESSED_ATTR, True)


def ai_response_suppressed(event: object) -> bool:
    return bool(getattr(event, _AI_RESPONSE_SUPPRESSED_ATTR, False))


def parse_datetime(value: str, timezone: str) -> int:
    value = value.strip()
    zone = ZoneInfo(timezone)

    for time_format in TIME_FORMATS:
        try:
            parsed = datetime.strptime(value, time_format)
        except ValueError:
            continue
        return int(parsed.replace(tzinfo=zone).timestamp())

    raise ValueError(
        "时间格式无效。使用 YYYY-MM-DD HH:MM，"
        "例如 2026-07-30 12:00"
    )


def parse_group_time_range(arguments: str, timezone: str) -> tuple[int, int, int]:
    match = RANGE_PATTERN.fullmatch(arguments.strip())
    if match is None:
        raise ValueError(
            "格式错误，应为：群号 开始时间 至 结束时间，"
            "例如 518779858 2026-07-30 12:00 至 2026-07-30 13:00"
        )

    group_id = int(match.group("group_id"))
    start_time = parse_datetime(match.group("start"), timezone)
    end_time = parse_datetime(match.group("end"), timezone)

    if start_time >= end_time:
        raise ValueError("结束时间必须晚于开始时间。")

    return group_id, start_time, end_time


def format_timestamp(timestamp: int, timezone: str) -> str:
    zone = ZoneInfo(timezone)
    return datetime.fromtimestamp(timestamp, tz=zone).strftime("%Y-%m-%d %H:%M:%S")


def format_date(timestamp: int, timezone: str) -> str:
    zone = ZoneInfo(timezone)
    return datetime.fromtimestamp(timestamp, tz=zone).strftime("%Y-%m-%d")


def serialize_segments(message: Iterable[Any]) -> str:
    segments: list[dict[str, Any]] = []

    for segment in message:
        segments.append(
            {
                "type": segment.type,
                "data": dict(segment.data),
            }
        )

    return json.dumps(segments, ensure_ascii=False, default=str)


def split_text(text: str, limit: int = 3_500) -> list[str]:
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text

    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break

        split_at = remaining.rfind("\n", 0, limit)
        if split_at <= 0:
            split_at = limit

        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:].lstrip("\n")

    return chunks


def compact_text(text: str, limit: int = 160) -> str:
    value = re.sub(r"\s+", " ", text).strip()
    if len(value) <= limit:
        return value
    return f"{value[:limit]}……"


def build_group_user_reply(
    user_id: int,
    message: str | Message,
) -> Message:
    reply = Message(
        [
            MessageSegment.mention(user_id),
            MessageSegment.text(" "),
        ]
    )
    if isinstance(message, Message):
        reply.extend(message)
    else:
        reply.append(MessageSegment.text(message))
    return reply
