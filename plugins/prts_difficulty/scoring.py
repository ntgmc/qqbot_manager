from __future__ import annotations

import math
from collections import Counter, defaultdict
from statistics import mean
from typing import Any, Iterable, Sequence

from .models import (
    MODE_CHALLENGE,
    MODE_NORMAL,
    HomeworkScore,
    HomeworkSummary,
    StageInfo,
    StageScore,
)
from .parsing import OperatorCatalog, parse_text_requirements, resolve_requirement


def percentile(values: Sequence[int], quantile: float, floor: int) -> int:
    if not values:
        return floor
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * quantile) - 1))
    return max(floor, int(ordered[index]))


def wilson_lower_bound(likes: int, votes: int, z: float = 1.96) -> float:
    if votes <= 0:
        return 0
    proportion = likes / votes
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
    votes = max(0, likes) + max(0, dislikes)
    view_evidence = min(1.0, math.log1p(max(0, views)) / math.log1p(p95_views))
    vote_evidence = min(1.0, math.log1p(votes) / math.log1p(p95_votes))
    volume = 0.65 * vote_evidence + 0.35 * view_evidence
    reputation = 0.5 + 0.5 * wilson_lower_bound(max(0, likes), votes)
    return round(100 * volume * reputation, 4)


def _level_progress(rarity: int, elite: int, level: int) -> float:
    rarity = max(0, min(6, rarity))
    elite = max(0, min(2, elite))
    level = max(1, level)
    if rarity >= 6:
        elite_one, elite_two, maximum = 50, 80, 90
    elif rarity == 5:
        elite_one, elite_two, maximum = 50, 70, 80
    elif rarity == 4:
        elite_one, elite_two, maximum = 50, 60, 70
    elif rarity == 3:
        elite_one, elite_two, maximum = 50, 0, 55
    else:
        elite_one, elite_two, maximum = 0, 0, 30

    if elite >= 2 and elite_two:
        cumulative = elite_one + elite_two + min(level, maximum)
        total = elite_one + elite_two + maximum
    elif elite >= 1 and elite_one:
        cumulative = elite_one + min(level, elite_two or maximum)
        total = elite_one + elite_two + maximum
    else:
        cumulative = min(level, elite_one or maximum)
        total = elite_one + elite_two + maximum
    return min(1.0, cumulative / max(1, total))


def training_cost(rarity: int, requirement: Any) -> float:
    level = _level_progress(rarity, requirement.elite, requirement.level)
    skill = min(1.0, max(0.0, (requirement.skill_level - 1) / 9))
    module = min(1.0, max(0.0, requirement.module / 3))
    potential = min(1.0, max(0.0, (requirement.potentiality - 1) / 5))
    return 0.55 * level + 0.30 * skill + 0.10 * module + 0.05 * potential


def execution_cost(actions: Any) -> float | None:
    if not isinstance(actions, list):
        return None
    manual_skills = 0
    retreats = 0
    timing_constraints = 0
    deploy_counts: Counter[str] = Counter()
    for action in actions:
        if not isinstance(action, dict):
            continue
        action_type = str(action.get("type", ""))
        if action_type == "Skill":
            manual_skills += 1
        if action_type == "Retreat":
            retreats += 1
        if action_type == "Deploy":
            deploy_counts[str(action.get("name", ""))] += 1
        if any(
            key in action
            for key in ("kills", "costs", "pre_delay", "timeout", "cost_changes")
        ):
            timing_constraints += 1
    repeated_deploys = sum(max(0, count - 1) for count in deploy_counts.values())
    redeploy = retreats + repeated_deploys
    return (
        0.35 * min(len(actions) / 40, 1)
        + 0.30 * min(manual_skills / 10, 1)
        + 0.20 * min(redeploy / 6, 1)
        + 0.15 * min(timing_constraints / 12, 1)
    )


def _operator_values(
    operator: dict[str, Any],
    catalog: OperatorCatalog,
    operator_text: dict[str, dict[str, int]],
    global_text: dict[str, int],
) -> tuple[float, float, bool, set[str]]:
    name = str(operator.get("name", "")).strip()
    info, known = catalog.get(name)
    requirement = resolve_requirement(
        operator,
        info.rarity,
        operator_text.get(name),
        global_text,
    )
    rarity = min(1.0, max(0.0, (info.rarity - 1) / 5))
    return rarity, training_cost(info.rarity, requirement), known, requirement.sources


