from __future__ import annotations

import copy
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import nonebot

try:
    nonebot.get_driver()
except ValueError:
    nonebot.init(
        driver="~none",
        management_group_id=1_000,
        owner_user_id=2_000,
        super_admin_user_ids={2_001},
        managed_group_ids={2_101, 2_102},
    )

from plugins.prts_difficulty.client import PrtsClient
from plugins.prts_difficulty.config import Config
from plugins.prts_difficulty.costs import CostCatalog
from plugins.prts_difficulty.database import DifficultyDatabase
from plugins.prts_difficulty.models import (
    MODE_NORMAL,
    SCORING_VERSION,
    HomeworkSummary,
    OperatorInfo,
    Requirement,
    StageInfo,
)
from plugins.prts_difficulty.parsing import OperatorCatalog, resolve_requirement
from plugins.prts_difficulty.scoring import (
    aggregate_stage_scores,
    confidence_score,
    execution_estimate,
    score_homework,
)
from plugins.prts_difficulty.service import DifficultyService, combine_stage_scores


def cost_payload() -> dict:
    row = {
        "evolve": [{"mat": 2}, {"mat": 3}],
        "skills": {
            "normal": [{"mat": 1}] * 6,
            "elite": [{"cost": [{"mat": 2}] * 3}] * 3,
        },
    }
    return {
        "cultivate": {key: copy.deepcopy(row) for key in ("a", "b", "c")},
        "levels": {
            "maxLevel": [[3, 3, 3]] * 6,
            "characterExp": [[100, 200]] * 3,
            "characterUpgradeCost": [[10, 20]] * 3,
            "eliteCost": [[100, 200]] * 6,
        },
        "modules": {
            "charEquip": {"char_a": ["default", "module_x"]},
            "equipDict": {
                "module_x": {
                    "charId": "char_a",
                    "unlockEvolvePhase": "PHASE_2",
                    "unlockLevel": 2,
                    "itemCost": {
                        str(rank): [
                            {"id": "mat", "count": rank},
                            {"id": "4001", "count": rank * 10},
                        ]
                        for rank in (1, 2, 3)
                    },
                }
            },
        },
        "values": {
            "code": 200,
            "data": [
                {"itemId": "2001", "itemValueAp": 1},
                {"itemId": "4001", "itemValueAp": 0.1},
                {"itemId": "mat", "itemValueAp": 10},
            ],
        },
        "game_sha": "a" * 40,
        "stages": {"stages": {"s": {"levelId": "obt/main/level_s"}}},
    }


def operator(name: str = "A", **requirements: int) -> dict:
    return {
        "name": name,
        "skill": 1,
        "requirements": {
            "elite": 0,
            "level": 2,
            "skill_level": 1,
            "module": 0,
            "potentiality": 1,
            **requirements,
        },
    }


