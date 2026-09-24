from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from statistics import mean
from typing import Any, Iterable, Sequence

from .costs import (
    ACTION_REFERENCE,
    BURST_REFERENCE,
    COST_REFERENCE_AP,
    SCARCITY_REFERENCE,
    CostCatalog,
    TrainingEstimate,
    normalize_cost,
)
from .models import (
    MODE_CHALLENGE,
    MODE_NORMAL,
    SCORING_VERSION,
    HomeworkScore,
    HomeworkSummary,
    OperatorInfo,
    OperatorObservation,
    OperatorScore,
    Requirement,
    StageInfo,
    StageScore,
)
from .parsing import (
    OperatorCatalog,
    normalize_text,
    parse_text_requirements,
    resolve_requirement,
)


MAX_ASSIGNMENTS = 20_000
ACTION_TYPES = {
    "部署": "Deploy",
    "技能": "Skill",
    "撤退": "Retreat",
    "二倍速": "SpeedUp",
    "子弹时间": "BulletTime",
    "技能用法": "SkillUsage",
    "打印": "Output",
    "摆完挂机": "SkillDaemon",
    "移动镜头": "MoveCamera",
    "重置全局计时器": "ResetStopwatch",
}


def _finite_float(value: Any, default: float | None = None) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return result if math.isfinite(result) else default


def percentile(values: Sequence[int], quantile: float, floor: int) -> int:
    if not values:
        return floor
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * quantile) - 1))
    return max(floor, ordered[index])


def wilson_lower_bound(likes: int, votes: int, z: float = 1.96) -> float:
    if votes <= 0:
        return 0
    proportion = min(votes, max(0, likes)) / votes
    denominator = 1 + z * z / votes
    centre = proportion + z * z / (2 * votes)
    margin = z * math.sqrt(
        proportion * (1 - proportion) / votes + z * z / (4 * votes * votes)
    )
    return max(0, (centre - margin) / denominator)


def confidence_score(
    *,
    views: int,
    likes: int,
    dislikes: int,
    p95_views: int,
    p95_votes: int,
) -> float:
    """Publication evidence, not a difficulty weight or a success probability."""
    votes = max(0, likes) + max(0, dislikes)
    view_evidence = min(1.0, math.log1p(max(0, views)) / math.log1p(max(1, p95_views)))
    vote_evidence = min(1.0, math.log1p(votes) / math.log1p(max(1, p95_votes)))
    return (
        100
        * (0.65 * vote_evidence + 0.35 * view_evidence)
        * (0.5 + 0.5 * wilson_lower_bound(likes, votes))
    )


def acquisition_cost(
    info: OperatorInfo,
    *,
    scored_on: date | None = None,
) -> float | None:
    rate = _finite_float(info.own_rate)
    return 1 - rate if rate is not None and 0 <= rate <= 1 else None


def training_cost(
    info: OperatorInfo,
    requirement: Requirement,
    *,
    skill_index: int | None = None,
    costs: CostCatalog | None = None,
) -> float | None:
    if costs is None:
        return None
    estimate = costs.estimate(info, requirement, skill_index)
    return normalize_cost(estimate.ap, COST_REFERENCE_AP) if estimate.complete else None


def _action_type(action: dict[str, Any]) -> str:
    raw = str(action.get("type", "Deploy"))
    return ACTION_TYPES.get(raw, raw)


