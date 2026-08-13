from pathlib import Path

from pydantic import BaseModel, Field, SecretStr


class Config(BaseModel):
    """Configuration shared by the management suite."""

    management_group_id: int
    managed_group_ids: set[int] = Field(default_factory=set)
    owner_user_id: int
    super_admin_user_ids: set[int] = Field(default_factory=set)
    recall_max_messages: int = 100

    message_database_path: Path = Path("data/qqbot_manager.sqlite3")
    message_retention_days: int = 90
    export_directory: Path = Path("data/exports")
    export_max_messages: int = 100_000
    analysis_report_directory: Path = Path("data/analysis_reports")
    analysis_report_font_path: Path | None = None

    qa_image_directory: Path = Path("data/qa_images")
    qa_image_max_bytes: int = Field(default=10 * 1024 * 1024, ge=1, le=100 * 1024 * 1024)
    qa_max_images: int = Field(default=3, ge=1, le=9)
    qa_max_question_length: int = Field(default=200, ge=1, le=2_000)
    qa_max_answer_length: int = Field(default=2_000, ge=1, le=20_000)
    qa_max_regex_length: int = Field(default=300, ge=1, le=5_000)
    qa_max_restricted_message_length: int = Field(default=100, ge=1, le=1_000)

    timezone: str = "Asia/Shanghai"
    analysis_max_range_days: int = 7
    analysis_max_messages: int = 5_000

    llm_api_key: SecretStr | None = None
    llm_base_url: str = "https://api.openai.com/v1"
    llm_model: str = ""
    llm_timeout_seconds: int = 120
    llm_connect_retries: int = Field(default=2, ge=0, le=5)
    llm_chunk_chars: int = 24_000

    inactive_days_default: int = 30
    cleanup_inactive_days_default: int = 60
    cleanup_max_level_default: int = 10
    cleanup_min_remaining_members: int = 100
    cleanup_action_delay_seconds: float = 1.0
    cleanup_auto_interval_hours: int = 24
    website_entry_group_id: int | None = None
    group_capacity_reserve: int = 20
    member_scan_interval_hours: int = 24
    member_scan_initial_delay_seconds: int = 120
    capacity_alert_cooldown_hours: int = 12
