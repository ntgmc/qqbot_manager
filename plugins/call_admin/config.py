from pydantic import BaseModel, Field


class Config(BaseModel):
    """Configuration for the management-call plugin."""

    management_group_id: int
    managed_group_ids: set[int] = Field(default_factory=set)
    admin_user_ids: set[int] = Field(default_factory=set)
    owner_user_id: int | None = None
    call_admin_keywords: set[str] = Field(
        default_factory=lambda: {
            "管理",
            "举报",
            "来人",
            "召唤管理",
        }
    )
    call_admin_cooldown_seconds: int = 60
