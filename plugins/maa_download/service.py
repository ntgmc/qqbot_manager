from __future__ import annotations

import asyncio
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

from nonebot import logger
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.exception import (
    ActionFailed, InvalidAccessToken, NetworkError, UnsupportedApi, UnsupportedContentType,
)

from framework.api import NamespaceStore
from framework.storage import StateStore
from plugins.bot_core.plugin_settings import plugin_settings

from .client import MaaReleaseClient, MaaReleaseError, ReleaseAsset, file_work


UPLOAD_CONFIRMATION_SECONDS = 600
UPLOAD_RECHECK_SECONDS = 30
SYNC_FAILURE_NOTIFY_INTERVAL_SECONDS = 6 * 60 * 60
UPLOAD_LABELS = {"stable": "正式版", "beta": "公测版", "resource": "资源包"}
UPLOAD_FOLDERS = {
    "stable": "MAA安装包-正式版（win-x64）",
    "beta": "MAA安装包-公测版（win-x64）",
    "resource": "MAA资源更新包",
}
PERMISSION_ERROR = re.compile(
    r"权限|无权|管理员|群主|permission|not authorized|not allowed|access denied|forbidden", re.IGNORECASE,
)


def group_upload_results(results: list[str], *, file_name: str = "") -> list[str]:
    grouped: dict[str, list[str]] = {}
    for result in results:
        match = re.fullmatch(r"群 (\d+)｜(.+)", result)
        detail = match[2] if match else result
        if file_name:
            detail = (
                detail.replace(f"（{file_name}）", "")
                .replace(f"，{file_name}）", "）")
                .replace(f" {file_name}，", "该文件，")
            )
        groups = grouped.pop(detail, [])
        if match and match[1] not in groups:
            groups.append(match[1])
        grouped[detail] = groups
    summaries = []
    for detail, groups in grouped.items():
        count = f"（共 {len(groups)} 个群）" if len(groups) > 1 else ""
        summaries.append(f"群 {'、'.join(groups)}{count}｜{detail}" if groups else detail)
    return summaries


@dataclass
class PendingUpload:
    group_id: int
    channel: str
    file_name: str
    file_size: int
    folder_id: str
    attempted_at: float
    automatic: bool = False
    upload_id: str = ""
    shared_file_path: str = ""
    previous_file_ids: list[str] | None = None

    @property
    def key(self) -> str:
        return f"{self.group_id}:{self.channel}"

    @property
    def result(self) -> str:
        return (
            f"群 {self.group_id}｜{UPLOAD_LABELS[self.channel]}：上传结果待确认"
            f"（{self.file_name}），稍后自动核对群文件。"
        )


@dataclass
class UploadProgress:
    source: str = ""
    started_at: float = 0
    started: float = 0
    finished: float | None = None
    stage: str = "尚未运行"
    stage_started: float = 0
    updated: float = 0
    channel: str = ""
    file_name: str = ""
    group_id: int | None = None
    group_index: int = 0
    group_total: int = 0
    mirror: str = ""
    downloaded: int = 0
    download_total: int = 0
    failures: int = 0
    last_error: str = ""
    results: list[str] = field(default_factory=list)


