from __future__ import annotations

import asyncio
import contextlib
import re
from datetime import datetime
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx
from nonebot import get_bots, get_driver, get_plugin_config, logger, on_message
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import FriendMessageEvent, GroupMessageEvent, MessageEvent
from nonebot.rule import Rule
from nonebot.typing import T_State

from framework.storage import SQLiteStateStore
from plugins.bot_core.database import plugin_config as manager_config, store as manager_store
from plugins.bot_core.interaction import ManagementError
from plugins.bot_core.notifications import send_admin_alert
from plugins.bot_core.messages import render_text_panel
from plugins.bot_core.permissions import permissions
from plugins.bot_core.plugin_settings import plugin_settings
from plugins.bot_core.response_blocks import response_blocks
from plugins.bot_core.runtime_config import runtime_settings

from .client import (
    CHANNEL_LABELS,
    PLATFORM_SPECS,
    MaaReleaseClient,
    MaaReleaseError,
    MirrorCatalog,
    MirrorStatus,
    ReleaseAsset,
    ReleaseInfo,
    ResourceUpdate,
)
from .config import Config
from .service import MaaUploadService, UPLOAD_RECHECK_SECONDS, group_upload_results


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
UPLOAD_TEST_ALIASES = {
    "正式": ("stable",),
    "正式版": ("stable",),
    "稳定": ("stable",),
    "稳定版": ("stable",),
    "公测": ("beta",),
    "公测版": ("beta",),
    "资源": ("resource",),
    "资源包": ("resource",),
    "全部": ("stable", "beta", "resource"),
}
UPLOAD_TEST_USAGE = "用法：MAA上传测试 [正式|公测|资源|全部] [覆盖]"
CLEANUP_USAGE = "用法：MAA清理旧版 [正式|公测|资源|全部]"
UPLOAD_CONTROL_COMMANDS = {"MAA暂停上传": False, "MAA恢复上传": True}
RESOURCE_ALIASES = frozenset({"资源", "资源包"})
COMMAND_ARGUMENT_ALIASES = {
    "MAA版本": frozenset(CHANNEL_ALIASES),
    "MAA下载": frozenset(CHANNEL_ALIASES) | frozenset(PLATFORM_ALIASES) | RESOURCE_ALIASES,
    "MAA上传测试": frozenset(UPLOAD_TEST_ALIASES) | {"覆盖"},
    "MAA清理旧版": frozenset(UPLOAD_TEST_ALIASES),
}
VERSION_USAGE = "用法：@Bot MAA版本 [稳定|公测|内测]"
DOWNLOAD_USAGE = (
    "用法：@Bot MAA下载 [稳定|公测|内测] "
    "[win-x64|win-arm64|macos|linux-x64|linux-x64-tar|linux-arm64|linux-arm64-tar]；"
    "@Bot MAA下载 资源"
)

plugin_config = get_plugin_config(Config)
driver = get_driver()
http_client: httpx.AsyncClient | None = None
release_client: MaaReleaseClient | None = None
upload_state: SQLiteStateStore | None = None
upload_task: asyncio.Task[None] | None = None
upload_service: MaaUploadService | None = None
service_lock = asyncio.Lock()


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
    if value in {"MAA镜像状态", "MAA上传状态"} or value in UPLOAD_CONTROL_COMMANDS:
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
    if not isinstance(event, (GroupMessageEvent, FriendMessageEvent)):
        return False
    if not await response_blocks.allows_response(bot, event):
        return False
    command = _recognized_command(event.get_plaintext())
    if command is None:
        return False
    is_upload_command = (
        command.startswith(("MAA上传测试", "MAA清理旧版"))
        or command == "MAA上传状态" or command in UPLOAD_CONTROL_COMMANDS
    )
    if isinstance(event, FriendMessageEvent):
        if not is_upload_command:
            return False
    else:
        group_id = int(event.data.peer_id)
        management_upload = is_upload_command and group_id == int(manager_config.management_group_id)
        if not (management_upload or plugin_settings.is_enabled("maa_download", group_id)):
            return False
        if not _mentions_bot(bot, event):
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
    if tokens and tokens[0] in RESOURCE_ALIASES:
        if len(tokens) != 1:
            raise ValueError(DOWNLOAD_USAGE)
        return "resource", ""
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
        f"📦 【MAA 最新版本】{CHANNEL_LABELS[release.channel]}",
        f"版本：{release.version}",
        f"发布：{_published_text(release.published_at)}",
        f"可下载平台：{_available_platform_count(release)} 种",
    ]
    highlights = _release_highlights(release.body)
    if highlights:
        lines.append("更新内容：")
        lines.extend(f"- {item}" for item in highlights)
    lines.append("发送“@Bot MAA下载 [通道] [平台]”获取镜像链接。")
    return "\n".join(lines)


