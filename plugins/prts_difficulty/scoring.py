from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from statistics import mean
from typing import Any, Iterable, Sequence

from .models import (
    MODE_CHALLENGE,
    MODE_NORMAL,
    HomeworkScore,
    HomeworkSummary,
    OperatorObservation,
    OperatorInfo,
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


def rarity_cost(rarity: int) -> float:
    normalized = min(1.0, max(0.0, (rarity - 3) / 3))
    return normalized * normalized


def roster_power(rarity: int) -> float:
    return {
        4: 0.15,
        5: 0.45,
        6: 1.0,
    }.get(rarity, 0.0)


def roster_strength(values: Sequence[float]) -> float:
    equivalent = sum(max(0.0, value) for value in values)
    operator_count = len(values)
    return min(
        1.0,
        0.85 * (1 - math.exp(-equivalent / 4))
        + 0.15 * min(operator_count / 12, 1),
    )


def acquisition_cost(info: OperatorInfo, *, scored_on: date | None = None) -> float:
    if info.own_rate is None:
        scarcity = rarity_cost(info.rarity)
    else:
        own_rate = min(0.90, max(0.05, info.own_rate))
        scarcity = math.log(0.90 / own_rate) / math.log(18)
    approach = info.obtain_approach
    channel = 1.0 if "限定" in approach else 0.1 if "赠送" in approach else 0.0
    recency = 0.0
    if info.release_date:
        try:
            released = date.fromisoformat(info.release_date)
            age_days = max(0, ((scored_on or date.today()) - released).days)
            recency = 2 ** (-age_days / 365)
        except ValueError:
            pass
    return min(1.0, max(0.0, 0.70 * scarcity + 0.20 * channel + 0.10 * recency))


def training_cost(
    info: OperatorInfo,
    requirement: Requirement,
    *,
    skill_index: int | None = None,
) -> float | None:
    fields = requirement.specified_fields
    components: list[tuple[float, float]] = []
    if "elite" in fields or "level" in fields:
        if "elite" not in fields:
            promotion = 0.5 * min(1.0, max(0.0, requirement.level / 90))
        elif requirement.elite >= 2:
            elite_scarcity = (
                1 - info.elite2_rate
                if info.elite2_rate is not None
                else 0.65
            )
            level_effort = 0.60 + 0.40 * min(
                1.0,
                max(0.0, requirement.level / 90),
            )
            promotion = 0.65 * elite_scarcity + 0.35 * level_effort
        elif requirement.elite == 1:
            promotion = 0.30 + 0.25 * min(
                1.0,
                max(0.0, requirement.level / 80),
            )
        else:
            promotion = 0.15 * min(1.0, max(0.0, requirement.level / 50))
        components.append((0.45, promotion))

    if "skill_level" in fields:
        if requirement.skill_level <= 7:
            skill = 0.20 * min(1.0, max(0.0, requirement.skill_level / 7))
        else:
            target = min(3, max(1, requirement.skill_level - 7))
            rates = info.skill_mastery_rates
            if rates:
                if skill_index is not None and 1 <= skill_index <= len(rates):
                    mastery_rate = rates[skill_index - 1][target - 1]
                else:
                    mastery_rate = max(rate[target - 1] for rate in rates)
                skill = 1 - mastery_rate
            else:
                skill = (0.45, 0.70, 1.0)[target - 1]
        components.append((0.35, skill))

    if "module" in fields and requirement.module > 0:
        target = min(3, max(1, requirement.module))
        module = (
            1 - info.module_rank_rates[target - 1]
            if info.module_rank_rates is not None
            else (0.40, 0.70, 1.0)[target - 1]
        )
        components.append((0.15, module))

    if "potentiality" in fields and requirement.potentiality > 1:
        potential = min(1.0, max(0.0, (requirement.potentiality - 1) / 5))
        components.append((0.05, potential))

    if not components:
        return None
    weight = sum(item[0] for item in components)
    return min(1.0, max(0.0, sum(w * value for w, value in components) / weight))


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
        0.35 * min(len(actions) / 24, 1)
        + 0.30 * min(manual_skills / 6, 1)
        + 0.20 * min(redeploy / 4, 1)
        + 0.15 * min(timing_constraints / 8, 1)
    )


