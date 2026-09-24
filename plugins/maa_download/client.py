from __future__ import annotations

import asyncio
import ipaddress
import json
import random
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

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


class MaaReleaseError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class ReleaseAsset:
    name: str
    size: int
    download_url: str


@dataclass(frozen=True, slots=True)
class ReleaseInfo:
    channel: str
    version: str
    published_at: str
    body: str
    assets: tuple[ReleaseAsset, ...]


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
    def _is_safe_public_url(value: str, *, mirror_base: bool = False) -> bool:
        if value != value.strip() or any(character.isspace() for character in value):
            return False
        parsed = urlparse(value)
        hostname = (parsed.hostname or "").lower().rstrip(".")
        try:
            port = parsed.port
        except ValueError:
            return False
        if (
            parsed.scheme != "https"
            or not hostname
            or parsed.username
            or parsed.password
            or parsed.fragment
            or port not in {None, 443}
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
