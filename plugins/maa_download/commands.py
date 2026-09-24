from __future__ import annotations

import contextlib
from datetime import datetime
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx
from nonebot import get_driver, get_plugin_config, logger, on_message
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import GroupMessageEvent, MessageEvent
from nonebot.rule import Rule
from nonebot.typing import T_State

from plugins.manager_suite.database import store as manager_store
from plugins.manager_suite.interaction import PermissionDenied
from plugins.manager_suite.permissions import permissions
from plugins.manager_suite.plugin_settings import plugin_settings
from plugins.manager_suite.response_blocks import response_blocks

from .client import (
    CHANNEL_LABELS,
    PLATFORM_SPECS,
    MaaReleaseClient,
    MaaReleaseError,
    MirrorCatalog,
    MirrorStatus,
    ReleaseAsset,
    ReleaseInfo,
)
from .config import Config


CHANNEL_ALIASES = {
    "稳定": "stable",
    "稳定版": "stable",
    "正式": "stable",
    "正式版": "stable",
    "stable": "stable",
    "公测": "beta",
    "公测版": "beta",
    "测试": "beta",
    "beta": "beta",
    "内测": "alpha",
    "内测版": "alpha",
    "开发": "alpha",
    "alpha": "alpha",
}
PLATFORM_ALIASES = {
    "win-x64": "win-x64",
    "windows-x64": "win-x64",
    "windows": "win-x64",
    "win64": "win-x64",
    "win": "win-x64",
    "x64": "win-x64",
    "win-arm64": "win-arm64",
    "windows-arm64": "win-arm64",
    "macos": "macos",
    "mac": "macos",
    "linux-x64": "linux-x64-appimage",
    "linux": "linux-x64-appimage",
    "linux-x64-appimage": "linux-x64-appimage",
    "linux-x64-tar": "linux-x64-tar",
    "linux-arm64": "linux-arm64-appimage",
    "linux-arm64-appimage": "linux-arm64-appimage",
    "linux-arm64-tar": "linux-arm64-tar",
}
COMMAND_ARGUMENT_ALIASES = {
    "MAA版本": frozenset(CHANNEL_ALIASES),
    "MAA下载": frozenset(CHANNEL_ALIASES) | frozenset(PLATFORM_ALIASES),
}
VERSION_USAGE = "用法：@Bot MAA版本 [稳定|公测|内测]"
DOWNLOAD_USAGE = (
    "用法：@Bot MAA下载 [稳定|公测|内测] "
    "[win-x64|win-arm64|macos|linux-x64|linux-x64-tar|linux-arm64|linux-arm64-tar]"
)

plugin_config = get_plugin_config(Config)
driver = get_driver()
http_client: httpx.AsyncClient | None = None
release_client: MaaReleaseClient | None = None


def _segment_user_id(segment: object) -> int | None:
    data = (
        segment.get("data")
        if isinstance(segment, dict)
        else getattr(segment, "data", None)
    )
    if not isinstance(data, dict):
        return None
    for key in ("user_id", "qq", "id"):
        try:
            return int(data[key])
        except (KeyError, TypeError, ValueError):
            continue
    return None


def _mentions_bot(bot: Bot, event: GroupMessageEvent) -> bool:
    bot_id = int(bot.self_id)
    for attribute in ("original_message", "message"):
        for segment in getattr(event, attribute, ()) or ():
            segment_type = (
                segment.get("type")
                if isinstance(segment, dict)
                else getattr(segment, "type", None)
            )
            if segment_type == "mention" and _segment_user_id(segment) == bot_id:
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
    return bool(getattr(event, "to_me", False))


def _recognized_command(text: str) -> str | None:
    value = text.strip()
    if value == "MAA镜像状态":
        return value
    for word, aliases in COMMAND_ARGUMENT_ALIASES.items():
        if value == word:
            return value
        if not value.startswith(word):
            continue
        remainder = value[len(word) :]
        if remainder[:1].isspace():
            return value
        if any(
            remainder == alias or remainder.startswith(f"{alias} ")
            for alias in aliases
        ):
            return value
    return None


