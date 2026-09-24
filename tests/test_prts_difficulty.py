from __future__ import annotations

import asyncio
import base64
from contextlib import closing
import json
import sqlite3
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import httpx
import nonebot
from nonebot.adapters.milky import MessageSegment
from nonebot.adapters.milky.event import FriendMessageEvent, GroupMessageEvent


nonebot.init(
    driver="~none",
    management_group_id=1_000,
    owner_user_id=2_000,
    super_admin_user_ids={2_001},
    managed_group_ids={2_101, 2_102},
)

from plugins.prts_difficulty.client import PrtsApiError, PrtsClient
from plugins.prts_difficulty.commands import (
    _format_stage,
    _format_stage_identity,
    _format_status,
    _handle_event_ranking,
    _handle_operator_query,
    _handle_operator_ranking,
    _handle_ranking,
    _mentions_bot,
    _parse_ranking_arguments,
    _parse_operator_ranking_arguments,
    prts_command_rule,
    _recognized_command,
)
from plugins.prts_difficulty.config import Config
from plugins.prts_difficulty.database import DifficultyDatabase
from plugins.prts_difficulty.models import (
    MODE_CHALLENGE,
    MODE_NORMAL,
    SCORING_VERSION,
    EventRankingPage,
    EventScore,
    HomeworkScore,
    HomeworkSummary,
    OperatorObservation,
    OperatorInfo,
    OperatorRankingPage,
    OperatorScore,
    Requirement,
    StageInfo,
    StageScore,
    SyncStatus,
)
from plugins.prts_difficulty.parsing import (
    OperatorCatalog,
    StageCatalog,
    extract_text_requirement,
    infer_stage_labels_from_titles,
    mode_mask_for_content,
    parse_text_requirements,
    resolve_requirement,
    stage_aliases,
)
from plugins.prts_difficulty.runtime import seconds_until_refresh
from plugins.prts_difficulty.scoring import (
    aggregate_stage_scores,
    aggregate_operator_scores,
    confidence_score,
    acquisition_cost,
    difficulty_label,
    execution_cost,
    extract_operator_observations,
    score_homework,
    training_cost,
    weighted_quantile,
)
from plugins.prts_difficulty.service import (
    DifficultyService,
    aggregate_event_scores,
    combine_stage_scores,
    confidence_adjusted_relation_score,
)


def make_summary(
    homework_id: int,
    content: dict[str, object],
    *,
    views: int = 1_000,
    likes: int = 100,
    dislikes: int = 2,
) -> HomeworkSummary:
    content_json = json.dumps(content, ensure_ascii=False)
    return HomeworkSummary(
        homework_id=homework_id,
        upload_time="2026-08-15T10:00:00",
        uploader="tester",
        views=views,
        likes=likes,
        dislikes=dislikes,
        rating_level=10,
        rating_ratio=0.98,
        not_enough_rating=False,
        content=content,
        content_json=content_json,
        summary_hash=f"hash-{homework_id}",
    )


def make_homework_score(
    homework_id: int,
    difficulty: float,
    *,
    stage_id: str = "main_01-01",
    mode_mask: int = MODE_NORMAL,
    confidence: float = 100,
    data_quality: float = 1,
    enriched: bool = True,
    operator_observations: tuple[OperatorObservation, ...] = (),
) -> HomeworkScore:
    return HomeworkScore(
        homework_id=homework_id,
        stage_id=stage_id,
        mode_mask=mode_mask,
        upload_time="2026-08-15T10:00:00",
        uploader=f"author-{homework_id}",
        views=100,
        likes=10,
        dislikes=0,
        rating_level=10,
        rating_ratio=1,
        not_enough_rating=False,
        confidence=confidence,
        roster_score=difficulty,
        rarity_score=difficulty,
        training_score=difficulty,
        execution_score=difficulty if enriched else None,
        difficulty_score=difficulty,
        data_quality=data_quality,
        metadata_coverage=1,
        detail_enriched=enriched,
        low_reliability=confidence < 30 or data_quality < 0.8,
        requirement_sources=("default",),
        summary_hash=f"hash-{homework_id}",
        operator_observations=operator_observations,
        training_specified=True,
        availability_coverage=1,
        complete=data_quality >= 0.8 and enriched,
        scoring_version=SCORING_VERSION,
        solution_hash=f"strategy-{homework_id}",
        difficulty_upper=difficulty if data_quality >= 0.8 and enriched else 100,
    )


def make_stage_score(
    score: float,
    *,
    stage_id: str = "main_01-01",
    stage_name: str = "1-1",
    cat_one: str = "主题曲",
    cat_two: str = "第一章",
    cat_three: str = "1-1",
    mode: str = "普通",
    confidence: float = 80,
) -> StageScore:
    return StageScore(
        stage_id=stage_id,
        stage_name=stage_name,
        cat_one=cat_one,
        cat_two=cat_two,
        cat_three=cat_three,
        mode=mode,
        typical_score=score,
        low_score=max(0, score - 5),
        confidence=confidence,
        sample_count=3,
        enriched_count=2,
        detail_coverage=2 / 3,
        roster_score=20,
        rarity_score=30,
        training_score=40,
        execution_score=50,
        computed_at=1_786_787_200,
        training_coverage=1,
        availability_coverage=1,
        provisional=False,
        support_count=3,
        scoring_version=SCORING_VERSION,
        threshold_upper=score,
    )


class ConfigTests(unittest.TestCase):
    def test_plugin_scope_is_not_environment_configurable(self) -> None:
        self.assertNotIn("prts_difficulty_enabled", Config.model_fields)
        self.assertNotIn("prts_difficulty_group_ids", Config.model_fields)

    def test_refresh_time_and_local_http_validation(self) -> None:
        config = Config(
            prts_api_base_url="http://localhost:8080/",
            prts_refresh_time="4:05",
        )
        self.assertEqual(config.prts_api_base_url, "http://localhost:8080")
        self.assertEqual(config.prts_refresh_time, "04:05")


