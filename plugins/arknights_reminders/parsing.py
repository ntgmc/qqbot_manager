from __future__ import annotations

import html
import hashlib
import json
import re
from dataclasses import replace
from datetime import datetime, timedelta
from html.parser import HTMLParser
from typing import Any, Iterable
from urllib.parse import quote, urljoin
from zoneinfo import ZoneInfo

from .models import (
    EventCategory,
    OfficialNewsItem,
    PrtsActivity,
    SourceObservation,
    canonical_event_key,
    normalize_identity,
)


TIME_RANGE_RE = re.compile(
    r"(?P<sm>\d{1,2})月(?P<sd>\d{1,2})日\s*"
    r"(?P<sh>\d{1,2}):(?P<smin>\d{2})\s*[-—~至到]\s*"
    r"(?P<em>\d{1,2})月(?P<ed>\d{1,2})日\s*"
    r"(?P<eh>\d{1,2}):(?P<emin>\d{2})"
)
SINGLE_TIME_RE = re.compile(
    r"(?P<m>\d{1,2})月(?P<d>\d{1,2})日\s*"
    r"(?P<h>\d{1,2}):(?P<min>\d{2})"
)
HEADING_RE = re.compile(r"^={2,6}\s*(.*?)\s*={2,6}$")
ANNOUNCEMENT_LINK_RE = re.compile(r"^\s*\|公告\s*=\s*([^\n]+)", re.MULTILINE)
YELLOW_SHOP_POOL_SECTIONS = (
    ("常驻标准寻访", "standard", "shop", "标准"),
    ("常驻中坚寻访&中坚甄选", "kernel", "shop2", "中坚"),
)
YELLOW_SHOP_POOL_TIME_RE = re.compile(
    r"(?P<start>20\d{2}-\d{2}-\d{2}\s+\d{2}:\d{2})\s*~\s*"
    r"<br\s*/?>\s*(?P<end>20\d{2}-\d{2}-\d{2}\s+\d{2}:\d{2})"
)
OPERATOR_AVATAR_RE = re.compile(
    r"\{\{干员头像\|(?P<name>[^|}]+)(?P<arguments>[^}]*)\}\}"
)
DESCRIPTIVE_CONTEXT_MARKERS = (
    "活动说明",
    "活动期间",
    "玩家可",
    "仅在本次",
    "暂不加入",
    "获取活动奖励",
)
DEADLINE_LINE_MARKERS = (
    "活动时间",
    "开放时间",
    "开启时间",
    "结束时间",
    "截止时间",
    "关闭时间",
    "过期时间",
    "失效时间",
    "领取时间",
    "售卖时间",
    "上架时间",
    "有效期",
)


def _timestamp(value: Any) -> int | None:
    if not isinstance(value, dict):
        return None
    try:
        return int(value["timestamp"])
    except (KeyError, TypeError, ValueError):
        return None


def _first_timestamp(printouts: dict[str, Any], name: str) -> int | None:
    values = printouts.get(name)
    if not isinstance(values, list) or not values:
        return None
    return _timestamp(values[0])


def parse_prts_ask(payload: dict[str, Any]) -> tuple[list[PrtsActivity], list[SourceObservation]]:
    results = payload.get("query", {}).get("results", {})
    if not isinstance(results, dict):
        raise ValueError("PRTS ask 响应缺少 query.results")

    activities: list[PrtsActivity] = []
    observations: list[SourceObservation] = []
    for fallback_title, row in results.items():
        if not isinstance(row, dict):
            continue
        title = str(row.get("fulltext") or fallback_title).strip()
        printouts = row.get("printouts")
        if not title or not isinstance(printouts, dict):
            continue
        page_url = str(row.get("fullurl") or "")
        if page_url.startswith("//"):
            page_url = f"https:{page_url}"
        start_at = _first_timestamp(printouts, "活动开始时间cn")
        end_at = _first_timestamp(printouts, "活动结束时间")
        exchange_end_at = _first_timestamp(printouts, "兑换结束时间")
        activity = PrtsActivity(title, start_at, end_at, exchange_end_at, page_url)
        activities.append(activity)

        if end_at is not None:
            section = "活动结束"
            observations.append(
                SourceObservation(
                    source_key=f"prts:activity:{title}:end",
                    canonical_key=canonical_event_key(title, "活动关卡", section),
                    source="prts",
                    activity_key=title,
                    page_title=title,
                    revision="ask",
                    category="活动关卡",
                    section_key=section,
                    title=f"{title}活动关卡",
                    body="活动关卡即将关闭。未完成的关卡、任务和奖励需要在截止前处理。",
                    deadline_at=end_at,
                    source_url=page_url,
                    excerpt="活动结束时间",
                    confidence="structured",
                )
            )
        if exchange_end_at is not None:
            section = "兑换结束"
            observations.append(
                SourceObservation(
                    source_key=f"prts:activity:{title}:exchange",
                    canonical_key=canonical_event_key(title, "活动商店", section),
                    source="prts",
                    activity_key=title,
                    page_title=title,
                    revision="ask",
                    category="活动商店",
                    section_key=section,
                    title=f"{title}活动商店",
                    body="活动兑换商店即将关闭。剩余代币只在截止前有效，按需完成兑换。",
                    deadline_at=exchange_end_at,
                    source_url=page_url,
                    excerpt="兑换结束时间",
                    confidence="structured",
                )
            )
    return activities, observations