@dataclass(frozen=True, slots=True)
class _OperatorCost:
    name: str
    roster_power: float
    acquisition: float
    training: float | None
    known: bool
    availability_known: bool
    sources: set[str]


def _operator_values(
    operator: dict[str, Any],
    catalog: OperatorCatalog,
    operator_text: dict[str, dict[str, int]],
    global_text: dict[str, int],
    scored_on: date | None,
) -> _OperatorCost:
    name = str(operator.get("name", "")).strip()
    info, known = catalog.get(name)
    requirement = resolve_requirement(
        operator,
        info.rarity,
        operator_text.get(name),
        global_text,
    )
    try:
        skill_index = int(operator.get("skill", 0))
    except (TypeError, ValueError):
        skill_index = 0
    return _OperatorCost(
        name=name,
        roster_power=roster_power(info.rarity),
        acquisition=acquisition_cost(info, scored_on=scored_on),
        training=training_cost(
            info,
            requirement,
            skill_index=skill_index if 1 <= skill_index <= 3 else None,
        ),
        known=known,
        availability_known=info.own_rate is not None,
        sources=requirement.sources,
    )


def _finite_float(value: Any, default: float | None = None) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if math.isfinite(result) else default


def _operator_observation_items(value: Any) -> Iterable[OperatorObservation]:
    if isinstance(value, OperatorObservation):
        return (value,)
    if isinstance(value, dict):
        value = (value,)
    try:
        items = iter(value or ())
    except TypeError:
        return ()
    result: list[OperatorObservation] = []
    for item in items:
        if isinstance(item, OperatorObservation):
            result.append(item)
        elif isinstance(item, dict):
            try:
                result.append(OperatorObservation(**item))
            except (TypeError, ValueError):
                continue
    return tuple(result)


def _is_public_operator_observation(observation: OperatorObservation) -> bool:
    """Keep actual operators in public statistics."""
    if not bool(observation.known):
        return False
    operator_id = str(observation.operator_id or "").strip().lower()
    return not operator_id.startswith(("token_", "trap_"))


