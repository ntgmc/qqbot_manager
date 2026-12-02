from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


MODE_NORMAL = 1
MODE_CHALLENGE = 2
SCORING_VERSION = "evidence-v3"


@dataclass(frozen=True, slots=True)
class StageInfo:
    stage_id: str
    name: str
    cat_one: str
    cat_two: str
    cat_three: str


@dataclass(frozen=True, slots=True)
class OperatorInfo:
    name: str
    rarity: int
    operator_id: str = ""
    own_rate: float | None = None
    elite2_rate: float | None = None
    skill_mastery_rates: tuple[tuple[float, float, float], ...] = ()
    module_rank_rates: tuple[float, float, float] | None = None
    progression_sample_size: int = 0
    obtain_approach: str = ""
    release_date: str = ""


@dataclass(slots=True)
class Requirement:
    elite: int = 0
    level: int = 1
    skill_level: int = 1
    module: int = 0
    module_level: int = 0
    potentiality: int = 1
    sources: set[str] = field(default_factory=set)
    specified_fields: set[str] = field(default_factory=set)


@dataclass(frozen=True, slots=True)
class HomeworkSummary:
    homework_id: int
    upload_time: str
    uploader: str
    views: int
    likes: int
    dislikes: int
    rating_level: int
    rating_ratio: float
    not_enough_rating: bool
    content: dict[str, Any]
    content_json: str
    summary_hash: str
    uploader_id: str = ""


@dataclass(frozen=True, slots=True)
class OperatorObservation:
    name: str
    operator_id: str = ""
    rarity: int = 6
    occurrence_weight: float = 1.0
    fixed: bool = True
    known: bool = True
    rarity_score: float = 0.0
    training_score: float = 0.0
    source_type: str = "prts_homework"
    training_specified: bool = False
    availability_known: bool = False


@dataclass(slots=True)
class HomeworkScore:
    homework_id: int
    stage_id: str
    mode_mask: int
    upload_time: str
    uploader: str
    views: int
    likes: int
    dislikes: int
    rating_level: int
    rating_ratio: float
    not_enough_rating: bool
    confidence: float
    roster_score: float
    rarity_score: float
    training_score: float
    execution_score: float | None
    difficulty_score: float
    data_quality: float
    metadata_coverage: float
    detail_enriched: bool
    low_reliability: bool
    requirement_sources: tuple[str, ...]
    summary_hash: str
    operator_observations: tuple[OperatorObservation, ...] = ()
    training_specified: bool = False
    availability_coverage: float = 0.0
    scoring_version: str = ""
    cost_version: str = ""
    training_cost_ap: float = 0.0
    difficulty_upper: float = 100.0
    complete: bool = False
    solution_hash: str = ""
    missing_fields: tuple[str, ...] = ()
    selected_operators: tuple[str, ...] = ()
    solutions: tuple[dict[str, Any], ...] = ()
    unused_operators: tuple[str, ...] = ()
    variable_difficulty: bool = False
    uploader_id: str = ""

    @property
    def aggregation_weight(self) -> float:
        return 1.0 if self.complete else 0.0


@dataclass(slots=True)
class StageScore:
    stage_id: str
    stage_name: str
    cat_one: str
    cat_two: str
    cat_three: str
    mode: str
    typical_score: float
    low_score: float
    confidence: float
    sample_count: int
    enriched_count: int
    detail_coverage: float
    roster_score: float
    rarity_score: float
    training_score: float
    execution_score: float
    typical_percentile: float = 0
    low_percentile: float = 0
    insufficient_samples: bool = False
    low_score_fallback: bool = False
    computed_at: int = 0
    training_coverage: float = 0.0
    availability_coverage: float = 0.0
    scoring_version: str = ""
    cost_version: str = ""
    provisional: bool = True
    support_count: int = 0
    observed_count: int = 0
    training_cost_ap: float = 0.0
    representative_homework_id: int = 0
    threshold_upper: float = 100.0
    missing_fields: tuple[str, ...] = ()
    map_context: dict[str, Any] = field(default_factory=dict)
    variable_difficulty: bool = False
    effective_support: float = 0.0
    representative_confidence: float = 0.0
    cost_components_ap: dict[str, float] = field(default_factory=dict)
    unused_operators: tuple[str, ...] = ()
    squad_cost_ap: float = 0.0


@dataclass(frozen=True, slots=True)
class RefreshResult:
    run_id: int
    status: str
    summaries: int
    eligible: int
    details_fetched: int
    stages: int
    error: str = ""


@dataclass(frozen=True, slots=True)
class SyncStatus:
    running: bool
    last_status: str | None
    phase: str
    last_started_at: int | None
    last_finished_at: int | None
    updated_at: int | None
    summaries: int
    summary_pages: int
    summary_total: int
    eligible: int
    details_processed: int
    details_total: int
    details_fetched: int
    stages: int
    error: str
    active_snapshot_id: int | None


@dataclass(frozen=True, slots=True)
class RankingPage:
    items: tuple[StageScore, ...]
    page: int
    page_count: int
    total: int


@dataclass(slots=True)
class EventScore:
    event_name: str
    typical_score: float
    low_score: float
    confidence: float
    stage_count: int
    challenge_stage_count: int
    typical_percentile: float = 0
    low_percentile: float = 0
    insufficient_stages: bool = False


@dataclass(frozen=True, slots=True)
class EventRankingPage:
    items: tuple[EventScore, ...]
    page: int
    page_count: int
    total: int


@dataclass(slots=True)
class OperatorScore:
    operator_name: str
    operator_id: str
    rarity: int
    mode: str
    appearance_rate: float
    fixed_rate: float
    weighted_homework_count: float
    stage_count: int
    with_difficulty: float
    without_difficulty: float
    difficulty_delta: float
    difficulty_correlation: float | None
    roster_score: float
    rarity_score: float
    training_score: float
    execution_score: float
    metadata_coverage: float
    data_quality: float
    confidence: float
    low_sample: bool
    typical_percentile: float = 0
    correlation_label: str = ""
    stage_id: str = ""
    training_coverage: float = 0.0
    availability_coverage: float = 0.0


@dataclass(frozen=True, slots=True)
class OperatorRankingPage:
    items: tuple[OperatorScore, ...]
    page: int
    page_count: int
    total: int
    overall_correlation: float | None = None