class ParsingTests(unittest.TestCase):
    def test_mode_mapping(self) -> None:
        self.assertEqual(mode_mask_for_content({"difficulty": 1}), MODE_NORMAL)
        self.assertEqual(mode_mask_for_content({"difficulty": 2}), MODE_CHALLENGE)
        self.assertEqual(
            mode_mask_for_content({"difficulty": 3}),
            MODE_NORMAL | MODE_CHALLENGE,
        )
        self.assertEqual(
            mode_mask_for_content({"stage_name": "main_14-01#f#"}),
            MODE_CHALLENGE,
        )
        self.assertEqual(mode_mask_for_content({"stage_name": "1-1"}), MODE_NORMAL)

    def test_stage_catalog_exact_and_unique_alias(self) -> None:
        stages = [
            StageInfo("main_01-01", "孤岛", "主题曲", "第一章", "1-1"),
            StageInfo("act_01", "孤岛", "活动", "活动一", "A-1"),
        ]
        catalog = StageCatalog(stages)
        self.assertEqual(catalog.resolve("MAIN_01-01#f#"), stages[0])
        self.assertEqual(catalog.resolve("A-1"), stages[1])
        self.assertIsNone(catalog.resolve("孤岛"))

    def test_stage_alias_accepts_standard_qualifier(self) -> None:
        stage = StageInfo(
            "hard_13-04",
            "湍流行动-4",
            "活动关卡",
            "湍流行动",
            "H13-4（标准）",
        )
        catalog = StageCatalog([stage])
        self.assertEqual(catalog.resolve("H13-4"), stage)
        self.assertEqual(catalog.resolve("H13-4（标准）"), stage)
        self.assertEqual(
            stage_aliases("H13-4（标准）"),
            {"h13-4", "h13-4(标准)"},
        )

    def test_stage_label_inference_uses_unique_repeated_title_text(self) -> None:
        stages = [
            StageInfo(
                "level_rune_02-03",
                "level_rune_02-03",
                "危机合约",
                "level_rune_02-03",
                "level_rune_02-03",
            ),
            StageInfo(
                "level_rune_02-04",
                "level_rune_02-04",
                "危机合约",
                "level_rune_02-04",
                "level_rune_02-04",
            ),
            StageInfo(
                "level_crisis_v2_01-01",
                "level_crisis_v2_01-01",
                "危机合约",
                "浊燃作战",
                "level_crisis_v2_01-01",
            ),
        ]
        inferred = infer_stage_labels_from_titles(
            stages,
            {
                "level_rune_02-03": [
                    "危机合约 符文试炼-3 低配",
                    "符文试炼-3 单核",
                    "【符文试炼-3】挂机",
                ],
                "level_rune_02-04": [
                    "危机合约 符文试炼-4 低配",
                    "符文试炼-4 单核",
                ],
                "level_crisis_v2_01-01": [
                    "浊燃作战 - 无名庇护所 - 低配",
                    "无名庇护所 单核",
                    "【无名庇护所】攻略",
                ],
            },
        )

        self.assertEqual(inferred[0].cat_three, "符文试炼-3")
        self.assertEqual(inferred[1].cat_three, "符文试炼-4")
        self.assertEqual(inferred[2].cat_three, "无名庇护所")

    def test_stage_label_inference_rejects_cross_stage_ambiguity(self) -> None:
        missing = StageInfo(
            "level_unknown_01",
            "level_unknown_01",
            "危机合约",
            "未分类",
            "level_unknown_01",
        )
        known = StageInfo(
            "known_stage",
            "已有名称",
            "危机合约",
            "未分类",
            "KNOWN-1",
        )
        inferred = infer_stage_labels_from_titles(
            [missing, known],
            {
                "level_unknown_01": ["低配 单核", "低配 挂机"],
                "known_stage": ["低配 自用", "KNOWN-1 低配"],
            },
        )

        self.assertEqual(inferred[0], missing)
        self.assertEqual(inferred[1], known)

    def test_stage_label_inference_rejects_weak_title_consensus(self) -> None:
        stage = StageInfo(
            "level_unknown_02",
            "level_unknown_02",
            "危机合约",
            "未分类",
            "level_unknown_02",
        )
        inferred = infer_stage_labels_from_titles(
            [stage],
            {
                "level_unknown_02": [
                    "维什戴尔单核 低配",
                    "维什戴尔单核 挂机",
                    "玛恩纳攻略",
                    "银灰攻略",
                    "棘刺攻略",
                    "山攻略",
                    "煌攻略",
                    "泥岩攻略",
                    "塞雷娅攻略",
                ]
            },
        )

        self.assertEqual(inferred[0], stage)

    def test_stage_label_inference_prefers_dominant_cross_stage_title(self) -> None:
        target = StageInfo(
            "level_crisis_v2_01-01",
            "level_crisis_v2_01-01",
            "危机合约",
            "浊燃作战",
            "level_crisis_v2_01-01",
        )
        other = StageInfo(
            "level_crisis_v2_01-02",
            "level_crisis_v2_01-02",
            "危机合约",
            "浊燃作战",
            "level_crisis_v2_01-02",
        )
        inferred = infer_stage_labels_from_titles(
            [target, other],
            {
                target.stage_id: [
                    "危机合约 灰烬泽地 620 看简介",
                    "危机合约 浊燃作战 灰烬泽地 镀层刻章",
                    "危机合约 灰烬泽地 干员替换",
                ],
                other.stage_id: ["灰烬泽地相关说明"],
            },
        )

        self.assertEqual(inferred[0].cat_three, "灰烬泽地")

    def test_stage_label_inference_keeps_tied_stage_specific_title(self) -> None:
        target = StageInfo(
            "level_crisis_v2_01-01",
            "level_crisis_v2_01-01",
            "危机合约",
            "浊燃作战",
            "level_crisis_v2_01-01",
        )
        other = StageInfo(
            "level_crisis_v2_01-02",
            "level_crisis_v2_01-02",
            "危机合约",
            "浊燃作战",
            "level_crisis_v2_01-02",
        )
        inferred = infer_stage_labels_from_titles(
            [target, other],
            {
                target.stage_id: [
                    "灰烬泽地 620",
                    "灰烬泽地 干员替换",
                ],
                other.stage_id: [
                    "灰烬泽地 旧作业",
                    "灰烬泽地 复盘",
                ],
            },
        )

        self.assertEqual(inferred[0].cat_three, "灰烬泽地")

    def test_compact_and_module_text(self) -> None:
        values = extract_text_requirement(
            "自测全员练度2803一级模组",
            allow_compact=True,
        )
        self.assertEqual(
            values,
            {
                "elite": 2,
                "level": 80,
                "skill_level": 10,
            "module_level": 1,
            },
        )

    def test_operator_and_global_text_are_separated(self) -> None:
        operator, global_values = parse_text_requirements(
            "全员精二60技能7\n泥岩精二90专三模三",
            ["泥岩", "山"],
        )
        self.assertEqual(global_values["elite"], 2)
        self.assertEqual(global_values["level"], 60)
        self.assertEqual(operator["泥岩"]["level"], 90)
        self.assertEqual(operator["泥岩"]["skill_level"], 10)
        self.assertNotIn("山", operator)

    def test_structured_requirement_has_highest_priority(self) -> None:
        requirement = resolve_requirement(
            {
                "name": "泥岩",
                "requirements": {
                    "elite": 1,
                    "level": 50,
                    "skill_level": 7,
                    "module": 0,
                    "potentiality": 1,
                },
            },
            6,
            {"elite": 2, "level": 90, "skill_level": 10},
            {},
        )
        self.assertEqual((requirement.elite, requirement.level), (1, 50))
        self.assertEqual(requirement.skill_level, 7)
        self.assertIn("structured", requirement.sources)

    def test_all_zero_structured_requirement_uses_default(self) -> None:
        requirement = resolve_requirement(
            {
                "requirements": {
                    "elite": 0,
                    "level": 0,
                    "skill_level": 0,
                    "module": 0,
                    "potentiality": 0,
                }
            },
            6,
            None,
            {},
        )
        self.assertEqual(
            (requirement.elite, requirement.level, requirement.skill_level),
            (2, 60, 10),
        )
        self.assertEqual(requirement.specified_fields, set())

    def test_operator_catalog_merges_progression_and_release_data(self) -> None:
        catalog = OperatorCatalog.from_payload(
            {"OPERATORS": [{"id": "char_test", "name": "测试", "rarity": 6}]},
            progression_payload={
                "code": 200,
                "data": {
                    "result": [
                        {
                            "charId": "char_test",
                            "own": 100,
                            "sampleSize": 200,
                            "elite": {"0": 20, "1": 20, "2": 60},
                            "skill1": {"0": 40, "1": 10, "2": 20, "3": 30},
                            "skill2": {"0": 100},
                            "skill3": {"0": 100},
                            "modX": {"0": 70, "1": 10, "2": 10, "3": 10},
                        }
                    ]
                },
            },
            release_payload={
                "char_test": {
                    "updateTime": "2026/07/17 12:00:00",
                    "obtainApproach": "限定干员",
                }
            },
        )
        info, known = catalog.get("测试")
        self.assertTrue(known)
        self.assertEqual(info.own_rate, 0.5)
        self.assertEqual(info.elite2_rate, 0.6)
        self.assertEqual(info.skill_mastery_rates[0], (0.6, 0.5, 0.3))
        self.assertEqual(info.module_rank_rates, (0.3, 0.2, 0.1))
        self.assertEqual(info.obtain_approach, "限定干员")
        self.assertEqual(info.release_date, "2026-07-17")


class ScoringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = OperatorCatalog.from_payload(
            {
                "OPERATORS": [
                    {"id": "six", "name": "六星", "rarity": 6},
                    {"id": "five", "name": "五星", "rarity": 5},
                    {"id": "four", "name": "四星", "rarity": 4},
                    {"id": "three", "name": "三星", "rarity": 3},
                    {"id": "other", "name": "另一六星", "rarity": 6},
                ]
            }
        )
        cls.stage = StageInfo("main_01-01", "1-1", "主题曲", "第一章", "1-1")

    def test_confidence_rewards_volume_and_discounts_dislikes(self) -> None:
        sparse = confidence_score(
            views=10,
            likes=1,
            dislikes=0,
            p95_views=1_000,
            p95_votes=100,
        )
        trusted = confidence_score(
            views=1_000,
            likes=100,
            dislikes=0,
            p95_views=1_000,
            p95_votes=100,
        )
        disputed = confidence_score(
            views=1_000,
            likes=50,
            dislikes=50,
            p95_views=1_000,
            p95_votes=100,
        )
        self.assertGreater(trusted, sparse)
        self.assertGreater(trusted, disputed)

    def test_difficulty_labels_focus_resolution_on_observed_score_range(self) -> None:
        cases = {
            0: "很容易",
            14.9: "很容易",
            15: "容易",
            29.9: "容易",
            30: "中等",
            44.9: "中等",
            45: "较难",
            54.9: "较难",
            55: "困难",
            64.9: "困难",
            65: "很困难",
            74.9: "很困难",
            75: "极难",
            100: "极难",
        }
        for score, expected in cases.items():
            with self.subTest(score=score):
                self.assertEqual(difficulty_label(score), expected)

    def test_missing_ownership_does_not_fall_back_to_rarity(self) -> None:
        for rarity in range(1, 7):
            self.assertIsNone(acquisition_cost(OperatorInfo("测试干员", rarity)))

    def test_acquisition_cost_does_not_double_count_channel_and_recency(self) -> None:
        regular_old = OperatorInfo(
            name="老常驻",
            rarity=6,
            own_rate=0.5,
            obtain_approach="常驻干员",
            release_date="2020-01-01",
        )
        limited_old = OperatorInfo(
            name="老限定",
            rarity=6,
            own_rate=0.5,
            obtain_approach="限定干员",
            release_date="2020-01-01",
        )
        regular_new = OperatorInfo(
            name="新常驻",
            rarity=6,
            own_rate=0.5,
            obtain_approach="常驻干员",
            release_date="2026-08-01",
        )
        scored_on = date(2026, 8, 18)
        self.assertEqual(
            acquisition_cost(limited_old, scored_on=scored_on),
            acquisition_cost(regular_old, scored_on=scored_on),
        )
        self.assertEqual(
            acquisition_cost(regular_new, scored_on=scored_on),
            acquisition_cost(regular_old, scored_on=scored_on),
        )

    def test_training_cost_requires_resource_data_instead_of_survey_proxies(self) -> None:
        common_training = OperatorInfo(
            name="常见练度",
            rarity=6,
            elite2_rate=0.9,
            skill_mastery_rates=((0.8, 0.7, 0.6),) * 3,
            module_rank_rates=(0.7, 0.6, 0.5),
        )
        rare_training = OperatorInfo(
            name="罕见练度",
            rarity=6,
            elite2_rate=0.2,
            skill_mastery_rates=((0.2, 0.1, 0.05),) * 3,
            module_rank_rates=(0.2, 0.1, 0.05),
        )
        requirement = Requirement(
            elite=2,
            level=60,
            skill_level=10,
            module=3,
            specified_fields={"elite", "level", "skill_level", "module"},
        )
        common_cost = training_cost(common_training, requirement, skill_index=1)
        rare_cost = training_cost(rare_training, requirement, skill_index=1)
        self.assertIsNone(common_cost)
        self.assertIsNone(rare_cost)

    def test_unspecified_training_is_excluded_instead_of_defaulted(self) -> None:
        summary = make_summary(
            10,
            {
                "stage_name": "main_01-01",
                "doc": {},
                "opers": [{"name": "六星"}],
                "groups": [],
                "actions": [],
            },
        )
        score = score_homework(
            summary,
            stage=self.stage,
            mode_mask=MODE_NORMAL,
            catalog=self.catalog,
            p95_views=1_000,
            p95_votes=100,
        )
        self.assertFalse(score.training_specified)
        self.assertEqual(score.training_score, 0)

    def test_execution_cost_increases_with_actions(self) -> None:
        simple = execution_cost([{"type": "Deploy", "name": "六星"}])
        complex_actions = [
            {"type": "Deploy", "name": "六星", "costs": 20},
            {"type": "Skill", "name": "六星", "kills": 10},
            {"type": "Retreat", "name": "六星"},
            {"type": "Deploy", "name": "六星", "pre_delay": 500},
        ]
        self.assertIsNotNone(simple)
        complex_score = execution_cost(complex_actions)
        self.assertIsNotNone(complex_score)
        self.assertGreater(complex_score, simple)
        self.assertAlmostEqual(complex_score, 0.25)
        self.assertIsNone(execution_cost(None))

    def test_missing_cost_data_remains_provisional_despite_explicit_training(self) -> None:
        low = make_summary(
            1,
            {
                "stage_name": "main_01-01",
                "doc": {},
                "opers": [{"name": "三星"}],
                "groups": [],
                "actions": [{"type": "Deploy", "name": "三星"}],
            },
        )
        high = make_summary(
            2,
            {
                "stage_name": "main_01-01",
                "doc": {"details": "全员练度2803一级模组"},
                "opers": [{"name": "六星"}, {"name": "另一六星"}],
                "groups": [],
                "actions": [
                    {"type": "Deploy", "name": "六星", "costs": 30},
                    {"type": "Skill", "name": "六星", "kills": 10},
                    {"type": "Retreat", "name": "六星"},
                    {"type": "Deploy", "name": "六星", "pre_delay": 100},
                ],
            },
        )
        low_score = score_homework(
            low,
            stage=self.stage,
            mode_mask=MODE_NORMAL,
            catalog=self.catalog,
            p95_views=1_000,
            p95_votes=100,
        )
        high_score = score_homework(
            high,
            stage=self.stage,
            mode_mask=MODE_NORMAL,
            catalog=self.catalog,
            p95_views=1_000,
            p95_votes=100,
        )
        self.assertFalse(high_score.complete)
        self.assertFalse(low_score.complete)
        self.assertIn("养成成本数据", high_score.missing_fields)
        self.assertEqual(high_score.training_score, low_score.training_score)
        self.assertGreater(high_score.difficulty_score, low_score.difficulty_score)

    def test_more_required_operators_accumulate_acquisition_burden(self) -> None:
        catalog = OperatorCatalog(
            OperatorInfo(
                operator_id=f"six-{index}",
                name=f"常见六星{index}",
                rarity=6,
                own_rate=0.9,
            )
            for index in range(6)
        )

        def score_with_count(count: int) -> HomeworkScore:
            summary = make_summary(
                count,
                {
                    "stage_name": "main_01-01",
                    "doc": {},
                    "opers": [
                        {"name": f"常见六星{index}"} for index in range(count)
                    ],
                    "groups": [],
                },
            )
            return score_homework(
                summary,
                stage=self.stage,
                mode_mask=MODE_NORMAL,
                catalog=catalog,
                p95_views=1_000,
                p95_votes=100,
            )

        one = score_with_count(1)
        three = score_with_count(3)
        six = score_with_count(6)
        self.assertLess(one.rarity_score, three.rarity_score)
        self.assertLess(three.rarity_score, six.rarity_score)
        self.assertLess(one.difficulty_score, three.difficulty_score)
        self.assertLess(three.difficulty_score, six.difficulty_score)

    def test_group_without_cost_data_cannot_claim_a_complete_route(self) -> None:
        summary = make_summary(
            3,
            {
                "stage_name": "main_01-01",
                "doc": {},
                "opers": [],
                "groups": [
                    {"name": "任选", "opers": [{"name": "六星"}, {"name": "三星"}]}
                ],
            },
        )
        score = score_homework(
            summary,
            stage=self.stage,
            mode_mask=MODE_NORMAL,
            catalog=self.catalog,
            p95_views=1_000,
            p95_votes=100,
        )
        self.assertEqual(score.rarity_score, 0)
        self.assertFalse(score.complete)
        self.assertIn("养成成本数据", score.missing_fields)

    def test_operator_observations_deduplicate_and_split_groups(self) -> None:
        content = {
            "doc": {},
            "opers": [{"name": "六星"}, {"name": "六星"}],
            "groups": [
                {
                    "opers": [
                        {"name": "三星"},
                        {"name": "另一六星"},
                        {"name": "六星"},
                    ]
                }
            ],
        }
        observations = extract_operator_observations(content, self.catalog)
        by_name = {item.name: item for item in observations}
        self.assertEqual(set(by_name), {"六星", "三星", "另一六星"})
        self.assertEqual(by_name["六星"].occurrence_weight, 1)
        self.assertTrue(by_name["六星"].fixed)
        self.assertAlmostEqual(by_name["三星"].occurrence_weight, 0.5)
        self.assertAlmostEqual(by_name["另一六星"].occurrence_weight, 0.5)
        self.assertFalse(by_name["三星"].fixed)

    def test_operator_association_is_monotonic_and_marks_small_samples(self) -> None:
        stages = {
            "main_01-01": self.stage,
        }
        scores = []
        for index in range(1, 6):
            scores.append(
                make_homework_score(
                    index,
                    60 + index * 5,
                    operator_observations=(
                        OperatorObservation(name="六星", rarity=6),
                    ),
                )
            )
        for index in range(6, 11):
            scores.append(
                make_homework_score(
                    index,
                    10 + (index - 6) * 5,
                    operator_observations=(
                        OperatorObservation(name="三星", rarity=3),
                    ),
                )
            )
        rows = aggregate_operator_scores(scores, stages, mode="普通")
        by_name = {row.operator_name: row for row in rows}
        self.assertGreater(by_name["六星"].difficulty_delta, 0)
        self.assertLess(by_name["三星"].difficulty_delta, 0)
        self.assertIsNotNone(by_name["六星"].difficulty_correlation)
        self.assertGreater(by_name["六星"].appearance_rate, 40)

        small = aggregate_operator_scores(scores[:2], stages, mode="普通")
        self.assertTrue(small[0].low_sample)
        self.assertIsNone(small[0].difficulty_correlation)

    def test_operator_aggregation_skips_malformed_legacy_values(self) -> None:
        score = make_homework_score(
            1,
            50,
            operator_observations=(
                OperatorObservation(
                    name="六星",
                    occurrence_weight="not-a-number",  # type: ignore[arg-type]
                ),
            ),
        )
        score.confidence = "not-a-number"  # type: ignore[assignment]
        score.operator_observations = (
            {"name": "六星", "occurrence_weight": 1.0},
            {"unexpected": "payload"},
        )  # type: ignore[assignment]
        rows = aggregate_operator_scores(
            [score],
            {self.stage.stage_id: self.stage},
            mode="普通",
        )
        self.assertEqual(rows, [])

    def test_operator_aggregation_handles_missing_execution_details(self) -> None:
        score = make_homework_score(
            1,
            50,
            enriched=False,
            operator_observations=(OperatorObservation(name="六星"),),
        )
        rows = aggregate_operator_scores(
            [score],
            {self.stage.stage_id: self.stage},
            mode="普通",
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].execution_score, 0)

    def test_operator_aggregation_excludes_tokens_and_unknowns(self) -> None:
        catalog = OperatorCatalog.from_payload(
            {
                "OPERATORS": [
                    {"id": "char_001_test", "name": "真实干员", "rarity": 6},
                    {"id": "token_001_test", "name": "关卡装置", "rarity": 0},
                    {"id": "trap_001_test", "name": "陷阱", "rarity": 0},
                ]
            }
        )
        self.assertEqual(set(catalog.by_name), {"真实干员"})
        observations = extract_operator_observations(
            {
                "opers": [
                    {"name": "真实干员"},
                    {"name": "关卡装置"},
                    {"name": "未知名称"},
                ],
                "groups": [],
                "doc": {},
            },
            catalog,
        )
        score = make_homework_score(
            1,
            60,
            operator_observations=observations,
        )
        rows = aggregate_operator_scores(
            [score],
            {self.stage.stage_id: self.stage},
            mode="普通",
        )
        self.assertEqual([row.operator_name for row in rows], ["真实干员"])

    def test_relation_rank_score_shrinks_low_confidence_extremes(self) -> None:
        self.assertGreater(
            confidence_adjusted_relation_score(12, 97),
            confidence_adjusted_relation_score(23, 58),
        )

    def test_operator_mode_and_category_filters(self) -> None:
        activity = StageInfo("activity-1", "活动一", "活动关卡", "孤星", "CW-1")
        scores = [
            make_homework_score(
                1,
                40,
                stage_id="activity-1",
                mode_mask=MODE_NORMAL | MODE_CHALLENGE,
                operator_observations=(OperatorObservation(name="六星"),),
            ),
            make_homework_score(
                2,
                80,
                stage_id="activity-1",
                mode_mask=MODE_CHALLENGE,
                operator_observations=(OperatorObservation(name="三星"),),
            ),
        ]
        rows = aggregate_operator_scores(
            scores,
            {activity.stage_id: activity},
            mode="综合",
            category="孤星",
        )
        self.assertEqual({row.operator_name for row in rows}, {"六星", "三星"})
        six = next(row for row in rows if row.operator_name == "六星")
        self.assertAlmostEqual(six.with_difficulty, 40)
        self.assertEqual(
            aggregate_operator_scores(
                scores,
                {activity.stage_id: activity},
                mode="普通",
                category="主题曲",
            ),
            [],
        )

    def test_weighted_quantiles_and_stage_aggregation(self) -> None:
        self.assertEqual(
            weighted_quantile([(10, 1), (50, 1), (90, 1)], 0.5),
            50,
        )
        stage = self.stage
        result = aggregate_stage_scores(
            [
                make_homework_score(1, 10),
                make_homework_score(2, 50),
                make_homework_score(3, 90),
            ],
            {stage.stage_id: stage},
            computed_at=123,
        )[0]
        self.assertEqual(result.typical_score, 50)
        self.assertEqual(result.low_score, 10)
        self.assertFalse(result.low_score_fallback)
        self.assertFalse(result.insufficient_samples)

    def test_zero_engagement_does_not_invalidate_independent_support(self) -> None:
        result = aggregate_stage_scores(
            [
                make_homework_score(1, 30, confidence=0),
                make_homework_score(2, 60, confidence=0),
            ],
            {self.stage.stage_id: self.stage},
            computed_at=123,
        )[0]
        self.assertEqual(result.typical_score, 60)
        self.assertEqual(result.low_score, 30)
        self.assertGreater(result.confidence, 0)
        self.assertFalse(result.insufficient_samples)


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_paginated_query_and_detail(self) -> None:
        requests: list[httpx.Request] = []
        progress_updates: list[tuple[int, int, int | None]] = []

        async def report_progress(page: int, count: int, total: int | None) -> None:
            progress_updates.append((page, count, total))

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path == "/copilot/query":
                page = int(request.url.params["page"])
                rows = [
                    {
                        "id": page,
                        "type": "PRTS",
                        "status": "PUBLIC",
                        "available": True,
                        "upload_time": "2026-08-15T10:00:00",
                        "uploader": "tester",
                        "views": 10,
                        "like": 2,
                        "dislike": 0,
                        "content": json.dumps(
                            {
                                "stage_name": "main_01-01",
                                "opers": [],
                                "groups": [],
                            }
                        ),
                    }
                ]
                return httpx.Response(
                    200,
                    json={
                        "status_code": 200,
                        "data": {
                            "has_next": page == 1,
                            "page": page,
                            "total": 2,
                            "data": rows,
                        },
                    },
                )
            if request.url.path == "/copilot/get/1":
                return httpx.Response(
                    200,
                    json={
                        "status_code": 200,
                        "data": {"content": json.dumps({"actions": []})},
                    },
                )
            raise AssertionError(request.url)

        config = Config(prts_request_retries=0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = PrtsClient(config, http)
            summaries = await client.fetch_homework_summaries(
                progress=report_progress
            )
            detail = await client.fetch_detail(1)

        self.assertEqual([summary.homework_id for summary in summaries], [1, 2])
        self.assertEqual(progress_updates, [(1, 1, 2), (2, 2, 2)])
        self.assertEqual(detail, {"actions": []})
        query_requests = [request for request in requests if request.url.path == "/copilot/query"]
        self.assertEqual(query_requests[0].url.params["limit"], "50")
        self.assertEqual(query_requests[0].url.params["type"], "PRTS")

    async def test_retries_transient_http_failure(self) -> None:
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(503)
            return httpx.Response(
                200,
                json={
                    "status_code": 200,
                    "data": [
                        {
                            "stage_id": "main_01-01",
                            "name": "1-1",
                            "cat_one": "主题曲",
                            "cat_two": "第一章",
                            "cat_three": "1-1",
                        }
                    ],
                },
            )

        config = Config(prts_request_retries=1)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = PrtsClient(config, http)
            with patch("plugins.prts_difficulty.client.asyncio.sleep", AsyncMock()):
                stages = await client.fetch_stages()
        self.assertEqual(calls, 2)
        self.assertEqual(stages[0].stage_id, "main_01-01")

    async def test_invalid_api_status_raises(self) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"status_code": 500, "data": None})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = PrtsClient(Config(prts_request_retries=0), http)
            with self.assertRaises(PrtsApiError):
                await client.fetch_stages()

    async def test_fetches_operator_statistics_and_release_payloads(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/statistics":
                return httpx.Response(
                    200,
                    json={"code": 200, "data": {"result": []}},
                )
            if request.url.path == "/releases":
                return httpx.Response(200, json={"char_test": {}})
            raise AssertionError(request.url)

        config = Config(
            prts_request_retries=0,
            prts_operator_statistics_url="http://localhost/statistics",
            prts_operator_release_url="http://localhost/releases",
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = PrtsClient(config, http)
            statistics = await client.fetch_operator_statistics_payload()
            releases = await client.fetch_operator_release_payload()
        self.assertEqual(statistics["code"], 200)
        self.assertIn("char_test", releases)

    async def test_decodes_github_operator_content(self) -> None:
        source = json.dumps(
            {"OPERATORS": [{"id": "one", "name": "测试", "rarity": 6}]}
        ).encode()

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "encoding": "base64",
                    "content": base64.b64encode(source).decode(),
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = PrtsClient(Config(prts_request_retries=0), http)
            payload = await client.fetch_operator_payload()
        self.assertEqual(payload["OPERATORS"][0]["name"], "测试")


class DatabaseAndServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "difficulty.sqlite3"
        self.database = DifficultyDatabase(self.path)
        await self.database.initialize()

    async def asyncTearDown(self) -> None:
        self.temp.cleanup()

    async def test_atomic_snapshot_and_detail_cache(self) -> None:
        run_id = await self.database.start_sync()
        await self.database.replace_snapshot(
            run_id,
            [make_homework_score(1, 40)],
            [make_stage_score(40)],
        )
        await self.database.finish_sync(
            run_id,
            status="success",
            summaries=1,
            eligible=1,
            stages=1,
        )
        await self.database.save_detail_cache(1, "hash-1", {"actions": []})

        failed_run = await self.database.start_sync()
        await self.database.finish_sync(failed_run, status="failed", error="boom")

        self.assertEqual(await self.database.active_snapshot_id(), run_id)
        rows = await self.database.list_stage_scores("普通")
        self.assertEqual(rows[0].typical_score, 40)
        self.assertEqual(
            await self.database.get_detail_cache(1, "hash-1"),
            {"actions": []},
        )
        self.assertIsNone(await self.database.get_detail_cache(1, "changed"))

    async def test_operator_observations_round_trip_with_snapshot(self) -> None:
        run_id = await self.database.start_sync()
        score = make_homework_score(
            1,
            40,
            operator_observations=(
                OperatorObservation(
                    name="六星",
                    operator_id="six",
                    rarity=6,
                    occurrence_weight=0.5,
                    fixed=False,
                ),
            ),
        )
        await self.database.replace_snapshot(
            run_id,
            [score],
            [make_stage_score(40)],
        )
        loaded = await self.database.list_homework_scores()
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].operator_observations[0].name, "六星")
        self.assertAlmostEqual(
            loaded[0].operator_observations[0].occurrence_weight,
            0.5,
        )

    async def test_sync_progress_and_legacy_schema_migration(self) -> None:
        legacy_path = Path(self.temp.name) / "legacy.sqlite3"
        with closing(sqlite3.connect(legacy_path)) as connection, connection:
            connection.execute(
                """
                CREATE TABLE sync_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    status TEXT NOT NULL,
                    started_at INTEGER NOT NULL,
                    finished_at INTEGER,
                    summaries INTEGER NOT NULL DEFAULT 0,
                    eligible INTEGER NOT NULL DEFAULT 0,
                    details_fetched INTEGER NOT NULL DEFAULT 0,
                    stages INTEGER NOT NULL DEFAULT 0,
                    error TEXT NOT NULL DEFAULT ''
                )
                """
            )

        database = DifficultyDatabase(legacy_path)
        await database.initialize()
        run_id = await database.start_sync()
        await database.update_sync_progress(
            run_id,
            phase="fetching_details",
            summaries=100,
            summary_pages=2,
            summary_total=120,
            eligible=80,
            details_processed=25,
            details_total=50,
            details_fetched=20,
        )
        status = await database.get_sync_status(running=True)

        self.assertEqual(status.phase, "fetching_details")
        self.assertEqual(status.summaries, 100)
        self.assertEqual(status.summary_pages, 2)
        self.assertEqual(status.summary_total, 120)
        self.assertEqual(status.eligible, 80)
        self.assertEqual(status.details_processed, 25)
        self.assertEqual(status.details_total, 50)
        self.assertEqual(status.details_fetched, 20)
        self.assertIsNotNone(status.updated_at)

    async def test_service_failure_preserves_active_snapshot(self) -> None:
        initial_run = await self.database.start_sync()
        await self.database.replace_snapshot(
            initial_run,
            [make_homework_score(1, 40)],
            [make_stage_score(40)],
        )
        await self.database.finish_sync(initial_run, status="success", stages=1)

        class FailingClient:
            async def fetch_stages(self):
                raise RuntimeError("upstream down")

            async def fetch_homework_summaries(self, *, progress=None):
                raise RuntimeError("upstream down")

            async def fetch_operator_payload(self):
                raise RuntimeError("upstream down")

        bundled = Path("plugins/prts_difficulty/resources/operators.json")
        service = DifficultyService(
            Config(prts_difficulty_database_path=self.path),
            self.database,
            FailingClient(),  # type: ignore[arg-type]
            bundled,
            Path(self.temp.name) / "operators.json",
        )
        result = await service.refresh(force=True)
        self.assertEqual(result.status, "failed")
        self.assertEqual(await self.database.active_snapshot_id(), initial_run)

    async def test_service_refresh_builds_queryable_snapshot(self) -> None:
        content = {
            "stage_name": "main_01-01",
            "difficulty": 1,
            "doc": {"details": "全员精二60技能7"},
            "opers": [{"name": "测试六星"}],
            "groups": [],
        }

        class SuccessfulClient:
            async def fetch_stages(self):
                return [
                    StageInfo(
                        "main_01-01",
                        "main_01-01",
                        "主题曲",
                        "第一章",
                        "main_01-01",
                    )
                ]

            async def fetch_homework_summaries(self, *, progress=None):
                summaries = [
                    make_summary(
                        index,
                        {
                            **content,
                            "doc": {
                                "title": f"训练关 {'低配' if index == 1 else '单核' if index == 2 else '攻略'}",
                                "details": "全员精二60技能7",
                            },
                        },
                        views=1_000 * index,
                        likes=20 * index,
                    )
                    for index in range(1, 4)
                ]
                if progress is not None:
                    await progress(1, len(summaries), len(summaries))
                return summaries

            async def fetch_operator_payload(self):
                return {
                    "OPERATORS": [
                        {"id": "six", "name": "测试六星", "rarity": 6}
                    ]
                }

            async def fetch_operator_statistics_payload(self):
                return {
                    "code": 200,
                    "data": {
                        "result": [
                            {
                                "charId": "six",
                                "own": 50,
                                "sampleSize": 100,
                                "elite": {"0": 5, "1": 5, "2": 40},
                                "skill1": {"0": 20, "3": 30},
                                "skill2": {"0": 50},
                                "skill3": {"0": 50},
                                "modX": {"0": 50},
                            }
                        ]
                    },
                }

            async def fetch_operator_release_payload(self):
                return {
                    "six": {
                        "updateTime": "2026/01/01 12:00:00",
                        "obtainApproach": "常驻干员",
                    }
                }

            async def fetch_detail(self, _homework_id: int):
                return {
                    **content,
                    "actions": [
                        {"type": "Deploy", "name": "测试六星", "costs": 20},
                        {"type": "Skill", "name": "测试六星", "kills": 10},
                    ],
                }

        service = DifficultyService(
            Config(
                prts_difficulty_database_path=self.path,
            ),
            self.database,
            SuccessfulClient(),  # type: ignore[arg-type]
            Path("plugins/prts_difficulty/resources/operators.json"),
            Path(self.temp.name) / "operators.json",
        )
        result = await service.refresh(force=True)
        rows = await service.get_stage_scores("main_01-01", "普通")
        ranking = await service.rank_stages(mode="普通")
        operator_ranking = await service.rank_operators(mode="普通")
        stage_operators = await service.get_stage_operator_stats("main_01-01", "普通")

        self.assertEqual(result.status, "success")
        self.assertEqual(result.eligible, 3)
        self.assertEqual(result.details_fetched, 3)
        status = await service.get_sync_status()
        self.assertEqual(status.phase, "success")
        self.assertEqual(status.details_processed, 3)
        self.assertEqual(status.details_total, 3)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].cat_three, "训练关")
        self.assertGreater(rows[0].typical_score, 0)
        self.assertEqual(rows[0].availability_coverage, 1)
        self.assertEqual(rows[0].training_coverage, 0)
        self.assertTrue(rows[0].provisional)
        self.assertTrue(
            (Path(self.temp.name) / "prts_operator_statistics.json").is_file()
        )
        self.assertTrue(
            (Path(self.temp.name) / "prts_operator_releases.json").is_file()
        )
        self.assertEqual(ranking.items, ())
        self.assertEqual(operator_ranking.items[0].operator_name, "测试六星")
        self.assertEqual(stage_operators[0].operator_name, "测试六星")

    async def test_detail_candidates_are_per_mode_and_confidence_sorted(self) -> None:
        class UnusedClient:
            pass

        service = DifficultyService(
            Config(
                prts_difficulty_database_path=self.path,
            ),
            self.database,
            UnusedClient(),  # type: ignore[arg-type]
            Path("plugins/prts_difficulty/resources/operators.json"),
            Path(self.temp.name) / "operators.json",
        )
        scores = [
            make_homework_score(1, 20, confidence=20),
            make_homework_score(2, 30, confidence=90),
            make_homework_score(
                3,
                40,
                stage_id="act_01",
                mode_mask=MODE_CHALLENGE,
                confidence=80,
            ),
        ]
        self.assertEqual(service._detail_candidates(scores), [2, 3, 1])

    async def test_stage_ranking_does_not_shrink_supported_thresholds(self) -> None:
        run_id = await self.database.start_sync()
        await self.database.replace_snapshot(
            run_id,
            [],
            [
                make_stage_score(
                    95,
                    stage_id="internal_low_confidence",
                    cat_three="TO-EX-8",
                    confidence=12,
                ),
                make_stage_score(
                    85,
                    stage_id="internal_reliable",
                    cat_three="JT8-3",
                    confidence=97,
                ),
            ],
        )
        await self.database.finish_sync(run_id, status="success", stages=2)
        service = DifficultyService(
            Config(prts_difficulty_database_path=self.path),
            self.database,
            object(),  # type: ignore[arg-type]
            Path("plugins/prts_difficulty/resources/operators.json"),
            Path(self.temp.name) / "operators.json",
        )

        ranking = await service.rank_stages(mode="普通")

        self.assertEqual(
            [row.stage_id for row in ranking.items],
            ["internal_low_confidence", "internal_reliable"],
        )
        self.assertGreater(ranking.items[0].typical_score, ranking.items[1].typical_score)

    async def test_operator_relation_ranking_shrinks_low_confidence_extremes(
        self,
    ) -> None:
        def operator(name: str, delta: float, confidence: float) -> OperatorScore:
            return OperatorScore(
                operator_name=name,
                operator_id=f"char_{name}",
                rarity=6,
                mode="综合",
                appearance_rate=1,
                fixed_rate=1,
                weighted_homework_count=10,
                stage_count=10,
                with_difficulty=60 + delta,
                without_difficulty=60,
                difficulty_delta=delta,
                difficulty_correlation=0.2,
                roster_score=50,
                rarity_score=100,
                training_score=70,
                execution_score=30,
                metadata_coverage=1,
                data_quality=1,
                confidence=confidence,
                low_sample=False,
            )

        service = DifficultyService(
            Config(prts_difficulty_database_path=self.path),
            self.database,
            object(),  # type: ignore[arg-type]
            Path("plugins/prts_difficulty/resources/operators.json"),
            Path(self.temp.name) / "operators.json",
        )
        rows = (
            operator("高可信", 12, 97),
            operator("低可信极值", 23, 58),
        )
        with patch.object(
            service,
            "_operator_rows",
            new=AsyncMock(return_value=rows),
        ):
            ranking = await service.rank_operators(metric="relation")

        self.assertEqual(
            [row.operator_name for row in ranking.items],
            ["高可信", "低可信极值"],
        )

    async def test_combined_stage_mode_handles_asymmetric_availability(self) -> None:
        stages = [
            make_stage_score(
                60,
                stage_id="stage_with_challenge",
                stage_name="普通突袭关",
                cat_three="EX-1",
                confidence=100,
            ),
            make_stage_score(
                90,
                stage_id="stage_with_challenge",
                stage_name="普通突袭关",
                cat_three="EX-1",
                mode="突袭",
                confidence=100,
            ),
            make_stage_score(
                70,
                stage_id="normal_only_stage",
                stage_name="仅普通关",
                cat_three="ST-1",
                confidence=80,
            ),
        ]

        combined = {
            score.stage_id: score for score in combine_stage_scores(stages)
        }
        with_challenge = combined["stage_with_challenge"]
        normal_only = combined["normal_only_stage"]
        self.assertEqual(with_challenge.mode, "综合")
        self.assertAlmostEqual(with_challenge.typical_score, 90, places=4)
        self.assertAlmostEqual(with_challenge.confidence, 100, places=4)
        self.assertAlmostEqual(normal_only.typical_score, 70, places=4)
        self.assertAlmostEqual(normal_only.confidence, 80, places=4)

        run_id = await self.database.start_sync()
        await self.database.replace_snapshot(run_id, [], stages)
        await self.database.finish_sync(run_id, status="success", stages=len(stages))
        service = DifficultyService(
            Config(prts_difficulty_database_path=self.path),
            self.database,
            object(),  # type: ignore[arg-type]
            Path("plugins/prts_difficulty/resources/operators.json"),
            Path(self.temp.name) / "operators.json",
        )
        queried = await service.get_stage_scores("EX-1")
        ranking = await service.rank_stages()

        self.assertEqual(len(queried), 1)
        self.assertEqual(queried[0].mode, "综合")
        self.assertEqual(
            [score.stage_id for score in ranking.items],
            ["stage_with_challenge", "normal_only_stage"],
        )

    async def test_event_ranking_averages_combined_activity_thresholds(self) -> None:
        stages = [
            make_stage_score(
                80,
                stage_id="lone_trail_1",
                cat_one="活动关卡",
                cat_two="孤星",
                cat_three="CW-1",
                confidence=100,
            ),
            make_stage_score(
                100,
                stage_id="lone_trail_1",
                cat_one="活动关卡",
                cat_two="孤星",
                cat_three="CW-1",
                mode="突袭",
                confidence=100,
            ),
            make_stage_score(
                60,
                stage_id="lone_trail_2",
                cat_one="活动关卡",
                cat_two="孤星",
                cat_three="CW-2",
                confidence=50,
            ),
            make_stage_score(
                100,
                stage_id="lone_trail_bad",
                cat_one="活动关卡",
                cat_two="孤星",
                cat_three="CW-EX-8",
                confidence=0,
            ),
            make_stage_score(
                99,
                stage_id="small_event",
                cat_one="活动关卡",
                cat_two="低可信活动",
                cat_three="TEST-1",
                confidence=10,
            ),
            make_stage_score(
                51,
                stage_id="no_confidence_event",
                cat_one="活动关卡",
                cat_two="无可信活动",
                cat_three="TEST-2",
                confidence=0,
            ),
            make_stage_score(
                90,
                stage_id="main_stage",
                cat_one="主题曲",
                cat_two="第十四章",
                cat_three="14-18",
                confidence=100,
            ),
        ]
        events = aggregate_event_scores(stages)
        lone_trail = next(event for event in events if event.event_name == "孤星")
        self.assertAlmostEqual(lone_trail.typical_score, 86.6667, places=4)
        self.assertAlmostEqual(lone_trail.low_score, 81.6667, places=4)
        self.assertEqual(lone_trail.stage_count, 3)
        self.assertEqual(lone_trail.challenge_stage_count, 1)
        self.assertFalse(lone_trail.insufficient_stages)

        run_id = await self.database.start_sync()
        await self.database.replace_snapshot(run_id, [], stages)
        await self.database.finish_sync(run_id, status="success", stages=len(stages))
        service = DifficultyService(
            Config(prts_difficulty_database_path=self.path),
            self.database,
            object(),  # type: ignore[arg-type]
            Path("plugins/prts_difficulty/resources/operators.json"),
            Path(self.temp.name) / "operators.json",
        )
        ranking = await service.rank_events()

        self.assertEqual(
            [event.event_name for event in ranking.items],
            ["孤星", "低可信活动", "无可信活动"],
        )

    async def test_event_ranking_demotes_low_confidence_events(self) -> None:
        stages = [
            make_stage_score(
                100,
                stage_id="low_event_1",
                cat_one="活动关卡",
                cat_two="高分低可信",
                cat_three="LOW-1",
                confidence=50,
            ),
            make_stage_score(
                100,
                stage_id="low_event_2",
                cat_one="活动关卡",
                cat_two="高分低可信",
                cat_three="LOW-2",
                confidence=50,
            ),
            *[
                make_stage_score(
                    60,
                    stage_id=f"reliable_event_{index}",
                    cat_one="活动关卡",
                    cat_two="中分高可信",
                    cat_three=f"GOOD-{index}",
                    confidence=100,
                )
                for index in range(1, 4)
            ],
        ]
        run_id = await self.database.start_sync()
        await self.database.replace_snapshot(run_id, [], stages)
        await self.database.finish_sync(run_id, status="success", stages=len(stages))
        service = DifficultyService(
            Config(prts_difficulty_database_path=self.path),
            self.database,
            object(),  # type: ignore[arg-type]
            Path("plugins/prts_difficulty/resources/operators.json"),
            Path(self.temp.name) / "operators.json",
        )

        ranking = await service.rank_events()

        self.assertEqual(
            [event.event_name for event in ranking.items],
            ["中分高可信", "高分低可信"],
        )

    async def test_event_ranking_uses_typical_score_for_reliable_events(self) -> None:
        run_id = await self.database.start_sync()
        await self.database.replace_snapshot(run_id, [], [])
        await self.database.finish_sync(run_id, status="success", stages=0)
        events = [
            EventScore(
                event_name="低难度中置信",
                typical_score=38.7,
                low_score=35.7,
                confidence=58,
                stage_count=10,
                challenge_stage_count=8,
            ),
            EventScore(
                event_name="高难度高置信",
                typical_score=43.1,
                low_score=37.6,
                confidence=100,
                stage_count=27,
                challenge_stage_count=13,
            ),
        ]
        service = DifficultyService(
            Config(prts_difficulty_database_path=self.path),
            self.database,
            object(),  # type: ignore[arg-type]
            Path("plugins/prts_difficulty/resources/operators.json"),
            Path(self.temp.name) / "operators.json",
        )
        with patch(
            "plugins.prts_difficulty.service.aggregate_event_scores",
            return_value=events,
        ):
            ranking = await service.rank_events()

        self.assertEqual(
            [event.event_name for event in ranking.items],
            ["高难度高置信", "低难度中置信"],
        )

    async def test_service_exposes_live_detail_progress(self) -> None:
        content = {
            "stage_name": "main_01-01",
            "difficulty": 1,
            "opers": [{"name": "测试六星"}],
            "groups": [],
        }
        detail_started = asyncio.Event()
        release_detail = asyncio.Event()

        class ProgressClient:
            async def fetch_stages(self):
                return [
                    StageInfo("main_01-01", "1-1", "主题曲", "第一章", "1-1")
                ]

            async def fetch_homework_summaries(self, *, progress=None):
                summaries = [make_summary(1, content, views=1_000, likes=100)]
                if progress is not None:
                    await progress(1, 1, 1)
                return summaries

            async def fetch_operator_payload(self):
                return {
                    "OPERATORS": [
                        {"id": "six", "name": "测试六星", "rarity": 6}
                    ]
                }

            async def fetch_detail(self, _homework_id: int):
                detail_started.set()
                await release_detail.wait()
                return {**content, "actions": []}

        service = DifficultyService(
            Config(
                prts_difficulty_database_path=self.path,
            ),
            self.database,
            ProgressClient(),  # type: ignore[arg-type]
            Path("plugins/prts_difficulty/resources/operators.json"),
            Path(self.temp.name) / "operators.json",
        )
        refresh_task = asyncio.create_task(service.refresh(force=True))
        await asyncio.wait_for(detail_started.wait(), timeout=2)
        status = await service.get_sync_status()

        self.assertTrue(status.running)
        self.assertEqual(status.phase, "fetching_details")
        self.assertEqual(status.summaries, 1)
        self.assertEqual(status.eligible, 1)
        self.assertEqual(status.details_processed, 0)
        self.assertEqual(status.details_total, 1)

        release_detail.set()
        result = await asyncio.wait_for(refresh_task, timeout=2)
        self.assertEqual(result.status, "success")


