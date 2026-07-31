from pathlib import Path

from pydantic import BaseModel, Field, SecretStr


class Config(BaseModel):
    """Configuration shared by the management suite."""

    management_group_id: int
    managed_group_ids: set[int] = Field(default_factory=set)
    admin_user_ids: set[int] = Field(default_factory=set)
    owner_user_id: int | None = None

    message_database_path: Path = Path("data/qqbot_manager.sqlite3")
    message_retention_days: int = 90
    export_directory: Path = Path("data/exports")
    export_max_messages: int = 100_000

    timezone: str = "Asia/Shanghai"
    analysis_max_range_days: int = 7
    analysis_max_messages: int = 5_000

    llm_api_key: SecretStr | None = None
    llm_base_url: str = "https://api.openai.com/v1"
    llm_model: str = ""
    llm_timeout_seconds: int = 120
    llm_chunk_chars: int = 24_000

    inactive_days_default: int = 30
    cleanup_inactive_days_default: int = 60
    cleanup_max_level_default: int = 10
    cleanup_max_members_per_run: int = 20
    cleanup_min_remaining_members: int = 100
    cleanup_action_delay_seconds: float = 1.0
    cleanup_auto_interval_hours: int = 24
    cleanup_two_person_approval_default: bool = True
    cleanup_approval_expires_minutes: int = 10
    website_entry_group_id: int | None = None
    group_capacity_reserve: int = 20
    member_scan_interval_hours: int = 24
    member_scan_initial_delay_seconds: int = 120
    capacity_alert_cooldown_hours: int = 12
