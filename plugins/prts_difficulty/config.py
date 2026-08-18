from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

from pydantic import BaseModel, Field, model_validator


class Config(BaseModel):
    """Configuration for the PRTS Plus difficulty plugin."""

    prts_difficulty_enabled: bool = False
    prts_difficulty_group_ids: set[int] = Field(default_factory=set)
    prts_difficulty_database_path: Path = Path("data/prts_difficulty.sqlite3")
    prts_api_base_url: str = "https://prts.maa.plus"
    prts_operator_metadata_url: str = (
        "https://raw.githubusercontent.com/ZOOT-Plus/zoot-plus-frontend/"
        "dev/src/models/generated/operators.json"
    )
    prts_operator_statistics_url: str = (
        "https://backend.yituliu.cn/survey/operator/result/v2"
    )
    prts_operator_release_url: str = (
        "https://ark.yituliu.cn/json/operator_update_time.json"
    )
    prts_refresh_time: str = "04:30"
    prts_stale_hours: int = Field(default=36, ge=1, le=24 * 30)
    prts_request_timeout_seconds: float = Field(default=15, gt=0, le=120)
    prts_request_retries: int = Field(default=3, ge=0, le=6)
    prts_page_size: int = Field(default=50, ge=1, le=50)
    prts_detail_samples_per_bucket: int = Field(default=5, ge=1, le=20)
    prts_detail_requests_per_second: float = Field(default=2, gt=0, le=10)
    timezone: str = "Asia/Shanghai"

    @staticmethod
    def _validate_remote_url(value: str, field: str) -> str:
        normalized = value.strip().rstrip("/")
        parsed = urlparse(normalized)
        local_hosts = {"localhost", "127.0.0.1", "::1"}
        if not parsed.hostname or (
            parsed.scheme != "https"
            and not (parsed.scheme == "http" and parsed.hostname in local_hosts)
        ):
            raise ValueError(f"{field} 必须使用 HTTPS；本机联调地址除外")
        if parsed.username or parsed.password:
            raise ValueError(f"{field} 不得包含用户名或密码")
        return normalized

    @model_validator(mode="after")
    def validate_plugin(self) -> "Config":
        self.prts_api_base_url = self._validate_remote_url(
            self.prts_api_base_url,
            "PRTS_API_BASE_URL",
        )
        self.prts_operator_metadata_url = self._validate_remote_url(
            self.prts_operator_metadata_url,
            "PRTS_OPERATOR_METADATA_URL",
        )
        self.prts_operator_statistics_url = self._validate_remote_url(
            self.prts_operator_statistics_url,
            "PRTS_OPERATOR_STATISTICS_URL",
        )
        self.prts_operator_release_url = self._validate_remote_url(
            self.prts_operator_release_url,
            "PRTS_OPERATOR_RELEASE_URL",
        )
        try:
            hour_text, minute_text = self.prts_refresh_time.split(":", 1)
            hour = int(hour_text)
            minute = int(minute_text)
        except (TypeError, ValueError) as error:
            raise ValueError("PRTS_REFRESH_TIME 必须使用 HH:MM 格式") from error
        if not 0 <= hour <= 23 or not 0 <= minute <= 59:
            raise ValueError("PRTS_REFRESH_TIME 必须是有效的 24 小时时间")
        self.prts_refresh_time = f"{hour:02d}:{minute:02d}"

        if self.prts_difficulty_enabled:
            if not self.prts_difficulty_group_ids:
                raise ValueError("启用 PRTS 难度插件时必须配置目标群")
            if any(group_id <= 0 for group_id in self.prts_difficulty_group_ids):
                raise ValueError("PRTS_DIFFICULTY_GROUP_IDS 必须是正整数群号")
        return self

    @property
    def refresh_hour_minute(self) -> tuple[int, int]:
        hour, minute = self.prts_refresh_time.split(":", 1)
        return int(hour), int(minute)
