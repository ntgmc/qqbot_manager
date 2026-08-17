from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Literal


EventCategory = Literal[
    "活动关卡",
    "活动商店",
    "奖励领取",
    "限时物品",
    "寻访",
    "寻访交换所",
    "免费寻访",
    "限时售卖",
    "周常",
    "月常",
    "自定义",
]
EventSource = Literal["prts", "official", "recurring", "manual"]
EventStatus = Literal["active", "paused", "expired"]
PreferenceMode = Literal["subscribe", "mute"]


CATEGORIES: tuple[EventCategory, ...] = (
    "活动关卡",
    "活动商店",
    "奖励领取",
    "限时物品",
    "寻访",
    "寻访交换所",
    "免费寻访",
    "限时售卖",
    "周常",
    "月常",
    "自定义",
)

LEAD_PRESETS: dict[str, int] = {
    "7天": 7 * 86_400,
    "3天": 3 * 86_400,
    "1天": 86_400,
    "12小时": 12 * 3_600,
    "3小时": 3 * 3_600,
    "1小时": 3_600,
}
LEAD_LABELS = {seconds: label for label, seconds in LEAD_PRESETS.items()}
DEFAULT_LEAD_SECONDS: tuple[int, ...] = (
    LEAD_PRESETS["3天"],
    LEAD_PRESETS["1天"],
    LEAD_PRESETS["12小时"],
)


def normalize_identity(value: str) -> str:
    normalized = value.casefold()
    normalized = re.sub(r"\[[^\]]*活动预告[^\]]*\]", "", normalized)
    normalized = re.sub(r"20\d{2}", "", normalized)
    normalized = re.sub(
        r"(?:限时)?(?:复刻)?(?:活动)?(?:即将)?(?:开启|上线|上架|结束)",
        "",
        normalized,
    )
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", normalized)


def canonical_event_key(
    activity_key: str,
    category: EventCategory,
    section_key: str,
) -> str:
    identity = "|".join(
        (
            normalize_identity(activity_key),
            category,
            normalize_identity(section_key),
        )
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class SourceObservation:
    source_key: str
    canonical_key: str
    source: EventSource
    activity_key: str
    page_title: str
    revision: str
    category: EventCategory
    section_key: str
    title: str
    body: str
    deadline_at: int
    source_url: str
    excerpt: str
    confidence: Literal["structured", "high", "candidate"]


@dataclass(frozen=True, slots=True)
class PrtsActivity:
    title: str
    start_at: int | None
    end_at: int | None
    exchange_end_at: int | None
    page_url: str


@dataclass(frozen=True, slots=True)
class OfficialNewsItem:
    article_id: str
    title: str
    published_at: int
    url: str


@dataclass(frozen=True, slots=True)
class ReminderEvent:
    id: int
    canonical_key: str
    source_kind: str
    title: str
    category: EventCategory
    body: str
    deadline_at: int
    scope_group_id: int | None
    status: EventStatus
    manual_locked: bool
    source_url: str
    updated_at: int


@dataclass(frozen=True, slots=True)
class Delivery:
    id: int
    event_id: int
    group_id: int
    user_id: int
    lead_seconds: int
    scheduled_at: int
    attempts: int
    deadline_at: int


@dataclass(frozen=True, slots=True)
class DeliveryBatch:
    event: ReminderEvent
    group_id: int
    lead_seconds: int
    deliveries: tuple[Delivery, ...]


@dataclass(frozen=True, slots=True)
class SyncSummary:
    source: str
    observations: int
    published: int
    candidates: int
    errors: tuple[str, ...] = ()
