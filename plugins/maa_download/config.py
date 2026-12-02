from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

from pydantic import BaseModel, Field, model_validator


GITHUB_HOST_SUFFIXES = ("github.com", "githubusercontent.com")


class Config(BaseModel):
    """Configuration for MAA release lookups and download mirrors."""

    maa_version_api_base_urls: tuple[str, ...] = (
        "https://api.maa.plus/MaaAssistantArknights/api/version",
        "https://cdn.jsdelivr.net/gh/MaaAssistantArknights/MaaRelease@main/"
        "MaaAssistantArknights/api/version",
    )
    maa_mirror_catalog_urls: tuple[str, ...] = (
        "https://scriptcat.org/scripts/code/900/"
        "Github%20Enhancement%20-%20High%20Speed%20Download.user.js",
    )
    maa_request_timeout_seconds: float = Field(default=15, gt=0, le=120)
    maa_mirror_probe_timeout_seconds: float = Field(default=10, gt=0, le=60)
    maa_version_cache_seconds: int = Field(default=300, ge=0, le=3600)
    maa_mirror_catalog_cache_seconds: int = Field(default=3600, ge=0, le=86400)
    maa_mirror_status_cache_seconds: int = Field(default=300, ge=0, le=3600)
    maa_mirror_probe_candidates: int = Field(default=8, ge=1, le=32)
    maa_mirror_max_links: int = Field(default=3, ge=1, le=10)
    maa_auto_upload_enabled: bool = True
    maa_auto_upload_group_ids: set[int] = Field(default_factory=set)
    maa_auto_upload_interval_seconds: int = Field(default=900, ge=60, le=86400)
    maa_auto_upload_notify_management: bool = False
    maa_auto_upload_database_path: Path = Path("data/maa_download.sqlite3")
    maa_upload_shared_directory: Path | None = None
    maa_resource_commits_api_urls: tuple[str, ...] = (
        "https://api.github.com/repos/MaaAssistantArknights/MaaResource/commits",
    )
    maa_resource_version_base_urls: tuple[str, ...] = (
        "https://cdn.jsdelivr.net/gh/MaaAssistantArknights/MaaResource",
        "https://fastly.jsdelivr.net/gh/MaaAssistantArknights/MaaResource",
    )
    maa_download_timeout_seconds: float = Field(default=300, gt=0, le=3600)
    maa_download_max_bytes: int = Field(default=1024 * 1024 * 1024, gt=0)
    maa_zip_max_files: int = Field(default=100_000, gt=0)
    maa_zip_max_file_bytes: int = Field(default=4 * 1024 * 1024 * 1024, gt=0)
    maa_zip_max_total_bytes: int = Field(default=8 * 1024 * 1024 * 1024, gt=0)
    timezone: str = "Asia/Shanghai"

    @staticmethod
    def _validate_url(value: str, field: str, *, allow_github: bool = False) -> str:
        normalized = value.strip().rstrip("/")
        parsed = urlparse(normalized)
        hostname = (parsed.hostname or "").lower()
        if (
            parsed.scheme != "https"
            or not hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(f"{field} 必须是不含凭据、查询参数或片段的 HTTPS 地址")
        if not allow_github and any(
            hostname == suffix or hostname.endswith(f".{suffix}")
            for suffix in GITHUB_HOST_SUFFIXES
        ):
            raise ValueError(f"{field} 不得直连 GitHub")
        return normalized

    @model_validator(mode="after")
    def validate_plugin(self) -> "Config":
        if not self.maa_version_api_base_urls:
            raise ValueError("MAA_VERSION_API_BASE_URLS 不能为空")
        if not self.maa_mirror_catalog_urls:
            raise ValueError("MAA_MIRROR_CATALOG_URLS 不能为空")
        if not self.maa_resource_commits_api_urls:
            raise ValueError("MAA_RESOURCE_COMMITS_API_URLS 不能为空")
        if not self.maa_resource_version_base_urls:
            raise ValueError("MAA_RESOURCE_VERSION_BASE_URLS 不能为空")
        if self.maa_upload_shared_directory is not None and not self.maa_upload_shared_directory.is_absolute():
            raise ValueError("MAA_UPLOAD_SHARED_DIRECTORY 必须是 Bot 与 Milky 均可访问的绝对路径")
        if any(group_id <= 0 for group_id in self.maa_auto_upload_group_ids):
            raise ValueError("MAA_AUTO_UPLOAD_GROUP_IDS 必须是正整数群号")
        if self.maa_mirror_max_links > self.maa_mirror_probe_candidates:
            raise ValueError("MAA_MIRROR_MAX_LINKS 不能大于 MAA_MIRROR_PROBE_CANDIDATES")
        self.maa_version_api_base_urls = tuple(
            self._validate_url(value, "MAA_VERSION_API_BASE_URLS")
            for value in self.maa_version_api_base_urls
        )
        self.maa_mirror_catalog_urls = tuple(
            self._validate_url(value, "MAA_MIRROR_CATALOG_URLS")
            for value in self.maa_mirror_catalog_urls
        )
        self.maa_resource_commits_api_urls = tuple(
            self._validate_url(value, "MAA_RESOURCE_COMMITS_API_URLS", allow_github=True)
            for value in self.maa_resource_commits_api_urls
        )
        self.maa_resource_version_base_urls = tuple(
            self._validate_url(value, "MAA_RESOURCE_VERSION_BASE_URLS")
            for value in self.maa_resource_version_base_urls
        )
        return self
