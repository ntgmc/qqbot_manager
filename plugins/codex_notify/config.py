from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator


class Config(BaseModel):
    codex_notify_enabled: bool = False
    codex_notify_token: SecretStr | None = None
    codex_notify_group_ids: set[int] = Field(default_factory=set)
    codex_notify_database_path: Path = Path("data/codex_notify.sqlite3")
    codex_notify_detail: Literal["simple", "full"] = "simple"
    codex_notify_max_message_chars: int = Field(default=3500, ge=500, le=4000)
    codex_notify_send_timeout_seconds: float = Field(default=15, gt=0, le=120)
    codex_notify_content_retention_days: int = Field(default=7, ge=1, le=3650)
    codex_notify_dedup_retention_days: int = Field(default=30, ge=1, le=3650)

    @field_validator("codex_notify_group_ids", mode="before")
    @classmethod
    def validate_groups(cls, value: object) -> object:
        if not isinstance(value, (list, tuple, set)):
            raise ValueError("CODEX_NOTIFY_GROUP_IDS 必须是群号列表")
        if any(type(group_id) is not int or group_id <= 0 for group_id in value):
            raise ValueError("CODEX_NOTIFY_GROUP_IDS 必须包含正整数群号")
        if len(set(value)) != len(value):
            raise ValueError("CODEX_NOTIFY_GROUP_IDS 不得包含重复群号")
        return value

    @model_validator(mode="after")
    def validate_enabled_service(self) -> "Config":
        if self.codex_notify_dedup_retention_days < self.codex_notify_content_retention_days:
            raise ValueError("通知去重保留期不得短于正文保留期")
        if not self.codex_notify_enabled:
            return self
        token = self.token()
        if self.codex_notify_token is not None and (
            len(token) < 32
            or not token.isascii()
            or any(
                character.isspace() or not character.isprintable()
                for character in token
            )
        ):
            raise ValueError("CODEX_NOTIFY_TOKEN 至少需要 32 个无空白 ASCII 字符")
        return self

    def token(self) -> str:
        return (
            ""
            if self.codex_notify_token is None
            else self.codex_notify_token.get_secret_value()
        )
