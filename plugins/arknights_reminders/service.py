from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import time
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from nonebot import logger
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.message import MessageSegment

from plugins.bot_core.notifications import send_admin_alert

from .client import OfficialClient, PrtsClient, ReminderSourceError
from .config import Config
from .database import ReminderDatabase
from .models import (
    CATEGORIES,
    DEFAULT_LEAD_SECONDS,
    Delivery,
    DeliveryBatch,
    ReminderEvent,
    SourceObservation,
    SyncSummary,
    canonical_event_key,
    normalize_identity,
)
from plugins.bot_core.plugin_settings import plugin_settings
from .parsing import (
    extract_prts_announcement_title,
    parse_official_article,
    parse_official_news_list,
    parse_prts_announcement,
    parse_prts_ask,
    parse_prts_yellow_shop_rotations,
)


class RefreshAlreadyRunning(RuntimeError):
    pass


PARSER_REVISION = "3"
DELIVERY_SCHEDULE_REVISION = "daytime-v1"


def _scheduled_at(deadline_at: int, lead_seconds: int, zone: ZoneInfo) -> int:
    scheduled = datetime.fromtimestamp(deadline_at - lead_seconds, zone)
    if not 9 <= scheduled.hour < 22:
        if scheduled.hour < 9:
            scheduled -= timedelta(days=1)
        scheduled = scheduled.replace(hour=21, minute=0, second=0, microsecond=0)
    return int(scheduled.timestamp())


def _related_identity(left: str, right: str) -> bool:
    first = normalize_identity(left)
    second = normalize_identity(right)
    if not first or not second:
        return False
    return first in second or second in first or any(
        first[index : index + 4] in second
        for index in range(max(0, len(first) - 3))
    )


def _observation_from_payload(payload: dict[str, Any]) -> SourceObservation:
    return SourceObservation(**payload)  # type: ignore[arg-type]