def execution_estimate(
    actions: Any,
    operators: Sequence[dict[str, Any]] = (),
) -> tuple[float, set[str]]:
    if not isinstance(actions, list) or not actions:
        return 0.0, {"动作详情"}
    missing: set[str] = set()
    total = burst = peak = 0
    previous_anchor: tuple[float, ...] | None = None
    stopwatch = False
    auto_by_name: dict[str, int] = {}
    for operator in operators:
        usage = _finite_float(operator.get("skill_usage", 0))
        if usage == 2:
            count = _finite_float(operator.get("skill_times", 1))
            if count is not None and count >= 0 and count.is_integer():
                auto_by_name[str(operator.get("name", ""))] = int(count)
    for action in actions:
        if not isinstance(action, dict):
            missing.add("动作格式")
            continue
        kind = _action_type(action)
        values = [
            _finite_float(action.get(key, 0))
            for key in (
                "kills",
                "costs",
                "cost_changes",
                "elapsed_time",
            )
        ]
        if any(value is None for value in values):
            missing.add("动作条件")
        anchor = tuple(value or 0.0 for value in values)
        pre, post = (
            _finite_float(action.get(key, 0)) for key in ("pre_delay", "post_delay")
        )
        if pre is None or post is None or min(pre, post) < 0:
            missing.add("动作延时")
        if (pre or 0) > 0 or (any(anchor) and anchor != previous_anchor):
            burst = 0
        if any(anchor):
            previous_anchor = anchor
        if anchor[-1] and not stopwatch:
            missing.add("全局计时器")
        if kind in {
            "Deploy",
            "Retreat",
            "Skill",
            "BulletTime",
            "SpeedUp",
            "MoveCamera",
        }:
            total += 1
            burst += 1
            peak = max(peak, burst)
            if kind == "Deploy":
                total += auto_by_name.pop(str(action.get("name", "")), 0)
        elif kind == "ResetStopwatch":
            stopwatch = True
            previous_anchor = None
            burst = 0
        elif kind not in {"Output", "SkillDaemon", "SkillUsage"}:
            missing.add("未识别动作")
        if (post or 0) > 0:
            burst = 0
    if not total:
        missing.add("有效操作")
    # B is a sequence-cluster proxy, never measured actions per second.
    return max(
        normalize_cost(total, ACTION_REFERENCE), normalize_cost(peak, BURST_REFERENCE)
    ), missing


def execution_cost(actions: Any) -> float | None:
    score, missing = execution_estimate(actions)
    return None if missing else score


@dataclass(frozen=True)
class _OperatorCost:
    name: str
    info: OperatorInfo
    raw: dict[str, Any]
    training: TrainingEstimate
    acquisition: float | None
    known: bool
    sources: set[str]
    missing: tuple[str, ...]


def _operator_values(
    raw: dict[str, Any],
    catalog: OperatorCatalog,
    operator_text: dict[str, dict[str, int]],
    global_text: dict[str, int],
    costs: CostCatalog | None,
) -> _OperatorCost:
    name = str(raw.get("name", "")).strip()
    info, known = catalog.get(name)
    requirement = resolve_requirement(
        raw, info.rarity, operator_text.get(name), global_text
    )
    skill = _finite_float(raw.get("skill", 0), 0.0) or 0.0
    skill_index = int(skill) if skill.is_integer() and 1 <= skill <= 3 else None
    estimate = (
        costs.estimate(info, requirement, skill_index)
        if costs
        else TrainingEstimate(
            0.0,
            ("养成成本数据",),
        )
    )
    missing = set(estimate.missing)
    if requirement.potentiality > 1:
        missing.add("潜能获取条件")
    if not known:
        missing.add("干员元数据")
    acquisition = acquisition_cost(info)
    return _OperatorCost(
        name,
        info,
        raw,
        estimate,
        acquisition,
        known,
        requirement.sources,
        tuple(sorted(missing)),
    )


def _operator_observation_items(value: Any) -> tuple[OperatorObservation, ...]:
    if isinstance(value, OperatorObservation):
        return (value,)
    if isinstance(value, dict):
        value = (value,)
    result: list[OperatorObservation] = []
    try:
        for item in value or ():
            if isinstance(item, OperatorObservation):
                result.append(item)
            elif isinstance(item, dict):
                try:
                    result.append(OperatorObservation(**item))
                except (TypeError, ValueError):
                    continue
    except TypeError:
        return ()
    return tuple(result)


def _is_public_operator_observation(observation: OperatorObservation) -> bool:
    return (
        observation.known
        and 1 <= observation.rarity <= 6
        and observation.source_type == "prts_homework"
        and not observation.operator_id.startswith(("token_", "trap_"))
    )


