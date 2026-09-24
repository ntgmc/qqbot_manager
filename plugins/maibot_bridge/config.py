from __future__ import annotations

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator


class Config(BaseModel):
    """Runtime settings for the restricted MaiBot compatibility bridge."""

    maibot_bridge_enabled: bool = False
    maibot_bridge_host: str = "127.0.0.1"
    maibot_bridge_port: int = Field(default=18082, ge=1, le=65_535)
    maibot_bridge_token: SecretStr | None = None
    maibot_bridge_outbound_enabled: bool = True
    maibot_bridge_queue_size: int = Field(default=500, ge=10, le=10_000)
    maibot_bridge_max_message_bytes: int = Field(
        default=4 * 1024 * 1024,
        ge=1024,
        le=32 * 1024 * 1024,
    )
    maibot_bridge_action_timeout_seconds: float = Field(
        default=15,
        gt=0,
        le=120,
    )
    maibot_bridge_heartbeat_seconds: float = Field(
        default=15,
        ge=5,
        le=300,
    )
    maibot_bridge_outbound_messages_per_minute: int = Field(
        default=12,
        ge=1,
        le=120,
    )

    @field_validator("maibot_bridge_host")
    @classmethod
    def validate_host(cls, value: str) -> str:
        host = value.strip()
        if not host:
            raise ValueError("MAIBOT_BRIDGE_HOST 不能为空")
        return host

    @model_validator(mode="after")
    def validate_enabled_bridge(self) -> "Config":
        if not self.maibot_bridge_enabled:
            return self
        if self.maibot_bridge_token is None:
            raise ValueError("启用 MaiBot 桥接时必须配置 MAIBOT_BRIDGE_TOKEN")
        token = self.maibot_bridge_token.get_secret_value()
        if len(token.encode("utf-8")) < 32:
            raise ValueError("MAIBOT_BRIDGE_TOKEN 至少需要 32 字节")
        return self

    def token(self) -> str:
        if self.maibot_bridge_token is None:
            return ""
        return self.maibot_bridge_token.get_secret_value()
