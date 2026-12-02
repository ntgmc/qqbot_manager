from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


NotificationEvent = Literal[
    "agent-turn-complete", "agent-turn-failed", "agent-turn-interrupted",
    "agent-approval-required",
]


MessageMode = Literal["text", "image", "auto"]


class NotificationPreferences(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    mention_events: list[NotificationEvent] = Field(default_factory=lambda: [
        "agent-turn-failed", "agent-turn-interrupted", "agent-approval-required",
    ])

    message_mode: MessageMode = "image"
    completion_mode: Literal["all", "none", "duration"] = "all"
    min_duration_minutes: int = Field(default=5, ge=1, le=1440)
    notify_events: list[Literal[
        "agent-turn-failed", "agent-turn-interrupted", "agent-approval-required",
    ]] = Field(default_factory=lambda: [
        "agent-turn-failed", "agent-turn-interrupted", "agent-approval-required",
    ])

    @field_validator("mention_events", "notify_events")
    @classmethod
    def validate_unique_events(cls, value: list[NotificationEvent]) -> list[NotificationEvent]:
        if len(value) != len(set(value)):
            raise ValueError("提醒事件不得重复")
        return value

    def should_notify(self, notification: Notification) -> bool:
        if notification.type == "agent-turn-complete":
            return self.completion_mode == "all" or (
                self.completion_mode == "duration"
                and notification.duration_ms is not None
                and notification.duration_ms > self.min_duration_minutes * 60_000
            )
        return notification.type in self.notify_events


class Notification(BaseModel):
    model_config = ConfigDict(strict=True)

    type: NotificationEvent | Literal["agent-turn-cancelled"]
    source: Literal["codex", "pi"] = "codex"
    thread_id: str = Field(alias="thread-id", min_length=1, max_length=256)
    turn_id: str = Field(alias="turn-id", min_length=1, max_length=256)
    thread_name: str = Field(default="", alias="thread-name", max_length=256)
    cwd: str = Field(default="", max_length=4096)
    last_assistant_message: str | None = Field(
        default=None, alias="last-assistant-message", max_length=64_000
    )
    error_message: str = Field(default="", alias="error-message", max_length=4000)
    duration_ms: int | None = Field(default=None, alias="duration-ms", ge=0, le=2**63 - 1)
    request_id: str | None = Field(default=None, alias="request-id", min_length=1, max_length=256)
    tool_name: str = Field(default="", alias="tool-name", max_length=128)

    @field_validator("thread_id", "turn_id", "request_id")
    @classmethod
    def validate_identifier(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if not value.strip() or any(
            character.isspace() or not character.isprintable()
            for character in value
        ):
            raise ValueError("会话和轮次标识不得为空或包含空白、控制字符")
        return value

    @field_validator("error_message")
    @classmethod
    def redact_error(cls, value: str) -> str:
        value = re.sub(r"https?://\S+", "[服务地址]", value, flags=re.IGNORECASE)
        return re.sub(r"(?i)\bBearer\s+\S+", "Bearer [已隐藏]", value)

    @model_validator(mode="after")
    def validate_approval(self) -> "Notification":
        if self.type == "agent-approval-required" and (
            self.request_id is None or not self.tool_name.strip()
        ):
            raise ValueError("授权提醒需要请求标识和操作名称")
        return self


def format_notification(
    notification: Notification, max_chars: int, *, detail: Literal["simple", "full"] = "simple"
) -> str:
    if notification.type == "agent-turn-cancelled":
        return ""
    project = notification.cwd.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    project = " ".join(project.split())[:120] or "未提供"
    agent = "Pi" if notification.source == "pi" else "Codex"
    title = {
        "agent-turn-complete": "✅ 【{agent} 本轮处理结束】",
        "agent-turn-failed": "❌ 【{agent} 本轮处理报错】",
        "agent-turn-interrupted": "⚠️ 【{agent} 本轮意外中断】",
        "agent-approval-required": "🔔 【{agent} 等待操作授权】",
    }[notification.type]
    header = title.format(agent=agent) + f"\n项目：{project}"
    thread_name = " ".join(notification.thread_name.split())[:120]
    if thread_name:
        header += f"\n会话：{thread_name}"
    if detail == "full":
        header += (
            f"\n会话 ID：{notification.thread_id[:64]}"
            f"\n轮次 ID：{notification.turn_id[:64]}"
        )
    if notification.duration_ms is not None:
        seconds = notification.duration_ms // 1000
        hours, seconds = divmod(seconds, 3600)
        minutes, seconds = divmod(seconds, 60)
        duration = (
            f"{hours}小时{minutes}分{seconds}秒" if hours else
            f"{minutes}分{seconds}秒" if minutes else
            f"{seconds}秒" if seconds else "不足1秒"
        )
        header += f"\n耗时：{duration}"
    if notification.type == "agent-approval-required":
        tool = " ".join(notification.tool_name.split())
        action = "\n请返回会话确认是否允许该操作。"
        remaining = max(0, max_chars - len(header) - len(action) - len("\n操作："))
        return (header + f"\n操作：{tool[:remaining]}" + action)[:max_chars]
    reply = (notification.last_assistant_message or "").strip()
    if notification.type != "agent-turn-complete":
        error = " ".join(notification.error_message.split())
        action = "\n请返回会话查看详情后继续。"
        if error:
            remaining = max(0, max_chars - len(header) - len(action) - len("\n原因："))
            header += f"\n原因：{error[:remaining]}"
        header += action
        return header[:max_chars] + ("\n\n" + reply if reply else "")
    if not reply:
        return header[:max_chars] + "\n本轮未提供最终回复。"
    return header[:max_chars] + "\n\n" + reply