class ThresholdTests(unittest.TestCase):
    def setUp(self) -> None:
        self.costs = CostCatalog(cost_payload())
        self.catalog = OperatorCatalog(
            [
                OperatorInfo("A", 6, "char_a", own_rate=0.9),
                OperatorInfo("B", 6, "char_b", own_rate=0.8),
                OperatorInfo("C", 3, "char_c", own_rate=0.95),
            ]
        )
        self.stage = StageInfo("s", "S-1", "主题曲", "章", "S-1")

    def score(self, index: int = 1, *, content: dict | None = None, likes: int = 20, dislikes: int = 0, uploader: str | None = None):
        content = content or {
            "opers": [operator()],
            "actions": [
                {"type": "Deploy", "name": "A", "location": [index, 1]},
            ],
        }
        summary = HomeworkSummary(
            index,
            "2026-08-01",
            f"author-{index}" if uploader is None else uploader,
            0,
            likes,
            dislikes,
            0,
            0,
            True,
            content,
            json.dumps(content),
            f"hash-{index}",
        )
        return score_homework(
            summary,
            stage=self.stage,
            mode_mask=MODE_NORMAL,
            catalog=self.catalog,
            p95_views=100,
            p95_votes=10,
            costs=self.costs,
        )

    def aggregate(self, rows):
        return aggregate_stage_scores(rows, {"s": self.stage}, computed_at=1)[0]

    def test_exact_level_promotion_skill_cost_and_monotonicity(self):
        info = self.catalog.get("A")[0]
        low = resolve_requirement(operator(), 6, None, {})
        self.assertEqual(self.costs.estimate(info, low, 1).ap, 1.5)
        high = resolve_requirement(
            operator(elite=2, level=2, skill_level=8), 6, None, {}
        )
        estimate = self.costs.estimate(info, high, 1)
        # E0/E1 max + E2 level 2, promotions, six skill levels, one mastery.
        self.assertEqual(estimate.ap, 170.5)
        self.assertTrue(estimate.complete)
        self.assertGreater(estimate.ap, self.costs.estimate(info, low, 1).ap)
        promoted = resolve_requirement(
            operator(elite=1, level=2, skill_level=8), 6, None, {}
        )
        self.assertEqual(self.costs.estimate(info, promoted, 1).ap, 169.0)

    def test_module_number_is_separate_from_rank_and_includes_lmd(self):
        info = self.catalog.get("A")[0]
        req = resolve_requirement(
            operator(elite=2, module=1), 6, {"module_level": 2}, {}
        )
        self.assertEqual(req.module, 1)
        estimate = self.costs.estimate(info, req, 1)
        self.assertTrue(estimate.complete)
        base = self.costs.estimate(
            info, resolve_requirement(operator(elite=2), 6, None, {}), 1
        )
        self.assertEqual(estimate.ap - base.ap, 33)
        unknown_rank = resolve_requirement(operator(elite=2, module=1), 6, None, {})
        self.assertIn("模组等级", self.costs.estimate(info, unknown_rank, 1).missing)

    def test_unknown_price_or_partial_training_is_never_complete(self):
        payload = cost_payload()
        payload["values"]["data"] = payload["values"]["data"][:2]
        costs = CostCatalog(payload)
        req = resolve_requirement(operator(skill_level=2), 6, None, {})
        self.assertIn(
            "材料价格.mat", costs.estimate(self.catalog.get("A")[0], req, 1).missing
        )
        row = self.score(content={"opers": [{"name": "A"}], "actions": [{"name": "A"}]})
        self.assertFalse(row.complete)
        self.assertEqual(row.difficulty_upper, 100)
        self.assertTrue(self.aggregate([row]).provisional)

    def test_fixed_and_group_targets_need_a_global_feasible_assignment(self):
        content = {
            "opers": [operator("A")],
            "groups": [
                {"name": "g1", "opers": [operator("A"), operator("B")]},
                {"name": "g2", "opers": [operator("B"), operator("C")]},
            ],
            "actions": [{"name": "A"}, {"name": "g1"}, {"name": "g2"}],
        }
        score = self.score(content=content)
        self.assertTrue(score.complete)
        self.assertEqual(score.selected_operators, ("A", "B", "C"))
        self.assertAlmostEqual(score.training_cost_ap, 4.5)
        content["groups"][1]["opers"] = [operator("B")]
        impossible = self.score(content=content)
        self.assertFalse(impossible.complete)
        self.assertIn("可行阵容", impossible.missing_fields)

    def test_duplicates_and_search_truncation_are_not_official_routes(self):
        duplicate = self.score(
            content={"opers": [operator(), operator()], "actions": [{"name": "A"}]}
        )
        self.assertFalse(duplicate.complete)
        with patch("plugins.prts_difficulty.scoring.MAX_ASSIGNMENTS", 1):
            truncated = self.score()
        self.assertFalse(truncated.complete)
        self.assertEqual(truncated.difficulty_score, 0)
        self.assertIn("阵容搜索未完成", truncated.missing_fields)

    def test_score_is_the_bottleneck_of_one_real_route(self):
        row = self.score()
        self.assertTrue(row.complete)
        self.assertEqual(
            row.difficulty_score,
            max(row.training_score, row.rarity_score, row.execution_score),
        )
        self.assertGreater(row.confidence, 50)
        self.assertEqual(self.aggregate([row, self.score(2)]).support_count, 2)

    def test_fixed_reference_does_not_depend_on_other_homeworks(self):
        row = self.score()
        self.score(
            99,
            content={
                "opers": [operator("B", elite=2, level=3, skill_level=10)],
                "actions": [{"name": "B"}],
            },
        )
        self.assertEqual(row.difficulty_score, self.score().difficulty_score)

    def test_copy_prose_timing_and_high_cost_do_not_raise_supported_threshold(self):
        a, b = self.score(), self.score(2)
        stage = self.aggregate([a, b])
        copied = replace(a, homework_id=9, uploader="copier")
        expensive = replace(
            b, homework_id=10, uploader="new", solution_hash="new", difficulty_score=99
        )
        bridge = replace(b, homework_id=11, uploader=a.uploader, difficulty_score=99)
        for extra in ([copied] * 100, [expensive], [bridge]):
            self.assertEqual(
                self.aggregate([a, b, *extra]).typical_score, stage.typical_score
            )
        content = {
            "opers": [operator(level=3)],
            "doc": {"title": "新标题"},
            "actions": [
                {"type": "Deploy", "name": "A", "location": [1, 1], "pre_delay": 42}
            ],
        }
        self.assertEqual(self.score(content=content).solution_hash, a.solution_hash)

    def test_cheapest_independent_pair_can_exclude_the_single_cheapest_row(self):
        a = replace(self.score(), difficulty_score=1, uploader="a", solution_hash="x")
        b = replace(self.score(2), difficulty_score=20, uploader="b", solution_hash="x")
        c = replace(self.score(3), difficulty_score=30, uploader="a", solution_hash="y")
        result = self.aggregate([a, b, c])
        self.assertFalse(result.provisional)
        self.assertEqual(result.typical_score, 30)
        self.assertEqual(result.low_score, 1)

    def test_one_author_or_one_strategy_cannot_supply_two_supports(self):
        a, b = self.score(), self.score(2)
        for copied in (
            replace(b, uploader=a.uploader),
            replace(b, solution_hash=a.solution_hash),
        ):
            self.assertTrue(self.aggregate([a, copied]).provisional)
        self.assertFalse(self.aggregate([a, b]).provisional)

    def test_unknown_ownership_remains_provisional_with_coverage_preserved(self):
        self.catalog = OperatorCatalog([OperatorInfo("A", 6, "char_a")])
        row = self.score()
        self.assertFalse(row.complete)
        self.assertEqual(row.availability_coverage, 0)
        self.assertEqual(row.rarity_score, 0)
        self.assertTrue(self.aggregate([row, self.score(2)]).provisional)

    def test_unspecified_module_does_not_add_cost_or_block_support(self):
        raw = operator()
        del raw["requirements"]["module"]
        row = self.score(content={"opers": [raw], "actions": [{"name": "A"}]})
        self.assertTrue(row.complete)
        self.assertEqual(row.training_cost_ap, self.score().training_cost_ap)

    def test_missing_ownership_preserves_known_lower_estimate(self):
        self.catalog = OperatorCatalog([
            OperatorInfo("A", 6, "char_a"),
            OperatorInfo("B", 6, "char_b", own_rate=0.8),
        ])
        row = self.score(content={
            "opers": [operator("A"), operator("B")],
            "actions": [{"name": "A"}, {"name": "B"}],
        })
        self.assertFalse(row.complete)
        self.assertEqual(row.availability_coverage, 0.5)
        self.assertAlmostEqual(row.rarity_score, 20)
        self.assertIn("持有率数据", row.missing_fields)

    def test_components_sum_to_cost_and_structured_module_level_is_used(self):
        raw = operator(elite=2, module=1, module_level=2)
        req = resolve_requirement(raw, 6, None, {})
        estimate = self.costs.estimate(self.catalog.get("A")[0], req, 1)
        self.assertTrue(estimate.complete)
        parts = dict(estimate.components_ap)
        self.assertAlmostEqual(sum(parts.values()), estimate.ap)
        self.assertEqual(parts["module"], 33)
        self.assertEqual(parts["skill"], 0)
        mastered = self.costs.estimate(
            self.catalog.get("A")[0],
            resolve_requirement(operator(elite=2, skill_level=8), 6, None, {}), 1,
        )
        self.assertEqual(dict(mastered.components_ap)["skill"], 80)

    def test_views_and_corpus_percentiles_cannot_create_confidence(self):
        for views, reference in ((0, 1), (10**9, 100)):
            self.assertEqual(confidence_score(views=views, likes=0, dislikes=0, p95_views=reference, p95_votes=1), 0)
        a = confidence_score(views=1, likes=10, dislikes=1, p95_views=1, p95_votes=1)
        b = confidence_score(views=10**9, likes=10, dislikes=1, p95_views=10**9, p95_votes=10**9)
        self.assertEqual(a, b)

    def test_fresh_unrated_or_disputed_homeworks_remain_visible_and_provisional(self):
        for votes in ((0, 0), (1, 0), (2, 20)):
            rows = [self.score(index, likes=votes[0], dislikes=votes[1]) for index in (1, 2)]
            result = self.aggregate(rows)
            self.assertTrue(all(row.complete for row in rows))
            self.assertTrue(result.provisional)
            self.assertEqual(result.support_count, 0)
            self.assertGreater(result.typical_score, 0)
            self.assertEqual(result.confidence, 0)

    def test_untrusted_cheap_copy_cannot_displace_reliable_evidence_or_lower_ranking(self):
        a, b = self.score(), self.score(2)
        bad = replace(a, homework_id=9, difficulty_score=0, confidence=0)
        result = self.aggregate([bad, a, b])
        self.assertFalse(result.provisional)
        self.assertEqual(result.support_count, 2)
        self.assertEqual(result.low_score, a.difficulty_score)
        self.assertEqual(result.typical_score, b.difficulty_score)

    def test_confidence_uses_feedback_strength_and_copies_do_not_inflate_it(self):
        weak = self.aggregate([self.score(likes=4), self.score(2, likes=4)])
        a, b = self.score(), self.score(2)
        strong = self.aggregate([a, b])
        self.assertGreater(strong.confidence, weak.confidence)
        self.assertLess(strong.confidence, min(a.confidence, b.confidence))
        copies = [replace(a, homework_id=i, uploader=f"copier-{i}") for i in range(10, 30)]
        self.assertEqual(self.aggregate([a, b, *copies]).confidence, strong.confidence)

    def test_unknown_author_cannot_supply_independent_support(self):
        result = self.aggregate([self.score(uploader=""), self.score(2)])
        self.assertTrue(result.provisional)

    def test_author_identity_survives_nickname_changes(self):
        a = replace(self.score(), uploader_id="user-1", uploader="原名")
        b = replace(self.score(2), uploader_id="user-1", uploader="新名")
        self.assertTrue(self.aggregate([a, b]).provisional)
        self.assertFalse(self.aggregate([a, replace(b, uploader_id="user-2")]).provisional)

    def test_undeployed_rare_member_does_not_inflate_known_cost_but_blocks_certainty(self):
        base = self.score()
        inflated = self.score(content={
            "opers": [operator(), operator("B", elite=2, level=3, skill_level=10)],
            "actions": [{"name": "A", "location": [1, 1]}],
        })
        self.assertEqual(inflated.training_cost_ap, base.training_cost_ap)
        self.assertEqual(inflated.difficulty_score, base.difficulty_score)
        self.assertEqual(inflated.unused_operators, ("B",))
        self.assertGreater(inflated.solutions[0]["squad_cost_ap"], inflated.training_cost_ap)
        self.assertFalse(inflated.complete)
        self.assertIn("未部署成员的编队被动或冗余待核验", inflated.missing_fields)

    def test_variable_conditions_are_not_mixed_or_called_easy(self):
        for category, stage_id in (("危机合约", "s"), ("活动关卡", "act1bossrush_01"), ("集成战略", "s"), ("保全派驻", "s")):
            with self.subTest(category=category, stage_id=stage_id):
                self.stage = StageInfo(stage_id, "地图", category, "赛季", "代号")
                rows = [self.score(index) for index in (1, 2)]
                result = aggregate_stage_scores(rows, {stage_id: self.stage}, computed_at=1)[0]
                self.assertTrue(result.variable_difficulty)
                self.assertTrue(result.provisional)
                self.assertEqual(result.support_count, 0)
                self.assertEqual(result.typical_score, 0)

    def test_combined_confidence_cannot_hide_a_weak_mode(self):
        normal = self.aggregate([self.score(), self.score(2)])
        challenge = replace(normal, mode="突袭", confidence=0, provisional=True)
        combined = combine_stage_scores([normal, challenge])[0]
        self.assertEqual(combined.confidence, 0)
        self.assertTrue(combined.provisional)

    def test_chinese_actions_output_defaults_and_timing_clusters(self):
        a, gaps = execution_estimate(
            [{"name": "A"}, {"type": "技能"}, {"type": "撤退"}]
        )
        b, _ = execution_estimate(
            [{"name": "A"}, {"type": "Skill"}, {"type": "Retreat"}]
        )
        self.assertFalse(gaps)
        self.assertEqual(a, b)
        self.assertEqual(
            a,
            execution_estimate(
                [
                    {"type": "Output"},
                    {"name": "A"},
                    {"type": "Skill"},
                    {"type": "Retreat"},
                ]
            )[0],
        )
        self.assertEqual(
            a,
            execution_estimate(
                [
                    {"name": "A", "timeout": 20_000},
                    {"type": "Skill"},
                    {"type": "Retreat"},
                ]
            )[0],
        )
        paced, _ = execution_estimate(
            [
                {"name": "A"},
                {"type": "Skill", "pre_delay": 500},
                {"type": "Retreat", "pre_delay": 500},
            ]
        )
        self.assertLess(paced, a)

    def test_uncountable_automatic_skills_are_ignored(self):
        row = operator()
        row["skill_usage"] = 1
        self.assertTrue(
            self.score(content={"opers": [row], "actions": [{"name": "A"}]}).complete
        )
        for usage in (0, 1, 2, 3):
            score, gaps = execution_estimate([
                {"name": "A"},
                {"type": "SkillUsage", "name": "A", "skill_usage": usage},
                {"type": "SkillDaemon"},
            ])
            self.assertFalse(gaps)
            self.assertEqual(score, execution_estimate([{"name": "A"}])[0])
        row["skill_usage"], row["skill_times"] = 2, "unknown"
        ignored = self.score(content={"opers": [row], "actions": [{"name": "A"}]})
        self.assertTrue(ignored.complete)
        self.assertEqual(ignored.execution_score, self.score().execution_score)
        row["skill_usage"], row["skill_times"] = 2, 10
        finite = self.score(content={"opers": [row], "actions": [{"name": "A"}]})
        self.assertGreater(finite.execution_score, self.score().execution_score)

    def test_potential_support_and_unknown_actions_remain_provisional(self):
        for content in (
            {"opers": [operator(potentiality=6)], "actions": [{"name": "A"}]},
            {
                "opers": [operator()],
                "doc": {"title": "借一"},
                "actions": [{"name": "A"}],
            },
            {"opers": [operator()], "actions": [{"type": "FutureAction", "name": "A"}]},
        ):
            self.assertFalse(self.score(content=content).complete)

    def test_modes_keep_real_representative_and_provisional_state(self):
        normal = self.aggregate([self.score(), self.score(2)])
        challenge = replace(
            normal,
            mode="突袭",
            typical_score=80,
            training_score=80,
            representative_homework_id=99,
        )
        combined = combine_stage_scores([normal, challenge])[0]
        self.assertEqual(combined.typical_score, 80)
        self.assertEqual(combined.training_score, 80)
        self.assertEqual(combined.representative_homework_id, 99)
        self.assertTrue(
            combine_stage_scores([normal, replace(challenge, provisional=True)])[
                0
            ].provisional
        )

    def test_cost_version_is_stable_and_mixed_versions_are_rejected(self):
        self.assertEqual(self.costs.version, CostCatalog(cost_payload()).version)
        with self.assertRaises(ValueError):
            self.aggregate([self.score(), replace(self.score(2), cost_version="other")])
        with self.assertRaises(ValueError):
            self.aggregate([self.score(), replace(self.score(2), scoring_version="old")])


class ThresholdPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = DifficultyDatabase(self.root / "scores.sqlite3")
        await self.db.initialize()

    async def asyncTearDown(self):
        self.temp.cleanup()

    async def test_pinned_cost_cache_and_map_context_survive_restart(self):
        client = AsyncMock()
        client.fetch_cost_payload.return_value = cost_payload()
        service = DifficultyService(
            config=Config(),
            database=self.db,
            client=client,
            bundled_operator_path=self.root / "unused",
            operator_cache_path=self.root / "operators.json",
        )
        first = await service._cost_catalog()
        self.assertIsNotNone(first)
        again = DifficultyService(
            config=Config(),
            database=self.db,
            client=client,
            bundled_operator_path=self.root / "unused",
            operator_cache_path=self.root / "operators.json",
        )
        self.assertEqual(first.version, (await again._cost_catalog()).version)
        client.fetch_cost_payload.assert_awaited_once()

    async def test_old_model_is_not_advertised_as_active(self):
        await self.db._write(
            lambda conn: conn.execute(
                "INSERT INTO meta(key,value) VALUES ('active_snapshot_id','7')"
            )
        )
        self.assertIsNone(await self.db.active_snapshot_id())
        self.assertTrue(await self.db.is_stale(36))

    async def test_refresh_round_trips_supported_routes_and_excludes_provisional_ranking(
        self,
    ):
        client = AsyncMock()
        stage = StageInfo("s", "S-1", "主题曲", "章", "S-1")
        client.fetch_stages.return_value = [stage]
        client.fetch_operator_payload.return_value = [
            {"name": "A", "id": "char_a", "rarity": 6}
        ]
        client.fetch_operator_statistics_payload.return_value = {
            "data": {
                "result": [
                    {"charId": "char_a", "own": 90, "sampleSize": 100},
                ]
            }
        }
        client.fetch_operator_release_payload.return_value = {}
        client.fetch_cost_payload.return_value = cost_payload()
        content = {"stage_name": "s", "opers": [operator()]}
        client.fetch_homework_summaries.return_value = [
            HomeworkSummary(
                index,
                "2026-08-01",
                f"author-{index}",
                0,
                20,
                0,
                0,
                0,
                True,
                content,
                json.dumps(content),
                f"hash-{index}",
            )
            for index in (1, 2)
        ]
        client.fetch_detail.side_effect = lambda index: {
            "actions": [{"name": "A", "location": [index, 1]}],
        }
        service = DifficultyService(
            Config(prts_detail_requests_per_second=10),
            self.db,
            client,
            self.root / "unused",
            self.root / "operators.json",
        )
        result = await service.refresh(force=True)
        self.assertEqual(result.status, "success")
        self.assertEqual(result.details_fetched, 2)
        ranking = await service.rank_stages(mode="普通")
        self.assertEqual(len(ranking.items), 1)
        stage_score = ranking.items[0]
        self.assertFalse(stage_score.provisional)
        self.assertEqual(stage_score.support_count, 2)
        stored = await self.db.list_homework_scores()
        self.assertTrue(all(row.complete for row in stored))
        self.assertEqual(stored[0].selected_operators, ("A",))
        self.assertEqual(stored[0].solutions[0]["operators"], ("A",))
        self.assertIsInstance(stored[0].missing_fields, tuple)
        self.assertIsInstance(stored[0].unused_operators, tuple)
        self.assertGreater(stage_score.effective_support, 1)
        self.assertGreater(stage_score.representative_confidence, 50)
        self.assertIn("cost_components_ap", stored[0].solutions[0])
        snapshot = await self.db.start_sync()
        await self.db.replace_snapshot(
            snapshot, stored, [replace(stage_score, provisional=True)]
        )
        self.assertEqual((await service.rank_stages(mode="普通")).items, ())
        with self.assertRaises(ValueError):
            await self.db.replace_snapshot(
                snapshot, stored, [replace(stage_score, scoring_version="old")]
            )

    async def test_invalid_cost_cache_is_refetched(self):
        path = self.root / f"prts_costs_{SCORING_VERSION}.json"
        DifficultyService._write_json(path, {"invalid": True})
        client = AsyncMock()
        client.fetch_cost_payload.return_value = cost_payload()
        service = DifficultyService(
            Config(),
            self.db,
            client,
            self.root / "unused",
            self.root / "operators.json",
        )
        self.assertIsNotNone(await service._cost_catalog())
        client.fetch_cost_payload.assert_awaited_once()

    async def test_client_uses_pinned_tables_and_post_for_values(self):
        seen = []
        payload = cost_payload()

        def handler(request):
            seen.append((request.method, str(request.url)))
            if "api.github.com" in request.url.host:
                data = {"sha": "a" * 40}
            elif request.url.path.endswith("/item/v7/value"):
                self.assertEqual(request.content, b"{}")
                data = payload["values"]
            else:
                key = {
                    "/cultivate.json": "cultivate",
                    "/level.json": "levels",
                    "/uniequip_table.json": "modules",
                    "/stage_table.json": "stages",
                }
                data = next(
                    value
                    for suffix, name in key.items()
                    if request.url.path.endswith(suffix)
                    for value in [payload[name]]
                )
            return httpx.Response(200, json=data)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            result = await PrtsClient(Config(), http).fetch_cost_payload()
        self.assertEqual(result["game_sha"], "a" * 40)
        self.assertTrue(
            any(method == "POST" and "/item/v7/value" in url for method, url in seen)
        )
        self.assertTrue(
            all(
                "/" + "a" * 40 + "/" in url
                for _, url in seen
                if "raw.githubusercontent.com" in url
            )
        )

    async def test_map_extraction_counts_buildable_tiles_and_deployment_limit(self):
        def handler(request):
            return httpx.Response(200, json={
                "options": {"characterLimit": 8, "initialCost": 10, "costIncreaseTime": 1},
                "mapData": {
                    "tiles": [{"buildableType": "NONE"}, {"buildableType": "MELEE"}],
                    "map": [[0, 1, 1]],
                },
                "waves": [{}, {}],
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            result = await PrtsClient(Config(), http).fetch_map_context("s", cost_payload())
        self.assertEqual(result["buildable_tiles"], 2)
        self.assertEqual(result["deployment_limit"], 8)