def extract_operator_observations(
    content: dict[str, Any],
    catalog: OperatorCatalog,
    *,
    scored_on: date | None = None,
    costs: CostCatalog | None = None,
) -> tuple[OperatorObservation, ...]:
    fixed = [row for row in content.get("opers", []) if isinstance(row, dict)]
    groups = [row for row in content.get("groups", []) if isinstance(row, dict)]
    raw = fixed + [
        row
        for group in groups
        for row in group.get("opers", [])
        if isinstance(row, dict)
    ]
    doc = content.get("doc") if isinstance(content.get("doc"), dict) else {}
    text, global_text = parse_text_requirements(
        f"{doc.get('title', '')}\n{doc.get('details', '')}",
        [str(row.get("name", "")) for row in raw],
    )
    observations: dict[str, OperatorObservation] = {}

    def add(row: dict[str, Any], weight: float, is_fixed: bool) -> None:
        value = _operator_values(row, catalog, text, global_text, costs)
        if not value.name:
            return
        previous = observations.get(value.name)
        observations[value.name] = OperatorObservation(
            name=value.name,
            operator_id=value.info.operator_id,
            rarity=value.info.rarity,
            occurrence_weight=min(
                1, weight + (previous.occurrence_weight if previous else 0)
            ),
            fixed=is_fixed or bool(previous and previous.fixed),
            known=value.known,
            rarity_score=max(
                100 * (value.acquisition or 0), previous.rarity_score if previous else 0
            ),
            training_score=max(
                100 * normalize_cost(value.training.ap, COST_REFERENCE_AP),
                previous.training_score if previous else 0,
            ),
            training_specified=value.training.complete
            or bool(previous and previous.training_specified),
            availability_known=value.acquisition is not None,
        )

    fixed_names: set[str] = set()
    for row in fixed:
        name = str(row.get("name", "")).strip()
        if name not in fixed_names:
            add(row, 1, True)
            fixed_names.add(name)
    for group in groups:
        candidates = {
            str(row.get("name", "")).strip(): row
            for row in group.get("opers", [])
            if isinstance(row, dict)
            and str(row.get("name", "")).strip() not in fixed_names
        }
        candidates.pop("", None)
        for row in candidates.values():
            add(row, 1 / len(candidates), False)
    return tuple(observations[name] for name in sorted(observations))


