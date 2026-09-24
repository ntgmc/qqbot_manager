from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

from nonebot import logger

from .client import PrtsClient
from .config import Config
from .costs import CostCatalog
from .database import DifficultyDatabase
from .models import (
    MODE_CHALLENGE,
    MODE_NORMAL,
    SCORING_VERSION,
    EventRankingPage,
    EventScore,
    HomeworkScore,
    HomeworkSummary,
    OperatorRankingPage,
    OperatorScore,
    RankingPage,
    RefreshResult,
    StageInfo,
    StageScore,
    SyncStatus,
)
from .parsing import (
    OperatorCatalog,
    StageCatalog,
    infer_stage_labels_from_titles,
    mode_mask_for_content,
    normalize_text,
    stage_aliases,
)
from .scoring import (
    _spearman_correlation,
    aggregate_operator_scores,
    aggregate_stage_scores,
    assign_percentiles,
    percentile,
    score_homework,
)


class RefreshAlreadyRunning(RuntimeError):
    pass


class DifficultyService:
    def __init__(
        self,
        config: Config,
        database: DifficultyDatabase,
        client: PrtsClient,
        bundled_operator_path: Path,
        operator_cache_path: Path,
    ):
        self.config = config
        self.database = database
        self.client = client
        self.bundled_operator_path = bundled_operator_path
        self.operator_cache_path = operator_cache_path
        self._refresh_lock = asyncio.Lock()
        self._costs: CostCatalog | None = None
        self._cost_payload: dict[str, Any] | None = None
        self._refresh_task: asyncio.Task[RefreshResult] | None = None
        self._operator_stats_cache: dict[
            tuple[int, str, str | None, str | None], tuple[OperatorScore, ...]
        ] = {}

    @property
    def is_refreshing(self) -> bool:
        return self._refresh_lock.locked() or (
            self._refresh_task is not None and not self._refresh_task.done()
        )

    @staticmethod
    def _write_json(path: Path, payload: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    @staticmethod
    def _read_json(path: Path) -> Any:
        return json.loads(path.read_text(encoding="utf-8"))

    async def _operator_payload(self) -> Any:
        try:
            payload = await self.client.fetch_operator_payload()
            await asyncio.to_thread(
                self._write_json,
                self.operator_cache_path,
                payload,
            )
            return payload
        except Exception as error:
            logger.warning(
                "更新 PRTS 干员元数据失败，使用本地缓存：error_type={}",
                type(error).__name__,
            )
        for path in (self.operator_cache_path, self.bundled_operator_path):
            try:
                if path.is_file():
                    return await asyncio.to_thread(self._read_json, path)
            except (OSError, ValueError, json.JSONDecodeError):
                logger.warning("读取 PRTS 干员元数据失败：path={}", path)
        raise RuntimeError("没有可用的 PRTS 干员元数据")

    async def _optional_operator_payload(
        self,
        method_name: str,
        cache_name: str,
        label: str,
    ) -> Any:
        cache_path = self.operator_cache_path.parent / cache_name
        fetcher = getattr(self.client, method_name, None)
        if callable(fetcher):
            try:
                payload = await fetcher()
                await asyncio.to_thread(
                    self._write_json,
                    cache_path,
                    payload,
                )
                return payload
            except Exception as error:
                logger.warning(
                    "更新{}失败，使用本地缓存：error_type={}",
                    label,
                    type(error).__name__,
                )
        try:
            if cache_path.is_file():
                return await asyncio.to_thread(self._read_json, cache_path)
        except (OSError, ValueError, json.JSONDecodeError):
            logger.warning("读取{}缓存失败：path={}", label, cache_path)
        return None

    async def _operator_catalog(self) -> OperatorCatalog:
        payload, progression, releases = await asyncio.gather(
            self._operator_payload(),
            self._optional_operator_payload(
                "fetch_operator_statistics_payload",
                "prts_operator_statistics.json",
                "一图流干员统计",
            ),
            self._optional_operator_payload(
                "fetch_operator_release_payload",
                "prts_operator_releases.json",
                "一图流干员实装信息",
            ),
        )
        return await asyncio.to_thread(
            OperatorCatalog.from_payload,
            payload,
            progression_payload=progression,
            release_payload=releases,
        )

    async def _cost_catalog(self, *, fetch: bool = True) -> CostCatalog | None:
        if self._costs is not None:
            return self._costs
        path = self.operator_cache_path.parent / f"prts_costs_{SCORING_VERSION}.json"
        if path.is_file():
            try:
                payload = await asyncio.to_thread(self._read_json, path)
                catalog = await asyncio.to_thread(CostCatalog, payload)
                self._cost_payload, self._costs = payload, catalog
                return catalog
            except (OSError, ValueError, TypeError, KeyError):
                logger.warning("养成成本缓存无效，将尝试重新获取")
        if not fetch or not callable(getattr(self.client, "fetch_cost_payload", None)):
            return None
        try:
            payload = await self.client.fetch_cost_payload()
            catalog = await asyncio.to_thread(CostCatalog, payload)
            await asyncio.to_thread(self._write_json, path, payload)
        except Exception as error:
            logger.warning("养成成本暂不可用，结果将标为暂定：{}", type(error).__name__)
            return None
        self._cost_payload, self._costs = payload, catalog
        return catalog

    @staticmethod
    def _eligible_summary(
        summary: HomeworkSummary,
        stage_catalog: StageCatalog,
    ) -> tuple[StageInfo, int] | None:
        content = summary.content
        if str(content.get("type", "COPILOT")) == "SSS":
            return None
        stage_name = str(content.get("stage_name", "")).strip()
        if not stage_name or "easy" in stage_name.lower():
            return None
        stage = stage_catalog.resolve(stage_name)
        if stage is None:
            return None
        return stage, mode_mask_for_content(content)

    def _score_summaries(
        self,
        stage_rows: list[StageInfo],
        summaries: list[HomeworkSummary],
        operators: OperatorCatalog,
    ) -> tuple[
        list[tuple[HomeworkSummary, StageInfo, int]],
        dict[str, StageInfo],
        dict[int, HomeworkScore],
        dict[int, tuple[HomeworkSummary, StageInfo, int]],
        int,
        int,
    ]:
        stage_catalog = StageCatalog(stage_rows)
        eligible: list[tuple[HomeworkSummary, StageInfo, int]] = []
        for summary in summaries:
            resolved = self._eligible_summary(summary, stage_catalog)
            if resolved is None:
                continue
            stage, mode_mask = resolved
            eligible.append((summary, stage, mode_mask))
        if not eligible:
            raise RuntimeError("PRTS Plus 没有返回可评分作业")

        titles_by_stage: dict[str, list[str]] = defaultdict(list)
        for summary, stage, _ in eligible:
            document = summary.content.get("doc")
            if not isinstance(document, dict):
                continue
            title = str(document.get("title", "")).strip()
            if title:
                titles_by_stage[stage.stage_id].append(title)
        inferred_stages = infer_stage_labels_from_titles(
            stage_rows,
            titles_by_stage,
        )
        stages_by_id = {stage.stage_id: stage for stage in inferred_stages}
        eligible = [
            (summary, stages_by_id[stage.stage_id], mode_mask)
            for summary, stage, mode_mask in eligible
        ]
        p95_views = percentile([item[0].views for item in eligible], 0.95, 100)
        p95_votes = percentile(
            [item[0].likes + item[0].dislikes for item in eligible],
            0.95,
            10,
        )
        scores_by_id: dict[int, HomeworkScore] = {}
        source_by_id: dict[int, tuple[HomeworkSummary, StageInfo, int]] = {}
        for summary, stage, mode_mask in eligible:
            scores_by_id[summary.homework_id] = score_homework(
                summary,
                stage=stage,
                mode_mask=mode_mask,
                catalog=operators,
                p95_views=p95_views,
                p95_votes=p95_votes,
                costs=self._costs,
            )
            source_by_id[summary.homework_id] = (summary, stage, mode_mask)
        return (
            eligible,
            stages_by_id,
            scores_by_id,
            source_by_id,
            p95_views,
            p95_votes,
        )

    async def refresh(self, *, force: bool = False) -> RefreshResult:
        if self._refresh_lock.locked():
            raise RefreshAlreadyRunning("作业数据刷新已在运行")
        async with self._refresh_lock:
            if not force and not await self.database.is_stale(self.config.prts_stale_hours):
                status = await self.get_sync_status()
                return RefreshResult(
                    run_id=status.active_snapshot_id or 0,
                    status="fresh",
                    summaries=status.summaries,
                    eligible=status.eligible,
                    details_fetched=0,
                    stages=status.stages,
                )
            run_id = await self.database.start_sync()
            summaries_count = 0
            summary_pages = 0
            summary_total = 0
            eligible_count = 0
            details_processed = 0
            details_total = 0
            details_fetched = 0
            stage_score_count = 0

            async def report_summary_progress(
                page: int,
                count: int,
                total: int | None,
            ) -> None:
                nonlocal summaries_count, summary_pages, summary_total
                summaries_count = count
                summary_pages = page
                if total is not None:
                    summary_total = total
                await self.database.update_sync_progress(
                    run_id,
                    phase="fetching_summaries",
                    summaries=summaries_count,
                    summary_pages=summary_pages,
                    summary_total=summary_total,
                )

            try:
                stage_rows, summaries, operators, _ = await asyncio.gather(
                    self.client.fetch_stages(),
                    self.client.fetch_homework_summaries(
                        progress=report_summary_progress
                    ),
                    self._operator_catalog(),
                    self._cost_catalog(),
                )
                summaries_count = len(summaries)
                await self.database.update_sync_progress(
                    run_id,
                    phase="scoring_summaries",
                    summaries=summaries_count,
                )
                (
                    eligible,
                    stages_by_id,
                    scores_by_id,
                    source_by_id,
                    p95_views,
                    p95_votes,
                ) = await asyncio.to_thread(
                    self._score_summaries,
                    stage_rows,
                    summaries,
                    operators,
                )
                eligible_count = len(eligible)
                await self.database.update_sync_progress(
                    run_id,
                    phase="scoring_summaries",
                    summaries=summaries_count,
                    eligible=eligible_count,
                )

                detail_ids = self._detail_candidates(list(scores_by_id.values()))
                details_total = len(detail_ids)
                await self.database.update_sync_progress(
                    run_id,
                    phase="fetching_details",
                    details_processed=0,
                    details_total=details_total,
                    details_fetched=0,
                )
                delay = 1 / self.config.prts_detail_requests_per_second
                last_request_at = 0.0
                last_progress_at = time.monotonic()
                for index, homework_id in enumerate(detail_ids, start=1):
                    summary, stage, mode_mask = source_by_id[homework_id]
                    detail = await self.database.get_detail_cache(
                        homework_id,
                        summary.summary_hash,
                    )
                    if detail is None:
                        wait = delay - (time.monotonic() - last_request_at)
                        if wait > 0:
                            await asyncio.sleep(wait)
                        try:
                            detail = await self.client.fetch_detail(homework_id)
                            last_request_at = time.monotonic()
                            await self.database.save_detail_cache(
                                homework_id,
                                summary.summary_hash,
                                detail,
                            )
                            details_fetched += 1
                        except Exception as error:
                            logger.warning(
                                "补全 PRTS 作业详情失败：homework_id={};error_type={}",
                                homework_id,
                                type(error).__name__,
                            )
                            detail = None
                    if detail is not None:
                        scores_by_id[homework_id] = await asyncio.to_thread(
                            score_homework,
                            summary,
                            stage=stage,
                            mode_mask=mode_mask,
                            catalog=operators,
                            p95_views=p95_views,
                            p95_votes=p95_votes,
                            detail_content=detail,
                            costs=self._costs,
                        )
                    details_processed = index
                    now = time.monotonic()
                    if (
                        index == details_total
                        or index % 25 == 0
                        or now - last_progress_at >= 5
                    ):
                        await self.database.update_sync_progress(
                            run_id,
                            phase="fetching_details",
                            details_processed=details_processed,
                            details_total=details_total,
                            details_fetched=details_fetched,
                        )
                        last_progress_at = now

                homework_scores = list(scores_by_id.values())
                await self.database.update_sync_progress(
                    run_id,
                    phase="aggregating",
                    details_processed=details_processed,
                    details_total=details_total,
                    details_fetched=details_fetched,
                )
                stage_scores = await asyncio.to_thread(
                    aggregate_stage_scores,
                    homework_scores,
                    stages_by_id,
                    computed_at=int(time.time()),
                )
                stage_score_count = len(stage_scores)
                await self.database.update_sync_progress(
                    run_id,
                    phase="writing_snapshot",
                    stages=stage_score_count,
                )
                await self.database.replace_snapshot(run_id, homework_scores, stage_scores)
                self._operator_stats_cache.clear()
                await self.database.finish_sync(
                    run_id,
                    status="success",
                    summaries=summaries_count,
                    summary_pages=summary_pages,
                    summary_total=summary_total,
                    eligible=eligible_count,
                    details_processed=details_processed,
                    details_total=details_total,
                    details_fetched=details_fetched,
                    stages=stage_score_count,
                )
                logger.info(
                    "PRTS 难度数据刷新完成：summaries={};eligible={};details={};stages={}",
                    summaries_count,
                    eligible_count,
                    details_fetched,
                    stage_score_count,
                )
                return RefreshResult(
                    run_id=run_id,
                    status="success",
                    summaries=summaries_count,
                    eligible=eligible_count,
                    details_fetched=details_fetched,
                    stages=stage_score_count,
                )
            except asyncio.CancelledError:
                await self.database.finish_sync(
                    run_id,
                    status="cancelled",
                    summaries=summaries_count,
                    summary_pages=summary_pages,
                    summary_total=summary_total,
                    eligible=eligible_count,
                    details_processed=details_processed,
                    details_total=details_total,
                    details_fetched=details_fetched,
                    stages=stage_score_count,
                    error="任务已取消",
                )
                raise
            except Exception as error:
                await self.database.finish_sync(
                    run_id,
                    status="failed",
                    summaries=summaries_count,
                    summary_pages=summary_pages,
                    summary_total=summary_total,
                    eligible=eligible_count,
                    details_processed=details_processed,
                    details_total=details_total,
                    details_fetched=details_fetched,
                    stages=stage_score_count,
                    error=f"{type(error).__name__}: {error}",
                )
                logger.exception("PRTS 难度数据刷新失败")
                return RefreshResult(
                    run_id=run_id,
                    status="failed",
                    summaries=summaries_count,
                    eligible=eligible_count,
                    details_fetched=details_fetched,
                    stages=stage_score_count,
                    error=str(error),
                )

    def _detail_candidates(self, scores: list[HomeworkScore]) -> list[int]:
        buckets: dict[tuple[str, int], list[HomeworkScore]] = defaultdict(list)
        for score in scores:
            if score.mode_mask & MODE_NORMAL:
                buckets[(score.stage_id, MODE_NORMAL)].append(score)
            if score.mode_mask & MODE_CHALLENGE:
                buckets[(score.stage_id, MODE_CHALLENGE)].append(score)
        selected: set[int] = set()
        for members in buckets.values():
            selected.update(member.homework_id for member in members)
        confidence_by_id = scores_by_confidence(scores)
        return sorted(
            selected,
            key=lambda item: confidence_by_id.get(item, 0),
            reverse=True,
        )

    def schedule_refresh(self, *, force: bool = False) -> bool:
        if self.is_refreshing:
            return False
        self._refresh_task = asyncio.create_task(
            self.refresh(force=force),
            name="qqbot-prts-difficulty-refresh",
        )
        return True

    async def cancel_refresh(self) -> None:
        task = self._refresh_task
        if task is None:
            return
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._refresh_task = None

    async def get_stage_scores(
        self, query: str, mode: str | None = None,
    ) -> list[StageScore]:
        rows = await self._get_stage_scores(query, mode)
        await self._cost_catalog(fetch=False)
        if self._cost_payload is None or self._costs is None:
            return rows
        fetcher = getattr(self.client, "fetch_map_context", None)
        if not callable(fetcher):
            return rows
        for row in rows:
            key = hashlib.sha256(f"{self._costs.version}:{row.stage_id}".encode()).hexdigest()
            path = self.operator_cache_path.parent / f"prts_map_{key}.json"
            try:
                if path.is_file():
                    context = await asyncio.to_thread(self._read_json, path)
                else:
                    context = await fetcher(row.stage_id, self._cost_payload)
                    await asyncio.to_thread(self._write_json, path, context)
                if isinstance(context, dict):
                    row.map_context = context
            except Exception as error:
                logger.warning("地图说明暂不可用：{}", type(error).__name__)
        return rows

    async def _get_stage_scores(
        self,
        query: str,
        mode: str | None = None,
    ) -> list[StageScore]:
        selected_mode = mode or "综合"
        if selected_mode == "综合":
            rows = combine_stage_scores(await self.database.list_stage_scores())
        else:
            rows = await self.database.list_stage_scores(selected_mode)
        key = normalize_text(query)
        exact = [row for row in rows if normalize_text(row.stage_id) == key]
        if exact:
            return sorted(exact, key=lambda row: row.mode)
        query_aliases = stage_aliases(query)
        aliases = [
            row
            for row in rows
            if query_aliases
            & (stage_aliases(row.stage_name) | stage_aliases(row.cat_three))
        ]
        unique: dict[tuple[str, str], StageScore] = {
            (row.stage_id, row.mode): row for row in aliases
        }
        return sorted(unique.values(), key=lambda row: (row.stage_id, row.mode))

    async def _operator_rows(
        self,
        *,
        mode: str,
        category: str | None = None,
        stage_id: str | None = None,
    ) -> tuple[OperatorScore, ...]:
        snapshot_id = await self.database.active_snapshot_id()
        if snapshot_id is None:
            return ()
        key = (snapshot_id, mode, category, stage_id)
        cached = self._operator_stats_cache.get(key)
        if cached is not None:
            return cached
        stage_rows = await self.database.list_stage_scores()
        stages = {
            row.stage_id: StageInfo(
                stage_id=row.stage_id,
                name=row.stage_name,
                cat_one=row.cat_one,
                cat_two=row.cat_two,
                cat_three=row.cat_three,
            )
            for row in stage_rows
        }
        scores = await self.database.list_homework_scores()
        rows = tuple(
            await asyncio.to_thread(
                aggregate_operator_scores,
                scores,
                stages,
                mode=mode,
                category=category,
                stage_id=stage_id,
            )
        )
        self._operator_stats_cache[key] = rows
        return rows

    async def get_operator_stats(
        self,
        query: str,
        mode: str = "综合",
        category: str | None = None,
    ) -> list[OperatorScore]:
        rows = await self._operator_rows(mode=mode, category=category)
        key = normalize_text(query)
        exact = [row for row in rows if normalize_text(row.operator_name) == key]
        if exact:
            return exact
        return [row for row in rows if key and key in normalize_text(row.operator_name)]

    async def get_stage_operator_stats(
        self,
        stage_id: str,
        mode: str = "综合",
        limit: int = 5,
    ) -> list[OperatorScore]:
        rows = await self._operator_rows(mode=mode, stage_id=stage_id)
        rows = [row for row in rows if row.metadata_coverage > 0]
        return sorted(
            rows,
            key=lambda row: (
                row.appearance_rate * (0.5 + 0.5 * row.confidence / 100),
                row.appearance_rate,
            ),
            reverse=True,
        )[: max(0, limit)]

    async def rank_operators(
        self,
        *,
        mode: str = "综合",
        metric: str = "appearance",
        category: str | None = None,
        page: int = 1,
    ) -> OperatorRankingPage:
        rows = list(await self._operator_rows(mode=mode, category=category))
        rows = [row for row in rows if row.metadata_coverage > 0]
        if metric == "relation":
            rows.sort(
                key=lambda row: (
                    confidence_adjusted_relation_score(
                        row.difficulty_delta,
                        row.confidence,
                    ),
                    row.confidence,
                    row.difficulty_delta,
                ),
                reverse=True,
            )
        else:
            rows.sort(
                key=lambda row: (
                    row.appearance_rate * (0.5 + 0.5 * row.confidence / 100),
                    row.confidence,
                    row.appearance_rate,
                ),
                reverse=True,
            )
        overall = _spearman_correlation(
            [
                (row.appearance_rate, row.with_difficulty)
                for row in rows
                if not row.low_sample
            ]
        )
        total = len(rows)
        page_count = max(1, math.ceil(total / 10))
        page = max(1, min(page, page_count))
        start = (page - 1) * 10
        return OperatorRankingPage(
            tuple(rows[start : start + 10]),
            page,
            page_count,
            total,
            overall_correlation=overall,
        )

    async def rank_stages(
        self,
        *,
        mode: str = "综合",
        metric: str = "typical",
        category: str | None = None,
        page: int = 1,
    ) -> RankingPage:
        if mode == "综合":
            rows = combine_stage_scores(await self.database.list_stage_scores())
        else:
            rows = await self.database.list_stage_scores(mode)
        if category:
            key = normalize_text(category)
            rows = [
                row
                for row in rows
                if key
                in {
                    normalize_text(row.cat_one),
                    normalize_text(row.cat_two),
                    normalize_text(row.cat_three),
                }
            ]
        attribute = "low_score" if metric == "low" else "typical_score"
        rows = [row for row in rows if not row.provisional]
        rows.sort(
            key=lambda row: (getattr(row, attribute), row.stage_id),
            reverse=True,
        )
        total = len(rows)
        page_count = max(1, math.ceil(total / 10))
        page = max(1, min(page, page_count))
        start = (page - 1) * 10
        return RankingPage(tuple(rows[start : start + 10]), page, page_count, total)

    async def rank_events(
        self,
        *,
        page: int = 1,
    ) -> EventRankingPage:
        rows = await self.database.list_stage_scores()
        events = aggregate_event_scores(rows)
        events.sort(
            key=lambda event: (
                event.confidence >= 30,
                event.typical_score if event.confidence >= 30 else event.confidence,
                event.confidence,
                event.typical_score,
            ),
            reverse=True,
        )
        total = len(events)
        page_count = max(1, math.ceil(total / 10))
        page = max(1, min(page, page_count))
        start = (page - 1) * 10
        return EventRankingPage(
            tuple(events[start : start + 10]),
            page,
            page_count,
            total,
        )

    async def get_sync_status(self) -> SyncStatus:
        return await self.database.get_sync_status(running=self.is_refreshing)


def scores_by_confidence(scores: list[HomeworkScore]) -> dict[int, float]:
    return {score.homework_id: score.confidence for score in scores}


def confidence_adjusted_relation_score(delta: float, confidence: float) -> float:
    reliability = min(100.0, max(0.0, confidence)) / 100
    return delta * reliability**2


def combine_stage_scores(rows: list[StageScore]) -> list[StageScore]:
    grouped: dict[str, dict[str, StageScore]] = defaultdict(dict)
    for row in rows:
        if row.mode in {"普通", "突袭"}:
            grouped[row.stage_id][row.mode] = row

    results: list[StageScore] = []
    mode_weights = {"普通": 1.0, "突袭": 0.5}
    for modes in grouped.values():
        available = [mode for mode in ("普通", "突袭") if mode in modes]
        preferred = max(modes.values(), key=lambda row: (row.typical_score, row.mode))
        contribution_weights = [
            mode_weights[mode] * min(100.0, max(0.0, modes[mode].confidence)) / 100
            for mode in available
        ]
        contribution_sum = sum(contribution_weights)
        def combined_value(attribute: str) -> float:
            return getattr(preferred, attribute)

        combined_confidence = (
            sum(
                modes[mode].confidence * weight
                for mode, weight in zip(
                    available,
                    contribution_weights,
                    strict=True,
                )
            )
            / contribution_sum
            if contribution_sum > 0
            else 0
        )
        sample_count = max(row.sample_count for row in modes.values())
        results.append(
            StageScore(
                stage_id=preferred.stage_id,
                stage_name=preferred.stage_name,
                cat_one=preferred.cat_one,
                cat_two=preferred.cat_two,
                cat_three=preferred.cat_three,
                mode="综合",
                typical_score=round(combined_value("typical_score"), 4),
                low_score=round(combined_value("low_score"), 4),
                confidence=round(combined_confidence, 4),
                sample_count=sample_count,
                enriched_count=max(row.enriched_count for row in modes.values()),
                detail_coverage=round(combined_value("detail_coverage"), 4),
                roster_score=round(combined_value("roster_score"), 4),
                rarity_score=round(combined_value("rarity_score"), 4),
                training_score=round(combined_value("training_score"), 4),
                execution_score=round(combined_value("execution_score"), 4),
                insufficient_samples=any(row.provisional for row in modes.values()),
                scoring_version=SCORING_VERSION,
                cost_version=preferred.cost_version,
                provisional=any(row.provisional for row in modes.values()),
                support_count=min(row.support_count for row in modes.values()),
                observed_count=max(row.observed_count for row in modes.values()),
                training_cost_ap=preferred.training_cost_ap,
                representative_homework_id=preferred.representative_homework_id,
                threshold_upper=max(row.threshold_upper for row in modes.values()),
                missing_fields=tuple(sorted({gap for row in modes.values() for gap in row.missing_fields})),
                low_score_fallback=all(
                    row.low_score_fallback for row in modes.values()
                ),
                computed_at=max(row.computed_at for row in modes.values()),
                training_coverage=round(combined_value("training_coverage"), 4),
                availability_coverage=round(
                    combined_value("availability_coverage"),
                    4,
                ),
            )
        )

    for attribute, target in (
        ("typical_score", "typical_percentile"),
        ("low_score", "low_percentile"),
    ):
        assign_percentiles(results, attribute, target)
    return results


def aggregate_event_scores(rows: list[StageScore]) -> list[EventScore]:
    activity_rows: list[StageScore] = []
    challenge_stages: set[tuple[str, str]] = set()
    event_category = normalize_text("活动关卡")
    uncategorized = normalize_text("未分类")
    for row in rows:
        event_name = row.cat_two.strip()
        if (
            normalize_text(row.cat_one) != event_category
            or not event_name
            or normalize_text(event_name) == uncategorized
        ):
            continue
        if row.mode in {"普通", "突袭"}:
            activity_rows.append(row)
            if row.mode == "突袭":
                challenge_stages.add((event_name, row.stage_id))

    grouped: dict[str, list[tuple[StageScore, bool]]] = defaultdict(list)
    for score in combine_stage_scores(activity_rows):
        if score.provisional:
            continue
        event_name = score.cat_two.strip()
        grouped[event_name].append(
            (
                score,
                (event_name, score.stage_id) in challenge_stages,
            )
        )

    results: list[EventScore] = []
    for event_name, members in grouped.items():
        weights = [member[0].confidence / 100 for member in members]
        weight_sum = sum(weights)
        scoring_weights = [1.0] * len(members)
        scoring_weight_sum = sum(scoring_weights)

        def weighted_average(attribute: str) -> float:
            return sum(
                getattr(member[0], attribute) * weight
                for member, weight in zip(members, scoring_weights, strict=True)
            ) / scoring_weight_sum

        effective = (
            weight_sum * weight_sum / sum(weight * weight for weight in weights)
            if weight_sum > 0
            else 0
        )
        confidence = (
            100
            * (1 - math.exp(-weight_sum / 3))
            * min(1.0, effective / 5)
        )
        results.append(
            EventScore(
                event_name=event_name,
                typical_score=round(weighted_average("typical_score"), 4),
                low_score=round(weighted_average("low_score"), 4),
                confidence=round(confidence, 4),
                stage_count=len(members),
                challenge_stage_count=sum(member[1] for member in members),
                insufficient_stages=len(members) < 3,
            )
        )

    for attribute, target in (
        ("typical_score", "typical_percentile"),
        ("low_score", "low_percentile"),
    ):
        ordered = sorted(results, key=lambda event: getattr(event, attribute))
        denominator = max(1, len(ordered) - 1)
        for index, event in enumerate(ordered):
            setattr(event, target, round(100 * index / denominator, 2))
    return results
