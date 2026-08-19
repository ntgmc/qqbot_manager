from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

from pydantic import BaseModel, Field, SecretStr, model_validator


class Config(BaseModel):
    """Configuration for the operator guessing game."""

    operator_guess_enabled: bool = False
    operator_guess_group_ids: set[int] = Field(default_factory=set)
    operator_guess_database_path: Path = Path("data/operator_guess.sqlite3")
    operator_guess_cache_directory: Path = Path("data/operator_guess_cache")

    operator_guess_character_table_url: str = (
        "https://raw.githubusercontent.com/Kengxxiao/ArknightsGameData/"
        "master/zh_CN/gamedata/excel/character_table.json"
    )
    operator_guess_skill_table_url: str = (
        "https://raw.githubusercontent.com/Kengxxiao/ArknightsGameData/"
        "master/zh_CN/gamedata/excel/skill_table.json"
    )
    operator_guess_skin_table_url: str = (
        "https://raw.githubusercontent.com/Kengxxiao/ArknightsGameData/"
        "master/zh_CN/gamedata/excel/skin_table.json"
    )
    operator_guess_portrait_base_url: str = (
        "https://raw.githubusercontent.com/fexli/ArknightsResource/main/charpack"
    )
    operator_guess_skill_icon_base_url: str = (
        "https://raw.githubusercontent.com/fexli/ArknightsResource/main/skills"
    )

    operator_guess_questions: int = Field(default=30, ge=1, le=100)
    operator_guess_finish_min: int = Field(default=15, ge=1, le=100)
    operator_guess_answer_limit: int = Field(default=10, ge=1, le=50)
    operator_guess_question_timeout_seconds: int = Field(default=60, ge=20, le=600)
    operator_guess_question_prepare_timeout_seconds: int = Field(
        default=30,
        ge=5,
        le=180,
    )
    operator_guess_selection_timeout_seconds: int = Field(default=60, ge=10, le=300)
    operator_guess_burst_window_ms: int = Field(default=120, ge=20, le=1000)
    operator_guess_resource_stale_hours: int = Field(default=24, ge=1, le=24 * 30)
    operator_guess_request_timeout_seconds: float = Field(default=20, gt=0, le=120)
    operator_guess_request_retries: int = Field(default=2, ge=0, le=6)
    operator_guess_asset_cache_concurrency: int = Field(default=8, ge=1, le=32)
    operator_guess_asset_retry_seconds: int = Field(default=30, ge=5, le=3600)
    operator_guess_cache_min_free_bytes: int = Field(
        default=1024 * 1024 * 1024,
        ge=0,
        le=20 * 1024 * 1024 * 1024,
    )
    operator_guess_http_proxy: SecretStr | None = None
    operator_guess_max_image_bytes: int = Field(
        default=15 * 1024 * 1024,
        ge=1024,
        le=50 * 1024 * 1024,
    )
    operator_guess_season_key: str = ""
    operator_guess_season_name: str = ""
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
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError(f"{field} 不得包含凭据、查询参数或片段")
        return normalized

    @model_validator(mode="after")
    def validate_plugin(self) -> "Config":
        url_fields = (
            "operator_guess_character_table_url",
            "operator_guess_skill_table_url",
            "operator_guess_skin_table_url",
            "operator_guess_portrait_base_url",
            "operator_guess_skill_icon_base_url",
        )
        for field in url_fields:
            value = self._validate_url(getattr(self, field), field.upper())
            setattr(self, field, value)
        if self.operator_guess_http_proxy is not None:
            proxy = self.operator_guess_http_proxy.get_secret_value().strip()
            if proxy:
                try:
                    parsed_proxy = urlparse(proxy)
                    proxy_hostname = parsed_proxy.hostname
                    parsed_proxy.port
                except ValueError as error:
                    raise ValueError(
                        "OPERATOR_GUESS_HTTP_PROXY 必须是有效的 HTTP(S) 代理地址"
                    ) from error
                if (
                    parsed_proxy.scheme not in {"http", "https"}
                    or not proxy_hostname
                    or parsed_proxy.path not in {"", "/"}
                    or parsed_proxy.params
                    or parsed_proxy.query
                    or parsed_proxy.fragment
                    or any(character.isspace() for character in proxy)
                ):
                    raise ValueError(
                        "OPERATOR_GUESS_HTTP_PROXY 必须是有效的 HTTP(S) 代理地址"
                    )
                self.operator_guess_http_proxy = SecretStr(proxy)
            else:
                self.operator_guess_http_proxy = None
        if self.operator_guess_finish_min > self.operator_guess_questions:
            raise ValueError("OPERATOR_GUESS_FINISH_MIN 不能大于题目数")
        if self.operator_guess_enabled:
            if not self.operator_guess_group_ids:
                raise ValueError("启用猜干员时必须配置目标群")
            if any(group_id <= 0 for group_id in self.operator_guess_group_ids):
                raise ValueError("OPERATOR_GUESS_GROUP_IDS 必须是正整数群号")
        self.operator_guess_season_key = self.operator_guess_season_key.strip()
        self.operator_guess_season_name = self.operator_guess_season_name.strip()
        if bool(self.operator_guess_season_name) and not self.operator_guess_season_key:
            raise ValueError("自定义赛季名称时必须同时配置赛季标识")
        return self