def _solution_hash(content: dict[str, Any]) -> str:
    groups = content.get("groups", [])
    aliases = {
        str(group.get("name", "")): f"group:{index}"
        for index, group in enumerate(groups)
    }

    def roster(rows: list[dict[str, Any]]) -> list[tuple[str, str]]:
        return sorted(
            (str(row.get("name", "")), str(row.get("skill", 0))) for row in rows
        )

    # Prose, requirements and timing tweaks do not make a copied strategy independent.
    raw_actions = content.get("actions")
    actions = [
        (
            _action_type(row),
            aliases.get(str(row.get("name", "")), str(row.get("name", ""))),
            row.get("location"),
            row.get("direction"),
        )
        for row in (raw_actions if isinstance(raw_actions, list) else [])
        if isinstance(row, dict) and _action_type(row) != "Output"
    ]
    payload = (
        roster(content.get("opers", [])),
        [roster(group["opers"]) for group in groups],
        actions,
    )
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def score_homework(
    summary: HomeworkSummary,
    *,
    stage: StageInfo,
    mode_mask: int,
    catalog: OperatorCatalog,
    p95_views: int,
    p95_votes: int,
    detail_content: dict[str, Any] | None = None,
    scored_on: date | None = None,
    costs: CostCatalog | None = None,
) -> HomeworkScore:
    content = {**summary.content, **(detail_content or {})}
    missing: set[str] = set()
    fixed, groups = content.get("opers", []), content.get("groups", [])
    if not isinstance(fixed, list) or not all(isinstance(row, dict) for row in fixed):
        fixed = []
        missing.add("固定阵容格式")
    if not isinstance(groups, list) or not all(
        isinstance(group, dict)
        and isinstance(group.get("opers"), list)
        and all(isinstance(row, dict) for row in group["opers"])
        for group in groups
    ):
        groups = []
        missing.add("替代组格式")
    content = {**content, "opers": fixed, "groups": groups}
    all_raw = fixed + [row for group in groups for row in group["opers"]]
    doc = content.get("doc") if isinstance(content.get("doc"), dict) else {}
    description = f"{doc.get('title', '')}\n{doc.get('details', '')}"
    if any(
        word in description for word in ("助战", "借一", "借用", "预置", "支援干员")
    ):
        missing.add("助战或预置干员条件")
    text, global_text = parse_text_requirements(
        description, [str(row.get("name", "")) for row in all_raw]
    )
    slots = [
        [_operator_values(row, catalog, text, global_text, costs)] for row in fixed
    ]
    slots += [
        [
            _operator_values(row, catalog, text, global_text, costs)
            for row in group["opers"]
        ]
        for group in groups
    ]
    if not slots or any(not slot for slot in slots):
        missing.add("可行阵容")
    if len(slots) > 12:
        missing.add("编队位置数量")
    group_names = [str(group.get("name", "")).strip() for group in groups]
    fixed_names = {str(row.get("name", "")).strip() for row in fixed}
    if len(set(group_names)) != len(group_names) or any(
        not name or name in fixed_names for name in group_names
    ):
        missing.add("替代组名称")
    solutions: list[dict[str, Any]] = []
    visited = 0
    truncated = False

    def visit(index: int, selected: list[_OperatorCost], used: set[str]) -> None:
        nonlocal visited, truncated
        if visited >= MAX_ASSIGNMENTS:
            truncated = True
            return
        visited += 1
        if index != len(slots):
            for value in sorted(slots[index], key=lambda item: item.name):
                if value.name and value.name not in used:
                    visit(index + 1, selected + [value], used | {value.name})
            return
        names = tuple(value.name for value in selected)
        aliases = dict(zip(group_names, names[len(fixed) :]))
        actions = content.get("actions")
        if isinstance(actions, list):
            actions = [
                {
                    **row,
                    "name": aliases.get(str(row.get("name", "")), row.get("name", "")),
                }
                if isinstance(row, dict)
                else row
                for row in actions
            ]
        execution, gaps = execution_estimate(actions, [value.raw for value in selected])
        gaps |= missing | {gap for value in selected for gap in value.missing}
        if isinstance(actions, list):
            for action in actions:
                if (
                    isinstance(action, dict)
                    and _action_type(action) == "Deploy"
                    and str(action.get("name", "")) not in used
                ):
                    gaps.add("部署对象")
        cost = sum(value.training.ap for value in selected)
        scarcity = [
            value.acquisition for value in selected if value.acquisition is not None
        ]
        acquisition = max(
            normalize_cost(sum(scarcity), SCARCITY_REFERENCE), max(scarcity, default=0)
        )
        training = normalize_cost(cost, COST_REFERENCE_AP)
        score = 100 * max(training, acquisition, execution)
        solutions.append(
            {
                "operators": names,
                "cost_ap": round(cost, 4),
                "training": round(100 * training, 4),
                "acquisition": round(100 * acquisition, 4),
                "execution": round(100 * execution, 4),
                "score": round(score, 4),
                "complete": not gaps,
                "missing": sorted(gaps),
                "metadata_coverage": sum(value.known for value in selected)
                / len(selected),
                "availability_coverage": len(scarcity) / len(selected),
                "training_coverage": sum(value.training.complete for value in selected)
                / len(selected),
                "sources": sorted(
                    {source for value in selected for source in value.sources}
                ),
            }
        )

    if slots and all(slots) and len(slots) <= 12:
        visit(0, [], set())
    if not solutions:
        missing.add("可行阵容")
        solutions = [
            {
                "operators": (),
                "cost_ap": 0.0,
                "training": 0.0,
                "acquisition": 0.0,
                "execution": 0.0,
                "score": 0.0,
                "complete": False,
                "missing": sorted(missing),
                "metadata_coverage": 0.0,
                "availability_coverage": 0.0,
                "training_coverage": 0.0,
                "sources": [],
            }
        ]
    if truncated:
        for solution in solutions:
            solution["complete"] = False
            solution["score"] = 0.0
            solution["missing"] = sorted(set(solution["missing"]) | {"阵容搜索未完成"})
    solutions.sort(
        key=lambda item: (
            not item["complete"],
            item["score"],
            item["cost_ap"],
            item["operators"],
        )
    )
    chosen = solutions[0]
    routes = [chosen]
    eligible = [item for item in solutions if item["complete"]] or solutions
    for axis in ("training", "acquisition", "execution"):
        candidate = min(
            eligible, key=lambda item: (item[axis], item["score"], item["operators"])
        )
        if candidate not in routes:
            routes.append(candidate)
    evidence = confidence_score(
        views=summary.views,
        likes=summary.likes,
        dislikes=summary.dislikes,
        p95_views=p95_views,
        p95_votes=p95_votes,
    )
    complete = bool(chosen["complete"])
    return HomeworkScore(
        homework_id=summary.homework_id,
        stage_id=stage.stage_id,
        mode_mask=mode_mask,
        upload_time=summary.upload_time,
        uploader=summary.uploader,
        views=summary.views,
        likes=summary.likes,
        dislikes=summary.dislikes,
        rating_level=summary.rating_level,
        rating_ratio=summary.rating_ratio,
        not_enough_rating=summary.not_enough_rating,
        confidence=evidence,
        roster_score=0.0,
        rarity_score=chosen["acquisition"],
        training_score=chosen["training"],
        execution_score=chosen["execution"]
        if isinstance(content.get("actions"), list)
        else None,
        difficulty_score=chosen["score"],
        data_quality=1.0 if complete else 0.0,
        metadata_coverage=chosen["metadata_coverage"],
        detail_enriched=isinstance(content.get("actions"), list),
        low_reliability=not complete,
        requirement_sources=tuple(chosen["sources"]),
        summary_hash=summary.summary_hash,
        operator_observations=extract_operator_observations(
            content, catalog, costs=costs
        ),
        training_specified=chosen["training_coverage"] == 1.0,
        availability_coverage=chosen["availability_coverage"],
        scoring_version=SCORING_VERSION,
        cost_version=costs.version if costs else "",
        training_cost_ap=chosen["cost_ap"],
        difficulty_upper=chosen["score"] if complete else 100.0,
        complete=complete,
        solution_hash=_solution_hash(content),
        missing_fields=tuple(chosen["missing"]),
        selected_operators=tuple(chosen["operators"]),
        solutions=tuple(routes),
    )


