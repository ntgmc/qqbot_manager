from __future__ import annotations

import asyncio
from copy import copy
import ipaddress
import json
import os
import random
import re
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event
from typing import Any
from urllib.parse import urljoin, urlparse
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo

import httpx
from nonebot import logger

from .config import Config


CHANNEL_LABELS = {
    "stable": "稳定版",
    "beta": "公测版",
    "alpha": "内测版",
}

PLATFORM_SPECS = {
    "win-x64": ("Windows x64", "win-x64.zip"),
    "win-arm64": ("Windows ARM64", "win-arm64.zip"),
    "macos": ("macOS 通用版", "macos-universal.dmg"),
    "linux-x64-appimage": ("Linux x64 AppImage", "linux-x86_64.AppImage"),
    "linux-x64-tar": ("Linux x64 压缩包", "linux-x86_64.tar.gz"),
    "linux-arm64-appimage": ("Linux ARM64 AppImage", "linux-aarch64.AppImage"),
    "linux-arm64-tar": ("Linux ARM64 压缩包", "linux-aarch64.tar.gz"),
}
MAX_MIRROR_CATALOG_BYTES = 512_000
MAX_MIRRORS = 100
MAX_PROBE_REDIRECTS = 3
MIRROR_BLOCK_PATTERN = re.compile(
    r"\bconst\s+download_url_us\s*=\s*\[(.*?)^\s*\],\s*clone_url\s*=",
    re.DOTALL | re.MULTILINE,
)
MIRROR_ROW_PATTERN = re.compile(
    r"^\s*\[\s*(['\"])(https://[^'\"]+)\1\s*,\s*(['\"])([^'\"]*)\3\s*,"
)
SCRIPT_VERSION_PATTERN = re.compile(r"^\s*//\s*@version\s+(\S+)", re.MULTILINE)
RESOURCE_UPDATE_PATTERN = re.compile(
    r"chore: Auto Update Game Resources - (\d{4}-\d{2}-\d{2})"
)
RESOURCE_SHA_PATTERN = re.compile(r"[0-9a-f]{40}")
DownloadProgress = Callable[[str, str, int, int], None]
ZIP_CHUNK_BYTES = 64 * 1024


async def file_work(function: Callable[..., Any], *args: Any, stop: Event | None = None) -> Any:
    """Finish file I/O before cancellation lets callers close or remove its files."""
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if stop is not None:
            stop.set()
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()
        raise


class MaaReleaseError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class ReleaseAsset:
    name: str
    size: int
    download_url: str

    @property
    def upload_id(self) -> str:
        path = urlparse(self.download_url).path
        if path.startswith("/MaaAssistantArknights/MaaResource/archive/"):
            return path.rsplit("/", 1)[-1].removesuffix(".zip")
        return self.name

    def matches_name(self, name: str) -> bool:
        return name == self.name or (
            self.upload_id != self.name
            and name.startswith("MaaResource-")
            and name.endswith(f"-{self.upload_id}.zip")
        )


@dataclass(frozen=True, slots=True)
class ReleaseInfo:
    channel: str
    version: str
    published_at: str
    body: str
    assets: tuple[ReleaseAsset, ...]


@dataclass(frozen=True, slots=True)
class ResourceUpdate:
    sha: str
    date: str
    activity_name: str = ""
    updated_at: str = ""

    @property
    def asset(self) -> ReleaseAsset:
        name = f"MaaResource-{self.date}-{self.sha}.zip"
        if self.activity_name:
            activity = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", self.activity_name).strip(" .")[:80]
            activity = activity or "未知活动"
            stamp = date.fromisoformat((self.updated_at or self.date)[:10]).strftime("%m%d")
            name = f"资源包_[{activity}]#{stamp}_{self.sha[:8]}.zip"
        return ReleaseAsset(
            name,
            0,
            "https://github.com/MaaAssistantArknights/MaaResource/"
            f"archive/{self.sha}.zip",
        )


@dataclass(frozen=True, slots=True)
class MirrorSource:
    base_url: str
    label: str


@dataclass(frozen=True, slots=True)
class MirrorCatalog:
    source_url: str
    version: str
    mirrors: tuple[MirrorSource, ...]


@dataclass(frozen=True, slots=True)
class MirrorStatus:
    host: str
    label: str
    url: str
    available: bool
    latency_ms: int
    status_code: int | None = None


