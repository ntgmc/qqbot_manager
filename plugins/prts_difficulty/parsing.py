from __future__ import annotations

import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import replace
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterable

from .models import (
    MODE_CHALLENGE,
    MODE_NORMAL,
    OperatorInfo,
    Requirement,
    StageInfo,
)


CHINESE_DIGITS = {
    "零": 0,
    "一": 1,
    "二": 2,
    "三": 3,
}
GLOBAL_REQUIREMENT_MARKERS = ("全员", "全部", "所有干员", "均练", "练度")
STAGE_QUALIFIER_RE = re.compile(
    r"\s*\((?:标准|普通|突袭|挑战|标准模式|普通模式|突袭模式)\)\s*$",
    re.IGNORECASE,
)
TITLE_CANDIDATE_LIMIT = 24
TITLE_TRIM_CHARS = " \t\r\n-–—_·|｜:：,，。;；/\\[]【】()（）<>《》"
TITLE_PART_RE = re.compile(r"\s+|[·|｜:：,，。;；/\\]+")
TITLE_NOISE_SUFFIX_RE = re.compile(
    r"(?:[\s\-–—_·|｜:：,，。;；/\\]+)?"
    r"(?:摆完挂机|保姆级|低配|高配|挂机|单核|双核|三核|少人|多人|"
    r"突袭|普通|标准|自用|复刻|攻略|作业|教程|演示|蚀刻章|信赖队|"
    r"信赖|无伤|借一)\s*$",
    re.IGNORECASE,
)
TITLE_NOISE_KEYS = {
    "低配",
    "高配",
    "挂机",
    "摆完挂机",
    "单核",
    "双核",
    "三核",
    "少人",
    "多人",
    "突袭",
    "普通",
    "标准",
    "自用",
    "复刻",
    "攻略",
    "作业",
    "教程",
    "演示",
    "蚀刻章",
    "信赖",
    "信赖队",
    "无伤",
    "借一",
}


DEFAULT_REQUIREMENTS: dict[int, tuple[int, int, int]] = {
    0: (0, 1, 1),
    1: (0, 30, 1),
    2: (0, 30, 1),
    3: (1, 55, 7),
    4: (1, 60, 7),
    5: (2, 40, 7),
    6: (2, 60, 10),
}


def normalize_text(value: str) -> str:
    text = unicodedata.normalize("NFKC", value).strip().lower()
    return re.sub(r"[\s_－—–]+", "", text)


def stage_aliases(value: str) -> set[str]:
    """Return exact and mode-qualifier-free aliases for a stage label."""

    normalized = unicodedata.normalize("NFKC", value).strip()
    if not normalized:
        return set()
    aliases = {normalize_text(normalized)}
    base = STAGE_QUALIFIER_RE.sub("", normalized).strip()
    if base != normalized:
        aliases.add(normalize_text(base))
    return {alias for alias in aliases if alias}


def _title_search_form(value: str) -> tuple[str, str, list[int]]:
    display = unicodedata.normalize("NFKC", value).strip()
    characters: list[str] = []
    positions: list[int] = []
    for index, character in enumerate(display):
        if character.isalnum():
            characters.append(character.casefold())
            positions.append(index)
    return display, "".join(characters), positions


def _placeholder_stage_label(value: str, stage_id: str) -> bool:
    return not value.strip() or normalize_text(value) == normalize_text(stage_id)