async def maa_command_rule(bot: Bot, event: MessageEvent, state: T_State) -> bool:
    if not isinstance(event, GroupMessageEvent):
        return False
    if not await response_blocks.allows_response(bot, event):
        return False
    command = _recognized_command(event.get_plaintext())
    if command is None:
        return False
    group_id = int(event.data.peer_id)
    if not plugin_settings.is_enabled("maa_download", group_id) or not _mentions_bot(
        bot,
        event,
    ):
        return False
    state["maa_command"] = command
    return True


maa_commands = on_message(rule=Rule(maa_command_rule), priority=7, block=True)


def _parse_channel(value: str) -> str:
    try:
        return CHANNEL_ALIASES[value.casefold()]
    except KeyError as error:
        raise ValueError(VERSION_USAGE) from error


def _parse_download_arguments(value: str) -> tuple[str, str]:
    tokens = value.casefold().split()
    if len(tokens) > 2:
        raise ValueError(DOWNLOAD_USAGE)
    channel = "stable"
    platform = "win-x64"
    if tokens and tokens[0] in CHANNEL_ALIASES:
        channel = CHANNEL_ALIASES[tokens.pop(0)]
    if tokens and tokens[0] in PLATFORM_ALIASES:
        platform = PLATFORM_ALIASES[tokens.pop(0)]
    if tokens:
        raise ValueError(DOWNLOAD_USAGE)
    return channel, platform


async def _require_channel_permission(
    bot: Bot,
    event: GroupMessageEvent,
    channel: str,
) -> None:
    if channel == "alpha":
        await permissions.require_role(
            bot,
            user_id=int(event.get_user_id()),
            minimum_role="admin",
            group_id=int(event.data.peer_id),
        )


def _published_text(value: str) -> str:
    if not value:
        return "未知"
    try:
        published = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return published.astimezone(ZoneInfo(plugin_config.timezone)).strftime(
            "%Y-%m-%d %H:%M"
        )
    except ValueError:
        return value


def _release_highlights(body: str) -> list[str]:
    highlights: list[str] = []
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("<details"):
            break
        if stripped.startswith("#### "):
            highlights.append(stripped[5:].strip())
        if len(highlights) >= 4:
            break
    return highlights


def _available_platform_count(release: ReleaseInfo) -> int:
    return sum(
        MaaReleaseClient.select_asset(release, platform) is not None
        for platform in PLATFORM_SPECS
    )


def _format_release(release: ReleaseInfo) -> str:
    lines = [
        f"【MAA 最新版本】{CHANNEL_LABELS[release.channel]}",
        f"版本：{release.version}",
        f"发布：{_published_text(release.published_at)}",
        f"可下载平台：{_available_platform_count(release)} 种",
    ]
    highlights = _release_highlights(release.body)
    if highlights:
        lines.append("更新亮点：")
        lines.extend(f"- {item}" for item in highlights)
    lines.append("发送“@Bot MAA下载 [通道] [平台]”获取镜像链接。")
    return "\n".join(lines)


def _format_size(size: int) -> str:
    return f"{size / 1024 / 1024:.1f} MiB"


def _format_download(
    release: ReleaseInfo,
    platform: str,
    asset: ReleaseAsset,
    catalog: MirrorCatalog,
    statuses: tuple[MirrorStatus, ...],
    max_links: int,
) -> str:
    lines = [
        f"【MAA 镜像下载】{CHANNEL_LABELS[release.channel]} {release.version}",
        f"平台：{PLATFORM_SPECS[platform][0]}",
        f"文件：{asset.name}",
        f"大小：{_format_size(asset.size)}",
        f"镜像目录：{catalog.version}｜发现 {len(catalog.mirrors)} 个｜实测 {len(statuses)} 个",
    ]
    available = sorted(
        (status for status in statuses if status.available),
        key=lambda status: status.latency_ms,
    )[:max_links]
    for index, status in enumerate(available, 1):
        lines.append(f"镜像 {index}（{status.host}）：\n{status.url}")
    lines.append("第三方镜像可能临时失效。需要确认时，发送“@Bot MAA镜像状态”。")
    return "\n".join(lines)


