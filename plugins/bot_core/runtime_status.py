from __future__ import annotations

import asyncio
import time
from collections import deque
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from nonebot import on_message
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import FriendMessageEvent, GroupMessageEvent, MessageEvent

from plugins.versions import PLUGIN_VERSIONS


def _distribution_version(name: str) -> str:
    try:
        return version(name)
    except PackageNotFoundError:
        return "未知"


def _collection_version() -> str:
    try:
        import tomllib

        project = tomllib.loads(
            (Path(__file__).resolve().parents[2] / "pyproject.toml").read_text(
                encoding="utf-8"
            )
        )["project"]
        return str(project["version"])
    except (KeyError, ModuleNotFoundError, OSError, TypeError, ValueError):
        return _distribution_version("qqbot_manager")


COLLECTION_VERSION = _collection_version()
NONEBOT_VERSION = _distribution_version("nonebot2")


class RuntimeStats:
    def __init__(self) -> None:
        self.private_messages: deque[float] = deque()
        self.group_messages: deque[float] = deque()
        self.total_group_sent = 0

    @staticmethod
    def _recent_count(values: deque[float], now: float) -> int:
        cutoff = now - 60
        while values and values[0] < cutoff:
            values.popleft()
        return len(values)

    def record_received(self, *, private: bool, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        self._recent_count(self.private_messages, current)
        self._recent_count(self.group_messages, current)
        values = self.private_messages if private else self.group_messages
        values.append(current)

    def record_group_sent(self) -> None:
        self.total_group_sent += 1

    def snapshot(
        self,
        *,
        now: float | None = None,
    ) -> tuple[int, int, int]:
        current = time.monotonic() if now is None else now
        return (
            self._recent_count(self.private_messages, current),
            self._recent_count(self.group_messages, current),
            self.total_group_sent,
        )


runtime_stats = RuntimeStats()
runtime_messages = on_message(priority=0, block=False)


@runtime_messages.handle()
async def record_received_message(event: MessageEvent) -> None:
    if isinstance(event, FriendMessageEvent):
        runtime_stats.record_received(private=True)
    elif isinstance(event, GroupMessageEvent):
        runtime_stats.record_received(private=False)


@Bot.on_called_api
async def record_sent_group_message(
    bot: Bot,
    exception: Exception | None,
    api: str,
    data: dict[str, Any],
    result: Any,
) -> None:
    if exception is None and api == "send_group_message" and "group_id" in data:
        runtime_stats.record_group_sent()


def _read_cpu_times() -> tuple[float, float] | None:
    try:
        values = [float(value) for value in Path("/proc/stat").read_text().splitlines()[0].split()[1:]]
    except (OSError, ValueError, IndexError):
        return None
    if len(values) < 4:
        return None
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    return sum(values), idle


async def _sample_cpu_percent() -> float | None:
    before = _read_cpu_times()
    if before is None:
        return None
    await asyncio.sleep(0.1)
    after = _read_cpu_times()
    if after is None:
        return None
    total = after[0] - before[0]
    if total <= 0:
        return None
    return max(0.0, min(100.0, (total - (after[1] - before[1])) * 100 / total))


def _memory_percent() -> float | None:
    try:
        memory = {
            parts[0].rstrip(":"): int(parts[1])
            for line in Path("/proc/meminfo").read_text().splitlines()
            if len(parts := line.split()) >= 2 and parts[1].isdecimal()
        }
        total = memory["MemTotal"]
        available = memory["MemAvailable"]
    except (OSError, KeyError, ValueError):
        return None
    return max(0.0, min(100.0, (total - available) * 100 / total)) if total else None


def _system_uptime() -> float | None:
    try:
        return float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "未知"
    days, remainder = divmod(max(0, int(seconds)), 86_400)
    hours, remainder = divmod(remainder, 3_600)
    minutes, seconds = divmod(remainder, 60)
    return f"{days}天{hours}小时{minutes}分{seconds}秒"


def _format_percent(value: float | None) -> str:
    return "未知" if value is None else f"{value:.0f}%"


async def _impl_info(bot: Bot) -> Any | None:
    try:
        return await bot.get_impl_info()
    except Exception:
        return None


async def render_runtime_status(bot: Bot) -> str:
    cpu_percent, impl = await asyncio.gather(_sample_cpu_percent(), _impl_info(bot))
    memory_percent = _memory_percent()
    private_rate, group_rate, total_sent = runtime_stats.snapshot()
    plugin_versions = ", ".join(
        f"{name} {plugin_version}"
        for name, plugin_version in PLUGIN_VERSIONS.items()
    )
    framework_version = (
        f"{impl.impl_name} {impl.impl_version}" if impl is not None else "未知"
    )
    login_protocol = f"Milky {impl.milky_version}" if impl is not None else "Milky"
    protocol_type = (
        getattr(impl.qq_protocol_type, "value", impl.qq_protocol_type)
        if impl is not None
        else "未知"
    )
    qq_protocol = (
        f"{protocol_type} {impl.qq_protocol_version}"
        if impl is not None
        else "未知"
    )
    connection_status = "已连接" if impl is not None else "无法确认"
    health_summary = "Bot 运行正常" if impl is not None else "Bot 连接状态未知"
    return (
        f"{health_summary} | CPU：{_format_percent(cpu_percent)} | "
        f"内存：{_format_percent(memory_percent)}\n\n"
        "🖥️ 【系统状态】\n"
        f"├─ CPU 占用：{_format_percent(cpu_percent)}\n"
        f"├─ 内存占用：{_format_percent(memory_percent)}\n"
        f"└─ 运行时长：{_format_duration(_system_uptime())}\n\n"
        "📊 【消息统计】\n"
        f"├─ 全局已发：{total_sent} 条\n"
        f"├─ 群聊速率：{group_rate} 条/分钟\n"
        f"└─ 私聊速率：{private_rate} 条/分钟\n\n"
        "🔗 【连接与协议】\n"
        f"├─ 连接状态：{connection_status}\n"
        f"├─ 登录协议：{login_protocol}\n"
        f"└─ QQ 协议：{qq_protocol}\n\n"
        "📦 【版本信息】\n"
        f"├─ 合集：{COLLECTION_VERSION}\n"
        f"├─ 框架：{framework_version} / NoneBot {NONEBOT_VERSION}\n"
        f"└─ 插件（{len(PLUGIN_VERSIONS)} 个）：{plugin_versions}"
    )