class MaaUploadService:
    def __init__(self, client: MaaReleaseClient, state: StateStore) -> None:
        self.client = client
        self.state = NamespaceStore(state, "maa_download")
        self.pending_state = NamespaceStore(state, "maa_download_pending")
        self.delete_denied = NamespaceStore(state, "maa_download_delete_denied")
        self.pending_uploads: dict[str, PendingUpload] = {}
        self.lock = asyncio.Lock()
        self.progress = UploadProgress()
        self.notifications: list[str] = []
        self._sync_failure_notify_after: dict[str, float] = {}
        self._shared_files: set[str] = set()

    async def cleanup(
        self, bot: Bot, *, channels: tuple[str, ...] = ("stable", "beta", "resource"),
    ) -> list[str]:
        if self.lock.locked():
            return ["MAA 上传或清理任务正在运行，完成后再试。"]
        await self.reconcile(bot)
        async with self.lock:
            group_ids = sorted(self.target_group_ids())
            if not group_ids:
                return ["没有可用的接收群，请配置接收群并开启群聊和 MAA 插件。"]
            results = []
            for channel in channels:
                label = UPLOAD_LABELS[channel]
                for group_id in group_ids:
                    if group_id not in self.target_group_ids():
                        continue
                    if f"{group_id}:{channel}" in self.pending_uploads:
                        results.append(f"群 {group_id}｜{label}：上传结果待确认，跳过清理。")
                        continue
                    try:
                        root = await bot.get_group_files(group_id=group_id)
                        folder_id = next((
                            folder.folder_id for folder in root.folders
                            if folder.folder_name == UPLOAD_FOLDERS[channel]
                        ), None)
                        outcome = await self._cleanup_old_files(
                            bot, group_id, channel, folder_id,
                        ) if folder_id is not None else "未找到目标文件夹，跳过清理。"
                        results.append(f"群 {group_id}｜{label}：{outcome or '没有可清理的旧版文件。'}")
                    except Exception as error:
                        logger.exception("MAA 读取清理文件夹失败：group={};channel={}", group_id, channel)
                        results.append(f"群 {group_id}｜{label}：清理失败（{type(error).__name__}）。")
            return results

    async def _cleanup_old_files(
        self, bot: Bot, group_id: int, channel: str, folder_id: str,
        *, current_file_id: str = "", previous_file_ids: list[str] | None = None,
    ) -> str:
        try:
            listing = await bot.get_group_files(group_id=group_id, parent_folder_id=folder_id)
            bot_files = [file for file in listing.files if file.uploader_id == int(bot.self_id)]
            if current_file_id:
                latest = next((file for file in bot_files if file.file_id == current_file_id), None)
            else:
                latest = max(bot_files, key=lambda file: file.uploaded_time, default=None)
            if latest is None:
                return "未找到 Bot 最新上传文件，跳过清理。"
            previous = set(previous_file_ids) if previous_file_ids is not None else None
            candidates = [
                file for file in listing.files if file.file_id != latest.file_id
                and (file.file_id in previous if previous is not None else file.uploaded_time < latest.uploaded_time)
            ]
            prefix = f"{bot.self_id}:{group_id}:{channel}:"
            denied = await self.delete_denied.list()
            if denied:
                present = {prefix + file.file_id for file in listing.files}
                for key in denied:
                    if key.startswith(prefix) and key not in present:
                        await self.delete_denied.delete(key)
            if not candidates:
                return ""
            role = ""
            try:
                member = await bot.get_group_member_info(group_id=group_id, user_id=int(bot.self_id))
                role = member.role
            except Exception as error:
                logger.warning("MAA 清理读取 Bot 群身份失败：group={};error={}", group_id, type(error).__name__)
            deleted = failed = 0
            for file in candidates:
                key = prefix + file.file_id
                if key in denied and (role not in {"admin", "owner"} or denied[key] == role):
                    continue
                try:
                    await bot.delete_group_file(group_id=group_id, file_id=file.file_id)
                    await self.delete_denied.delete(key)
                    deleted += 1
                except ActionFailed as error:
                    if PERMISSION_ERROR.search(str(error.info)) or (
                        role == "member" and file.uploader_id != int(bot.self_id)
                    ):
                        await self.delete_denied.set(key, role)
                    else:
                        failed += 1
                        logger.warning("MAA 删除旧版失败：group={};file={};error=ActionFailed", group_id, file.file_id)
                except Exception as error:
                    failed += 1
                    logger.warning("MAA 删除旧版失败：group={};file={};error={}", group_id, file.file_id, type(error).__name__)
            result = f"清理旧版：删除 {deleted} 个"
            if failed:
                result += f"，失败 {failed} 个，可稍后手动重试"
            return result
        except Exception as error:
            logger.exception("MAA 清理旧版失败：group={};channel={}", group_id, channel)
            return f"旧版清理失败（{type(error).__name__}），可稍后手动重试"

    async def _prepare_shared_file(self, content: bytes) -> Path | None:
        directory = self.client.config.maa_upload_shared_directory
        if directory is None:
            return None
        try:
            directory.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=directory, prefix="maa-upload-", suffix=".zip", delete=False) as file:
                path = Path(file.name).resolve()
                self._shared_files.add(str(path))
                await file_work(file.write, content)
            return path
        except OSError as error:
            logger.warning("MAA 共享目录写入失败，沿用二进制和群文件链接上传：error={}", type(error).__name__)
            return None

    async def _cleanup_shared_files(self) -> None:
        try:
            rows = await self.pending_state.list()
            retained = {row.get("shared_file_path", "") for row in rows.values()}
            for name in self._shared_files - retained:
                await asyncio.to_thread(Path(name).unlink, missing_ok=True)
                self._shared_files.discard(name)
        except Exception as error:
            logger.warning("MAA 共享临时文件清理失败，将重试：error={}", type(error).__name__)

    def discard_inactive_notifications(self) -> None:
        active = self.target_group_ids()
        self.notifications[:] = [
            notification for notification in self.notifications
            if (match := re.match(r"群 (\d+)｜", notification)) is None
            or int(match.group(1)) in active
        ]

    def _record_notification(self, group_id: int, channel: str, file_name: str, result: str) -> None:
        if not self.client.config.maa_auto_upload_notify_management:
            return
        if channel == "resource":
            if file_name.startswith("资源包_"):
                version = file_name.removeprefix("资源包_").removesuffix(".zip")
            else:
                update_date, sha = file_name.removeprefix("MaaResource-").removesuffix(".zip").rsplit("-", 1)
                version = f"{update_date}（{sha[:8]}）"
        else:
            version = file_name.removeprefix("MAA-").removesuffix("-win-x64.zip")
        result = re.sub(r"^上传成功（[^）]+）", "上传成功", result)
        self.notifications.append(f"群 {group_id}｜{UPLOAD_LABELS[channel]} {version}：{result}")

    def _set_stage(self, stage: str) -> None:
        now = time.monotonic()
        if stage != self.progress.stage:
            self.progress.stage_started = now
        self.progress.stage = stage
        self.progress.updated = now

    def _download_progress(self, stage: str, mirror: str, downloaded: int, total: int) -> None:
        if mirror != self.progress.mirror:
            self.progress.stage_started = time.monotonic()
        self.progress.mirror = mirror
        self.progress.downloaded = downloaded
        self.progress.download_total = total
        self._set_stage(stage)

    def _describe_results(self) -> list[str]:
        progress = self.progress
        if not progress.results:
            return []
        results = group_upload_results(progress.results, file_name=progress.file_name)
        limit = "（显示最近 12 条）" if len(results) > 12 else ""
        return [f"本次结果{limit}：", *results[-12:]]

    def describe_status(self) -> str:
        progress = self.progress
        lines = [f"任务：{'运行中' if self.lock.locked() else '空闲'}"]
        if not progress.started_at:
            return "\n".join(
                lines + [f"阶段：{progress.stage}", "最近任务：尚未运行。"] + self._describe_results()
            )
        now = time.monotonic()
        end = progress.finished if progress.finished is not None else now
        started = datetime.fromtimestamp(
            progress.started_at, ZoneInfo(self.client.config.timezone)
        ).strftime("%Y-%m-%d %H:%M:%S")
        lines.extend([
            f"任务来源：{progress.source}｜开始：{started}",
            f"阶段：{progress.stage}｜总耗时：{int(end - progress.started)} 秒",
        ])
        if progress.finished is None:
            lines.append(
                f"当前阶段已持续：{int(now - progress.stage_started)} 秒｜"
                f"最后进展：{int(now - progress.updated)} 秒前"
            )
        if progress.channel:
            lines.append(f"当前文件类型：{UPLOAD_LABELS[progress.channel]}")
        if progress.file_name:
            lines.append(f"文件：{progress.file_name}")
        if progress.group_id is not None:
            lines.append(f"目标群：{progress.group_id}（{progress.group_index}/{progress.group_total}）")
            lines.append(f"文件夹：{UPLOAD_FOLDERS[progress.channel]}")
        if progress.mirror:
            lines.append(f"镜像节点：{progress.mirror}")
        if progress.downloaded or progress.download_total:
            downloaded = progress.downloaded / 1024 / 1024
            total = progress.download_total / 1024 / 1024
            lines.append(
                f"已下载：{downloaded:.2f} / {total:.2f} MiB"
                f"（{progress.downloaded / progress.download_total:.1%}）"
                if progress.download_total else f"已下载：{downloaded:.2f} MiB（总大小未知）"
            )
        if progress.last_error:
            lines.append(f"最近错误：{progress.last_error}")
        lines.extend(self._describe_results())
        return "\n".join(lines)

    def target_group_ids(self) -> set[int]:
        return (
            self.client.config.maa_auto_upload_group_ids
            & plugin_settings.group_ids("maa_download")
        )

    def _finish_stage(self) -> None:
        pending = len(self.pending_uploads)
        details = []
        if pending:
            details.append(f"{pending} 项待确认")
        if self.progress.failures:
            details.append(f"{self.progress.failures} 项失败")
        stage = "等待确认" if pending else "已完成"
        self._set_stage(stage + (f"（{'，'.join(details)}）" if details else ""))

    async def reconcile(self, bot: Bot) -> None:
        if self.lock.locked():
            return
        async with self.lock:
            rows = await self.pending_state.list()
            self._shared_files.update(row["shared_file_path"] for row in rows.values() if row.get("shared_file_path"))
            active = self.target_group_ids()
            for key, row in rows.items():
                if row["group_id"] not in active:
                    await self.pending_state.delete(key)
            self.pending_uploads = {
                key: PendingUpload(**row) for key, row in rows.items()
                if row["group_id"] in active
            }
            self.discard_inactive_notifications()
            had_pending = bool(self.pending_uploads)
            for pending in list(self.pending_uploads.values()):
                await self._reconcile_pending(bot, pending)
            await self._cleanup_shared_files()
            if had_pending and (self.progress.finished is not None or not self.progress.started_at):
                self._finish_stage()

    async def _reconcile_pending(self, bot: Bot, pending: PendingUpload) -> str | None:
        if pending.result not in self.progress.results:
            self.progress.results.append(pending.result)
        try:
            files = await asyncio.wait_for(bot.get_group_files(
                group_id=pending.group_id, parent_folder_id=pending.folder_id,
            ), timeout=5)
            existing = next((
                file for file in files.files
                if file.file_name == pending.file_name and file.file_size == pending.file_size
            ), None)
            if existing is not None:
                await self.state.set(pending.key, pending.upload_id or pending.file_name)
                result = (
                    f"群 {pending.group_id}｜{UPLOAD_LABELS[pending.channel]}："
                    f"上传成功（已核对群文件，{pending.file_name}）"
                )
            elif time.time() - pending.attempted_at < UPLOAD_CONFIRMATION_SECONDS:
                return None
            else:
                result = (
                    f"群 {pending.group_id}｜{UPLOAD_LABELS[pending.channel]}："
                    f"未确认成功，群文件中未找到 {pending.file_name}，下轮可重试。"
                )
            await self.pending_state.delete(pending.key)
            self.pending_uploads.pop(pending.key, None)
            if existing is None:
                self.progress.failures += 1
                self.progress.last_error = (
                    f"群 {pending.group_id}｜{UPLOAD_LABELS[pending.channel]}｜"
                    "核对上传结果｜等待结束后仍未找到同名、同大小文件"
                )
            if existing is not None:
                cleanup = await self._cleanup_old_files(
                    bot, pending.group_id, pending.channel, pending.folder_id,
                    current_file_id=existing.file_id, previous_file_ids=pending.previous_file_ids,
                )
                if cleanup:
                    result += f"；{cleanup}"
            self.progress.results[self.progress.results.index(pending.result)] = result
            if pending.automatic:
                self._record_notification(
                    pending.group_id, pending.channel, pending.file_name,
                    ("上传成功（已核对）" + (f"；{cleanup}" if cleanup else ""))
                    if existing is not None else "未确认成功，下轮重试",
                )
            self.progress.updated = time.monotonic()
            return getattr(existing, "file_id", "") if existing is not None else None
        except Exception as error:
            # A failed listing cannot establish whether an upload succeeded.
            logger.warning(
                "MAA 待确认上传核对失败，将继续核对：group={};error={}",
                pending.group_id, type(error).__name__,
            )
            return None

    async def _wait_for_source(self, bot: Bot, pending: PendingUpload) -> str | None:
        remaining = max(0, UPLOAD_CONFIRMATION_SECONDS - (time.time() - pending.attempted_at))
        deadline = time.monotonic() + remaining
        while pending.group_id in self.target_group_ids():
            self._set_stage(f"等待来源群上传成功（群 {pending.group_id}，核对群文件）")
            file_id = await self._reconcile_pending(bot, pending)
            if file_id or pending.key not in self.pending_uploads:
                return file_id
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(UPLOAD_RECHECK_SECONDS, remaining))
        return None

    def _defer_groups(self, group_ids: list[int], channel: str) -> None:
        self.progress.results.extend(
            f"群 {group_id}｜{UPLOAD_LABELS[channel]}：暂缓上传，等待来源群上传成功。"
            for group_id in group_ids if group_id in self.target_group_ids()
        )

    async def sync(
        self,
        bot: Bot,
        *,
        channels: tuple[str, ...] = ("stable", "beta", "resource"),
        force: bool = False,
        overwrite: bool = False,
    ) -> list[str]:
        if self.lock.locked():
            return ["MAA 上传任务正在运行，完成后再试。\n" + self.describe_status()]
        await self.reconcile(bot)
        async with self.lock:
            if not self.target_group_ids():
                return ["没有可用的接收群，请配置接收群并开启群聊和 MAA 插件。"]
            now = time.monotonic()
            self.progress = UploadProgress(
                source="手动测试" if force else "自动同步", started_at=time.time(),
                started=now, stage_started=now, updated=now,
            )
            results = self.progress.results
            try:
                for channel in channels:
                    label = UPLOAD_LABELS[channel]
                    self.progress.channel = channel
                    self.progress.file_name = ""
                    self.progress.group_id = None
                    self.progress.mirror = ""
                    self.progress.downloaded = self.progress.download_total = 0
                    self._set_stage("获取资源更新提交" if channel == "resource" else "查询最新版本")
                    try:
                        if channel == "resource":
                            update = await self.client.fetch_resource_update()
                            if update is None:
                                results.append("资源包：未找到自动资源更新提交。")
                                continue
                            asset = update.asset
                        else:
                            release = await self.client.fetch_release(channel, force=True)
                            if channel == "beta" and "-" not in release.version.partition("+")[0]:
                                results.append(f"公测版：{release.version} 为正式版，跳过重复上传。")
                                continue
                            asset = self.client.select_asset(release, "win-x64")
                            if asset is None:
                                results.append(f"{label}：暂无 win-x64 安装包。")
                                logger.warning("MAA 自动上传暂无 win-x64 安装包：channel={}", channel)
                                continue
                        await self._deliver(bot, channel, asset, force=force, overwrite=overwrite)
                    except Exception as error:
                        self.progress.failures += 1
                        self.progress.last_error = f"{label}｜{self.progress.stage}｜{type(error).__name__}"
                        if isinstance(error, MaaReleaseError):
                            self.progress.last_error += f"：{error}"
                        logger.exception("MAA 自动同步失败，下次重试：channel={}", channel)
                        results.append(f"{label}：同步失败（{type(error).__name__}），查看日志后重试。")
                        if not force and self.client.config.maa_auto_upload_notify_management:
                            now = time.monotonic()
                            if now >= self._sync_failure_notify_after.get(channel, 0):
                                notification = f"{label}：同步失败，请查看上传状态"
                                if notification not in self.notifications:
                                    self.notifications.append(notification)
                                self._sync_failure_notify_after[channel] = now + SYNC_FAILURE_NOTIFY_INTERVAL_SECONDS
                self._finish_stage()
                return list(results)
            except asyncio.CancelledError:
                self._set_stage("已取消")
                raise
            finally:
                self.progress.finished = time.monotonic()
                await self._cleanup_shared_files()

    async def _deliver(
        self, bot: Bot, channel: str, asset: ReleaseAsset, *,
        force: bool = False, overwrite: bool = False,
    ) -> list[str]:
        self.progress.file_name = asset.name
        self.progress.download_total = asset.size
        self._set_stage("检查各群上传记录")
        pending: list[int] = []
        waiting: list[PendingUpload] = []
        synced_groups: list[int] = []
        for group_id in sorted(self.target_group_ids()):
            key = f"{group_id}:{channel}"
            unconfirmed = self.pending_uploads.get(key)
            if unconfirmed is not None:
                self.progress.results.append(unconfirmed.result)
                waiting.append(unconfirmed)
            else:
                recorded = await self.state.get(key)
                synced = recorded == asset.upload_id or (
                    isinstance(recorded, str) and asset.matches_name(recorded)
                )
                if force or overwrite or not synced:
                    pending.append(group_id)
                elif synced:
                    synced_groups.append(group_id)
        if not pending:
            if not waiting:
                self.progress.results.append(f"{UPLOAD_LABELS[channel]}：所有接收群均已同步。")
            return []
        results: list[str] = []
        label = UPLOAD_LABELS[channel]
        self.progress.group_total = len(pending)
        source: tuple[int, str] | None = None
        if waiting and not synced_groups:
            candidate = waiting[0]
            self.progress.group_id = candidate.group_id
            self.progress.group_index = 1
            self.progress.group_total += len(waiting)
            if candidate.upload_id == asset.upload_id or asset.matches_name(candidate.file_name):
                file_id = await self._wait_for_source(bot, candidate)
                if file_id:
                    source = (candidate.group_id, file_id)
            if source is None:
                self._defer_groups(pending, channel)
                return []
        self._set_stage("获取镜像并下载文件")
        content = await self.client.download_asset(asset, progress=self._download_progress)
        shared_file = content if isinstance(content, Path) else None
        if shared_file is not None:
            self._shared_files.add(str(shared_file))
        file_size = shared_file.stat().st_size if shared_file is not None else len(content)
        binary = None if shared_file is not None else content

        async def raw_content() -> bytes:
            nonlocal binary
            if binary is None:
                binary = await file_work(content.read_bytes)
            return binary

        for group_id in synced_groups:
            if source is not None:
                break
            if group_id not in self.target_group_ids():
                continue
            self._set_stage(f"查找已同步来源群文件（群 {group_id}）")
            try:
                root = await asyncio.wait_for(bot.get_group_files(group_id=group_id), timeout=5)
                folder_id = next((
                    folder.folder_id for folder in root.folders
                    if folder.folder_name == UPLOAD_FOLDERS[channel]
                ), None)
                if folder_id is not None:
                    files = await asyncio.wait_for(bot.get_group_files(
                        group_id=group_id, parent_folder_id=folder_id,
                    ), timeout=5)
                    existing = next((
                        file for file in files.files if asset.matches_name(file.file_name)
                        and file.file_size == file_size and getattr(file, "file_id", "")
                    ), None)
                    if existing is not None:
                        source = (group_id, existing.file_id)
            except Exception as error:
                logger.warning("MAA 已同步来源群查询失败：group={};error={}", group_id, type(error).__name__)
        if source is None and waiting:
            self._defer_groups(pending, channel)
            return []
        if shared_file is None and source is None:
            shared_file = await self._prepare_shared_file(content)
        for index, group_id in enumerate(pending, 1):
            if group_id not in self.target_group_ids():
                continue
            if source is not None and source[0] not in self.target_group_ids():
                self._defer_groups(pending[index - 1:], channel)
                break
            self.progress.group_id = group_id
            self.progress.group_index = index
            unconfirmed: PendingUpload | None = None
            blocked = False
            try:
                self._set_stage("读取群文件夹")
                root = await bot.get_group_files(group_id=group_id)
                folder_id = next(
                    (
                        folder.folder_id for folder in root.folders
                        if folder.folder_name == UPLOAD_FOLDERS[channel]
                    ),
                    None,
                )
                if folder_id is None:
                    self._set_stage("创建群文件夹")
                    folder_id = await bot.create_group_folder(
                        group_id=group_id, folder_name=UPLOAD_FOLDERS[channel]
                    )
                self._set_stage("检查群内已有文件")
                files = await bot.get_group_files(
                    group_id=group_id, parent_folder_id=folder_id
                )
                if overwrite:
                    await self.state.delete(f"{group_id}:{channel}")
                    self._set_stage("删除同名群文件")
                    for file in files.files:
                        if file.file_name == asset.name:
                            await bot.delete_group_file(group_id=group_id, file_id=file.file_id)
                existing = None if overwrite else next((
                    file for file in files.files
                    if asset.matches_name(file.file_name) and file.file_size == file_size
                ), None)
                exists = existing is not None
                file_id = getattr(existing, "file_id", "")
                upload_url: str | None = None
                if not exists:
                    if source is not None:
                        self._set_stage(f"获取可复用群文件链接（来源群 {source[0]}）")
                        try:
                            upload_url = await asyncio.wait_for(bot.get_group_file_download_url(
                                group_id=source[0], file_id=source[1],
                            ), timeout=5)
                            if not isinstance(upload_url, str) or not MaaReleaseClient._is_safe_public_url(
                                upload_url, allow_http=True,
                            ):
                                raise MaaReleaseError("群文件下载链接无效")
                        except Exception as error:
                            upload_url = None
                            logger.warning(
                                "MAA 群文件链接不可用，改用二进制上传：group={};error={}",
                                source[0], type(error).__name__,
                            )
                    upload_path = shared_file if source is None else None
                    unconfirmed = PendingUpload(
                        group_id, channel, asset.name, file_size, folder_id, time.time(),
                        automatic=not force, upload_id=asset.upload_id,
                        shared_file_path=str(upload_path) if upload_path is not None else "",
                        previous_file_ids=[file.file_id for file in files.files],
                    )
                    await self.pending_state.set(unconfirmed.key, asdict(unconfirmed))
                    self.pending_uploads[unconfirmed.key] = unconfirmed
                    self._set_stage(
                        "共享路径上传（等待 Milky 返回）" if upload_path is not None else
                        f"复用群文件链接（来源群 {source[0]}，等待 Milky 返回）"
                        if upload_url and source is not None else "上传群文件（等待 Milky 返回）"
                    )
                    try:
                        file_id = await bot.upload_group_file(
                            group_id=group_id,
                            **({"path": upload_path} if upload_path is not None else
                               {"url": upload_url} if upload_url else {"raw": await raw_content()}),
                            file_name=asset.name,
                            parent_folder_id=folder_id,
                        )
                    except ActionFailed:
                        if upload_url is None and upload_path is None:
                            raise
                        self._set_stage(
                            "共享路径被拒绝，改用二进制上传（等待 Milky 返回）" if upload_path is not None else
                            "复用链接被拒绝，改用二进制上传（等待 Milky 返回）"
                        )
                        if upload_path is not None:
                            shared_file = None
                        upload_path = None
                        upload_url = None
                        unconfirmed.shared_file_path = ""
                        unconfirmed.attempted_at = time.time()
                        await self.pending_state.set(unconfirmed.key, asdict(unconfirmed))
                        file_id = await bot.upload_group_file(
                            group_id=group_id, raw=await raw_content(),
                            file_name=asset.name, parent_folder_id=folder_id,
                        )
                self._set_stage("保存上传结果")
                await self.state.set(f"{group_id}:{channel}", asset.upload_id)
                if unconfirmed is not None:
                    await self.pending_state.delete(unconfirmed.key)
                    self.pending_uploads.pop(unconfirmed.key, None)
                if source is None and file_id:
                    source = (group_id, file_id)
                outcome = "文件已存在" if exists else (
                    "上传成功（共享路径）" if upload_path is not None else
                    "上传成功（复用群文件链接）" if upload_url else "上传成功"
                )
                self._set_stage("清理旧版群文件")
                cleanup = await self._cleanup_old_files(
                    bot, group_id, channel, folder_id, current_file_id="" if exists else file_id,
                    previous_file_ids=unconfirmed.previous_file_ids if unconfirmed is not None else None,
                )
                results.append(
                    f"群 {group_id}｜{label}：{outcome}（{asset.name}）"
                    + (f"；{cleanup}" if cleanup else "")
                )
                blocked = source is None
                if not force:
                    self._record_notification(
                        group_id, channel, asset.name, outcome + (f"；{cleanup}" if cleanup else ""),
                    )
                logger.info(
                    "MAA 群文件已同步：group={};channel={};file={}",
                    group_id, channel, asset.name,
                )
            except Exception as error:
                uncertain = (
                    unconfirmed is not None
                    and isinstance(error, (NetworkError, TimeoutError))
                    and not isinstance(error, (InvalidAccessToken, UnsupportedApi, UnsupportedContentType))
                )
                if uncertain:
                    logger.warning(
                        "MAA 上传响应中断，等待核对群文件：group={};channel={};error={}",
                        group_id, channel, type(error).__name__,
                    )
                    if source is None and index < len(pending):
                        file_id = await self._wait_for_source(bot, unconfirmed)
                        if file_id:
                            source = (group_id, file_id)
                    blocked = source is None
                    results.append(
                        unconfirmed.result if unconfirmed.key in self.pending_uploads else
                        self.progress.results[-1]
                    )
                    if not force and unconfirmed.key in self.pending_uploads:
                        self._record_notification(group_id, channel, asset.name, "结果待确认")
                else:
                    if unconfirmed is not None:
                        await self.pending_state.delete(unconfirmed.key)
                        self.pending_uploads.pop(unconfirmed.key, None)
                    self.progress.failures += 1
                    self.progress.last_error = (
                        f"群 {group_id}｜{label}｜{self.progress.stage}｜{type(error).__name__}"
                    )
                    results.append(f"群 {group_id}｜{label}：上传失败（{type(error).__name__}）。")
                    if not force:
                        self._record_notification(group_id, channel, asset.name, "上传失败")
                    logger.exception(
                        "MAA 群文件上传失败，下次重试：group={};channel={}",
                        group_id, channel,
                    )
            if results[-1] not in self.progress.results:
                self.progress.results.append(results[-1])
            self.progress.updated = time.monotonic()
            if blocked:
                self._defer_groups(pending[index:], channel)
                break
        return results