def weighted_quantile(values: Iterable[tuple[float, float]], quantile: float) -> float:
    ordered = sorted((value, weight) for value, weight in values if weight > 0)
    if not ordered:
        return 0.0
    threshold = sum(weight for _, weight in ordered) * quantile
    cumulative = 0.0
    for value, weight in ordered:
        cumulative += weight
        if cumulative >= threshold:
            return value
    return ordered[-1][0]


def independent_representatives(scores: Sequence[HomeworkScore]) -> list[HomeworkScore]:
    """Find the cheapest independent pair without transitive copy-bridge merging."""
    ordered = sorted(
        scores,
        key=lambda row: (not row.complete, row.difficulty_score, row.homework_id),
    )
    complete = [row for row in ordered if row.complete]

    def key(row: HomeworkScore) -> tuple[str, str]:
        return normalize_text(
            row.uploader
        ) or "unknown", row.solution_hash or row.summary_hash

    def independent(left: HomeworkScore, right: HomeworkScore) -> bool:
        a, b = key(left), key(right)
        return a[0] != b[0] and a[1] != b[1]

    selected: list[HomeworkScore] = []
    for index, row in enumerate(complete):
        previous = next(
            (other for other in complete[:index] if independent(other, row)), None
        )
        if previous is not None:
            selected = [previous, row]
            break
    if not selected and ordered:
        selected = [ordered[0]]
    for row in ordered:
        if all(independent(row, other) for other in selected):
            selected.append(row)
    return selected


def assign_percentiles(rows: Sequence[Any], attribute: str, target: str) -> None:
    eligible = [row for row in rows if not getattr(row, "provisional", False)]
    values = sorted({getattr(row, attribute) for row in eligible})
    ranks = {
        value: 100 * index / max(1, len(values) - 1)
        for index, value in enumerate(values)
    }
    for row in rows:
        setattr(row, target, round(ranks.get(getattr(row, attribute), 0.0), 2))