def score_homework(
    summary: HomeworkSummary,
    *,
    stage: StageInfo,
    mode_mask: int,
    catalog: OperatorCatalog,
    p95_views: int,
    p95_votes: int,
    detail_content: dict[str, Any] | None = None,
) -> HomeworkScore:
    content = detail_content or summary.content
    raw_operators = content.get("opers") if isinstance(content.get("opers"), list) else []
    raw_groups = content.get("groups") if isinstance(content.get("groups"), list) else []
    names = [
        str(operator.get("name", ""))
        for operator in raw_operators
        if isinstance(operator, dict)
    ]
    for group in raw_groups:
        if not isinstance(group, dict):
            continue
        names.extend(
            str(operator.get("name", ""))
            for operator in group.get("opers", [])
            if isinstance(operator, dict)
        )
    doc = content.get("doc") if isinstance(content.get("doc"), dict) else {}
    description = f"{doc.get('title', '')}\n{doc.get('details', '')}"
    operator_text, global_text = parse_text_requirements(description, names)

    selected: list[tuple[str, float, float, bool, set[str]]] = []
    selected_names: set[str] = set()
    for operator in raw_operators:
        if not isinstance(operator, dict):
            continue
        name = str(operator.get("name", "")).strip()
        if not name or name in selected_names:
            continue
        rarity, training, known, sources = _operator_values(
            operator,
            catalog,
            operator_text,
            global_text,
        )
        selected.append((name, rarity, training, known, sources))
        selected_names.add(name)

    for group in raw_groups:
        if not isinstance(group, dict):
            continue
        candidates: list[tuple[str, float, float, bool, set[str]]] = []
        for operator in group.get("opers", []):
            if not isinstance(operator, dict):
                continue
            name = str(operator.get("name", "")).strip()
            if not name:
                continue
            rarity, training, known, sources = _operator_values(
                operator,
                catalog,
                operator_text,
                global_text,
            )
            candidates.append((name, rarity, training, known, sources))
        if not candidates:
            continue
        candidate = min(candidates, key=lambda value: 0.4 * value[1] + 0.6 * value[2])
        if candidate[0] not in selected_names:
            selected.append(candidate)
            selected_names.add(candidate[0])

    roster = min(len(selected) / 12, 1)
    rarity = mean(value[1] for value in selected) if selected else 0
    training = mean(value[2] for value in selected) if selected else 0
    known_count = sum(1 for value in selected if value[3])
    metadata_coverage = known_count / len(selected) if selected else 0
    sources = sorted({source for value in selected for source in value[4]})
    execution = execution_cost(content.get("actions"))
    if execution is None:
        difficulty = 100 * (
            0.20 / 0.80 * roster
            + 0.25 / 0.80 * rarity
            + 0.35 / 0.80 * training
        )
    else:
        difficulty = 100 * (
            0.20 * roster
            + 0.25 * rarity
            + 0.35 * training
            + 0.20 * execution
        )
    confidence = confidence_score(
        views=summary.views,
        likes=summary.likes,
        dislikes=summary.dislikes,
        p95_views=p95_views,
        p95_votes=p95_votes,
    )
    data_quality = (metadata_coverage + (1 if execution is not None else 0.8)) / 2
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
        confidence=confidence,
        roster_score=round(100 * roster, 4),
        rarity_score=round(100 * rarity, 4),
        training_score=round(100 * training, 4),
        execution_score=None if execution is None else round(100 * execution, 4),
        difficulty_score=round(difficulty, 4),
        data_quality=round(data_quality, 4),
        metadata_coverage=round(metadata_coverage, 4),
        detail_enriched=execution is not None,
        low_reliability=confidence < 30 or data_quality < 0.8,
        requirement_sources=tuple(sources),
        summary_hash=summary.summary_hash,
    )


