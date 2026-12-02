from pathlib import Path
from typing import Literal
from urllib.parse import urlparse, urlunsplit

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator

from plugins.bot_core.site_footer import filing_text, police_filing_text


def normalize_llm_base_url(value: str) -> str:
    address = value.strip().rstrip("/")
    try:
        parsed = urlparse(address)
    except ValueError as error:
        raise ValueError("AI 接口地址格式无效。") from error
    if (
        len(address) > 500
        or any(char.isspace() for char in address)
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
        or not parsed.hostname
        or (
            parsed.scheme != "https"
            and not (
                parsed.scheme == "http"
                and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
            )
        )
    ):
        raise ValueError("AI 接口地址必须使用 HTTPS；本机联调地址除外。")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("AI 接口地址不得包含凭据、查询参数或片段。")
    try:
        parsed.port
    except ValueError as error:
        raise ValueError("AI 接口端口无效。") from error
    for suffix in ("/chat/completions", "/responses", "/messages"):
        if address.endswith(suffix):
            base = address.removesuffix(suffix)
            return base if base.endswith("/v1") else address
    return address if address.endswith("/v1") else f"{address}/v1"


class Config(BaseModel):
    """Configuration shared by the management suite."""

    management_group_id: int
    # Legacy one-time migration source; runtime group scope is stored in SQLite.
    managed_group_ids: set[int] = Field(default_factory=set)
    owner_user_id: int
    super_admin_user_ids: set[int] = Field(default_factory=set)
    recall_max_messages: int = 100
    recent_speech_default_count: int = Field(default=20, ge=1, le=100)

    message_database_path: Path = Path("data/qqbot_manager.sqlite3")
    message_retention_days: int = 90
    data_retention_cleanup_enabled: bool = False
    export_report_retention_days: int = Field(default=30, ge=1, le=3650)
    export_directory: Path = Path("data/exports")
    export_max_messages: int = 100_000
    analysis_report_directory: Path = Path("data/analysis_reports")
    analysis_report_font_path: Path | None = None

    qa_image_directory: Path = Path("data/qa_images")
    qa_image_max_bytes: int = Field(default=10 * 1024 * 1024, ge=1, le=100 * 1024 * 1024)
    qa_image_max_pixels: int = Field(default=16_000_000, ge=1, le=40_000_000)
    qa_image_max_frames: int = Field(default=100, ge=1, le=1_000)
    qa_max_images: int = Field(default=3, ge=1, le=9)
    qa_max_question_length: int = Field(default=200, ge=1, le=2_000)
    qa_max_answer_length: int = Field(default=2_000, ge=1, le=20_000)
    qa_max_regex_length: int = Field(default=300, ge=1, le=5_000)
    qa_max_restricted_message_length: int = Field(default=100, ge=1, le=1_000)

    timezone: str = "Asia/Shanghai"
    analysis_max_range_days: int = 7
    analysis_max_messages: int = 5_000

    llm_api_key: SecretStr | None = None
    llm_protocol: Literal["chat", "responses", "messages"] = "chat"
    llm_base_url: str = "https://api.openai.com/v1"
    llm_model: str = ""
    llm_timeout_seconds: int = 120
    llm_connect_retries: int = Field(default=2, ge=0, le=5)
    llm_empty_response_retries: int = Field(default=1, ge=0, le=3)
    llm_max_concurrent_requests: int = Field(default=3, ge=1, le=16)
    llm_chunk_chars: int = 24_000
    llm_summary_max_tokens: int = Field(default=500, ge=128, le=4_096)
    llm_report_max_tokens: int = Field(default=2_000, ge=256, le=16_384)

    inactive_days_default: int = 30
    cleanup_inactive_days_default: int = 60
    cleanup_max_level_default: int = 10
    cleanup_min_remaining_members: int = 100
    cleanup_action_delay_seconds: float = 1.0
    cleanup_auto_interval_hours: int = 24
    member_scan_interval_hours: int = 24
    member_scan_initial_delay_seconds: int = 120

    website_notifications_enabled: bool = False
    website_status_alerts_enabled: bool = True
    website_operations_alerts_enabled: bool = True
    website_failure_alert_delay_seconds: int = Field(default=900, ge=0, le=86_400)
    website_events_url: str = ""
    website_status_url: str = ""
    website_events_token: SecretStr | None = None
    website_notification_group_ids: set[int] = Field(default_factory=set)
    website_registration_enabled: bool = False
    website_registration_url: str = ""
    website_registration_group_id: int | None = None
    website_poll_interval_seconds: int = Field(default=60, ge=5, le=3_600)
    website_request_timeout_seconds: float = Field(default=10, gt=0, le=120)
    website_qqbot_token: SecretStr | None = None
    website_reward_maintainer_ids: set[int] = Field(default_factory=set)
    website_qqbot_poll_interval_seconds: int = Field(default=15, ge=10, le=3_600)

    message_sending_enabled: bool = True

    web_admin_public_url: str = ""
    web_admin_owner_token: SecretStr | None = None
    web_footer_icp: str = ""
    web_footer_police: str = ""

    web_admin_host: str = "127.0.0.1"
    web_admin_port: int = Field(default=8080, ge=1, le=65_535)
    web_admin_link_ttl_seconds: int = Field(default=300, ge=60, le=3_600)
    web_admin_session_ttl_seconds: int = Field(
        default=43_200,
        ge=300,
        le=604_800,
    )

    @field_validator("web_admin_owner_token")
    @classmethod
    def validate_web_admin_owner_token(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and len(value.get_secret_value().encode("utf-8")) < 32:
            raise ValueError("WEB_ADMIN_OWNER_TOKEN 至少需要 32 字节")
        return value

    @field_validator("llm_base_url")
    @classmethod
    def validate_llm_base_url(cls, value: str) -> str:
        return normalize_llm_base_url(value)

    @field_validator("website_reward_maintainer_ids")
    @classmethod
    def validate_website_reward_maintainers(cls, value: set[int]) -> set[int]:
        if any(not 10000 <= user_id <= 999999999999 for user_id in value):
            raise ValueError("WEBSITE_REWARD_MAINTAINER_IDS 必须是 5 到 12 位的 QQ 号")
        return value

    @property
    def website_schedule_enabled(self) -> bool:
        return self.website_notifications_enabled and self.website_qqbot_token is not None

    @field_validator("web_footer_icp")
    @classmethod
    def validate_footer_icp(cls, value: str) -> str:
        return filing_text(value)

    @field_validator("web_footer_police")
    @classmethod
    def validate_footer_police(cls, value: str) -> str:
        return police_filing_text(value)

    @model_validator(mode="after")
    def validate_web_admin(self) -> "Config":
        self.web_admin_public_url = self.web_admin_public_url.strip().rstrip("/")
        self.web_admin_host = self.web_admin_host.strip()
        if not self.web_admin_host:
            raise ValueError("WEB_ADMIN_HOST 不能为空")
        if not self.web_admin_public_url:
            return self
        parsed = urlparse(self.web_admin_public_url)
        local_hosts = {"localhost", "127.0.0.1", "::1"}
        if not parsed.hostname or (
            parsed.scheme != "https"
            and not (parsed.scheme == "http" and parsed.hostname in local_hosts)
        ):
            raise ValueError("WEB_ADMIN_PUBLIC_URL 必须使用 HTTPS；本机联调地址除外")
        if parsed.username or parsed.password:
            raise ValueError("WEB_ADMIN_PUBLIC_URL 不得包含用户名或密码")
        if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            raise ValueError("WEB_ADMIN_PUBLIC_URL 只能填写站点根地址")
        return self

    def _validate_website_registration(self, local_hosts: set[str]) -> None:
        self.website_registration_url = self.website_registration_url.strip()
        if not self.website_registration_url:
            raise ValueError("启用网站内测注册时必须配置 WEBSITE_REGISTRATION_URL")
        registration_url = urlparse(self.website_registration_url)
        if not registration_url.hostname or (
            registration_url.scheme != "https"
            and not (
                registration_url.scheme == "http"
                and registration_url.hostname in local_hosts
            )
        ):
            raise ValueError(
                "WEBSITE_REGISTRATION_URL 必须使用 HTTPS；本机联调地址除外"
            )
        if registration_url.username or registration_url.password:
            raise ValueError("WEBSITE_REGISTRATION_URL 不得包含用户名或密码")
        if registration_url.query or registration_url.fragment:
            raise ValueError("WEBSITE_REGISTRATION_URL 不得包含查询参数或片段")
        if self.website_registration_group_id is None:
            raise ValueError("启用网站内测注册时必须配置 WEBSITE_REGISTRATION_GROUP_ID")
        if self.website_registration_group_id <= 0:
            raise ValueError("WEBSITE_REGISTRATION_GROUP_ID 必须是正整数群号")

    @model_validator(mode="after")
    def validate_website_qqbot(self) -> "Config":
        if not self.website_schedule_enabled:
            return self
        token = self.website_qqbot_token
        if token is None or len(token.get_secret_value().encode("utf-8")) < 32:
            raise ValueError("WEBSITE_QQBOT_TOKEN 至少需要 32 字节")
        if self.website_events_token is not None and token == self.website_events_token:
            raise ValueError("WEBSITE_QQBOT_TOKEN 不得复用 WEBSITE_EVENTS_TOKEN")
        return self

    @model_validator(mode="after")
    def validate_website_notifications(self) -> "Config":
        if not self.website_notifications_enabled:
            if not self.website_registration_enabled:
                return self

            local_hosts = {"localhost", "127.0.0.1", "::1"}
            self._validate_website_registration(local_hosts)
            if self.website_events_token is None:
                raise ValueError("启用网站内测注册时必须配置 WEBSITE_EVENTS_TOKEN")
            token = self.website_events_token.get_secret_value()
            if len(token.encode("utf-8")) < 32:
                raise ValueError("WEBSITE_EVENTS_TOKEN 至少需要 32 字节")
            return self

        self.website_events_url = self.website_events_url.strip()
        if not self.website_events_url:
            raise ValueError("启用网站通知时必须配置 WEBSITE_EVENTS_URL")
        parsed = urlparse(self.website_events_url)
        local_hosts = {"localhost", "127.0.0.1", "::1"}
        if not parsed.hostname or (
            parsed.scheme != "https"
            and not (parsed.scheme == "http" and parsed.hostname in local_hosts)
        ):
            raise ValueError("WEBSITE_EVENTS_URL 必须使用 HTTPS；本机联调地址除外")
        if parsed.username or parsed.password:
            raise ValueError("WEBSITE_EVENTS_URL 不得包含用户名或密码")

        self.website_status_url = self.website_status_url.strip()
        if not self.website_status_url:
            self.website_status_url = urlunsplit(
                (parsed.scheme, parsed.netloc, "/api/status", "", "")
            )
        status_url = urlparse(self.website_status_url)
        if not status_url.hostname or (
            status_url.scheme != "https"
            and not (
                status_url.scheme == "http"
                and status_url.hostname in local_hosts
            )
        ):
            raise ValueError("WEBSITE_STATUS_URL 必须使用 HTTPS；本机联调地址除外")
        if status_url.username or status_url.password:
            raise ValueError("WEBSITE_STATUS_URL 不得包含用户名或密码")
        if status_url.query or status_url.fragment:
            raise ValueError("WEBSITE_STATUS_URL 不得包含查询参数或片段")

        if self.website_events_token is None:
            raise ValueError("启用网站通知时必须配置 WEBSITE_EVENTS_TOKEN")
        token = self.website_events_token.get_secret_value()
        if len(token.encode("utf-8")) < 32:
            raise ValueError("WEBSITE_EVENTS_TOKEN 至少需要 32 字节")

        if not self.website_notification_group_ids:
            raise ValueError("启用网站通知时必须配置 WEBSITE_NOTIFICATION_GROUP_IDS")
        if any(group_id <= 0 for group_id in self.website_notification_group_ids):
            raise ValueError("WEBSITE_NOTIFICATION_GROUP_IDS 必须是正整数群号")
        if self.management_group_id in self.website_notification_group_ids:
            raise ValueError("网站通知群不得包含 MANAGEMENT_GROUP_ID")
        if self.website_registration_enabled:
            self._validate_website_registration(local_hosts)
        return self