def _clean_title_candidate(value: str, stage: StageInfo) -> str:
    candidate = re.sub(
        r"\s+",
        " ",
        unicodedata.normalize("NFKC", value),
    ).strip(TITLE_TRIM_CHARS)
    for known_prefix in sorted(
        (stage.cat_one, stage.cat_two, stage.stage_id),
        key=len,
        reverse=True,
    ):
        prefix = unicodedata.normalize("NFKC", known_prefix).strip()
        if not prefix:
            continue
        candidate = re.sub(
            rf"^{re.escape(prefix)}[\s\-–—_·|｜:：,，。;；/\\\[\]【】()（）]+",
            "",
            candidate,
            count=1,
            flags=re.IGNORECASE,
        ).strip(TITLE_TRIM_CHARS)
    previous = None
    while candidate and candidate != previous:
        previous = candidate
        candidate = TITLE_NOISE_SUFFIX_RE.sub("", candidate).strip(
            TITLE_TRIM_CHARS
        )
    candidate = re.sub(r"\s+\d+$", "", candidate).strip(TITLE_TRIM_CHARS)
    return candidate


def _valid_title_candidate(value: str, stage: StageInfo) -> bool:
    _, key, _ = _title_search_form(value)
    if len(key) < 2 or key.isdigit():
        return False
    if (
        key.isascii()
        and not any(character.isdigit() for character in key)
        and len(key) < 4
    ):
        return False
    noise_keys = {_title_search_form(value)[1] for value in TITLE_NOISE_KEYS}
    if key in noise_keys:
        return False
    known_keys = {
        _title_search_form(value)[1]
        for value in (stage.stage_id, stage.cat_one, stage.cat_two)
    }
    return key not in known_keys


