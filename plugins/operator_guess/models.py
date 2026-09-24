from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal


GuessMode = Literal[
    "portrait",
    "portrait_hard",
    "portrait_extreme",
    "portrait_nightmare",
    "portrait_pixel",
    "skill",
]


@dataclass(frozen=True, slots=True)
class SkillInfo:
    skill_id: str
    name: str
    icon_url: str


@dataclass(frozen=True, slots=True)
class OperatorInfo:
    operator_id: str
    name: str
    rarity: int
    profession: str
    sub_profession: str
    portrait_urls: tuple[str, ...]
    skills: tuple[SkillInfo, ...]


@dataclass(slots=True)
class PreparedQuestion:
    operator: OperatorInfo
    mode: GuessMode
    image: bytes
    media_state: object | None = None
    hints: list[str] = field(default_factory=list)


@dataclass(slots=True)
class PlayerScore:
    user_id: int
    nickname: str
    round_score: int = 0
    correct_points: int = 0
    podium_points: int = 0
    max_combo: int = 1
    correct_answers: int = 0
    wrong_answers: int = 0
    fastest_correct_ms: int | None = None

    @property
    def total_points(self) -> int:
        return self.correct_points + self.podium_points


@dataclass(frozen=True, slots=True)
class SeasonIdentity:
    key: str
    name: str
    starts_at: int


@dataclass(frozen=True, slots=True)
class LeaderboardEntry:
    user_id: int
    nickname: str
    points: int
    games: int
    wins: int
    max_combo: int
    correct_answers: int
    wrong_answers: int
    fastest_correct_ms: int | None


@dataclass(frozen=True, slots=True)
class OperatorAlias:
    alias: str
    alias_key: str
    operator_id: str
    operator_name: str
    updated_by: int