def parse_prts_yellow_shop_rotations(
    *,
    wikitext: str,
    revision: str,
    timezone_name: str,
    api_url: str,
) -> list[SourceObservation]:
    zone = ZoneInfo(timezone_name)
    base = api_url.rsplit("/", 1)[0] + "/"
    source_url = urljoin(base, f"w/{quote('卡池一览')}")
    observations: list[SourceObservation] = []
    for section_title, pool_kind, shop_field, display_kind in YELLOW_SHOP_POOL_SECTIONS:
        section_match = re.search(
            rf"^=={re.escape(section_title)}==\s*$\n"
            r"(?P<body>.*?)(?=^==[^=].*==\s*$|\Z)",
            wikitext,
            re.MULTILINE | re.DOTALL,
        )
        if section_match is None:
            continue
        rows = re.split(
            r"^\|-\s*$", section_match.group("body"), flags=re.MULTILINE
        )
        for row in rows:
            pool_match = re.search(r"^\|(\d+)\s*$", row, re.MULTILINE)
            time_match = YELLOW_SHOP_POOL_TIME_RE.search(row)
            if pool_match is None or time_match is None:
                continue
            after_time = row[time_match.end() :]
            six_star_cell = re.search(r"^\|([^\n]+)", after_time, re.MULTILINE)
            if six_star_cell is None:
                continue
            operators = []
            for avatar in OPERATOR_AVATAR_RE.finditer(six_star_cell.group(1)):
                if re.search(
                    rf"\|\s*{shop_field}\s*=\s*1(?:\||$)",
                    avatar.group("arguments"),
                ):
                    operators.append(avatar.group("name").strip())
            if not operators:
                continue
            end = datetime.strptime(
                time_match.group("end"), "%Y-%m-%d %H:%M"
            ).replace(tzinfo=zone)
            refresh = end + timedelta(minutes=1)
            operator_names = "、".join(dict.fromkeys(operators))
            pool_id = pool_match.group(1)
            date_key = refresh.date().isoformat()
            canonical_key = f"recurring:yellow-shop:{date_key}"
            if pool_kind == "kernel":
                canonical_key = f"recurring:yellow-shop:kernel:{date_key}"
            observations.append(
                SourceObservation(
                    source_key=f"prts:{pool_kind}-pool:{pool_id}:yellow-shop",
                    canonical_key=canonical_key,
                    source="prts",
                    activity_key=f"{section_title}#{pool_id}",
                    page_title="卡池一览",
                    revision=revision,
                    category="黄票商店",
                    section_key=f"高级凭证区180黄票六星干员（{display_kind}）",
                    title=(
                        f"高级凭证区180黄票干员刷新（{display_kind}）："
                        f"{operator_names}"
                    ),
                    body=(
                        f"{display_kind}寻访对应的高级凭证区六星干员"
                        f"【{operator_names}】即将离店；兑换需要180高级凭证，"
                        "按需在刷新前完成兑换。"
                    ),
                    deadline_at=int(refresh.timestamp()),
                    source_url=source_url,
                    excerpt=(
                        f"{section_title}#{pool_id}；{time_match.group('start')} 至 "
                        f"{time_match.group('end')}；六星进店：{operator_names}"
                    ),
                    confidence="structured",
                )
            )
    return observations