def aggregate_stage_scores(
    scores: Sequence[HomeworkScore],
    stages: dict[str, StageInfo],
    *,
    computed_at: int,
) -> list[StageScore]:
    grouped: dict[tuple[str, str], list[HomeworkScore]] = defaultdict(list)
    if len({score.cost_version for score in scores}) > 1:
        raise ValueError("不能聚合不同成本版本的作业")
    for score in scores:
        for bit, mode in ((MODE_NORMAL, "普通"), (MODE_CHALLENGE, "突袭")):
            if score.mode_mask & bit:
                grouped[(score.stage_id, mode)].append(score)
    results: list[StageScore] = []
    for (stage_id, mode), members in grouped.items():
        representatives = independent_representatives(members)
        supported = [row for row in representatives if row.complete]
        provisional = len(supported) < 2
        chosen = (
            (supported[1] if len(supported) >= 2 else supported[0])
            if supported
            else representatives[0]
        )
        low = min(
            (row for row in members if row.complete),
            key=lambda row: row.difficulty_score,
            default=representatives[0],
        )
        stage = stages[stage_id]
        enriched = sum(row.detail_enriched for row in members)
        results.append(
            StageScore(
                stage_id=stage.stage_id,
                stage_name=stage.name,
                cat_one=stage.cat_one,
                cat_two=stage.cat_two,
                cat_three=stage.cat_three,
                mode=mode,
                typical_score=chosen.difficulty_score,
                low_score=low.difficulty_score,
                confidence=round(100 * (1 - math.exp(-len(supported) / 3)), 4),
                sample_count=len(members),
                enriched_count=enriched,
                detail_coverage=enriched / len(members),
                roster_score=0.0,
                rarity_score=chosen.rarity_score,
                training_score=chosen.training_score,
                execution_score=chosen.execution_score or 0.0,
                insufficient_samples=provisional,
                low_score_fallback=not supported,
                computed_at=computed_at,
                training_coverage=sum(row.training_specified for row in members)
                / len(members),
                availability_coverage=mean(
                    row.availability_coverage for row in members
                ),
                scoring_version=SCORING_VERSION,
                cost_version=chosen.cost_version,
                provisional=provisional,
                support_count=len(supported),
                observed_count=len(representatives),
                training_cost_ap=chosen.training_cost_ap,
                representative_homework_id=chosen.homework_id,
                threshold_upper=100.0 if provisional else chosen.difficulty_score,
                missing_fields=chosen.missing_fields,
            )
        )
    assign_percentiles(results, "typical_score", "typical_percentile")
    assign_percentiles(results, "low_score", "low_percentile")
    return results


def _spearman_correlation(values: Sequence[tuple[float, float]]) -> float | None:
    if len(values) < 3:
        return None

    def ranks(items: Sequence[float]) -> list[float]:
        ordered = sorted(enumerate(items), key=lambda item: item[1])
        result = [0.0] * len(items)
        index = 0
        while index < len(ordered):
            end = index + 1
            while end < len(ordered) and ordered[end][1] == ordered[index][1]:
                end += 1
            for position in range(index, end):
                result[ordered[position][0]] = (index + end - 1) / 2 + 1
            index = end
        return result

    x, y = ranks([item[0] for item in values]), ranks([item[1] for item in values])
    mx, my = mean(x), mean(y)
    vx, vy = sum((v - mx) ** 2 for v in x), sum((v - my) ** 2 for v in y)
    if vx <= 0 or vy <= 0:
        return None
    return round(sum((a - mx) * (b - my) for a, b in zip(x, y)) / math.sqrt(vx * vy), 4)