class MaaReleaseClient:
    def __init__(self, config: Config, client: httpx.AsyncClient):
        self.config = config
        self.client = client
        self._cache: dict[str, tuple[float, ReleaseInfo]] = {}
        self._resource_version_cache: ResourceUpdate | None = None
        self._mirror_catalog_cache: tuple[float, MirrorCatalog] | None = None
        self._mirror_status_cache: dict[
            tuple[str, str, str, tuple[str, ...]],
            tuple[float, tuple[MirrorStatus, ...]],
        ] = {}

    async def fetch_release(self, channel: str, *, force: bool = False) -> ReleaseInfo:
        if channel not in CHANNEL_LABELS:
            raise ValueError(f"未知 MAA 发布通道：{channel}")
        now = time.monotonic()
        cached = self._cache.get(channel)
        if not force and cached is not None and cached[0] > now:
            return cached[1]

        last_error: Exception | None = None
        for base_url in self.config.maa_version_api_base_urls:
            try:
                response = await self.client.get(f"{base_url}/{channel}.json")
                response.raise_for_status()
                release = self._parse_release(channel, response.json())
                self._cache[channel] = (
                    now + self.config.maa_version_cache_seconds,
                    release,
                )
                return release
            except (httpx.HTTPError, json.JSONDecodeError, MaaReleaseError) as error:
                last_error = error
        raise MaaReleaseError(
            f"MAA 版本信息请求失败：{type(last_error).__name__}"
        ) from last_error

    async def fetch_resource_update(self) -> ResourceUpdate | None:
        last_error: Exception | None = None
        for api_url in self.config.maa_resource_commits_api_urls:
            try:
                page = 1
                while True:
                    response = await self.client.get(
                        api_url, params={"per_page": 100, "page": page}
                    )
                    response.raise_for_status()
                    rows = response.json()
                    if not isinstance(rows, list):
                        raise MaaReleaseError("MAA 资源提交 API 返回格式不正确")
                    update = self._select_resource_update(rows)
                    if update is not None:
                        return await self._name_resource_update(update)
                    if len(rows) < 100:
                        return None
                    page += 1
            except (httpx.HTTPError, json.JSONDecodeError, MaaReleaseError) as error:
                last_error = error
        raise MaaReleaseError(
            f"MAA 资源提交请求失败：{type(last_error).__name__}"
        ) from last_error

    async def _name_resource_update(self, update: ResourceUpdate) -> ResourceUpdate:
        cached = self._resource_version_cache
        if cached is not None and cached.sha == update.sha:
            return cached
        for base_url in self.config.maa_resource_version_base_urls:
            url = f"{base_url}@{update.sha}/resource/version.json"
            try:
                for _ in range(MAX_PROBE_REDIRECTS + 1):
                    if not self._is_safe_public_url(url):
                        raise MaaReleaseError("MAA 资源元数据地址不安全")
                    response = await self.client.get(url, follow_redirects=False)
                    if response.is_redirect:
                        location = response.headers.get("Location")
                        if not location:
                            raise MaaReleaseError("MAA 资源元数据缺少跳转地址")
                        url = urljoin(url, location)
                        continue
                    response.raise_for_status()
                    payload = response.json()
                    if not isinstance(payload, dict) or not isinstance(payload.get("activity"), dict):
                        raise MaaReleaseError("MAA 资源活动信息格式不正确")
                    activity = payload["activity"].get("name")
                    if not isinstance(activity, str) or not activity.strip():
                        raise MaaReleaseError("MAA 资源活动名称缺失")
                    updated_at = payload.get("last_updated", "")
                    if not isinstance(updated_at, str):
                        raise MaaReleaseError("MAA 资源更新时间格式不正确")
                    resource_date = update.date
                    if updated_at:
                        updated = datetime.fromisoformat(updated_at)
                        if updated.tzinfo is None:
                            updated = updated.replace(tzinfo=timezone.utc)
                        updated = updated.astimezone(ZoneInfo(self.config.timezone))
                        resource_date = updated.date().isoformat()
                        updated_at = updated.isoformat(sep=" ")
                    named = ResourceUpdate(update.sha, resource_date, activity.strip(), updated_at)
                    self._resource_version_cache = named
                    return named
                raise MaaReleaseError("MAA 资源元数据跳转次数过多")
            except (httpx.HTTPError, json.JSONDecodeError, ValueError, MaaReleaseError):
                continue
        logger.warning("MAA 资源活动元数据不可用，沿用提交命名：sha={}", update.sha)
        return update

    @staticmethod
    def _select_resource_update(rows: list[Any]) -> ResourceUpdate | None:
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("commit"), dict):
                continue
            message = row["commit"].get("message")
            sha = row.get("sha")
            if not isinstance(message, str) or not isinstance(sha, str):
                continue
            title = message.split("\n", 1)[0].strip()
            match = RESOURCE_UPDATE_PATTERN.fullmatch(title)
            if match is None or RESOURCE_SHA_PATTERN.fullmatch(sha) is None:
                continue
            update_date = match.group(1)
            try:
                date.fromisoformat(update_date)
            except ValueError:
                continue
            return ResourceUpdate(sha, update_date)
        return None

    @staticmethod
    def _parse_release(channel: str, payload: Any) -> ReleaseInfo:
        if not isinstance(payload, dict) or not isinstance(payload.get("details"), dict):
            raise MaaReleaseError("MAA 版本 API 返回格式不正确")
        version = str(payload.get("version", "")).strip()
        details = payload["details"]
        rows = details.get("assets")
        if not version or len(version) > 64 or not isinstance(rows, list):
            raise MaaReleaseError("MAA 版本 API 缺少版本或安装包信息")

        assets: list[ReleaseAsset] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name", "")).strip()
            download_url = str(row.get("browser_download_url", "")).strip()
            try:
                size = max(0, int(row.get("size", 0)))
            except (TypeError, ValueError):
                continue
            if name and MaaReleaseClient._is_allowed_download_url(download_url):
                assets.append(ReleaseAsset(name, size, download_url))
        if not assets:
            raise MaaReleaseError("MAA 版本 API 未返回可信的 GitHub 安装包")
        return ReleaseInfo(
            channel=channel,
            version=version,
            published_at=str(details.get("published_at", "")).strip(),
            body=str(details.get("body", "")),
            assets=tuple(assets),
        )

    @staticmethod
    def _is_allowed_download_url(value: str) -> bool:
        parsed = urlparse(value)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "github.com"
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            return False
        parts = parsed.path.strip("/").split("/")
        if parts[:3] == ["MaaAssistantArknights", "MaaResource", "archive"]:
            return (
                len(parts) == 4
                and parts[3].endswith(".zip")
                and RESOURCE_SHA_PATTERN.fullmatch(parts[3][:-4]) is not None
            )
        return (
            len(parts) >= 6
            and parts[0] == "MaaAssistantArknights"
            and parts[1] in {"MaaAssistantArknights", "MaaRelease"}
            and parts[2:4] == ["releases", "download"]
        )

    @staticmethod
    def select_asset(release: ReleaseInfo, platform: str) -> ReleaseAsset | None:
        try:
            suffix = PLATFORM_SPECS[platform][1]
        except KeyError as error:
            raise ValueError(f"未知 MAA 平台：{platform}") from error
        expected = f"MAA-{release.version}-{suffix}"
        matches = [asset for asset in release.assets if asset.name == expected]
        if not matches:
            return None
        return max(
            matches,
            key=lambda asset: "/MaaRelease/releases/" in asset.download_url,
        )

    async def fetch_mirror_catalog(
        self,
        *,
        force: bool = False,
    ) -> MirrorCatalog:
        now = time.monotonic()
        cached = self._mirror_catalog_cache
        if not force and cached is not None and cached[0] > now:
            return cached[1]

        last_error: Exception | None = None
        for source_url in self.config.maa_mirror_catalog_urls:
            try:
                text = await self._fetch_mirror_catalog_text(source_url)
                catalog = self._parse_mirror_catalog(source_url, text)
                self._mirror_catalog_cache = (
                    time.monotonic() + self.config.maa_mirror_catalog_cache_seconds,
                    catalog,
                )
                return catalog
            except (httpx.HTTPError, UnicodeDecodeError, MaaReleaseError) as error:
                last_error = error
        raise MaaReleaseError(
            f"GitHub 镜像目录请求失败：{type(last_error).__name__}"
        ) from last_error

    async def _fetch_mirror_catalog_text(self, source_url: str) -> str:
        chunks: list[bytes] = []
        size = 0
        async with self.client.stream(
            "GET",
            source_url,
            headers={"Accept": "text/plain"},
        ) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > MAX_MIRROR_CATALOG_BYTES:
                    raise MaaReleaseError("GitHub 镜像目录内容过大")
                chunks.append(chunk)
        return b"".join(chunks).decode("utf-8-sig")

    @staticmethod
    def _parse_mirror_catalog(source_url: str, text: str) -> MirrorCatalog:
        block_match = MIRROR_BLOCK_PATTERN.search(text)
        if block_match is None:
            raise MaaReleaseError("GitHub 镜像目录格式不正确")

        mirrors: list[MirrorSource] = []
        seen: set[str] = set()
        for line in block_match.group(1).splitlines():
            if line.lstrip().startswith("//"):
                continue
            row_match = MIRROR_ROW_PATTERN.match(line)
            if row_match is None:
                continue
            base_url = row_match.group(2).rstrip("/")
            if base_url in seen or not MaaReleaseClient._is_safe_public_url(
                base_url,
                mirror_base=True,
            ):
                continue
            mirrors.append(MirrorSource(base_url, row_match.group(4).strip()))
            seen.add(base_url)
            if len(mirrors) >= MAX_MIRRORS:
                break
        if not mirrors:
            raise MaaReleaseError("GitHub 镜像目录没有可用的 Release 节点")
        version_match = SCRIPT_VERSION_PATTERN.search(text)
        return MirrorCatalog(
            source_url=source_url,
            version=version_match.group(1) if version_match else "未知",
            mirrors=tuple(mirrors),
        )

    @staticmethod
    def _is_safe_public_url(
        value: str, *, mirror_base: bool = False, allow_http: bool = False
    ) -> bool:
        if value != value.strip() or any(character.isspace() for character in value):
            return False
        parsed = urlparse(value)
        hostname = (parsed.hostname or "").lower().rstrip(".")
        try:
            port = parsed.port
        except ValueError:
            return False
        if (
            parsed.scheme not in ({"http", "https"} if allow_http else {"https"})
            or not hostname
            or parsed.username
            or parsed.password
            or parsed.fragment
            or port not in {None, 80 if parsed.scheme == "http" else 443}
            or hostname == "localhost"
            or hostname.endswith((".localhost", ".local"))
            or any(
                hostname == suffix or hostname.endswith(f".{suffix}")
                for suffix in ("github.com", "githubusercontent.com")
            )
        ):
            return False
        if mirror_base and parsed.query not in {"", "https://github.com"}:
            return False
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            return "." in hostname
        return address.is_global

    @staticmethod
    def _build_mirror_url(source: MirrorSource, asset: ReleaseAsset) -> str:
        return f"{source.base_url}{urlparse(asset.download_url).path}"

    async def resolve_mirrors(
        self,
        asset: ReleaseAsset,
        *,
        force: bool = False,
    ) -> tuple[MirrorCatalog, tuple[MirrorStatus, ...]]:
        catalog = await self.fetch_mirror_catalog(force=force)
        key = (
            asset.download_url,
            catalog.source_url,
            catalog.version,
            tuple(source.base_url for source in catalog.mirrors),
        )
        now = time.monotonic()
        cached = self._mirror_status_cache.get(key)
        if not force and cached is not None and cached[0] > now:
            return catalog, cached[1]

        candidate_count = min(
            self.config.maa_mirror_probe_candidates,
            len(catalog.mirrors),
        )
        sources = random.sample(catalog.mirrors, candidate_count)
        statuses = tuple(
            await asyncio.gather(*(self._probe(source, asset) for source in sources))
        )
        self._mirror_status_cache = {
            cache_key: value
            for cache_key, value in self._mirror_status_cache.items()
            if value[0] > now
        }
        self._mirror_status_cache[key] = (
            time.monotonic() + self.config.maa_mirror_status_cache_seconds,
            statuses,
        )
        return catalog, statuses

    async def download_asset(
        self, asset: ReleaseAsset, *, progress: DownloadProgress | None = None
    ) -> bytes | Path:
        if not self._is_allowed_download_url(asset.download_url):
            raise MaaReleaseError("MAA 下载地址不可信")
        if asset.size > self.config.maa_download_max_bytes:
            raise MaaReleaseError("MAA 文件超过下载大小限制")
        if progress is not None:
            progress("获取镜像目录并探测节点", "", 0, asset.size)
        _, statuses = await self.resolve_mirrors(asset)
        available = sorted(
            (status for status in statuses if status.available),
            key=lambda status: status.latency_ms,
        )
        directory = self.config.maa_upload_shared_directory
        if directory is not None:
            try:
                directory.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                logger.warning("MAA 共享目录不可写，使用本地临时文件：error={}", type(error).__name__)
                directory = None
        last_error: Exception | None = None
        for status in available:
            downloaded: Path | None = None
            prepared: Path | None = None
            retained: Path | None = None
            try:
                try:
                    file = NamedTemporaryFile(dir=directory, prefix="maa-upload-", suffix=".zip", delete=False)
                except OSError:
                    if directory is None:
                        raise
                    logger.warning("MAA 共享目录不可写，使用本地临时文件")
                    directory = None
                    file = NamedTemporaryFile(prefix="maa-upload-", suffix=".zip", delete=False)
                with file:
                    downloaded = Path(file.name).resolve()
                prepared = downloaded.with_suffix(".prepared.zip")
                await self._download_mirror(status.url, asset.size, downloaded, progress=progress)
                resource_sha = asset.upload_id if asset.upload_id != asset.name else ""
                stop = Event()
                result = await file_work(self._prepare_zip, downloaded, resource_sha, stop, stop=stop)
                if directory is not None:
                    # Ownership passes to the upload service, including uncertain platform sends.
                    retained = result
                    return result
                return await file_work(result.read_bytes)
            except (httpx.HTTPError, MaaReleaseError) as error:
                last_error = error
            except OSError as error:
                raise MaaReleaseError("MAA 临时文件读写失败，请检查磁盘空间和目录权限") from error
            finally:
                for path in (downloaded, prepared):
                    if path is not None and path != retained:
                        path.unlink(missing_ok=True)
        raise MaaReleaseError(
            f"MAA 文件下载失败：{last_error if isinstance(last_error, MaaReleaseError) else type(last_error).__name__}"
            if last_error is not None else "没有可用的 MAA 下载镜像"
        ) from last_error

    async def _download_mirror(
        self, url: str, expected_size: int, destination: Path, *, progress: DownloadProgress | None = None
    ) -> None:
        for _ in range(MAX_PROBE_REDIRECTS + 1):
            if not self._is_safe_public_url(url):
                raise MaaReleaseError("MAA 镜像跳转地址不安全")
            host = urlparse(url).hostname or ""
            if progress is not None:
                progress("下载文件", host, 0, expected_size)
            async with self.client.stream(
                "GET", url,
                timeout=self.config.maa_download_timeout_seconds,
                follow_redirects=False,
            ) as response:
                if response.is_redirect:
                    location = response.headers.get("Location")
                    if not location:
                        raise MaaReleaseError("MAA 镜像缺少跳转地址")
                    url = urljoin(url, location)
                    continue
                response.raise_for_status()
                if response.status_code != 200:
                    raise MaaReleaseError("MAA 镜像未返回完整文件")
                if "text/html" in response.headers.get("Content-Type", "").casefold():
                    raise MaaReleaseError("MAA 镜像返回网页而非文件")
                content_length = response.headers.get("Content-Length", "")
                total = expected_size or (int(content_length) if content_length.isdecimal() else 0)
                if total > self.config.maa_download_max_bytes:
                    raise MaaReleaseError("MAA 文件超过下载大小限制")
                size = 0
                with destination.open("wb") as file:
                    async for chunk in response.aiter_bytes(chunk_size=ZIP_CHUNK_BYTES):
                        size += len(chunk)
                        if size > self.config.maa_download_max_bytes:
                            raise MaaReleaseError("MAA 文件超过下载大小限制")
                        await file_work(file.write, chunk)
                        if progress is not None:
                            progress("下载文件", host, size, total)
                if not size or (expected_size and size != expected_size):
                    raise MaaReleaseError("MAA 文件下载不完整")
                if progress is not None:
                    progress("校验 ZIP", host, size, size)
                return
        raise MaaReleaseError("MAA 镜像跳转次数过多")

    def _prepare_zip(self, source: Path, resource_sha: str, stop: Event | None = None) -> Path:
        def cancelled() -> None:
            if stop is not None and stop.is_set():
                raise MaaReleaseError("MAA ZIP 校验已取消")

        try:
            cancelled()
            with ZipFile(source) as archive:
                entries = archive.infolist()
                if len(entries) > self.config.maa_zip_max_files:
                    raise MaaReleaseError("MAA ZIP 文件数超过限制")
                total_size = 0
                for info in entries:
                    cancelled()
                    if info.file_size > self.config.maa_zip_max_file_bytes:
                        raise MaaReleaseError("MAA ZIP 单文件解压大小超过限制")
                    total_size += info.file_size
                    if total_size > self.config.maa_zip_max_total_bytes:
                        raise MaaReleaseError("MAA ZIP 总解压大小超过限制")
                if not entries:
                    raise MaaReleaseError("MAA ZIP 文件为空或损坏")
                prefix = f"MaaResource-{resource_sha}/"
                if resource_sha and any(not info.filename.startswith(prefix) for info in entries):
                    raise MaaReleaseError("MAA 资源 ZIP 顶层目录不正确")

                total_read = 0

                def copy_entry(info, target=None):
                    nonlocal total_read
                    file_read = 0
                    with archive.open(info) as entry:
                        while True:
                            cancelled()
                            chunk = entry.read(ZIP_CHUNK_BYTES)
                            if not chunk:
                                break
                            file_read += len(chunk)
                            total_read += len(chunk)
                            if file_read > self.config.maa_zip_max_file_bytes or total_read > self.config.maa_zip_max_total_bytes:
                                raise MaaReleaseError("MAA ZIP 实际解压大小超过限制")
                            if target is not None:
                                target.write(chunk)
                    if file_read != info.file_size:
                        raise MaaReleaseError("MAA ZIP 文件为空或损坏")

                if not resource_sha:
                    for info in entries:
                        copy_entry(info)
                    return source
                prepared = source.with_suffix(".prepared.zip")
                descriptor = os.open(prepared, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "w+b") as file, ZipFile(file, "w") as renamed:
                    renamed.comment = archive.comment
                    for info in entries:
                        updated = copy(info)
                        updated.filename = "MaaResource-main/" + info.filename.removeprefix(prefix)
                        with renamed.open(updated, "w") as target:
                            copy_entry(info, target)
                cancelled()
                return prepared
        except MaaReleaseError:
            raise
        except (BadZipFile, RuntimeError, NotImplementedError, EOFError, zlib.error) as error:
            raise MaaReleaseError("MAA 镜像未返回有效的 ZIP 文件") from error

    async def _probe(
        self,
        source: MirrorSource,
        asset: ReleaseAsset,
    ) -> MirrorStatus:
        mirror_url = self._build_mirror_url(source, asset)
        request_url = mirror_url
        host = urlparse(source.base_url).hostname or source.base_url
        started = time.perf_counter()
        status_code: int | None = None
        try:
            for _ in range(MAX_PROBE_REDIRECTS + 1):
                async with self.client.stream(
                    "GET",
                    request_url,
                    headers={"Range": "bytes=0-0"},
                    timeout=self.config.maa_mirror_probe_timeout_seconds,
                    follow_redirects=False,
                ) as response:
                    status_code = response.status_code
                    if response.is_redirect:
                        location = response.headers.get("Location")
                        redirected = (
                            urljoin(request_url, location) if location else ""
                        )
                        if not self._is_safe_public_url(redirected):
                            available = False
                            break
                        request_url = redirected
                        continue
                    content_type = response.headers.get(
                        "Content-Type",
                        "",
                    ).casefold()
                    available = status_code == 206
                    if status_code == 200 and "text/html" not in content_type:
                        first_chunk = b""
                        async for chunk in response.aiter_bytes():
                            first_chunk = chunk[:512]
                            break
                        prefix = first_chunk.lstrip().lower()
                        available = not prefix.startswith((b"<!doctype html", b"<html"))
                    break
            else:
                available = False
        except httpx.HTTPError:
            available = False
        return MirrorStatus(
            host=host,
            label=source.label,
            url=mirror_url,
            available=available,
            latency_ms=round((time.perf_counter() - started) * 1000),
            status_code=status_code,
        )