def infer_stage_labels_from_titles(
    stages: Iterable[StageInfo],
    titles_by_stage: dict[str, Iterable[str]],
) -> list[StageInfo]:
    """Fill placeholder stage labels from repeated, stage-unique homework titles."""

    stage_rows = list(stages)
    all_titles: dict[str, list[str]] = {}
    sampled_titles: dict[str, list[tuple[str, str, list[int]]]] = {}
    for stage_id, raw_titles in titles_by_stage.items():
        seen: set[str] = set()
        search_titles: list[str] = []
        samples: list[tuple[str, str, list[int]]] = []
        for raw_title in raw_titles:
            display, search, positions = _title_search_form(str(raw_title))
            if not search or search in seen:
                continue
            seen.add(search)
            search_titles.append(search)
            if len(samples) < TITLE_CANDIDATE_LIMIT:
                samples.append((display, search, positions))
        all_titles[stage_id] = search_titles
        sampled_titles[stage_id] = samples

    inferred: list[StageInfo] = []
    for stage in stage_rows:
        if not _placeholder_stage_label(stage.cat_three, stage.stage_id):
            inferred.append(stage)
            continue
        if not _placeholder_stage_label(stage.name, stage.stage_id):
            inferred.append(replace(stage, cat_three=stage.name))
            continue

        samples = sampled_titles.get(stage.stage_id, [])
        if len(samples) < 2:
            inferred.append(stage)
            continue
        candidates: dict[str, str] = {}
        for left_index, (left_display, left_search, left_positions) in enumerate(
            samples[:-1]
        ):
            for _, right_search, _ in samples[left_index + 1 :]:
                matcher = SequenceMatcher(
                    None,
                    left_search,
                    right_search,
                    autojunk=False,
                )
                for block in matcher.get_matching_blocks():
                    if block.size < 2:
                        continue
                    start = left_positions[block.a]
                    end = left_positions[block.a + block.size - 1] + 1
                    common = left_display[start:end]
                    for fragment in (common, *TITLE_PART_RE.split(common)):
                        candidate = _clean_title_candidate(fragment, stage)
                        if not _valid_title_candidate(candidate, stage):
                            continue
                        _, candidate_key, _ = _title_search_form(candidate)
                        existing = candidates.get(candidate_key)
                        if existing is None or len(candidate) < len(existing):
                            candidates[candidate_key] = candidate

        stage_titles = all_titles.get(stage.stage_id, [])
        minimum_support = max(2, (len(stage_titles) + 3) // 4)
        ranked: list[tuple[int, int, str]] = []
        for candidate_key, candidate in candidates.items():
            support = sum(candidate_key in title for title in stage_titles)
            if support < minimum_support:
                continue
            other_support = max(
                (
                    sum(candidate_key in title for title in other_titles)
                    for other_stage_id, other_titles in all_titles.items()
                    if other_stage_id != stage.stage_id
                ),
                default=0,
            )
            if other_support > support:
                continue
            ranked.append((support, len(candidate_key), candidate))
        if not ranked:
            inferred.append(stage)
            continue
        _, _, label = max(ranked, key=lambda item: (item[0], item[1]))
        inferred.append(replace(stage, cat_three=label))
    return inferred


def strip_stage_suffix(stage_name: str) -> tuple[str, bool]:
    normalized = unicodedata.normalize("NFKC", stage_name).strip()
    challenge_suffix = "#f#" in normalized
    return normalized.split("#f#", 1)[0], challenge_suffix


def mode_mask_for_content(content: dict[str, Any]) -> int:
    stage_name = str(content.get("stage_name", ""))
    _, challenge_suffix = strip_stage_suffix(stage_name)
    difficulty = content.get("difficulty", 0)
    try:
        value = int(difficulty)
    except (TypeError, ValueError):
        value = 0
    if value == 1:
        return MODE_NORMAL
    if value == 2:
        return MODE_CHALLENGE
    if value == 3:
        return MODE_NORMAL | MODE_CHALLENGE
    return MODE_CHALLENGE if challenge_suffix else MODE_NORMAL


def variable_difficulty_stage(stage: StageInfo) -> bool:
    labels = f"{stage.cat_one} {stage.cat_two} {stage.name}"
    return any(
        word in labels
        for word in ("危机合约", "引航者试炼", "集成战略", "保全派驻", "生息演算")
    ) or any(
        word in stage.stage_id.lower()
        for word in ("crisis", "bossrush", "rogue", "sandbox", "recalrune")
    ) or stage.stage_id.lower().startswith("lt_")


class StageCatalog:
    def __init__(self, stages: Iterable[StageInfo]):
        self.by_id: dict[str, StageInfo] = {}
        aliases: dict[str, list[StageInfo]] = defaultdict(list)
        for stage in stages:
            self.by_id[normalize_text(stage.stage_id)] = stage
            for value in (stage.name, stage.cat_three):
                for key in stage_aliases(value):
                    if stage not in aliases[key]:
                        aliases[key].append(stage)
        self.unique_aliases = {
            key: values[0] for key, values in aliases.items() if len(values) == 1
        }

    def resolve(self, raw_stage_name: str) -> StageInfo | None:
        base_name, _ = strip_stage_suffix(raw_stage_name)
        key = normalize_text(base_name)
        if key in self.by_id:
            return self.by_id[key]
        for alias in stage_aliases(base_name):
            stage = self.unique_aliases.get(alias)
            if stage is not None:
                return stage
        return None


class OperatorCatalog:
    def __init__(self, operators: Iterable[OperatorInfo]):
        self.by_name = {operator.name: operator for operator in operators}

    @classmethod
    def from_payload(
        cls,
        payload: Any,
        *,
        progression_payload: Any = None,
        release_payload: Any = None,
    ) -> "OperatorCatalog":
        rows = payload.get("OPERATORS", []) if isinstance(payload, dict) else payload
        operators: list[OperatorInfo] = []
        if not isinstance(rows, list):
            raise ValueError("干员元数据格式不正确")
        progression_rows = progression_payload
        if isinstance(progression_rows, dict) and isinstance(
            progression_rows.get("data"), dict
        ):
            progression_rows = progression_rows["data"]
        if isinstance(progression_rows, dict):
            progression_rows = progression_rows.get("result", [])
        progression_by_id = {
            str(row.get("charId", "")): row
            for row in progression_rows or []
            if isinstance(row, dict) and str(row.get("charId", ""))
        }
        releases = release_payload if isinstance(release_payload, dict) else {}

        def count_at_least(values: Any, target: int, denominator: int) -> float:
            if not isinstance(values, dict) or denominator <= 0:
                return 0.0
            total = 0
            for rank in range(target, 4):
                try:
                    total += max(0, int(values.get(str(rank), values.get(rank, 0))))
                except (TypeError, ValueError):
                    continue
            return min(1.0, total / denominator)

        for row in rows:
            if not isinstance(row, dict):
                continue
            operator_id = str(row.get("id", "")).strip()
            prof = str(row.get("prof", "")).strip().upper()
            if prof == "TOKEN" or operator_id.lower().startswith(
                ("token_", "trap_")
            ):
                continue
            name = str(row.get("name", "")).strip()
            if not name:
                continue
            try:
                rarity = max(0, min(6, int(row.get("rarity", 6))))
            except (TypeError, ValueError):
                rarity = 6
            progression = progression_by_id.get(operator_id, {})
            try:
                own = max(0, int(progression.get("own", 0)))
                sample_size = max(0, int(progression.get("sampleSize", 0)))
            except (TypeError, ValueError):
                own = 0
                sample_size = 0
            own_rate = min(1.0, own / sample_size) if sample_size > 0 else None
            elite2_rate = (
                count_at_least(progression.get("elite"), 2, own)
                if own > 0
                else None
            )
            skill_rates = (
                tuple(
                    tuple(
                        count_at_least(
                            progression.get(f"skill{index}"),
                            target,
                            own,
                        )
                        for target in range(1, 4)
                    )
                    for index in range(1, 4)
                )
                if own > 0
                else ()
            )
            module_rows = [
                progression.get(f"mod{module_type}")
                for module_type in ("X", "Y", "D", "A", "B")
                if isinstance(progression.get(f"mod{module_type}"), dict)
            ]
            module_rates = (
                tuple(
                    max(
                        count_at_least(module, target, own)
                        for module in module_rows
                    )
                    for target in range(1, 4)
                )
                if own > 0 and module_rows
                else None
            )
            release = releases.get(operator_id, {})
            if not isinstance(release, dict):
                release = {}
            release_date = str(release.get("updateTime", ""))[:10].replace("/", "-")
            operators.append(
                OperatorInfo(
                    name=name,
                    rarity=rarity,
                    operator_id=operator_id,
                    own_rate=own_rate,
                    elite2_rate=elite2_rate,
                    skill_mastery_rates=skill_rates,
                    module_rank_rates=module_rates,
                    progression_sample_size=sample_size,
                    obtain_approach=str(release.get("obtainApproach", "")),
                    release_date=release_date,
                )
            )
        if not operators:
            raise ValueError("干员元数据为空")
        return cls(operators)

    @classmethod
    def from_file(cls, path: Path) -> "OperatorCatalog":
        return cls.from_payload(json.loads(path.read_text(encoding="utf-8")))

    def get(self, name: str) -> tuple[OperatorInfo, bool]:
        operator = self.by_name.get(name)
        if operator is None:
            return OperatorInfo(name=name, rarity=6), False
        return operator, True


def default_requirement(rarity: int) -> Requirement:
    elite, level, skill_level = DEFAULT_REQUIREMENTS.get(
        rarity,
        DEFAULT_REQUIREMENTS[6],
    )
    return Requirement(
        elite=elite,
        level=level,
        skill_level=skill_level,
        module=0,
        potentiality=1,
        sources={"default"},
    )


def _digit(value: str) -> int:
    return CHINESE_DIGITS.get(value, int(value) if value.isdigit() else 0)


def extract_text_requirement(text: str, *, allow_compact: bool) -> dict[str, int]:
    normalized = unicodedata.normalize("NFKC", text)
    values: dict[str, int] = {}

    compact = re.search(r"(?<!\d)([012])(\d{2})([0-3])(?!\d)", normalized)
    if allow_compact and compact:
        values["elite"] = int(compact.group(1))
        values["level"] = int(compact.group(2))
        mastery = int(compact.group(3))
        values["skill_level"] = 7 + mastery if mastery else 7

    elite_level = re.search(
        r"(?:精英?|[eE])\s*([012零一二])\s*(?:阶段)?\s*(\d{1,2})?",
        normalized,
    )
    if elite_level:
        values["elite"] = _digit(elite_level.group(1))
        if elite_level.group(2):
            values["level"] = int(elite_level.group(2))

    explicit_level = re.search(r"(?:等级|[lL][vV]|level)\s*[.:：]?\s*(\d{1,2})", normalized)
    if explicit_level:
        values["level"] = int(explicit_level.group(1))

    mastery = re.search(r"专(?:精)?\s*([一二三123])", normalized)
    if mastery:
        values["skill_level"] = 7 + _digit(mastery.group(1))
    elif re.search(r"无专精|不专|技能\s*7", normalized):
        values["skill_level"] = 7

    module = re.search(
        r"(?:(?:模组?|module)\s*([一二三123])(?:级)?|([一二三123])级?模组)",
        normalized,
        re.I,
    )
    if module:
        values["module_level"] = _digit(module.group(1) or module.group(2))
    elif re.search(r"无模组|无模|不带模组", normalized):
        values["module"] = 0

    potential = re.search(r"潜能?\s*([一二三四五六123456])", normalized)
    if potential:
        chinese_potential = {"四": 4, "五": 5, "六": 6}
        token = potential.group(1)
        values["potentiality"] = chinese_potential.get(token, _digit(token))
    return values


def _merge_max(target: dict[str, int], incoming: dict[str, int]) -> None:
    for key, value in incoming.items():
        target[key] = max(target.get(key, value), value)


def parse_text_requirements(
    text: str,
    operator_names: Iterable[str],
) -> tuple[dict[str, dict[str, int]], dict[str, int]]:
    operator_values: dict[str, dict[str, int]] = defaultdict(dict)
    global_values: dict[str, int] = {}
    names = sorted(set(operator_names), key=len, reverse=True)
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        matched_names = [name for name in names if name and name in line]
        is_global = any(marker in line for marker in GLOBAL_REQUIREMENT_MARKERS)
        values = extract_text_requirement(
            line,
            allow_compact=bool(matched_names or is_global),
        )
        if not values:
            continue
        if is_global:
            _merge_max(global_values, values)
        for name in matched_names:
            _merge_max(operator_values[name], values)
    return dict(operator_values), global_values


def _structured_requirement(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    if all(key in raw and raw[key] == 0 for key in ("elite", "level", "skill_level", "potentiality")) and raw.get("module") in (0, -1):
        return None
    values: dict[str, int] = {}
    for key in ("elite", "level", "skill_level", "module", "module_level", "potentiality"):
        if key not in raw or raw[key] is None or isinstance(raw[key], bool):
            continue
        try:
            value = int(raw[key])
        except (TypeError, ValueError):
            continue
        if value < 0 or (key in {"level", "skill_level", "potentiality"} and value == 0):
            continue
        values[key] = value
    return values or None


def resolve_requirement(
    operator: dict[str, Any],
    rarity: int,
    operator_text: dict[str, int] | None,
    global_text: dict[str, int],
) -> Requirement:
    requirement = default_requirement(rarity)
    for source, values in (
        ("global_text", global_text),
        ("operator_text", operator_text or {}),
    ):
        if values:
            for key, value in values.items():
                setattr(requirement, key, value)
                requirement.specified_fields.add(key)
            requirement.sources.add(source)
    structured = _structured_requirement(operator.get("requirements"))
    if structured is not None:
        for key, value in structured.items():
            if key == "module" and value < 0:
                continue
            if key in {"level", "skill_level", "potentiality"} and value == 0:
                continue
            setattr(requirement, key, value)
            requirement.specified_fields.add(key)
            requirement.sources.add("structured")
            if key == "module" and value == 0:
                requirement.module_level = 0
                requirement.specified_fields.discard("module_level")
    return requirement