class ReminderService:
    def __init__(
        self,
        config: Config,
        database: ReminderDatabase,
        prts_client: PrtsClient,
        official_client: OfficialClient,
    ):
        self.config = config
        self.database = database
        self.prts_client = prts_client
        self.official_client = official_client
        self._refresh_lock = asyncio.Lock()
        self._dispatch_lock = asyncio.Lock()
        self._refresh_task: asyncio.Task[list[SyncSummary]] | None = None
        self._last_sync: dict[str, dict[str, Any]] = {}
        self._source_failure_counts: dict[str, int] = {}
        self._alerted_source_errors: dict[str, tuple[str, ...]] = {}
        self._paused_sources: set[str] = set()

    @property
    def group_ids(self) -> set[int]:
        return plugin_settings.group_ids("arknights_reminders")

    async def initialize(self) -> None:
        migrated_preferences = await self.database.initialize()
        self._paused_sources = {
            source
            for source in ("PRTS", "官网")
            if await self.database.get_meta(f"refresh_paused:{source}") == "1"
        }
        now = int(time.time())
        await self.ensure_recurring_events(now)
        await self.database.expire_events(now)
        schedule_changed = (
            await self.database.get_meta("delivery_schedule_revision")
            != DELIVERY_SCHEDULE_REVISION
        )
        if migrated_preferences or schedule_changed:
            for event in await self.database.list_active_events(now=now):
                await self.rebuild_event_deliveries(
                    event, now=now, allow_catchup=not migrated_preferences
                )
        if schedule_changed:
            await self.database.set_meta(
                "delivery_schedule_revision", DELIVERY_SCHEDULE_REVISION
            )

    async def _match_existing_canonical(
        self, observation: SourceObservation
    ) -> SourceObservation:
        existing = await self.database.get_event_by_canonical(
            observation.canonical_key
        )
        if existing is not None:
            return observation
        near = await self.database.find_events_near(
            observation.category, observation.deadline_at
        )
        observation_title = normalize_identity(observation.title)
        for event in near:
            event_title = normalize_identity(event.title)
            same_title = bool(observation_title and observation_title == event_title)
            same_page = bool(
                observation.source_url
                and event.source_url
                and observation.source_url == event.source_url
            )
            if (
                same_title
                or same_page
                or _related_identity(observation.activity_key, event.title)
                or _related_identity(observation.title, event.title)
            ):
                return replace(observation, canonical_key=event.canonical_key)
        return observation

    async def _process_observation(
        self, observation: SourceObservation, *, now: int
    ) -> tuple[int, int]:
        if observation.deadline_at <= now:
            return 0, 0
        observation = await self._match_existing_canonical(observation)
        await self.database.upsert_observation(observation)
        rows = await self.database.list_observations(observation.canonical_key)
        deadlines = sorted({int(row["deadline_at"]) for row in rows})
        event = await self.database.get_event_by_canonical(observation.canonical_key)
        if deadlines and deadlines[-1] - deadlines[0] > 60:
            created = await self.database.create_candidate(
                observation.canonical_key,
                "source_conflict",
                {
                    "observation": asdict(observation),
                    "deadlines": deadlines,
                    "existing_event_id": None if event is None else event.id,
                },
            )
            return 0, int(created)
        if event is not None and event.manual_locked:
            if (
                event.deadline_at != observation.deadline_at
                or event.title != observation.title
                or event.body != observation.body
            ):
                created = await self.database.create_candidate(
                    observation.canonical_key,
                    "manual_lock_changed",
                    {
                        "observation": asdict(observation),
                        "existing_event_id": event.id,
                    },
                )
                return 0, int(created)
            return 0, 0

        source_names = sorted({str(row["source"]) for row in rows})
        source_kind = "+".join(source_names) or observation.source
        preferred = next(
            (
                row
                for row in rows
                if row["confidence"] == "structured" and row["source"] == "prts"
            ),
            None,
        )
        if preferred is None:
            preferred = next(
                (row for row in rows if row["source"] == "prts"),
                rows[0] if rows else None,
            )
        chosen = observation
        if preferred is not None:
            chosen = replace(
                observation,
                title=str(preferred["title"]),
                body=str(preferred["body"]),
                source_url=str(preferred["source_url"]),
            )
        deadline_at = int(preferred["deadline_at"]) if preferred else observation.deadline_at
        event, changed, created = await self.database.upsert_auto_event(
            chosen,
            deadline_at=deadline_at,
            source_kind=source_kind,
        )
        if changed:
            await self.rebuild_event_deliveries(event, now=now, allow_catchup=True)
        return int(created), 0

    async def refresh_prts(self) -> SyncSummary:
        now = int(time.time())
        published = 0
        candidates = 0
        errors: list[str] = []
        payload = await self.prts_client.fetch_activities()
        activities, observations = parse_prts_ask(payload)
        active_activities = [
            activity
            for activity in activities
            if max(
                activity.start_at or 0,
                activity.end_at or 0,
                activity.exchange_end_at or 0,
            )
            >= now - 86_400
            and (activity.start_at or now) >= now - 180 * 86_400
        ][:30]
        active_titles = [activity.title for activity in active_activities]
        revisions = await self.prts_client.fetch_revisions(active_titles)
        announcement_refs: dict[str, int] = {}

        for observation in observations:
            created, candidate = await self._process_observation(observation, now=now)
            published += created
            candidates += candidate

        yellow_shop_observations: list[SourceObservation] = []
        yellow_shop_page = "卡池一览"
        try:
            yellow_shop_revision = (
                await self.prts_client.fetch_revisions([yellow_shop_page])
            ).get(yellow_shop_page, "")
            revision_source = f"prts:yellow-shop-pools-{PARSER_REVISION}"
            previous_revision = await self.database.get_source_revision(
                revision_source, yellow_shop_page
            )
            if not yellow_shop_revision or yellow_shop_revision != previous_revision:
                wikitext, _ = await self.prts_client.fetch_page(yellow_shop_page)
                yellow_shop_observations = parse_prts_yellow_shop_rotations(
                    wikitext=wikitext,
                    revision=yellow_shop_revision,
                    timezone_name=self.config.timezone,
                    api_url=self.config.arknights_prts_api_url,
                )
                for observation in yellow_shop_observations:
                    if observation.deadline_at <= now:
                        continue
                    created, candidate = await self._process_observation(
                        observation, now=now
                    )
                    published += created
                    candidates += candidate
                if yellow_shop_revision:
                    await self.database.set_source_revision(
                        revision_source, yellow_shop_page, yellow_shop_revision
                    )
        except Exception as error:
            errors.append(f"{yellow_shop_page}: {type(error).__name__}")

        for activity in active_activities:
            revision = revisions.get(activity.title, "")
            cache_key = f"prts:announcement:{activity.title}"
            announcement = await self.database.get_meta(cache_key)
            previous_revision = await self.database.get_source_revision(
                "prts", activity.title
            )
            if not announcement or revision != previous_revision:
                try:
                    wikitext, _ = await self.prts_client.fetch_page(activity.title)
                    announcement = extract_prts_announcement_title(wikitext)
                    if announcement:
                        await self.database.set_meta(cache_key, announcement)
                    if revision:
                        await self.database.set_source_revision(
                            "prts", activity.title, revision
                        )
                except Exception as error:
                    errors.append(f"{activity.title}: {type(error).__name__}")
                    continue
            if announcement:
                page_title = announcement.split("#", 1)[0].strip()
                if page_title:
                    reference = activity.start_at or now
                    announcement_refs[page_title] = min(
                        announcement_refs.get(page_title, reference), reference
                    )

        announcement_titles = sorted(announcement_refs)
        announcement_revisions = await self.prts_client.fetch_revisions(
            announcement_titles
        )
        for page_title in announcement_titles:
            revision = announcement_revisions.get(page_title, "")
            revision_source = f"prts:parser-{PARSER_REVISION}"
            previous = await self.database.get_source_revision(
                revision_source, page_title
            )
            if revision and revision == previous:
                continue
            try:
                wikitext, _ = await self.prts_client.fetch_page(page_title)
                parsed = parse_prts_announcement(
                    page_title=page_title,
                    wikitext=wikitext,
                    activity_key=page_title,
                    revision=revision,
                    reference_at=announcement_refs[page_title],
                    timezone_name=self.config.timezone,
                    api_url=self.config.arknights_prts_api_url,
                )
                # The structured activity index already supplies the canonical
                # activity/shop deadlines. Keep announcement-specific items
                # here to avoid publishing duplicate generic rows.
                parsed = [
                    observation
                    for observation in parsed
                    if observation.category not in {"活动关卡", "活动商店"}
                ]
                if parsed:
                    await self.database.prune_page_observations(
                        source="prts",
                        page_title=page_title,
                        retained_source_keys={item.source_key for item in parsed},
                    )
                for observation in parsed:
                    created, candidate = await self._process_observation(
                        observation, now=now
                    )
                    published += created
                    candidates += candidate
                if revision:
                    await self.database.set_source_revision(
                        revision_source, page_title, revision
                    )
            except Exception as error:
                detail = str(error) if isinstance(error, ReminderSourceError) else type(error).__name__
                errors.append(f"{page_title}: {detail}")
        return SyncSummary(
            "PRTS",
            len(observations) + len(yellow_shop_observations),
            published,
            candidates,
            tuple(errors),
        )

    async def refresh_official(self) -> SyncSummary:
        now = int(time.time())
        published = 0
        candidates = 0
        errors: list[str] = []
        list_html = await self.official_client.fetch_news_list()
        items = parse_official_news_list(
            list_html, self.config.arknights_official_news_url
        )
        observations_count = 0
        recent_items = [
            item
            for item in items[:12]
            if item.published_at >= now - 120 * 86_400
        ]
        semaphore = asyncio.Semaphore(3)

        async def fetch_and_parse(item: OfficialNewsItem):
            async with semaphore:
                article_html = await self.official_client.fetch_article(item.url)
            return await asyncio.to_thread(
                parse_official_article,
                article_html,
                item=item,
                timezone_name=self.config.timezone,
            )

        results = await asyncio.gather(
            *(fetch_and_parse(item) for item in recent_items),
            return_exceptions=True,
        )
        for item, result in zip(recent_items, results, strict=True):
            if isinstance(result, BaseException):
                errors.append(f"{item.article_id}: {type(result).__name__}")
                continue
            parsed = result
            try:
                revision = parsed[0].revision if parsed else ""
                revision_source = f"official:parser-{PARSER_REVISION}"
                previous = await self.database.get_source_revision(
                    revision_source, item.article_id
                )
                if revision and revision == previous:
                    continue
                if parsed:
                    await self.database.prune_page_observations(
                        source="official",
                        page_title=item.title,
                        retained_source_keys={row.source_key for row in parsed},
                    )
                observations_count += len(parsed)
                for observation in parsed:
                    created, candidate = await self._process_observation(
                        observation, now=now
                    )
                    published += created
                    candidates += candidate
                if revision:
                    await self.database.set_source_revision(
                        revision_source, item.article_id, revision
                    )
            except Exception as error:
                errors.append(f"{item.article_id}: {type(error).__name__}")
        return SyncSummary(
            "官网",
            observations_count,
            published,
            candidates,
            tuple(errors),
        )

    async def refresh(self, source: str = "全部") -> list[SyncSummary]:
        if self._refresh_lock.locked():
            raise RefreshAlreadyRunning
        async with self._refresh_lock:
            started_at = int(time.time())
            summaries: list[SyncSummary] = []
            requested = source.casefold()
            if requested in {"全部", "prts"}:
                try:
                    summaries.append(await self.refresh_prts())
                except Exception as error:
                    logger.exception("明日方舟 PRTS 截止事项刷新失败")
                    summaries.append(
                        SyncSummary(
                            "PRTS",
                            0,
                            0,
                            0,
                            (
                                str(error)
                                if isinstance(error, ReminderSourceError)
                                else type(error).__name__,
                            ),
                        )
                    )
            if requested in {"全部", "官网"}:
                try:
                    summaries.append(await self.refresh_official())
                except Exception as error:
                    logger.exception("明日方舟官网截止事项刷新失败")
                    summaries.append(
                        SyncSummary("官网", 0, 0, 0, (type(error).__name__,))
                    )
            await self.ensure_recurring_events()
            await self.database.expire_events(int(time.time()))
            self._last_sync = {
                summary.source: {
                    **asdict(summary),
                    "started_at": started_at,
                    "finished_at": int(time.time()),
                }
                for summary in summaries
            }
            candidate_total = sum(summary.candidates for summary in summaries)
            error_total = 0
            alert_errors: list[str] = []
            for summary in summaries:
                if summary.errors:
                    self._source_failure_counts[summary.source] = (
                        self._source_failure_counts.get(summary.source, 0) + 1
                    )
                    error_total += len(summary.errors)
                    if (
                        self._source_failure_counts[summary.source] >= 3
                        and self._alerted_source_errors.get(summary.source) != summary.errors
                    ):
                        alert_errors.extend(
                            f"{summary.source}: {error}" for error in summary.errors
                        )
                        self._alerted_source_errors[summary.source] = summary.errors
                else:
                    self._source_failure_counts[summary.source] = 0
                    self._alerted_source_errors.pop(summary.source, None)
            if candidate_total or alert_errors:
                details = []
                if candidate_total:
                    details.append(f"待审候选 {candidate_total}")
                if error_total:
                    details.append(f"来源错误 {error_total}")
                with contextlib.suppress(Exception):
                    await send_admin_alert(
                        self._active_bot_for_alert(),
                        "明日方舟提醒同步完成：" + "，".join(details) + "。"
                        + ("\n" + "；".join(alert_errors[:4]) if alert_errors else ""),
                        mention_admins=False,
                    )
            return summaries

    def _active_bot_for_alert(self) -> Bot:
        from nonebot import get_bots

        bot = next(
            (value for value in get_bots().values() if isinstance(value, Bot)),
            None,
        )
        if bot is None:
            raise RuntimeError("当前没有可用 Milky Bot")
        return bot

    def schedule_refresh(self, source: str = "全部") -> bool:
        if self._refresh_task is not None and not self._refresh_task.done():
            return False
        self._refresh_task = asyncio.create_task(
            self.refresh(source), name="qqbot-arknights-reminder-refresh"
        )
        return True

    async def set_refresh_paused(self, source: str, paused: bool) -> None:
        sources = ("PRTS", "官网") if source == "全部" else (source,)
        for name in sources:
            await self.database.set_meta(f"refresh_paused:{name}", "1" if paused else "0")
            if paused:
                self._paused_sources.add(name)
            else:
                self._paused_sources.discard(name)

    def schedule_automatic_refresh(self) -> bool:
        sources = {"PRTS", "官网"} - self._paused_sources
        if not sources:
            return True
        return self.schedule_refresh("全部" if len(sources) == 2 else sources.pop())

    async def cancel_refresh(self) -> None:
        if self._refresh_task is None:
            return
        self._refresh_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._refresh_task
        self._refresh_task = None

    async def ensure_recurring_events(self, now: int | None = None) -> None:
        current_timestamp = int(time.time()) if now is None else now
        zone = ZoneInfo(self.config.timezone)
        current = datetime.fromtimestamp(current_timestamp, zone)

        async def materialize(
            key: str,
            title: str,
            category: str,
            body: str,
            deadline: datetime,
            *,
            refresh_existing: bool = False,
        ) -> None:
            existing = await self.database.get_event_by_canonical(key)
            if existing is not None and (
                not refresh_existing
                or existing.source_kind != "recurring"
                or existing.manual_locked
                or existing.status != "active"
            ):
                return
            event = await self.database.create_manual_event(
                canonical_key=key,
                title=title,
                category=category,
                body=body,
                deadline_at=int(deadline.timestamp()),
                scope_group_id=None,
                source_kind="recurring",
                manual_locked=False,
            )
            if existing is None:
                await self.rebuild_event_deliveries(
                    event, now=current_timestamp, allow_catchup=False
                )

        weekly = current.replace(hour=4, minute=0, second=0, microsecond=0)
        weekly += timedelta(days=(7 - weekly.weekday()) % 7)
        if weekly <= current:
            weekly += timedelta(days=7)
        for index in range(8):
            deadline = weekly + timedelta(days=7 * index)
            key = f"recurring:weekly:{deadline.date().isoformat()}"
            await materialize(
                key,
                "明日方舟周常重置",
                "周常",
                "周常即将重置。检查每周任务、剿灭作战进度与报酬，以及可能过期的周期限理智药剂。",
                deadline,
            )

        year = current.year
        month = current.month
        for _ in range(4):
            candidate = datetime(year, month, 1, 4, 0, tzinfo=zone)
            if candidate > current:
                key = f"recurring:monthly:{candidate.date().isoformat()}"
                await materialize(
                    key,
                    "明日方舟月常重置",
                    "月常",
                    "月常即将重置。检查绿票商店、黄票商店和肉鸽月度小队的刷新内容。",
                    candidate,
                    refresh_existing=True,
                )
            month += 1
            if month == 13:
                month = 1
                year += 1

        rotation_interval = timedelta(days=14)

        async def materialize_yellow_shop(
            *,
            pool_kind: str,
            display_kind: str,
            anchor: datetime,
        ) -> None:
            first_refresh = anchor
            if first_refresh <= current:
                elapsed = current - first_refresh
                first_refresh += rotation_interval * (
                    elapsed // rotation_interval + 1
                )
            for index in range(8):
                deadline = first_refresh + rotation_interval * index
                date_key = deadline.date().isoformat()
                key = f"recurring:yellow-shop:{date_key}"
                if pool_kind == "kernel":
                    key = f"recurring:yellow-shop:kernel:{date_key}"
                await materialize(
                    key,
                    f"180黄票干员刷新（{display_kind}）",
                    "黄票商店",
                    f"{display_kind}寻访对应的六星干员即将轮换；"
                    "兑换需要180高级凭证，按需在刷新前完成兑换。",
                    deadline,
                    refresh_existing=True,
                )

        await materialize_yellow_shop(
            pool_kind="standard",
            display_kind="标准",
            anchor=datetime(2026, 8, 13, 4, 0, tzinfo=zone),
        )
        await materialize_yellow_shop(
            pool_kind="kernel",
            display_kind="中坚",
            anchor=datetime(2026, 8, 6, 4, 0, tzinfo=zone),
        )

    async def rebuild_event_deliveries(
        self,
        event: ReminderEvent,
        *,
        now: int,
        allow_catchup: bool,
    ) -> int:
        await self.database.cancel_pending_deliveries(event_id=event.id)
        subscribers = await self.database.effective_subscribers(event, self.group_ids)
        rows: list[tuple[int, int, int, int]] = []
        grace = self.config.arknights_reminder_catchup_grace_minutes * 60
        zone = ZoneInfo(self.config.timezone)
        daytime = 9 <= datetime.fromtimestamp(now, zone).hour < 22
        for group_id, users in subscribers.items():
            for user_id, leads in users.items():
                for lead in leads:
                    scheduled = _scheduled_at(event.deadline_at, lead, zone)
                    if daytime and scheduled < now < event.deadline_at - lead:
                        scheduled = now
                    if scheduled >= now or (
                        allow_catchup and now - scheduled <= grace and event.deadline_at > now
                    ):
                        rows.append((group_id, user_id, lead, scheduled))
        return await self.database.insert_deliveries(event.id, rows)

    async def subscribe_category(
        self, group_id: int, user_id: int, category: str, leads: tuple[int, ...]
    ) -> None:
        await self.database.set_category_subscription(group_id, user_id, category, leads)
        now = int(time.time())
        for event in await self.database.list_active_events(now=now, category=category):
            if event.scope_group_id not in (None, group_id):
                continue
            await self.rebuild_event_deliveries(event, now=now, allow_catchup=False)

    async def unsubscribe_category(
        self, group_id: int, user_id: int, category: str
    ) -> bool:
        removed = await self.database.remove_category_subscription(
            group_id, user_id, category
        )
        now = int(time.time())
        for event in await self.database.list_active_events(now=now, category=category):
            await self.rebuild_event_deliveries(event, now=now, allow_catchup=False)
        return removed

    async def create_manual_event(
        self,
        *,
        actor_id: int,
        title: str,
        category: str,
        body: str,
        deadline_at: int,
        scope_group_id: int | None,
    ) -> ReminderEvent:
        if category not in CATEGORIES:
            raise ValueError("未知提醒模板")
        if deadline_at <= int(time.time()):
            raise ValueError("截止时间必须晚于当前时间")
        key = canonical_event_key(
            f"manual-{secrets.token_hex(8)}", category, title
        )
        event = await self.database.create_manual_event(
            canonical_key=key,
            title=title,
            category=category,
            body=body,
            deadline_at=deadline_at,
            scope_group_id=scope_group_id,
        )
        await self.database.record_admin_audit(actor_id, "create", event.id, title)
        await self.rebuild_event_deliveries(
            event, now=int(time.time()), allow_catchup=False
        )
        return event

    async def modify_event(
        self, *, actor_id: int, event_id: int, field: str, value: Any
    ) -> ReminderEvent:
        if field == "category" and value not in CATEGORIES:
            raise ValueError("未知事项分类")
        if field == "deadline_at" and int(value) <= int(time.time()):
            raise ValueError("截止时间必须晚于当前时间")
        if not await self.database.update_event(event_id, field, value):
            raise ValueError("事项不存在")
        event = await self.database.get_event(event_id)
        assert event is not None
        await self.database.record_admin_audit(
            actor_id, "modify", event_id, f"{field}={value}"
        )
        await self.rebuild_event_deliveries(
            event, now=int(time.time()), allow_catchup=True
        )
        return event

    async def set_event_status(
        self, *, actor_id: int, event_id: int, status: str
    ) -> ReminderEvent:
        if not await self.database.set_event_status(event_id, status):
            raise ValueError("事项不存在")
        event = await self.database.get_event(event_id)
        assert event is not None
        await self.database.record_admin_audit(actor_id, status, event_id, event.title)
        if status == "active":
            await self.rebuild_event_deliveries(
                event, now=int(time.time()), allow_catchup=True
            )
        return event

    async def delete_event(self, *, actor_id: int, event_id: int) -> bool:
        event = await self.database.get_event(event_id)
        if event is None:
            return False
        deleted = await self.database.delete_event(event_id)
        if deleted:
            await self.database.record_admin_audit(
                actor_id, "delete", event_id, event.title
            )
        return deleted

    async def sync_source(self, *, actor_id: int, event_id: int) -> ReminderEvent:
        if not await self.database.unlock_event(event_id):
            raise ValueError("事项不存在")
        event = await self.database.get_event(event_id)
        assert event is not None
        observations = await self.database.list_observations(event.canonical_key)
        if observations:
            observation = _observation_from_payload(
                {
                    key: observations[-1][key]
                    for key in SourceObservation.__dataclass_fields__
                }
            )
            await self._process_observation(observation, now=int(time.time()))
        await self.database.record_admin_audit(
            actor_id, "sync_source", event_id, event.title
        )
        refreshed = await self.database.get_event(event_id)
        assert refreshed is not None
        return refreshed

    async def publish_candidate(
        self, *, actor_id: int, candidate_id: int
    ) -> ReminderEvent:
        candidate = await self.database.get_candidate(candidate_id)
        if candidate is None or candidate["status"] != "pending":
            raise ValueError("候选不存在或已处理")
        payload = json.loads(str(candidate["payload_json"]))
        observation = _observation_from_payload(payload["observation"])
        existing_id = payload.get("existing_event_id")
        if existing_id:
            event = await self.modify_event(
                actor_id=actor_id,
                event_id=int(existing_id),
                field="deadline_at",
                value=observation.deadline_at,
            )
        else:
            event = await self.database.create_manual_event(
                canonical_key=observation.canonical_key,
                title=observation.title,
                category=observation.category,
                body=observation.body,
                deadline_at=observation.deadline_at,
                scope_group_id=None,
                source_kind=observation.source,
                source_url=observation.source_url,
                manual_locked=True,
            )
            await self.rebuild_event_deliveries(
                event, now=int(time.time()), allow_catchup=True
            )
        await self.database.resolve_candidate(candidate_id, "published")
        await self.database.record_admin_audit(
            actor_id, "publish_candidate", candidate_id, event.title
        )
        return event

    async def reject_candidate(self, *, actor_id: int, candidate_id: int) -> bool:
        resolved = await self.database.resolve_candidate(candidate_id, "rejected")
        if resolved:
            await self.database.record_admin_audit(
                actor_id, "reject_candidate", candidate_id, ""
            )
        return resolved

    async def dispatch_due(self, bot: Bot) -> int:
        async with self._dispatch_lock:
            now = int(time.time())
            current = datetime.fromtimestamp(now, ZoneInfo(self.config.timezone))
            if not 9 <= current.hour < 22:
                return 0
            claim = asyncio.create_task(self.database.claim_due_deliveries(
                now=now,
                grace_seconds=self.config.arknights_reminder_catchup_grace_minutes * 60,
            ))
            batches: list[DeliveryBatch] = []
            try:
                try:
                    batches = await asyncio.shield(claim)
                except asyncio.CancelledError:
                    # SQLite may have committed while the caller was being cancelled.
                    batches = await claim
                    raise
                return await self._dispatch_batches(bot, batches, now)
            finally:
                # Only this claim's unfinished rows are released. Sent, skipped,
                # cancelled and failed rows retain their outcomes and retry policy.
                await self.database.release_deliveries(
                    delivery.id for batch in batches for delivery in batch.deliveries
                )

    async def _dispatch_batches(
        self, bot: Bot, batches: list[DeliveryBatch], now: int,
    ) -> int:
        group_ids = self.group_ids
        sent = 0
        final_failures = 0
        grouped: dict[int, list[Delivery]] = {}
        events = {batch.event.id: batch.event for batch in batches}
        for batch in batches:
            grouped.setdefault(batch.group_id, []).extend(batch.deliveries)
        zone = ZoneInfo(self.config.timezone)
        for group_id, deliveries in grouped.items():
            if group_id not in group_ids:
                await self.database.cancel_pending_deliveries(group_id=group_id)
                continue
            try:
                members = await bot.get_group_member_list(
                    group_id=group_id, no_cache=True
                )
                valid_members = {int(member.user_id) for member in members}
            except Exception as error:
                final_failures += await self.database.mark_deliveries_failed(
                    deliveries,
                    now=now,
                    error=f"member_list:{type(error).__name__}",
                )
                continue
            by_user: dict[int, list[Delivery]] = {}
            missing: list[int] = []
            for delivery in deliveries:
                if delivery.user_id in valid_members:
                    by_user.setdefault(delivery.user_id, []).append(delivery)
                else:
                    missing.append(delivery.id)
            await self.database.mark_deliveries_skipped(missing, "not_group_member")
            max_mentions = self.config.arknights_reminder_max_mentions_per_message
            user_ids = sorted(by_user)
            for index in range(0, len(user_ids), max_mentions):
                chunk_users = user_ids[index : index + max_mentions]
                chunk = [
                    delivery
                    for user_id in chunk_users
                    for delivery in by_user[user_id]
                ]
                chunk_events = sorted(
                    (events[event_id] for event_id in {d.event_id for d in chunk}),
                    key=lambda event: (event.deadline_at, event.id),
                )
                event_numbers = {
                    event.id: number for number, event in enumerate(chunk_events, 1)
                }
                recipients: dict[tuple[int, ...], list[int]] = {}
                for user_id in chunk_users:
                    numbers = tuple(sorted({
                        event_numbers[delivery.event_id]
                        for delivery in by_user[user_id]
                    }))
                    recipients.setdefault(numbers, []).append(user_id)
                message = [MessageSegment.text("⏰ 【明日方舟截止提醒】\n")]
                for numbers, users in recipients.items():
                    labels = "、".join(str(number) for number in numbers)
                    message.append(MessageSegment.text(f"事项{labels}："))
                    for user_id in users:
                        message.extend([
                            MessageSegment.mention(user_id),
                            MessageSegment.text(" "),
                        ])
                    message.append(MessageSegment.text("\n"))
                for event in chunk_events:
                    deadline = datetime.fromtimestamp(
                        event.deadline_at, zone
                    ).strftime("%Y-%m-%d %H:%M")
                    days, remaining = divmod(
                        max(1, (event.deadline_at - now + 59) // 60), 1_440
                    )
                    hours, minutes = divmod(remaining, 60)
                    remaining_text = "".join(
                        f"{value}{unit}"
                        for value, unit in ((days, "天"), (hours, "小时"), (minutes, "分钟"))
                        if value
                    )
                    body = (
                        f"\n{event_numbers[event.id]}. {event.title}\n"
                        f"剩余约{remaining_text}｜截止：{deadline}\n"
                        f"{event.body}\n"
                    )
                    if event.source_url:
                        body += f"来源：{event.source_url}\n"
                    message.append(MessageSegment.text(body))
                categories = " ".join(dict.fromkeys(
                    event.category for event in chunk_events
                ))
                message.append(MessageSegment.text(
                    f"\n停止同类提醒：@Bot 提醒 取消订阅 {categories}\n"
                    f"其他群成员可发送“@Bot 提醒 订阅 {categories}”订阅同类通知。"
                ))
                try:
                    await bot.send_group_message(
                        group_id=group_id,
                        message=message,
                    )
                    await self.database.mark_deliveries_sent(
                        (delivery.id for delivery in chunk), now
                    )
                    sent += len(chunk)
                except Exception as error:
                    final_failures += await self.database.mark_deliveries_failed(
                        chunk,
                        now=now,
                        error=f"send:{type(error).__name__}",
                    )
        if final_failures:
            with contextlib.suppress(Exception):
                await send_admin_alert(
                    bot,
                    f"明日方舟截止提醒有 {final_failures} 条投递重试耗尽。",
                )
        return sent

    def status(self) -> dict[str, Any]:
        return {
            "refresh_running": self._refresh_lock.locked(),
            "paused_sources": sorted(self._paused_sources),
            "last_sync": dict(self._last_sync),
        }


def default_leads() -> tuple[int, ...]:
    return DEFAULT_LEAD_SECONDS