def extract_operator_observations(
    content: dict[str, Any],
    catalog: OperatorCatalog,
    *,
    scored_on: date | None = None,
) -> tuple[OperatorObservation, ...]:
    """Extract fixed and alternative roster mentions with per-homework weights."""
    raw_operators = content.get("opers") if isinstance(content.get("opers"), list) else []
    raw_groups = content.get("groups") if isinstance(content.get("groups"), list) else []
    names = [
        str(operator.get("name", "")).strip()
        for operator in raw_operators
        if isinstance(operator, dict) and str(operator.get("name", "")).strip()
    ]
    for group in raw_groups:
        if not isinstance(group, dict):
            continue
        names.extend(
            str(operator.get("name", "")).strip()
            for operator in group.get("opers", [])
            if isinstance(operator, dict) and str(operator.get("name", "")).strip()
        )
    doc = content.get("doc") if isinstance(content.get("doc"), dict) else {}
    description = f"{doc.get('title', '')}\n{doc.get('details', '')}"
    operator_text, global_text = parse_text_requirements(description, names)

    observations: dict[str, OperatorObservation] = {}

    def build(operator: dict[str, Any], *, weight: float, fixed: bool) -> None:
        name = str(operator.get("name", "")).strip()
        if not name:
            return
        info, known = catalog.get(name)
        requirement = resolve_requirement(
            operator,
            info.rarity,
            operator_text.get(name),
            global_text,
        )
        try:
            skill_index = int(operator.get("skill", 0))
        except (TypeError, ValueError):
            skill_index = 0
        training = training_cost(
            info,
            requirement,
            skill_index=skill_index if 1 <= skill_index <= 3 else None,
        )
        rarity_score = 100 * acquisition_cost(info, scored_on=scored_on)
        training_score_value = 100 * (training or 0)
        previous = observations.get(name)
        if previous is None:
            observations[name] = OperatorObservation(
                name=name,
                operator_id=info.operator_id,
                rarity=info.rarity,
                occurrence_weight=min(1.0, max(0.0, weight)),
                fixed=fixed,
                known=known,
                rarity_score=round(rarity_score, 4),
                training_score=round(training_score_value, 4),
                training_specified=training is not None,
                availability_known=info.own_rate is not None,
            )
            return
        merged_weight = min(1.0, previous.occurrence_weight + max(0.0, weight))
        observations[name] = OperatorObservation(
            name=previous.name,
            operator_id=previous.operator_id or info.operator_id,
            rarity=max(previous.rarity, info.rarity),
            occurrence_weight=merged_weight,
            fixed=previous.fixed or fixed,
            known=previous.known and known,
            rarity_score=max(previous.rarity_score, rarity_score),
            training_score=max(previous.training_score, training_score_value),
            training_specified=previous.training_specified or training is not None,
            availability_known=previous.availability_known or info.own_rate is not None,
        )

    fixed_names: set[str] = set()
    for operator in raw_operators:
        if not isinstance(operator, dict):
            continue
        name = str(operator.get("name", "")).strip()
        if name and name not in fixed_names:
            build(operator, weight=1.0, fixed=True)
            fixed_names.add(name)

    for group in raw_groups:
        if not isinstance(group, dict):
            continue
        candidates: dict[str, dict[str, Any]] = {}
        for operator in group.get("opers", []):
            if not isinstance(operator, dict):
                continue
            name = str(operator.get("name", "")).strip()
            if name and name not in fixed_names and name not in candidates:
                candidates[name] = operator
        if not candidates:
            continue
        weight = 1.0 / len(candidates)
        for operator in candidates.values():
            build(operator, weight=weight, fixed=False)
    return tuple(sorted(observations.values(), key=lambda item: item.name))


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
) -> HomeworkScore:
    content = dict(summary.content)
    if detail_content:
        content.update(detail_content)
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
    observations = extract_operator_observations(
        content,
        catalog,
        scored_on=scored_on,
    )

    selected: list[_OperatorCost] = []
    selected_names: set[str] = set()
    for operator in raw_operators:
        if not isinstance(operator, dict):
            continue
        name = str(operator.get("name", "")).strip()
        if not name or name in selected_names:
            continue
        value = _operator_values(
            operator,
            catalog,
            operator_text,
            global_text,
            scored_on,
        )
        selected.append(value)
        selected_names.add(name)

    for group in raw_groups:
        if not isinstance(group, dict):
            continue
        candidates: list[_OperatorCost] = []
        for operator in group.get("opers", []):
            if not isinstance(operator, dict):
                continue
            name = str(operator.get("name", "")).strip()
            if not name:
                continue
            value = _operator_values(
                operator,
                catalog,
                operator_text,
                global_text,
                scored_on,
            )
            candidates.append(value)
        if not candidates:
            continue
        candidate = min(
            candidates,
            key=lambda value: 0.50 * value.roster_power
            + (3 / 14) * value.acquisition
            + (2 / 7) * (value.training or 0),
        )
        if candidate.name not in selected_names:
            selected.append(candidate)
            selected_names.add(candidate.name)

    roster = roster_strength([value.roster_power for value in selected])
    acquisition_values = [value.acquisition for value in selected]
    acquisition = (
        0.65 * max(acquisition_values) + 0.35 * mean(acquisition_values)
        if acquisition_values
        else 0
    )
    training_values = [
        value.training for value in selected if value.training is not None
    ]
    training = (
        0.60 * max(training_values) + 0.40 * mean(training_values)
        if training_values
        else None
    )
    known_count = sum(1 for value in selected if value.known)
    availability_count = sum(1 for value in selected if value.availability_known)
    metadata_coverage = known_count / len(selected) if selected else 0
    availability_coverage = availability_count / len(selected) if selected else 0
    sources = sorted({source for value in selected for source in value.sources})
    execution = execution_cost(content.get("actions"))
    components = [(0.35, roster), (0.15, acquisition)]
    if training is not None:
        components.append((0.20, training))
    if execution is not None:
        components.append((0.30, execution))
    component_weight = sum(weight for weight, _ in components)
    difficulty = 100 * sum(
        weight * value for weight, value in components
    ) / component_weight
    confidence = confidence_score(
        views=summary.views,
        likes=summary.likes,
        dislikes=summary.dislikes,
        p95_views=p95_views,
        p95_votes=p95_votes,
    )
    acquisition_quality = 0.6 + 0.4 * availability_coverage
    training_quality = 1.0 if training is not None else 0.65
    execution_quality = 1.0 if execution is not None else 0.65
    data_quality = (
        0.50 * acquisition_quality
        + 0.25 * training_quality
        + 0.25 * execution_quality
    )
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
        rarity_score=round(100 * acquisition, 4),
        training_score=round(100 * (training or 0), 4),
        execution_score=None if execution is None else round(100 * execution, 4),
        difficulty_score=round(difficulty, 4),
        data_quality=round(data_quality, 4),
        metadata_coverage=round(metadata_coverage, 4),
        detail_enriched=execution is not None,
        low_reliability=confidence < 30 or data_quality < 0.8,
        requirement_sources=tuple(sources),
        summary_hash=summary.summary_hash,
        operator_observations=observations,
        training_specified=training is not None,
        availability_coverage=round(availability_coverage, 4),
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
        if attribute == "training_score" and not bool(
            getattr(score, "training_specified", False)
        ):
            continue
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
                training_coverage=round(
                    sum(bool(member.training_specified) for member in members)
                    / len(members),
                    4,
                ),
                availability_coverage=round(
                    mean(member.availability_coverage for member in members),
                    4,
                ),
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