def _format_size(size: int) -> str:
    return f"{size / 1024 / 1024:.1f} MiB"


def _format_download(
    release: ReleaseInfo | ResourceUpdate,
    platform: str,
    asset: ReleaseAsset,
    catalog: MirrorCatalog,
    statuses: tuple[MirrorStatus, ...],
    max_links: int,
) -> str:
    if isinstance(release, ResourceUpdate):
        lines = [
            "📥 【MAA 资源镜像下载】",
            f"资源更新：{release.date}｜提交：{release.sha[:8]}",
            "内容：MaaResource 源码 ZIP",
        ]
        if release.activity_name:
            lines.append(f"活动：{release.activity_name}")
            if release.updated_at:
                lines.append(f"资源更新时间：{release.updated_at}")
    else:
        lines = [
            f"📥 【MAA 镜像下载】{CHANNEL_LABELS[release.channel]} {release.version}",
            f"平台：{PLATFORM_SPECS[platform][0]}",
        ]
    lines.extend([
        f"文件：{asset.name}",
        f"大小：{_format_size(asset.size) if asset.size else '下载前未知'}",
        f"镜像目录：{catalog.version}｜发现 {len(catalog.mirrors)} 个｜实测 {len(statuses)} 个",
    ])
    available = sorted(
        (status for status in statuses if status.available),
        key=lambda status: status.latency_ms,
    )[:max_links]
    for index, status in enumerate(available, 1):
        lines.append(f"镜像 {index}（{status.host}）：\n{status.url}")
    return "\n".join(lines)


