from __future__ import annotations

import re
import time
import unicodedata
from collections import deque
from dataclasses import dataclass
from hashlib import blake2b

from ahocorasick_rs import AhoCorasick

ZERO_WIDTH = re.compile("[\u200b-\u200f\u2060\ufeff]")
SEPARATORS = re.compile(r"[\s\-_.·•,，。!！?？:：;；/\\|、]+")
DOMAIN_RE = re.compile(
    r"(?<![a-z0-9-])"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z]{2,24}(?::\d{1,5})?(?:/[^\s]*)?",
    re.IGNORECASE,
)
DOT_TRANSLATION = str.maketrans({"。": ".", "．": ".", "｡": "."})
EVASION_TRANSLATION = str.maketrans({"钕": "女"})

LEAD_PHRASES = (
    "浏览器搜索",
    "浏览器打开",
    "复制到浏览器",
    "搜索就可以找到",
    "搜索即可找到",
    "打开链接",
    "点击链接",
    "访问网站",
)
ADULT_PHRASES = (
    "愿意付出",
    "女大",
    "同城约",
    "上门服务",
    "成人内容",
    "成人视频",
    "裸聊",
    "约炮",
    "空降",
    "可约",
    "学生妹",
)
CONTACT_PHRASES = (
    "加我",
    "加好友",
    "加群",
    "私聊",
    "联系我",
    "联系客服",
    "微信",
    "v信",
    "vx",
    "qq群",
    "群号",
    "telegram",
    "电报",
)
AD_RISK_THRESHOLD = 7
RECENT_BEHAVIOR_SECONDS = 600.0
RAPID_CANDIDATE_SECONDS = 60.0
RAPID_CANDIDATE_COUNT = 3
RECENT_ENFORCEMENT_SECONDS = 3600.0
FIRST_MESSAGE_WINDOW_SECONDS = 86_400.0
RECENT_REJOIN_SECONDS = 7 * 86_400.0
MAX_RECENT_CANDIDATES = 512
MAX_TRACKED_MEMBERS = 4096
SIMHASH_DISTANCE = 3


def normalize_forbidden_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).lower()
    normalized = ZERO_WIDTH.sub("", normalized)
    return SEPARATORS.sub("", normalized)


def normalize_structural_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).lower()
    normalized = ZERO_WIDTH.sub("", normalized).translate(DOT_TRANSLATION)
    return re.sub(r"\s+", "", normalized)


def extract_domains(value: str) -> tuple[str, ...]:
    structural = normalize_structural_text(value)
    domains = {
        match.group(0).split("/", 1)[0].rsplit(":", 1)[0].strip(".")
        for match in DOMAIN_RE.finditer(structural)
    }
    return tuple(sorted(domain for domain in domains if domain))


class ScopedWordMatcher:
    def __init__(self, rules: tuple[tuple[int, int, int | None, str], ...]) -> None:
        by_word: dict[str, list[tuple[int, int, int, int | None]]] = {}
        for order, (rule_id, group_id, management_group_id, word) in enumerate(rules):
            if word:
                by_word.setdefault(word, []).append(
                    (order, rule_id, group_id, management_group_id)
                )
        self._words = tuple(by_word)
        self._rules = tuple(tuple(by_word[word]) for word in self._words)
        self._automaton = AhoCorasick(list(self._words)) if self._words else None

    def match(
        self,
        text: str,
        *,
        group_id: int,
        management_group_id: int,
    ) -> list[int]:
        if self._automaton is None or not text:
            return []
        indexes = {
            index
            for index, _start, _end in self._automaton.find_matches_as_indexes(
                text,
                overlapping=True,
            )
        }
        matches = [
            (order, rule_id)
            for index in indexes
            for order, rule_id, scope, rule_management_group_id in self._rules[index]
            if scope == group_id
            or (scope == 0 and rule_management_group_id == management_group_id)
        ]
        matches.sort()
        return [rule_id for _order, rule_id in matches]