def _spearman_correlation(values: Sequence[tuple[float, float]]) -> float | None:
    if len(values) < 2:
        return None

    def ranks(items: Sequence[float]) -> list[float]:
        ordered = sorted(enumerate(items), key=lambda item: item[1])
        result = [0.0] * len(items)
        index = 0
        while index < len(ordered):
            end = index + 1
            while end < len(ordered) and ordered[end][1] == ordered[index][1]:
                end += 1
            rank = (index + end - 1) / 2 + 1
            for position in range(index, end):
                result[ordered[position][0]] = rank
            index = end
        return result

    x = [value[0] for value in values]
    y = [value[1] for value in values]
    x_rank = ranks(x)
    y_rank = ranks(y)
    x_mean = mean(x_rank)
    y_mean = mean(y_rank)
    numerator = sum((left - x_mean) * (right - y_mean) for left, right in zip(x_rank, y_rank, strict=True))
    left_variance = sum((value - x_mean) ** 2 for value in x_rank)
    right_variance = sum((value - y_mean) ** 2 for value in y_rank)
    if left_variance <= 0 or right_variance <= 0:
        return None
    return round(numerator / math.sqrt(left_variance * right_variance), 4)


def aggregate_operator_scores(
    scores: Sequence[HomeworkScore],
    stages: dict[str, StageInfo],
    *,
    mode: str = "综合",
    category: str | None = None,
    stage_id: str | None = None,
) -> list[OperatorScore]:
    """Aggregate roster mentions and difficulty association from scored homework."""
    mode_factors = {
        "普通": ((MODE_NORMAL, 1.0),),
        "突袭": ((MODE_CHALLENGE, 1.0),),
        "综合": ((MODE_NORMAL, 1.0), (MODE_CHALLENGE, 0.5)),
    }.get(mode, ((MODE_NORMAL, 1.0), (MODE_CHALLENGE, 0.5)))
    category_key = normalize_text(category) if category else ""

    scope_total = {
        "weight": 0.0,
        "weight_sq": 0.0,
        "difficulty": 0.0,
        "difficulty_sq": 0.0,
    }
    accumulators: dict[str, dict[str, Any]] = {}

    def matches(stage: StageInfo) -> bool:
        if stage_id is not None and stage.stage_id != stage_id:
            return False
        if not category_key:
            return True
        return category_key in {
            normalize_text(stage.cat_one),
            normalize_text(stage.cat_two),
            normalize_text(stage.cat_three),
        }

    for score in scores:
        stage = stages.get(score.stage_id)
        if stage is None or not matches(stage):
            continue
        try:
            raw_weight = score.aggregation_weight
        except (TypeError, ValueError, ZeroDivisionError):
            continue
        base_weight = _finite_float(raw_weight, 0.0) or 0.0
        if base_weight <= 0:
            continue
        try:
            score_mode_mask = int(score.mode_mask)
        except (TypeError, ValueError):
            continue
        difficulty_score = _finite_float(score.difficulty_score, 0.0) or 0.0
        roster_score = _finite_float(score.roster_score, 0.0) or 0.0
        execution_score = _finite_float(score.execution_score)
        for mode_bit, mode_factor in mode_factors:
            if not score_mode_mask & mode_bit:
                continue
            weight = base_weight * mode_factor
            if weight <= 0:
                continue
            scope_total["weight"] += weight
            scope_total["weight_sq"] += weight * weight
            scope_total["difficulty"] += weight * difficulty_score
            scope_total["difficulty_sq"] += weight * difficulty_score**2
            for observation in _operator_observation_items(
                getattr(score, "operator_observations", ())
            ):
                if not _is_public_operator_observation(observation):
                    continue
                observation_name = str(observation.name or "").strip()
                if not observation_name:
                    continue
                occurrence = min(
                    1.0,
                    max(0.0, _finite_float(observation.occurrence_weight, 0.0) or 0.0),
                )
                if occurrence <= 0:
                    continue
                item = accumulators.setdefault(
                    observation_name,
                    {
                        "operator_id": observation.operator_id,
                        "rarity": observation.rarity,
                        "presence": 0.0,
                        "presence_sq": 0.0,
                        "fixed": 0.0,
                        "difficulty": 0.0,
                        "roster": 0.0,
                        "rarity_score": 0.0,
                        "training_score": 0.0,
                        "training_weight": 0.0,
                        "execution_score": 0.0,
                        "execution_weight": 0.0,
                        "detail_quality": 0.0,
                        "known": 0.0,
                        "availability_known": 0.0,
                        "homework_ids": set(),
                        "stage_ids": set(),
                    },
                )
                presence_weight = weight * occurrence
                item["presence"] += presence_weight
                item["presence_sq"] += presence_weight * presence_weight
                if bool(observation.fixed):
                    item["fixed"] += presence_weight
                item["difficulty"] += presence_weight * difficulty_score
                item["roster"] += presence_weight * roster_score
                item["rarity_score"] += presence_weight * (
                    _finite_float(observation.rarity_score, 0.0) or 0.0
                )
                if bool(getattr(observation, "training_specified", False)):
                    item["training_score"] += presence_weight * (
                        _finite_float(observation.training_score, 0.0) or 0.0
                    )
                    item["training_weight"] += presence_weight
                if execution_score is not None:
                    item["execution_score"] += presence_weight * execution_score
                    item["execution_weight"] += presence_weight
                    item["detail_quality"] += presence_weight
                else:
                    item["detail_quality"] += presence_weight * 0.8
                item["known"] += presence_weight * (1 if bool(observation.known) else 0)
                item["availability_known"] += presence_weight * (
                    1 if bool(getattr(observation, "availability_known", False)) else 0
                )
                item["homework_ids"].add(score.homework_id)
                item["stage_ids"].add(score.stage_id)

    total_weight = scope_total["weight"]
    if total_weight <= 0:
        return []
    total_difficulty = scope_total["difficulty"]
    total_difficulty_sq = scope_total["difficulty_sq"]
    overall_mean = total_difficulty / total_weight
    overall_variance = max(0.0, total_difficulty_sq / total_weight - overall_mean**2)
    results: list[OperatorScore] = []
    for name, item in accumulators.items():
        presence = item["presence"]
        if presence <= 0:
            continue
        absent_weight = max(0.0, total_weight - presence)
        with_difficulty = item["difficulty"] / presence
        without_difficulty = (
            (total_difficulty - item["difficulty"]) / absent_weight
            if absent_weight > 0
            else with_difficulty
        )
        delta = with_difficulty - without_difficulty
        mean_x = presence / total_weight
        mean_x2 = item["presence_sq"] / total_weight
        covariance = item["difficulty"] / total_weight - mean_x * overall_mean
        variance_x = max(0.0, mean_x2 - mean_x**2)
        correlation = None
        if (
            len(item["homework_ids"]) >= 5
            and absent_weight > 0
            and variance_x > 0
            and overall_variance > 0
        ):
            correlation = round(
                covariance / math.sqrt(variance_x * overall_variance),
                4,
            )
        effective = (
            presence * presence / item["presence_sq"]
            if item["presence_sq"] > 0
            else 0
        )
        metadata_coverage = item["known"] / presence
        availability_coverage = item["availability_known"] / presence
        detail_quality = item["detail_quality"] / presence
        data_quality = (
            0.35 * metadata_coverage
            + 0.30 * availability_coverage
            + 0.35 * detail_quality
        )
        confidence = 100 * (
            1 - math.exp(-presence / 3)
        ) * min(1.0, effective / 5) * data_quality
        low_sample = len(item["homework_ids"]) < 5 or absent_weight <= 0
        relation_label = "样本不足" if low_sample else "无明显相关"
        if correlation is not None:
            if correlation >= 0.1:
                relation_label = "正相关"
            elif correlation <= -0.1:
                relation_label = "负相关"
        results.append(
            OperatorScore(
                operator_name=name,
                operator_id=item["operator_id"],
                rarity=item["rarity"],
                mode=mode,
                appearance_rate=round(100 * presence / total_weight, 4),
                fixed_rate=round(100 * item["fixed"] / total_weight, 4),
                weighted_homework_count=round(presence, 4),
                stage_count=len(item["stage_ids"]),
                with_difficulty=round(with_difficulty, 4),
                without_difficulty=round(without_difficulty, 4),
                difficulty_delta=round(delta, 4),
                difficulty_correlation=correlation,
                roster_score=round(item["roster"] / presence, 4),
                rarity_score=round(item["rarity_score"] / presence, 4),
                training_score=(
                    round(item["training_score"] / item["training_weight"], 4)
                    if item["training_weight"] > 0
                    else 0.0
                ),
                execution_score=(
                    round(
                        item["execution_score"] / item["execution_weight"],
                        4,
                    )
                    if item["execution_weight"] > 0
                    else 0.0
                ),
                metadata_coverage=round(metadata_coverage, 4),
                data_quality=round(data_quality, 4),
                confidence=round(confidence, 4),
                low_sample=low_sample,
                correlation_label=relation_label,
                stage_id=stage_id or "",
                training_coverage=round(item["training_weight"] / presence, 4),
                availability_coverage=round(availability_coverage, 4),
            )
        )

    ordered = sorted(results, key=lambda item: item.appearance_rate)
    denominator = max(1, len(ordered) - 1)
    for index, item in enumerate(ordered):
        item.typical_percentile = round(100 * index / denominator, 2)
    return results


def difficulty_label(score: float) -> str:
    if score < 15:
        return "很容易"
    if score < 30:
        return "容易"
    if score < 45:
        return "中等"
    if score < 55:
        return "较难"
    if score < 65:
        return "困难"
    if score < 75:
        return "很困难"
    return "极难"
