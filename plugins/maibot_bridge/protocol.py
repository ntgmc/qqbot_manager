from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlparse

from nonebot.adapters.milky.event import GroupMessageEvent
from nonebot.adapters.milky.message import Message, MessageSegment


def group_message_event_payload(
    event: GroupMessageEvent,
    *,
    bot_id: int,
) -> dict[str, Any]:
    """Convert a Milky group message to the OneBot subset used by MaiBot."""

    member = getattr(event.data, "group_member", None)
    sender_id = int(event.data.sender_id)
    nickname = str(getattr(member, "nickname", "") or sender_id)
    card = str(getattr(member, "card", "") or "")
    role = str(getattr(member, "role", "member") or "member")
    title = str(getattr(member, "title", "") or "")
    level = str(getattr(member, "level", "") or "")
    message = [_incoming_segment(segment) for segment in event.original_message]
    message = [segment for segment in message if segment is not None]
    if not message:
        message = [{"type": "text", "data": {"text": "[unsupported]"}}]

    return {
        "time": int(event.data.time),
        "self_id": int(bot_id),
        "post_type": "message",
        "message_type": "group",
        "sub_type": "normal",
        "message_id": int(event.data.message_seq),
        "group_id": int(event.data.peer_id),
        "user_id": sender_id,
        "anonymous": None,
        "message": message,
        "raw_message": event.get_plaintext(),
        "font": 0,
        "sender": {
            "user_id": sender_id,
            "nickname": nickname,
            "card": card,
            "sex": str(getattr(member, "sex", "unknown") or "unknown"),
            "age": 0,
            "area": "",
            "level": level,
            "role": role,
            "title": title,
        },
    }


def message_from_onebot(
    value: object,
    *,
    group_id: int,
    message_groups: Mapping[str, int],
) -> Message:
    """Convert the safe outbound OneBot message subset to Milky segments."""

    if isinstance(value, str):
        return Message(value)
    if not isinstance(value, Sequence) or isinstance(value, (bytes, bytearray)):
        raise ValueError("message 必须是字符串或结构化消息段列表")

    message = Message()
    for raw_segment in value:
        if not isinstance(raw_segment, Mapping):
            raise ValueError("消息段格式无效")
        segment_type = str(raw_segment.get("type") or "").strip()
        data = raw_segment.get("data", {})
        if not isinstance(data, Mapping):
            raise ValueError(f"{segment_type or 'unknown'} 消息段 data 格式无效")

        if segment_type == "text":
            message.append(MessageSegment.text(str(data.get("text") or "")))
            continue
        if segment_type == "at":
            target = str(data.get("qq") or "").strip()
            if target == "all":
                raise ValueError("MaiBot 不允许 @全体成员")
            if not target.isdecimal() or int(target) <= 0:
                raise ValueError("at 消息段缺少有效 QQ 号")
            message.append(MessageSegment.mention(int(target)))
            continue
        if segment_type == "reply":
            message_id = str(data.get("id") or "").strip()
            if not message_id.isdecimal() or int(message_id) <= 0:
                raise ValueError("reply 消息段缺少有效消息 ID")
            known_group_id = message_groups.get(message_id)
            if known_group_id is None:
                raise ValueError("只能引用 MaiBot 桥接缓存中的消息")
            if known_group_id != group_id:
                raise ValueError("不能引用其他群的消息")
            message.append(MessageSegment.reply(int(message_id)))
            continue
        if segment_type == "face":
            face_id = str(data.get("id") or "").strip()
            if not face_id:
                raise ValueError("face 消息段缺少表情 ID")
            message.append(MessageSegment.face(face_id))
            continue
        if segment_type in {"image", "record", "video"}:
            message.append(_outbound_media_segment(segment_type, data))
            continue
        raise ValueError(f"不支持的 MaiBot 出站消息段：{segment_type or 'unknown'}")

    if not message:
        raise ValueError("message 不能为空")
    return message


def _incoming_segment(segment: object) -> dict[str, Any] | None:
    segment_type = str(getattr(segment, "type", "") or "")
    data = getattr(segment, "data", {})
    if not isinstance(data, Mapping):
        data = {}

    if segment_type == "text":
        return {"type": "text", "data": {"text": str(data.get("text") or "")}}
    if segment_type == "mention":
        return {"type": "at", "data": {"qq": str(data.get("user_id") or "")}}
    if segment_type == "mention_all":
        return {"type": "at", "data": {"qq": "all"}}
    if segment_type == "reply":
        return {"type": "reply", "data": {"id": str(data.get("message_seq") or "")}}
    if segment_type == "face":
        return {"type": "face", "data": {"id": str(data.get("face_id") or "")}}
    if segment_type == "image":
        return {
            "type": "image",
            "data": {
                "file": str(data.get("resource_id") or ""),
                "url": str(data.get("temp_url") or data.get("uri") or ""),
                "summary": str(data.get("summary") or ""),
                "sub_type": 1 if data.get("sub_type") == "sticker" else 0,
            },
        }
    if segment_type == "record":
        return {
            "type": "record",
            "data": {
                "file": "",
                "url": str(data.get("temp_url") or data.get("uri") or ""),
            },
        }
    if segment_type == "video":
        return {
            "type": "video",
            "data": {
                "file": str(data.get("resource_id") or ""),
                "url": str(data.get("temp_url") or data.get("uri") or ""),
            },
        }
    if segment_type == "file":
        return {
            "type": "file",
            "data": {
                "file": str(data.get("file_name") or ""),
                "file_size": int(data.get("file_size") or 0),
            },
        }
    if segment_type == "forward":
        return {"type": "text", "data": {"text": "[合并转发消息]"}}
    if segment_type in {"light_app", "market_face", "xml"}:
        return {"type": "text", "data": {"text": f"[{segment_type}]"}}
    return None


def _outbound_media_segment(
    segment_type: str,
    data: Mapping[str, Any],
) -> MessageSegment:
    source = str(data.get("file") or data.get("url") or "").strip()
    if not source:
        raise ValueError(f"{segment_type} 消息段缺少媒体来源")

    if source.startswith("base64://"):
        base64_value = source.removeprefix("base64://")
        if not base64_value:
            raise ValueError(f"{segment_type} 消息段的 base64 数据为空")
        if segment_type == "image":
            return MessageSegment.image(base64=base64_value)
        if segment_type == "record":
            return MessageSegment.record(base64=base64_value)
        return MessageSegment.video(base64=base64_value)

    parsed = urlparse(source)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("媒体仅允许 http(s) URL 或 base64 数据")
    if segment_type == "image":
        return MessageSegment.image(url=source)
    if segment_type == "record":
        return MessageSegment.record(url=source)
    return MessageSegment.video(url=source)
