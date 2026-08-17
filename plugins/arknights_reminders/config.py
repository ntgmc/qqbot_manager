from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

from pydantic import BaseModel, Field, model_validator


class Config(BaseModel):
    """Configuration for the Arknights deadline reminder plugin."""

    arknights_reminders_enabled: bool = False
    arknights_reminder_group_ids: set[int] = Field(default_factory=set)
    arknights_reminder_database_path: Path = Path(
        "data/arknights_reminders.sqlite3"
    )
    arknights_prts_api_url: str = "https://prts.wiki/api.php"
    arknights_official_news_url: str = "https://ak.hypergryph.com/news"
    arknights_reminder_refresh_interval_minutes: int = Field(
        default=30, ge=5, le=24 * 60
    )
    arknights_reminder_dispatch_interval_seconds: int = Field(
        default=60, ge=10, le=600
    )
    arknights_reminder_request_timeout_seconds: float = Field(
        default=15, gt=0, le=120
    )
    arknights_reminder_request_retries: int = Field(default=3, ge=0, le=6)
    arknights_reminder_max_mentions_per_message: int = Field(
        default=50, ge=1, le=100
    )
    arknights_reminder_catchup_grace_minutes: int = Field(
        default=360, ge=0, le=24 * 60
    )
    timezone: str = "Asia/Shanghai"

    @staticmethod
    def _validate_url(value: str, field: str) -> str:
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
        self.arknights_prts_api_url = self._validate_url(
            self.arknights_prts_api_url,
            "ARKNIGHTS_PRTS_API_URL",
        )
        self.arknights_official_news_url = self._validate_url(
            self.arknights_official_news_url,
            "ARKNIGHTS_OFFICIAL_NEWS_URL",
        )
        if self.arknights_reminders_enabled:
            if not self.arknights_reminder_group_ids:
                raise ValueError("启用明日方舟提醒时必须配置目标群")
            if any(group_id <= 0 for group_id in self.arknights_reminder_group_ids):
                raise ValueError("ARKNIGHTS_REMINDER_GROUP_IDS 必须是正整数群号")
        return self