def weighted_quantile(
    values: Iterable[tuple[float, float]],
    quantile: float,
) -> float:
    ordered = sorted(
        ((value, max(0.0, weight)) for value, weight in values if weight > 0),
        key=lambda item: item[0],
    )
    if not ordered:
        return 0
    total = sum(weight for _, weight in ordered)
    threshold = total * quantile
    cumulative = 0.0
    for value, weight in ordered:
        cumulative += weight
        if cumulative >= threshold:
            return value
    return ordered[-1][0]


def _aggregate_component(scores: Sequence[HomeworkScore], attribute: str) -> float:
    values: list[tuple[float, float]] = []
    unweighted: list[tuple[float, float]] = []
    for score in scores:
        value = getattr(score, attribute)
        if value is None:
            continue
        unweighted.append((float(value), 1))
        values.append((float(value), score.aggregation_weight))
    return weighted_quantile(values or unweighted, 0.5)


def aggregate_stage_scores(
    scores: Sequence[HomeworkScore],
    stages: dict[str, StageInfo],
    *,
    computed_at: int,
) -> list[StageScore]:
    grouped: dict[tuple[str, str], list[HomeworkScore]] = defaultdict(list)
    for score in scores:
        if score.mode_mask & MODE_NORMAL:
            grouped[(score.stage_id, "普通")].append(score)
        if score.mode_mask & MODE_CHALLENGE:
            grouped[(score.stage_id, "突袭")].append(score)

    results: list[StageScore] = []
    for (stage_id, mode), members in grouped.items():
        weighted = [
            (member.difficulty_score, member.aggregation_weight)
            for member in members
            if member.aggregation_weight > 0
        ]
        fallback_weighted = [
            (member.difficulty_score, 1.0) for member in members
        ]
        typical = weighted_quantile(weighted or fallback_weighted, 0.5)
        reliable = [
            member
            for member in members
            if member.confidence >= 30 and member.data_quality >= 0.8
        ]
        low_fallback = len(reliable) < 3
        low_members = reliable if len(reliable) >= 3 else members
        low_values = [
                (member.difficulty_score, member.aggregation_weight)
                for member in low_members
                if member.aggregation_weight > 0
            ]
        if not low_values:
            low_values = [(member.difficulty_score, 1.0) for member in low_members]
        low = weighted_quantile(low_values, 0.25)
        weights = [member.aggregation_weight for member in members if member.aggregation_weight > 0]
        weight_sum = sum(weights)
        effective = weight_sum * weight_sum / sum(weight * weight for weight in weights) if weights else 0
        confidence = 100 * (1 - math.exp(-weight_sum / 3)) * min(1.0, effective / 5)
        enriched = sum(member.detail_enriched for member in members)
        stage = stages[stage_id]
        results.append(
            StageScore(
                stage_id=stage.stage_id,
                stage_name=stage.name,
                cat_one=stage.cat_one,
                cat_two=stage.cat_two,
                cat_three=stage.cat_three,
                mode=mode,
                typical_score=round(typical, 4),
                low_score=round(low, 4),
                confidence=round(confidence, 4),
                sample_count=len(members),
                enriched_count=enriched,
                detail_coverage=round(enriched / len(members), 4),
                roster_score=round(_aggregate_component(members, "roster_score"), 4),
                rarity_score=round(_aggregate_component(members, "rarity_score"), 4),
                training_score=round(_aggregate_component(members, "training_score"), 4),
                execution_score=round(_aggregate_component(members, "execution_score"), 4),
                insufficient_samples=len(members) < 3,
                low_score_fallback=low_fallback,
                computed_at=computed_at,
            )
        )

    for mode in ("普通", "突袭"):
        mode_scores = [score for score in results if score.mode == mode]
        for attribute, target in (
            ("typical_score", "typical_percentile"),
            ("low_score", "low_percentile"),
        ):
            ordered = sorted(mode_scores, key=lambda score: getattr(score, attribute))
            denominator = max(1, len(ordered) - 1)
            for index, score in enumerate(ordered):
                setattr(score, target, round(100 * index / denominator, 2))
    return results


def difficulty_label(score: float) -> str:
    if score < 20:
        return "很容易"
    if score < 40:
        return "容易"
    if score < 60:
        return "中等"
    if score < 80:
        return "困难"
    return "很困难"