def _simhash64(text: str) -> int:
    if not text:
        return 0
    width = min(4, len(text))
    positions = len(text) - width + 1
    step = max(1, positions // 512)
    weights = [0] * 64
    for position in range(0, positions, step):
        token = text[position : position + width]
        value = int.from_bytes(
            blake2b(token.encode("utf-8"), digest_size=8).digest(),
            "big",
        )
        for bit in range(64):
            weights[bit] += 1 if value & (1 << bit) else -1
    result = 0
    for bit, weight in enumerate(weights):
        if weight >= 0:
            result |= 1 << bit
    return result


@dataclass(frozen=True, slots=True)
class BehaviorHistorySignals:
    repeated: bool
    rapid: bool
    cross_sender_domain: bool
    cross_group_similar: bool
    domain_rotation: bool
    coordinated_new_domain: bool
    first_message_after_join: bool
    rejoined_recently: bool
    recent_recall: bool
    recent_warning_score: int


@dataclass(frozen=True, slots=True)
class _RecentCandidate:
    timestamp: float
    digest: bytes
    fingerprint: int
    wording_fingerprint: int | None
    group_id: int
    sender_id: int
    domains: frozenset[str]
    new_member: bool


class BehaviorRiskTracker:
    def __init__(self, clock=time.monotonic) -> None:
        # ponytail: runtime-only windows; persist them if restart continuity matters.
        self._clock = clock
        self._recent: deque[_RecentCandidate] = deque()
        self._joined: dict[tuple[int, int], tuple[float, bool]] = {}
        self._left: dict[tuple[int, int], float] = {}
        self._recent_recalls: dict[tuple[int, int], float] = {}
        self._recent_warnings: dict[tuple[int, int], tuple[float, int]] = {}

    def _prune(self, now: float) -> None:
        cutoff = now - RECENT_BEHAVIOR_SECONDS
        while self._recent and self._recent[0].timestamp <= cutoff:
            self._recent.popleft()
        stale_joins = [
            key
            for key, (timestamp, _rejoined) in self._joined.items()
            if now - timestamp > FIRST_MESSAGE_WINDOW_SECONDS
        ]
        for key in stale_joins:
            self._joined.pop(key, None)
        for values, seconds in (
            (self._left, RECENT_REJOIN_SECONDS),
            (self._recent_recalls, RECENT_ENFORCEMENT_SECONDS),
        ):
            stale = [
                key for key, timestamp in values.items() if now - timestamp > seconds
            ]
            for key in stale:
                values.pop(key, None)
        stale_warnings = [
            key
            for key, (timestamp, _score) in self._recent_warnings.items()
            if now - timestamp > RECENT_ENFORCEMENT_SECONDS
        ]
        for key in stale_warnings:
            self._recent_warnings.pop(key, None)

    @staticmethod
    def _limit(values: dict[tuple[int, int], object]) -> None:
        while len(values) > MAX_TRACKED_MEMBERS:
            values.pop(next(iter(values)))

    def mark_joined(self, group_id: int, sender_id: int) -> None:
        now = self._clock()
        self._prune(now)
        key = (group_id, sender_id)
        left_at = self._left.pop(key, None)
        self._joined[key] = (
            now,
            left_at is not None and now - left_at <= RECENT_REJOIN_SECONDS,
        )
        self._limit(self._joined)

    def mark_left(self, group_id: int, sender_id: int) -> None:
        now = self._clock()
        self._prune(now)
        key = (group_id, sender_id)
        self._joined.pop(key, None)
        self._left[key] = now
        self._limit(self._left)

    def consume_first_message(self, group_id: int, sender_id: int) -> tuple[bool, bool]:
        now = self._clock()
        self._prune(now)
        joined = self._joined.pop((group_id, sender_id), None)
        return (joined is not None, joined[1] if joined is not None else False)

    def mark_recalled(self, group_id: int, sender_id: int) -> None:
        now = self._clock()
        self._recent_recalls[(group_id, sender_id)] = now
        self._limit(self._recent_recalls)

    def mark_warned(self, group_id: int, sender_id: int, count: int) -> None:
        now = self._clock()
        key = (group_id, sender_id)
        if count <= 0:
            self._recent_warnings.pop(key, None)
            return
        self._recent_warnings[key] = (now, min(count, 3))
        self._limit(self._recent_warnings)

    def observe(
        self,
        group_id: int,
        sender_id: int,
        text: str,
        *,
        new_member: bool = False,
        first_message: bool = False,
        rejoined: bool = False,
    ) -> BehaviorHistorySignals:
        now = self._clock()
        self._prune(now)

        rapid_cutoff = now - RAPID_CANDIDATE_SECONDS
        fingerprint_text = normalize_forbidden_text(text.translate(EVASION_TRANSLATION))
        digest = blake2b(fingerprint_text.encode("utf-8"), digest_size=8).digest()
        fingerprint = _simhash64(fingerprint_text)
        domains = frozenset(extract_domains(text))
        wording = normalize_forbidden_text(
            DOMAIN_RE.sub("", normalize_structural_text(text)).translate(
                EVASION_TRANSLATION
            )
        )
        wording_fingerprint = _simhash64(wording) if len(wording) >= 8 else None
        repeated = any(
            recent.digest == digest
            or (recent.fingerprint ^ fingerprint).bit_count() <= SIMHASH_DISTANCE
            for recent in self._recent
        )
        rapid = (
            1
            + sum(
                recent.timestamp > rapid_cutoff
                and recent.group_id == group_id
                and recent.sender_id == sender_id
                for recent in self._recent
            )
            >= RAPID_CANDIDATE_COUNT
        )
        cross_sender_domain = bool(domains) and any(
            recent.sender_id != sender_id and not domains.isdisjoint(recent.domains)
            for recent in self._recent
        )
        cross_group_similar = any(
            recent.group_id != group_id
            and (recent.fingerprint ^ fingerprint).bit_count() <= SIMHASH_DISTANCE
            for recent in self._recent
        )
        domain_rotation = wording_fingerprint is not None and any(
            recent.sender_id == sender_id
            and recent.domains
            and domains
            and recent.domains.isdisjoint(domains)
            and recent.wording_fingerprint is not None
            and (
                recent.wording_fingerprint ^ wording_fingerprint
            ).bit_count()
            <= SIMHASH_DISTANCE
            for recent in self._recent
        )
        coordinated_new_domain = new_member and bool(domains) and any(
            recent.new_member
            and recent.sender_id != sender_id
            and not domains.isdisjoint(recent.domains)
            for recent in self._recent
        )
        key = (group_id, sender_id)
        warning = self._recent_warnings.get(key)
        self._recent.append(
            _RecentCandidate(
                now,
                digest,
                fingerprint,
                wording_fingerprint,
                group_id,
                sender_id,
                domains,
                new_member,
            )
        )
        while len(self._recent) > MAX_RECENT_CANDIDATES:
            self._recent.popleft()
        return BehaviorHistorySignals(
            repeated=repeated,
            rapid=rapid,
            cross_sender_domain=cross_sender_domain,
            cross_group_similar=cross_group_similar,
            domain_rotation=domain_rotation,
            coordinated_new_domain=coordinated_new_domain,
            first_message_after_join=first_message,
            rejoined_recently=rejoined,
            recent_recall=key in self._recent_recalls,
            recent_warning_score=warning[1] if warning is not None else 0,
        )

    def clear(self) -> None:
        self._recent.clear()
        self._joined.clear()
        self._left.clear()
        self._recent_recalls.clear()
        self._recent_warnings.clear()


@dataclass(frozen=True, slots=True)
class AdRiskMatch:
    score: int
    signals: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MemberRisk:
    score: int
    signals: tuple[str, ...]


def assess_member_risk(member: object | None, *, now: float | None = None) -> MemberRisk:
    if member is None:
        return MemberRisk(0, ())

    score = 0
    signals: list[str] = []
    current_time = int(time.time() if now is None else now)
    join_time = int(getattr(member, "join_time", 0) or 0)
    if 0 < join_time <= current_time:
        membership_age = current_time - join_time
        if membership_age <= 600:
            score += 2
            signals.append("new_member_10m")
        elif membership_age <= 86_400:
            score += 1
            signals.append("new_member_24h")

    raw_level = getattr(member, "level", None)
    if raw_level is not None and 0 <= int(raw_level) <= 1:
        score += 1
        signals.append("low_group_level")
    return MemberRisk(score, tuple(signals))


def detect_ad_risk(
    text: str,
    history: BehaviorHistorySignals,
    member_risk: MemberRisk | None = None,
    *,
    forwarded: bool = True,
) -> AdRiskMatch | None:
    structural = normalize_structural_text(text)
    domains = extract_domains(structural)
    if not domains:
        return None

    collapsed = normalize_forbidden_text(text.translate(EVASION_TRANSLATION))
    content_without_domains = normalize_forbidden_text(
        DOMAIN_RE.sub("", structural).translate(EVASION_TRANSLATION)
    )
    score = 2
    signals = ["domain"]
    if forwarded:
        score += 3
        signals.insert(0, "forward")
    if len(domains) >= 2:
        score += 2
        signals.append("multiple_domains")
    if any(phrase in content_without_domains for phrase in CONTACT_PHRASES):
        score += 1
        signals.append("contact_phrase")
    if any(phrase in collapsed for phrase in LEAD_PHRASES):
        score += 3
        signals.append("lead_phrase")
    if any(phrase in collapsed for phrase in ADULT_PHRASES):
        score += 2
        signals.append("adult_phrase")
    if history.rapid:
        score += 2
        signals.append("rapid")
    if history.repeated:
        score += 1
        signals.append("repeated")
    if history.cross_sender_domain:
        score += 3
        signals.append("cross_sender_domain")
    if history.cross_group_similar:
        score += 3
        signals.append("cross_group_similar")
    if history.domain_rotation:
        score += 2
        signals.append("domain_rotation")
    if history.coordinated_new_domain:
        score += 2
        signals.append("coordinated_new_domain")
    if history.first_message_after_join:
        score += 2
        signals.append("first_message_after_join")
    if history.rejoined_recently:
        score += 2
        signals.append("rejoined_recently")
    if history.recent_recall:
        score += 2
        signals.append("recent_recall")
    if history.recent_warning_score:
        score += history.recent_warning_score
        signals.append(f"recent_warnings_{history.recent_warning_score}")
    if member_risk is not None:
        score += member_risk.score
        signals.extend(member_risk.signals)
    if score < AD_RISK_THRESHOLD:
        return None
    return AdRiskMatch(score, tuple(signals))