def _format_mirror_status(
    release: ReleaseInfo,
    catalog: MirrorCatalog,
    statuses: tuple[MirrorStatus, ...],
) -> str:
    source_host = urlparse(catalog.source_url).hostname or catalog.source_url
    lines = [
        f"【MAA 镜像状态】{release.version}｜Windows x64",
        f"目录：{source_host} {catalog.version}",
        f"节点：发现 {len(catalog.mirrors)} 个｜本次抽样 {len(statuses)} 个",
    ]
    for status in statuses:
        if status.available:
            state = f"可用｜{status.latency_ms} ms｜HTTP {status.status_code}"
        else:
            code = (
                f"HTTP {status.status_code}"
                if status.status_code is not None
                else "连接失败"
            )
            state = f"不可用｜{status.latency_ms} ms｜{code}"
        label = f"（{status.label}）" if status.label else ""
        lines.append(f"- {status.host}{label}：{state}")
    lines.append("状态由 Bot 所在服务器实时探测，用户本地网络结果可能不同。")
    return "\n".join(lines)


def get_release_client() -> MaaReleaseClient | None:
    return release_client


@maa_commands.handle()
async def handle_maa_command(
    bot: Bot,
    event: GroupMessageEvent,
    state: T_State,
) -> None:
    command = str(state["maa_command"])
    client = get_release_client()
    if client is None:
        await maa_commands.finish("MAA 下载服务仍在启动。稍后再试。")
    try:
        if command.startswith("MAA版本"):
            tail = command[len("MAA版本") :].strip()
            channel = _parse_channel(tail) if tail else "stable"
            await _require_channel_permission(bot, event, channel)
            release = await client.fetch_release(channel)
            await maa_commands.finish(_format_release(release))
        if command.startswith("MAA下载"):
            channel, platform = _parse_download_arguments(
                command[len("MAA下载") :].strip()
            )
            await _require_channel_permission(bot, event, channel)
            release = await client.fetch_release(channel)
            asset = client.select_asset(release, platform)
            if asset is None:
                await maa_commands.finish(
                    f"{CHANNEL_LABELS[channel]} {release.version} "
                    f"暂无 {PLATFORM_SPECS[platform][0]} 安装包。"
                )
            catalog, statuses = await client.resolve_mirrors(asset)
            if not any(status.available for status in statuses):
                await maa_commands.finish(
                    f"动态镜像目录 {catalog.version} 共发现 {len(catalog.mirrors)} 个节点，"
                    f"本次抽样的 {len(statuses)} 个节点均不可用。稍后再试。"
                )
            await maa_commands.finish(
                _format_download(
                    release,
                    platform,
                    asset,
                    catalog,
                    statuses,
                    client.config.maa_mirror_max_links,
                )
            )
        if command == "MAA镜像状态":
            release = await client.fetch_release("stable", force=True)
            asset = client.select_asset(release, "win-x64")
            if asset is None:
                await maa_commands.finish(
                    "当前稳定版暂无 Windows x64 安装包，无法探测镜像。"
                )
            catalog, statuses = await client.resolve_mirrors(asset, force=True)
            await maa_commands.finish(
                _format_mirror_status(release, catalog, statuses)
            )
    except ValueError as error:
        await maa_commands.finish(str(error))
    except PermissionDenied as error:
        await maa_commands.finish(str(error))
    except MaaReleaseError as error:
        logger.exception("MAA 版本或镜像查询失败：command={!r}", command)
        await maa_commands.finish(str(error))


async def sync_maa_download() -> None:
    global http_client, release_client

    enabled = bool(plugin_settings.group_ids("maa_download"))
    if not enabled:
        if http_client is not None:
            await http_client.aclose()
        http_client = None
        release_client = None
        logger.info("MAA 下载插件没有启用群")
        return
    if release_client is not None:
        return
    http_client = httpx.AsyncClient(
        timeout=plugin_config.maa_request_timeout_seconds,
        follow_redirects=True,
        headers={
            "Accept": "application/json,application/octet-stream",
            "User-Agent": "qqbot-manager/maa-download",
        },
    )
    release_client = MaaReleaseClient(plugin_config, http_client)
    logger.info(
        "MAA 下载插件已启动：groups={}",
        len(plugin_settings.group_ids("maa_download")),
    )


plugin_settings.register_reload("maa_download", sync_maa_download)


@driver.on_startup
async def start_maa_download() -> None:
    await manager_store.initialize()
    await plugin_settings.load()
    await sync_maa_download()


@driver.on_shutdown
async def stop_maa_download() -> None:
    global http_client, release_client

    if http_client is not None:
        with contextlib.suppress(Exception):
            await http_client.aclose()
    http_client = None
    release_client = None
