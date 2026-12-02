import re

from pydantic import BaseModel, Field, field_validator


DEFAULT_REMINDER_PATTERNS = (
    r"再(?:说|聊|发|吵)(?:下去)?[\s，,]*(?:这|本)?群(?:就|都)?要?(?:没|炸|被封|封)了(?=$|[\s，,。.!！?？:：])",
    r"(?:群)?管理(?:员)?[\s，,]*(?:呢|在[吗么]|在不在)[\s，,。.!！?？:：]*(?:快|赶紧|出来)?(?:管|处理|看)一下(?=$|[\s，,。.!！?？:：])",
    r"(?:群)?管理(?:员)?[\s，,]*(?:快|赶紧|出来)?[\s，,]*(?:管|处理)一下(?=$|[\s，,。.!！?？:：])",
    r"别(?:再)?(?:吵|骂)了[\s，,。.!！?？:：]*(?:找|叫|喊)?(?:群)?管理(?:员)?(?=$|[\s，,。.!！?？:：])",
)


def validate_reminder_patterns(patterns: list[str]) -> list[str]:
    if len(patterns) > 20:
        raise ValueError("提示正则最多 20 条。")
    for index, pattern in enumerate(patterns, 1):
        if (
            not isinstance(pattern, str) or not pattern.strip() or len(pattern) > 500
            or "\n" in pattern or "\r" in pattern
        ):
            raise ValueError(f"第 {index} 条提示正则应为 1 至 500 字的单行表达式。")
        try:
            re.compile(pattern)
        except (re.error, OverflowError, RecursionError) as error:
            raise ValueError(f"第 {index} 条提示正则无效：{error}") from error
    return patterns


class Config(BaseModel):
    """Configuration for the management-call plugin."""

    management_group_id: int
    call_admin_keywords: set[str] = Field(
        default_factory=lambda: {
            "管理",
            "举报",
            "召唤管理",
            "呼叫管理",
        }
    )
    call_admin_reminder_patterns: list[str] = Field(
        default_factory=lambda: list(DEFAULT_REMINDER_PATTERNS)
    )
    call_admin_cooldown_seconds: int = 60
    timezone: str = "Asia/Shanghai"

    @field_validator("call_admin_reminder_patterns")
    @classmethod
    def valid_reminder_patterns(cls, patterns: list[str]) -> list[str]:
        return validate_reminder_patterns(patterns)