class CommandAndRuntimeTests(unittest.TestCase):
    def test_stage_format_reports_acquisition_and_training_coverage(self) -> None:
        score = make_stage_score(50)
        score.training_coverage = 0
        score.availability_coverage = 0.75
        output = _format_stage(score)
        self.assertIn("代表解法：养成 40.0｜获取 30.0｜操作 50.0", output)
        self.assertIn("养成要求 0%｜持有率 75%", output)
        self.assertIn("独立支持：3", output)
        self.assertNotIn("星级", output)

    @staticmethod
    def _group_event(*segments: MessageSegment, to_me: bool = False) -> GroupMessageEvent:
        event = GroupMessageEvent.model_validate(
            {
                "type": "message_receive",
                "self_id": 9_999,
                "time": 1,
                "data": {
                    "message_scene": "group",
                    "peer_id": 123,
                    "message_seq": 1,
                    "sender_id": 456,
                    "time": 1,
                    "segments": [segment.dump() for segment in segments],
                },
            }
        )
        event.to_me = to_me
        return event

    @staticmethod
    def _friend_event(sender_id: int) -> FriendMessageEvent:
        return FriendMessageEvent.model_validate(
            {
                "type": "message_receive",
                "self_id": 9_999,
                "time": 1,
                "data": {
                    "message_scene": "friend",
                    "peer_id": sender_id,
                    "message_seq": 1,
                    "sender_id": sender_id,
                    "time": 1,
                    "segments": [
                        MessageSegment.text("关卡难度 TO-EX-7").dump()
                    ],
                },
            }
        )

    def test_mentions_bot_accepts_original_message_and_to_me_fallback(self) -> None:
        bot = type("BotStub", (), {"self_id": "9999"})()
        mentioned = self._group_event(
            MessageSegment.mention(9_999),
            MessageSegment.text("关卡难度 TO-EX-7"),
        )
        self.assertTrue(_mentions_bot(bot, mentioned))

        to_me = self._group_event(
            MessageSegment.text("关卡难度 TO-EX-7"),
            to_me=True,
        )
        self.assertTrue(_mentions_bot(bot, to_me))

    def test_command_rule_accepts_real_milky_mention(self) -> None:
        bot = type("BotStub", (), {"self_id": "9999"})()
        event = self._group_event(
            MessageSegment.mention(9_999),
            MessageSegment.text("关卡难度 TO-EX-7"),
        )
        state: dict[str, object] = {}
        with patch(
            "plugins.prts_difficulty.commands.plugin_settings.group_ids",
            return_value={123},
        ), patch(
            "plugins.prts_difficulty.commands.plugin_settings.is_enabled",
            return_value=True,
        ):
            self.assertTrue(asyncio.run(prts_command_rule(bot, event, state)))
        self.assertEqual(state["prts_command"], "关卡难度 TO-EX-7")

    def test_compact_command_rule_accepts_real_milky_mention(self) -> None:
        bot = type("BotStub", (), {"self_id": "9999"})()
        event = self._group_event(
            MessageSegment.mention(9_999),
            MessageSegment.text("关卡难度TO-S-1"),
        )
        state: dict[str, object] = {}
        with patch(
            "plugins.prts_difficulty.commands.plugin_settings.group_ids",
            return_value={123},
        ), patch(
            "plugins.prts_difficulty.commands.plugin_settings.is_enabled",
            return_value=True,
        ):
            self.assertTrue(asyncio.run(prts_command_rule(bot, event, state)))
        self.assertEqual(state["prts_command"], "关卡难度TO-S-1")

    def test_owner_private_message_triggers_without_mention(self) -> None:
        bot = type("BotStub", (), {"self_id": "9999"})()
        owner_state: dict[str, object] = {}
        outsider_state: dict[str, object] = {}
        with patch(
            "plugins.prts_difficulty.commands.plugin_settings.group_ids",
            return_value={123},
        ):
            self.assertTrue(
                asyncio.run(
                    prts_command_rule(
                        bot,
                        self._friend_event(2_000),
                        owner_state,
                    )
                )
            )
            self.assertFalse(
                asyncio.run(
                    prts_command_rule(
                        bot,
                        self._friend_event(2_001),
                        outsider_state,
                    )
                )
            )
        self.assertEqual(owner_state["prts_command"], "关卡难度 TO-EX-7")
        self.assertEqual(outsider_state, {})

    def test_disabled_group_rejects_command(self) -> None:
        bot = type("BotStub", (), {"self_id": "9999"})()
        event = self._group_event(
            MessageSegment.mention(9_999),
            MessageSegment.text("关卡难度 TO-EX-7"),
        )
        with patch(
            "plugins.prts_difficulty.commands.plugin_settings.group_ids",
            return_value={2_101},
        ), patch(
            "plugins.prts_difficulty.commands.plugin_settings.is_enabled",
            return_value=False,
        ):
            matched = asyncio.run(prts_command_rule(bot, event, {}))

        self.assertFalse(matched)

    def test_command_recognition_and_ranking_arguments(self) -> None:
        self.assertEqual(_recognized_command("关卡难度 1-7 普通"), "关卡难度 1-7 普通")
        self.assertEqual(_recognized_command("关卡难度 1-7 综合"), "关卡难度 1-7 综合")
        self.assertEqual(_recognized_command("关卡难度TO-S-1"), "关卡难度TO-S-1")
        self.assertEqual(
            _recognized_command("活动难度排行 2"),
            "活动难度排行 2",
        )
        self.assertEqual(_recognized_command("活动难度排行2"), "活动难度排行2")
        self.assertEqual(_recognized_command("难度排行突袭"), "难度排行突袭")
        self.assertIsNone(_recognized_command("作业数据状态 多余"))
        self.assertIsNone(_recognized_command("难度排行榜"))
        self.assertEqual(
            _parse_ranking_arguments("突袭 活动 3"),
            ("突袭", "活动", 3),
        )
        self.assertEqual(
            _parse_ranking_arguments("综合 活动 2"),
            ("综合", "活动", 2),
        )
        self.assertEqual(_parse_ranking_arguments(""), ("综合", None, 1))
        self.assertEqual(
            _parse_operator_ranking_arguments("关联 突袭 活动关卡 2"),
            ("relation", "突袭", "活动关卡", 2),
        )
        self.assertEqual(
            _parse_operator_ranking_arguments("出场 综合"),
            ("appearance", "综合", None, 1),
        )
        self.assertEqual(_recognized_command("干员排行 关联 普通"), "干员排行 关联 普通")
        self.assertEqual(_recognized_command("干员统计 史尔特尔 综合"), "干员统计 史尔特尔 综合")
        self.assertEqual(_recognized_command("干员统计史尔特尔"), "干员统计史尔特尔")

    def test_seconds_until_daily_refresh(self) -> None:
        config = Config(prts_refresh_time="04:30", timezone="Asia/Shanghai")
        before = datetime(2026, 8, 15, 4, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        after = datetime(2026, 8, 15, 5, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        self.assertEqual(seconds_until_refresh(config, before), 30 * 60)
        self.assertEqual(seconds_until_refresh(config, after), 23.5 * 3600)

    def test_status_format_shows_live_progress(self) -> None:
        status = SyncStatus(
            running=True,
            last_status="running",
            phase="fetching_details",
            last_started_at=1_776_444_342,
            last_finished_at=None,
            updated_at=1_776_449_742,
            summaries=39_913,
            summary_pages=799,
            summary_total=39_913,
            eligible=12_845,
            details_processed=3_151,
            details_total=6_302,
            details_fetched=3_000,
            stages=0,
            error="",
            active_snapshot_id=None,
        )
        output = _format_status(status)
        self.assertIn("状态：刷新中（补全详情）", output)
        self.assertIn("摘要：39913｜可评分：12845", output)
        self.assertIn("详情进度：3151/6302（50.0%）｜本次新增：3000", output)

    def test_stage_identity_prefers_cat_three_without_duplicate_name(self) -> None:
        named = make_stage_score(
            80,
            stage_id="act25side_ex08",
            stage_name="寂寥的光",
            cat_three="TO-EX-8",
        )
        duplicate = make_stage_score(
            80,
            stage_id="main_08-17",
            stage_name="JT8-3",
            cat_three="JT8-3",
        )
        internal_name = make_stage_score(
            80,
            stage_id="level_rune_02-04",
            stage_name="level_rune_02-04",
            cat_three="符文试炼-4",
        )
        fallback = make_stage_score(
            80,
            stage_id="custom_stage",
            stage_name="自定义关卡",
            cat_three="",
        )

        self.assertEqual(_format_stage_identity(named), "TO-EX-8 寂寥的光")
        self.assertEqual(_format_stage_identity(duplicate), "JT8-3")
        self.assertEqual(_format_stage_identity(internal_name), "符文试炼-4")
        self.assertEqual(_format_stage_identity(fallback), "custom_stage 自定义关卡")


class EventCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_operator_commands_report_aggregation_failure(self) -> None:
        class Service:
            async def rank_operators(self, **kwargs):
                raise TypeError("legacy operator payload")

            async def get_operator_stats(self, *args, **kwargs):
                raise TypeError("legacy operator payload")

        service = Service()
        with patch(
            "plugins.prts_difficulty.commands.get_service",
            return_value=service,
        ):
            ranking = await _handle_operator_ranking("干员排行")
            query = await _handle_operator_query("干员统计 史尔特尔")

        self.assertIn("干员统计暂不可用", ranking)
        self.assertIn("干员统计暂不可用", query)

    async def test_event_ranking_output(self) -> None:
        class Service:
            async def rank_events(self, *, page: int):
                self.request = page
                return EventRankingPage(
                    items=(
                        EventScore(
                            event_name="孤星",
                            typical_score=72.5,
                            low_score=61.2,
                            confidence=93,
                            stage_count=18,
                            challenge_stage_count=8,
                        ),
                    ),
                    page=page,
                    page_count=1,
                    total=1,
                )

        service = Service()
        with patch(
            "plugins.prts_difficulty.commands.get_service",
            return_value=service,
        ):
            output = await _handle_event_ranking("活动难度排行 1")

        self.assertEqual(service.request, 1)
        self.assertIn("【PRTS 活动难度排行】", output)
        self.assertIn("孤星｜门槛 72.5 很困难｜低配 61.2", output)
        self.assertIn("置信 93｜关卡 18｜含突袭 8", output)
        self.assertIn("按正式关卡的综合门槛取平均", output)

    async def test_event_ranking_rejects_mode_argument(self) -> None:
        with patch(
            "plugins.prts_difficulty.commands.get_service",
            return_value=object(),
        ):
            output = await _handle_event_ranking("活动难度排行 突袭")
        self.assertEqual(output, "用法：@Bot 活动难度排行 [页码]")

    async def test_operator_ranking_and_query_output(self) -> None:
        operator = OperatorScore(
            operator_name="测试六星",
            operator_id="six",
            rarity=6,
            mode="普通",
            appearance_rate=62.5,
            fixed_rate=50,
            weighted_homework_count=8,
            stage_count=4,
            with_difficulty=72,
            without_difficulty=60,
            difficulty_delta=12,
            difficulty_correlation=0.32,
            roster_score=25,
            rarity_score=100,
            training_score=80,
            execution_score=40,
            metadata_coverage=1,
            data_quality=0.9,
            confidence=88,
            low_sample=False,
        )

        class Service:
            async def rank_operators(self, **kwargs):
                self.ranking_kwargs = kwargs
                return OperatorRankingPage((operator,), 1, 1, 1, 0.25)

            async def get_operator_stats(self, *args, **kwargs):
                self.query_args = (args, kwargs)
                return [operator]

        service = Service()
        with patch(
            "plugins.prts_difficulty.commands.get_service",
            return_value=service,
        ):
            ranking = await _handle_operator_ranking("干员排行 关联 普通 活动关卡 2")
            query = await _handle_operator_query("干员统计 测试六星 普通 活动关卡")

        self.assertEqual(service.ranking_kwargs["metric"], "relation")
        self.assertEqual(service.ranking_kwargs["mode"], "普通")
        self.assertEqual(service.ranking_kwargs["category"], "活动关卡")
        self.assertEqual(service.ranking_kwargs["page"], 2)
        self.assertIn("【PRTS 干员关联排行】普通｜活动关卡", ranking)
        self.assertIn("测试六星｜难度差 +12.0", ranking)
        self.assertIn("按置信度收缩排序", ranking)
        self.assertIn("【PRTS 干员统计】测试六星｜普通", query)
        self.assertIn("替代候选率：12.5%", query)
        self.assertIn("完整度 0.90", query)
        self.assertIn("平均门槛：获取", query)


class BundledOperatorTests(unittest.TestCase):
    def test_bundled_operator_snapshot_is_populated(self) -> None:
        catalog = OperatorCatalog.from_file(
            Path("plugins/prts_difficulty/resources/operators.json")
        )
        self.assertGreater(len(catalog.by_name), 400)
        self.assertNotIn("共振装置", catalog.by_name)
        self.assertNotIn("雷鸣地雷", catalog.by_name)
        self.assertEqual(catalog.get("维什戴尔")[0].rarity, 6)