def aggregate_operator_scores(
    scores: Sequence[HomeworkScore],
    stages: dict[str, StageInfo],
    *,
    mode: str = "综合",
    category: str | None = None,
    stage_id: str | None = None,
) -> list[OperatorScore]:
    factors = {
        "普通": ((MODE_NORMAL, 1.0),),
        "突袭": ((MODE_CHALLENGE, 1.0),),
        "综合": ((MODE_NORMAL, 1.0), (MODE_CHALLENGE, 0.5)),
    }.get(mode, ())
    observations: dict[str, list[tuple[HomeworkScore, OperatorObservation, float]]] = (
        defaultdict(list)
    )
    population: list[tuple[HomeworkScore, float]] = []
    for score in scores:
        stage = stages.get(score.stage_id)
        if (
            _finite_float(score.confidence) is None
            or _finite_float(score.difficulty_score) is None
        ):
            continue
        if stage is None or (stage_id and score.stage_id != stage_id):
            continue
        if category and normalize_text(category) not in {
            normalize_text(stage.cat_one),
            normalize_text(stage.cat_two),
            normalize_text(stage.cat_three),
        }:
            continue
        weight = sum(factor for bit, factor in factors if score.mode_mask & bit)
        if weight <= 0:
            continue
        population.append((score, weight))
        for observation in _operator_observation_items(score.operator_observations):
            if (
                _is_public_operator_observation(observation)
                and observation.name.strip()
            ):
                occurrence = min(
                    1.0, max(0.0, _finite_float(observation.occurrence_weight, 0) or 0)
                )
                if occurrence:
                    observations[observation.name].append(
                        (score, observation, weight * occurrence)
                    )
    total = sum(weight for _, weight in population)
    if not total:
        return []
    known_population = [
        (score, weight) for score, weight in population if score.complete
    ]
    known_total = sum(weight for _, weight in known_population)
    overall = (
        sum(score.difficulty_score * weight for score, weight in known_population)
        / known_total
        if known_total
        else 0
    )
    variance = (
        sum(
            weight * (score.difficulty_score - overall) ** 2
            for score, weight in known_population
        )
        / known_total
        if known_total
        else 0
    )
    results: list[OperatorScore] = []
    for name, rows in observations.items():
        presence = sum(weight for _, _, weight in rows)
        fixed = sum(weight for _, obs, weight in rows if obs.fixed)
        known_rows = [
            (score, obs, weight) for score, obs, weight in rows if score.complete
        ]
        known_presence = sum(weight for _, _, weight in known_rows)
        with_difficulty = (
            sum(score.difficulty_score * weight for score, _, weight in known_rows)
            / known_presence
            if known_presence
            else 0
        )
        absent = max(0.0, known_total - known_presence)
        without = (
            (overall * known_total - with_difficulty * known_presence) / absent
            if absent
            else with_difficulty
        )
        ids = {score.homework_id for score, _, _ in known_rows}
        stage_ids = {score.stage_id for score, _, _ in rows}
        training_rows = [
            (obs.training_score, weight)
            for _, obs, weight in rows
            if obs.training_specified
        ]
        execution_rows = [
            (score.execution_score, weight)
            for score, _, weight in known_rows
            if score.execution_score is not None
        ]
        known = sum(weight for _, obs, weight in rows if obs.known) / presence
        availability = (
            sum(weight for _, obs, weight in rows if obs.availability_known) / presence
        )
        detail = (
            sum(
                weight * (1.0 if score.detail_enriched else 0.8)
                for score, _, weight in rows
            )
            / presence
        )
        quality = 0.35 * known + 0.30 * availability + 0.35 * detail
        mean_x = known_presence / known_total if known_total else 0
        mean_x2 = (
            sum(weight * obs.occurrence_weight for _, obs, weight in known_rows)
            / known_total
            if known_total
            else 0
        )
        variance_x = max(0.0, mean_x2 - mean_x**2)
        correlation = None
        low_sample = len(ids) < 5 or absent <= 0
        if not low_sample and variance > 0 and variance_x > 0:
            correlation = round(
                (with_difficulty - overall) * mean_x / math.sqrt(variance * variance_x),
                4,
            )
        label = (
            "样本不足"
            if low_sample
            else (
                "正相关"
                if correlation is not None and correlation >= 0.1
                else "负相关"
                if correlation is not None and correlation <= -0.1
                else "无明显相关"
            )
        )
        effective = presence**2 / sum(weight**2 for _, _, weight in rows)

        def average(items: list[tuple[float, float]]) -> float:
            return (
                round(sum(v * w for v, w in items) / sum(w for _, w in items), 4)
                if items
                else 0.0
            )

        first = rows[0][1]
        results.append(
            OperatorScore(
                operator_name=name,
                operator_id=first.operator_id,
                rarity=first.rarity,
                mode=mode,
                appearance_rate=round(100 * presence / total, 4),
                fixed_rate=round(100 * fixed / total, 4),
                weighted_homework_count=round(presence, 4),
                stage_count=len(stage_ids),
                with_difficulty=round(with_difficulty, 4),
                without_difficulty=round(without, 4),
                difficulty_delta=round(with_difficulty - without, 4),
                difficulty_correlation=correlation,
                roster_score=0.0,
                rarity_score=average([(obs.rarity_score, w) for _, obs, w in rows]),
                training_score=average(training_rows),
                execution_score=average(execution_rows),
                metadata_coverage=round(known, 4),
                data_quality=round(quality, 4),
                confidence=round(
                    100
                    * (1 - math.exp(-presence / 3))
                    * min(1, effective / 5)
                    * quality,
                    4,
                ),
                low_sample=low_sample,
                correlation_label=label,
                stage_id=stage_id or "",
                training_coverage=round(sum(w for _, w in training_rows) / presence, 4),
                availability_coverage=round(availability, 4),
            )
        )
    assign_percentiles(results, "appearance_rate", "typical_percentile")
    return results


def difficulty_label(score: float) -> str:
    for threshold, label in (
        (15, "很容易"),
        (30, "容易"),
        (45, "中等"),
        (55, "较难"),
        (65, "困难"),
        (75, "很困难"),
    ):
        if score < threshold:
            return label
    return "极难"