def _format_mirror_status(
    release: ReleaseInfo,
    catalog: MirrorCatalog,
    statuses: tuple[MirrorStatus, ...],
) -> str:
    source_host = urlparse(catalog.source_url).hostname or catalog.source_url
    lines = [
        f"🌐 【MAA 镜像状态】{release.version}｜Windows x64",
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
    lines.append("检测位置：Bot 服务器。")
    return "\n".join(lines)


def get_release_client() -> MaaReleaseClient | None:
    return release_client


def _format_upload_status() -> str:
    configured = plugin_config.maa_auto_upload_group_ids
    enabled = configured & plugin_settings.group_ids("maa_download")
    lines = [
        "MAA 上传状态：",
        f"配置接收群：{len(configured)} 个｜当前可用群：{len(enabled)} 个",
        f"自动检查间隔：{plugin_config.maa_auto_upload_interval_seconds} 秒",
    ]
    if configured - enabled:
        lines.append("未启用群聊或 MAA 插件：" + "、".join(map(str, sorted(configured - enabled))))
    if not any(isinstance(bot, Bot) for bot in get_bots().values()):
        lines.append("Bot 未连接，自动上传等待连接。")
    if not plugin_config.maa_auto_upload_enabled:
        lines.append("自动任务：已暂停，发送 MAA恢复上传 继续")
    elif upload_task is None:
        lines.append("自动任务：未启动")
    elif upload_task.done():
        lines.append("自动任务：已停止，请检查日志。")
    else:
        lines.append("自动任务：已启动")
    if upload_service is not None:
        lines.append(upload_service.describe_status())
    else:
        lines.append("上传服务：未启动；配置可用接收群后启动。")
    return "\n".join(lines)


def _format_upload_test_results(results: list[str]) -> str:
    by_file: dict[str, list[str]] = {}
    for result in results:
        match = re.fullmatch(
            r"群 \d+｜[^：]+：(?:上传成功（已核对群文件，"
            r"|(?:上传结果待确认|文件已存在|上传成功(?:（[^）]+）)?)（)(.+)）"
            r"(?:，稍后自动核对群文件。)?(?:；.+)?",
            result,
        )
        file_name = match[1] if match else ""
        by_file.setdefault(file_name, []).append(result)
    lines = ["MAA 上传测试结果："]
    for file_name, rows in by_file.items():
        if file_name:
            lines.append(f"文件：{file_name}")
        lines.extend(group_upload_results(rows, file_name=file_name))
    return "\n".join(lines)


async def test_maa_upload(bot: Bot, event: MessageEvent, arguments: str) -> str:
    await permissions.require_role(
        bot, user_id=int(event.get_user_id()), minimum_role="owner", group_id=None
    )
    tokens = arguments.split()
    overwrite = bool(tokens and tokens[-1] == "覆盖")
    if overwrite:
        tokens.pop()
    try:
        channels = UPLOAD_TEST_ALIASES[" ".join(tokens) or "全部"]
    except KeyError as error:
        raise ValueError(UPLOAD_TEST_USAGE) from error
    if service_lock.locked():
        return "MAA 服务正在处理任务，完成后再试。\n" + _format_upload_status()
    async with service_lock:
        service = upload_service
        if service is None or not service.target_group_ids():
            return "没有可用的接收群，请配置接收群并开启群聊和 MAA 插件。"
        if service.lock.locked():
            return "MAA 上传任务正在运行，完成后再试。\n" + _format_upload_status()
        await maa_commands.send("已开始 MAA 上传测试，下载和上传可能需要几分钟。")
        results = await service.sync(bot, channels=channels, force=True, overwrite=overwrite)
    return _format_upload_test_results(results)


async def cleanup_maa_files(bot: Bot, event: MessageEvent, arguments: str) -> str:
    await permissions.require_role(
        bot, user_id=int(event.get_user_id()), minimum_role="owner", group_id=None,
    )
    try:
        channels = UPLOAD_TEST_ALIASES[arguments.strip() or "全部"]
    except KeyError as error:
        raise ValueError(CLEANUP_USAGE) from error
    if service_lock.locked():
        return "MAA 服务正在处理任务，完成后再试。"
    async with service_lock:
        service = upload_service
        if service is None or not service.target_group_ids():
            return "没有可用的接收群，请配置接收群并开启群聊和 MAA 插件。"
        if service.lock.locked():
            return "MAA 上传或清理任务正在运行，完成后再试。"
        await maa_commands.send("已开始清理 MAA 旧版文件。")
        results = await service.cleanup(bot, channels=channels)
    return "MAA 旧版清理结果：\n" + "\n".join(group_upload_results(results))


@maa_commands.handle()
async def handle_maa_command(
    bot: Bot,
    event: MessageEvent,
    state: T_State,
) -> None:
    command = str(state["maa_command"])
    try:
        if command in UPLOAD_CONTROL_COMMANDS:
            actor_id = int(event.get_user_id())
            await permissions.require_role(bot, user_id=actor_id, minimum_role="owner", group_id=None)
            enabled = UPLOAD_CONTROL_COMMANDS[command]
            await runtime_settings.set(
                "maa.maa_auto_upload_enabled", "开" if enabled else "关", actor_id=actor_id,
            )
            await maa_commands.finish(
                "已恢复 MAA 自动上传，将按原接收群继续核对和补传。" if enabled else
                "已暂停 MAA 自动上传，接收群和上传记录已保留。发送 MAA恢复上传 继续。"
            )
        if command == "MAA上传状态":
            await permissions.require_role(
                bot, user_id=int(event.get_user_id()), minimum_role="owner", group_id=None
            )
            if upload_service is not None and not service_lock.locked():
                async with service_lock:
                    await upload_service.reconcile(bot)
            await maa_commands.finish(await render_text_panel(_format_upload_status()))
        if command.startswith("MAA清理旧版"):
            await maa_commands.finish(
                await render_text_panel(
                    await cleanup_maa_files(bot, event, command[len("MAA清理旧版"):].strip())
                )
            )
        if command.startswith("MAA上传测试"):
            await maa_commands.finish(
                await render_text_panel(
                    await test_maa_upload(bot, event, command[len("MAA上传测试"):].strip())
                )
            )
        client = get_release_client()
        if client is None:
            await maa_commands.finish("MAA 下载服务仍在启动。稍后再试。")
        if command.startswith("MAA版本"):
            tail = command[len("MAA版本") :].strip()
            channel = _parse_channel(tail) if tail else "stable"
            await _require_channel_permission(bot, event, channel)
            release = await client.fetch_release(channel)
            await maa_commands.finish(await render_text_panel(_format_release(release)))
        if command.startswith("MAA下载"):
            channel, platform = _parse_download_arguments(
                command[len("MAA下载") :].strip()
            )
            if channel == "resource":
                release = await client.fetch_resource_update()
                if release is None:
                    await maa_commands.finish("未找到自动资源更新提交，暂时无法提供资源包链接。")
                asset = release.asset
            else:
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
                    f"本次检测的 {len(statuses)} 个节点均不可用，请稍后再试。"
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
                await render_text_panel(_format_mirror_status(release, catalog, statuses))
            )
    except ValueError as error:
        await maa_commands.finish(str(error))
    except ManagementError as error:
        await maa_commands.finish(str(error))
    except MaaReleaseError as error:
        logger.exception("MAA 版本或镜像查询失败：command={!r}", command)
        await maa_commands.finish(str(error))