def extract_prts_announcement_title(wikitext: str) -> str | None:
    match = ANNOUNCEMENT_LINK_RE.search(wikitext)
    if match is None:
        return None
    value = match.group(1).strip()
    value = value.split("<!--", 1)[0].strip()
    value = re.sub(r"^\[\[|\]\]$", "", value).strip()
    if "|" in value:
        value = value.split("|", 1)[0].strip()
    return value or None


def strip_wiki_markup(value: str) -> str:
    text = value
    text = re.sub(r"\[\[(?:[^\]|]+\|)?([^\]]+)\]\]", r"\1", text)
    for _ in range(5):
        replaced = re.sub(r"\{\{[^{}|]+(?:\|[^{}|]*)*\|([^{}|]+)\}\}", r"\1", text)
        if replaced == text:
            break
        text = replaced
    text = re.sub(r"\{\{[^{}]+\}\}", "", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = text.replace("'''", "").replace("''", "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip(" ：:")


def _build_local_datetime(
    month: int,
    day: int,
    hour: int,
    minute: int,
    reference: datetime,
) -> datetime:
    candidate = datetime(
        reference.year,
        month,
        day,
        hour,
        minute,
        tzinfo=reference.tzinfo,
    )
    if candidate < reference - timedelta(days=180):
        candidate = candidate.replace(year=candidate.year + 1)
    elif candidate > reference + timedelta(days=330):
        candidate = candidate.replace(year=candidate.year - 1)
    return candidate


def parse_deadline_from_text(
    value: str,
    *,
    reference_at: int,
    timezone_name: str,
) -> int | None:
    reference = datetime.fromtimestamp(reference_at, ZoneInfo(timezone_name))
    range_match = TIME_RANGE_RE.search(value)
    if range_match is not None:
        start = _build_local_datetime(
            int(range_match.group("sm")),
            int(range_match.group("sd")),
            int(range_match.group("sh")),
            int(range_match.group("smin")),
            reference,
        )
        end_year = start.year
        end_values = (
            int(range_match.group("em")),
            int(range_match.group("ed")),
            int(range_match.group("eh")),
            int(range_match.group("emin")),
        )
        if end_values < (start.month, start.day, start.hour, start.minute):
            end_year += 1
        end = datetime(end_year, *end_values, tzinfo=start.tzinfo)
        return int(end.timestamp())

    single = SINGLE_TIME_RE.search(value)
    if single is None:
        return None
    deadline = _build_local_datetime(
        int(single.group("m")),
        int(single.group("d")),
        int(single.group("h")),
        int(single.group("min")),
        reference,
    )
    return int(deadline.timestamp())


def classify_deadline(heading: str, context: str, line: str) -> EventCategory | None:
    local = f"{context} {line}"
    if "寻访数据契约交换所" in local or (
        "交换所" in local and "寻访" in local
    ):
        return "寻访交换所"
    if (
        "每日赠送" in local and "寻访" in local
    ) or ("免费" in local and "寻访" in local):
        return "免费寻访"
    if any(word in local for word in ("过期", "凭证", "理智", "合剂", "药剂")):
        return "限时物品"
    if any(word in local for word in ("活动商店", "兑换处", "兑换商店", "背包")):
        return "活动商店"
    if any(word in local for word in ("家具商店", "时装", "礼包", "售卖", "上架")):
        return "限时售卖"
    if any(word in local for word in ("签到", "登录", "领取", "奖励")):
        return "奖励领取"
    if any(word in local for word in ("关卡", "SideStory", "故事集", "危机合约")):
        return "活动关卡"
    if "寻访" in local:
        return "寻访"

    if "寻访数据契约交换所" in heading or (
        "交换所" in heading and "寻访" in heading
    ):
        return "寻访交换所"
    if ("每日赠送" in heading or "免费" in heading) and "寻访" in heading:
        return "免费寻访"
    if any(word in heading for word in ("过期", "凭证", "理智", "合剂", "药剂")):
        return "限时物品"
    if any(word in heading for word in ("活动商店", "兑换处", "兑换商店", "背包")):
        return "活动商店"
    if any(word in heading for word in ("家具商店", "时装", "礼包", "售卖", "上架")):
        return "限时售卖"
    if any(word in heading for word in ("签到", "登录", "领取", "奖励")):
        return "奖励领取"
    if any(word in heading for word in ("关卡", "SideStory", "故事集", "危机合约")):
        return "活动关卡"
    if "寻访" in heading:
        return "寻访"
    return None


def _is_section_context(value: str) -> bool:
    if len(value) > 80 or any(marker in value for marker in DESCRIPTIVE_CONTEXT_MARKERS):
        return False
    return value.startswith("【") or any(
        marker in value
        for marker in ("商店", "交换所", "寻访", "签到", "开放关卡")
    )


def _is_deadline_line(value: str) -> bool:
    return any(marker in value for marker in DEADLINE_LINE_MARKERS) or any(
        marker in value for marker in ("截止", "关闭", "结束", "过期", "失效")
    )


def _activity_stage_title(heading: str, activity_key: str) -> str:
    for pattern in (
        r"SideStory[「【]([^」】]+)[」】]",
        r"故事集[「【]([^」】]+)[」】]",
    ):
        match = re.search(pattern, heading, re.IGNORECASE)
        if match is not None:
            return f"{match.group(1).strip()}活动关卡"
    return f"{activity_key}活动关卡"


def _default_body(category: EventCategory) -> str:
    return {
        "活动关卡": "活动关卡即将关闭。未完成的关卡和任务需要在截止前处理。",
        "活动商店": "活动商店即将关闭。剩余代币只在截止前有效。",
        "奖励领取": "活动奖励领取即将截止。确认是否仍有未领取奖励。",
        "限时物品": "限时物品即将过期。检查并处理需要使用的物品。",
        "寻访": "限时寻访即将结束。确认抽取计划，资源如何分配由你判断。",
        "寻访交换所": "寻访交换所即将关闭。剩余兑换需要在截止前完成。",
        "免费寻访": "免费寻访即将结束。未使用的免费次数不会保留。",
        "限时售卖": "限时售卖即将结束。按需确认购买计划。",
        "黄票商店": "高级凭证区180黄票干员合同即将刷新。按需完成兑换。",
        "周常": "周常即将重置。检查每周任务和剿灭进度。",
        "月常": "月常即将重置。检查绿票商店、黄票商店和肉鸽月度小队。",
        "自定义": "自定义事项即将截止。",
    }[category]


def parse_timed_lines(
    lines: Iterable[str],
    *,
    source: str,
    page_title: str,
    activity_key: str,
    revision: str,
    source_url: str,
    reference_at: int,
    timezone_name: str,
) -> list[SourceObservation]:
    heading = page_title
    context = ""
    observations: dict[tuple[str, EventCategory], tuple[int, SourceObservation]] = {}
    for raw_line in lines:
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        heading_match = HEADING_RE.match(raw_line)
        if heading_match is not None:
            heading = strip_wiki_markup(heading_match.group(1)) or page_title
            context = ""
            continue

        cleaned = strip_wiki_markup(raw_line)
        if not cleaned:
            continue
        if (
            not TIME_RANGE_RE.search(cleaned)
            and not SINGLE_TIME_RE.search(cleaned)
            and _is_section_context(cleaned)
        ):
            context = cleaned
            continue

        if not _is_deadline_line(cleaned):
            context = ""
            continue

        deadline = parse_deadline_from_text(
            cleaned,
            reference_at=reference_at,
            timezone_name=timezone_name,
        )
        if deadline is None:
            continue
        category = classify_deadline(heading, context, cleaned)
        if category is None:
            context = ""
            continue
        label_rank = 3 if "过期" in cleaned or "交换所" in cleaned else 2
        if "关卡开放时间" in cleaned or "开放时间" in cleaned:
            label_rank += 1
        if cleaned.startswith("活动时间"):
            label_rank -= 1
        observation_activity_key = heading if heading != page_title else activity_key
        display_section = context or heading
        if category in {"活动关卡", "活动商店", "寻访交换所", "免费寻访"}:
            section_key = category
        elif category == "寻访":
            section_key = heading
        else:
            section_key = display_section
        if category == "活动关卡":
            title = _activity_stage_title(heading, observation_activity_key)
        elif category in {"寻访", "免费寻访"}:
            title = heading
        else:
            title = display_section
        if category not in title:
            title = f"{title} · {category}"
        canonical = canonical_event_key(
            observation_activity_key, category, section_key
        )
        source_key = (
            f"{source}:{normalize_identity(observation_activity_key)}:{page_title}:"
            f"{normalize_identity(section_key)}:{category}"
        )
        observation = SourceObservation(
            source_key=source_key,
            canonical_key=canonical,
            source="prts" if source == "prts" else "official",
            activity_key=observation_activity_key,
            page_title=page_title,
            revision=revision,
            category=category,
            section_key=section_key,
            title=title[:160],
            body=_default_body(category),
            deadline_at=deadline,
            source_url=source_url,
            excerpt=cleaned[:500],
            confidence="high",
        )
        key = (canonical, category)
        previous = observations.get(key)
        if previous is not None and category == "活动关卡":
            fallback_title = f"{observation_activity_key}活动关卡"
            previous_observation = previous[1]
            if (
                observation.title == fallback_title
                and previous_observation.title != fallback_title
            ):
                observation = replace(
                    observation, title=previous_observation.title
                )
        if previous is None or label_rank >= previous[0]:
            observations[key] = (label_rank, observation)
        context = ""
    return [value[1] for value in observations.values()]


def parse_prts_announcement(
    *,
    page_title: str,
    wikitext: str,
    activity_key: str,
    revision: str,
    reference_at: int,
    timezone_name: str,
    api_url: str,
) -> list[SourceObservation]:
    base = api_url.rsplit("/", 1)[0] + "/"
    source_url = urljoin(base, f"w/{quote(page_title.replace(' ', '_'), safe='/')}")
    return parse_timed_lines(
        wikitext.splitlines(),
        source="prts",
        page_title=page_title,
        activity_key=activity_key,
        revision=revision,
        source_url=source_url,
        reference_at=reference_at,
        timezone_name=timezone_name,
    )


class _OfficialBlockParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[str] = []
        self._capture: str | None = None
        self._buffer: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"p", "h1", "h2", "h3"}:
            self._capture = tag
            self._buffer = []
        elif tag == "br" and self._capture is not None:
            self._buffer.append(" ")

    def handle_data(self, data: str) -> None:
        if self._capture is not None:
            self._buffer.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != self._capture:
            return
        value = re.sub(r"\s+", " ", "".join(self._buffer)).strip()
        if value:
            prefix = "==" if tag.startswith("h") else ""
            self.blocks.append(f"{prefix}{value}{prefix}")
        self._capture = None
        self._buffer = []


def parse_official_news_list(html_text: str, base_url: str) -> list[OfficialNewsItem]:
    decoded = html.unescape(html_text)
    decoded = decoded.replace('\\"', '"').replace("\\u0026", "&")
    pattern = re.compile(
        r'"cid":"(?P<cid>\d+)".*?"title":"(?P<title>(?:\\.|[^"\\])*)"'
        r'.*?"displayTime":(?P<time>\d+)',
        re.DOTALL,
    )
    items: dict[str, OfficialNewsItem] = {}
    for match in pattern.finditer(decoded):
        article_id = match.group("cid")
        try:
            title = json.loads(f'"{match.group("title")}"')
        except json.JSONDecodeError:
            title = match.group("title")
        if not any(word in title for word in ("活动", "寻访", "复刻", "限定")):
            continue
        items.setdefault(
            article_id,
            OfficialNewsItem(
                article_id=article_id,
                title=title,
                published_at=int(match.group("time")),
                url=f"{base_url.rstrip('/')}/{article_id}",
            ),
        )
    return sorted(items.values(), key=lambda item: item.published_at, reverse=True)


def parse_official_article(
    html_text: str,
    *,
    item: OfficialNewsItem,
    timezone_name: str,
) -> list[SourceObservation]:
    parser = _OfficialBlockParser()
    parser.feed(html_text)
    revision = hashlib.sha256(html_text.encode("utf-8")).hexdigest()
    return parse_timed_lines(
        parser.blocks,
        source="official",
        page_title=item.title,
        activity_key=item.title,
        revision=revision,
        source_url=item.url,
        reference_at=item.published_at,
        timezone_name=timezone_name,
    )