async def notify_auto_upload(bot: Bot, service: MaaUploadService) -> None:
    service.discard_inactive_notifications()
    if not service.client.config.maa_auto_upload_notify_management:
        service.notifications.clear()
        return
    if not service.notifications:
        return
    results = list(service.notifications)
    try:
        await send_admin_alert(
            bot, "MAA 定时上传结果：\n" + "\n".join(group_upload_results(results)), mention_admins=False,
        )
    except Exception:
        logger.exception("MAA 定时上传管理群通知发送失败，将重试")
    else:
        del service.notifications[:len(results)]


async def auto_upload_loop(service: MaaUploadService) -> None:
    next_sync = 0.0
    while True:
        try:
            bot = next(
                (bot for bot in get_bots().values() if isinstance(bot, Bot)),
                None,
            )
            if bot is not None:
                now = asyncio.get_running_loop().time()
                if now >= next_sync:
                    await service.sync(bot)
                    next_sync = asyncio.get_running_loop().time() + plugin_config.maa_auto_upload_interval_seconds
                else:
                    await service.reconcile(bot)
                await notify_auto_upload(bot, service)
        except Exception:
            logger.exception("MAA 自动上传循环异常")
        await asyncio.sleep(UPLOAD_RECHECK_SECONDS)


async def _stop_auto_upload_task() -> None:
    global upload_task

    if upload_task is not None:
        upload_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await upload_task
        upload_task = None


async def _stop_auto_upload() -> None:
    global upload_state, upload_service

    await _stop_auto_upload_task()
    upload_service = None
    if upload_state is not None:
        await upload_state.close()
        upload_state = None


async def sync_maa_download() -> None:
    global http_client, release_client, upload_state, upload_task, upload_service

    async with service_lock:
        group_ids = plugin_settings.group_ids("maa_download")
        upload_groups = group_ids & plugin_config.maa_auto_upload_group_ids
        if not upload_groups:
            await _stop_auto_upload()
        if not group_ids:
            if http_client is not None:
                await http_client.aclose()
            http_client = None
            release_client = None
            logger.info("MAA 下载插件没有启用群")
            return
        if release_client is None:
            http_client = httpx.AsyncClient(
                timeout=plugin_config.maa_request_timeout_seconds,
                follow_redirects=True,
                headers={
                    "Accept": "application/json,application/octet-stream",
                    "User-Agent": "qqbot-manager/maa-download",
                },
            )
            release_client = MaaReleaseClient(plugin_config, http_client)
            logger.info("MAA 下载插件已启动：groups={}", len(group_ids))
        if upload_groups and upload_service is None:
            upload_state = SQLiteStateStore(plugin_config.maa_auto_upload_database_path)
            upload_service = MaaUploadService(release_client, upload_state)
        if not plugin_config.maa_auto_upload_enabled:
            await _stop_auto_upload_task()
        elif upload_service is not None and upload_task is None:
            upload_task = asyncio.create_task(
                auto_upload_loop(upload_service), name="qqbot-maa-auto-upload"
            )
            logger.info("MAA 自动上传已启动：groups={}", len(upload_groups))


async def reload_maa_download() -> None:
    async with service_lock:
        await _stop_auto_upload_task()
    await sync_maa_download()


runtime_settings.register("maa", plugin_config, reload_callback=reload_maa_download)
plugin_settings.register_reload("maa_download", sync_maa_download)


@driver.on_startup
async def start_maa_download() -> None:
    await manager_store.initialize()
    await runtime_settings.load()
    await plugin_settings.load()
    await sync_maa_download()


@driver.on_shutdown
async def stop_maa_download() -> None:
    global http_client, release_client

    async with service_lock:
        await _stop_auto_upload()
        if http_client is not None:
            with contextlib.suppress(Exception):
                await http_client.aclose()
        http_client = None
        release_client = None
