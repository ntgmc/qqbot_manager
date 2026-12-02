"""Regex matching shared by the command rule and its isolated worker process."""

from __future__ import annotations

import json
import re
import sys


DEFAULT_OVERVIEW_PATTERNS = (
    r"(?:这次刷什么|活动刷图)[?？。！!]*",
    r"(?:这次|这回|本次|本期|当前|现在|今天)?的?(?:活动)?(?:推荐)?"
    r"刷(?:什么|啥|哪关|哪个关卡|哪个图|哪里)(?:材料)?(?:好|比较好|最划算)?[?？。！!]*",
)
DEFAULT_MATERIAL_PATTERNS = (
    r"(?:去哪刷|材料掉落)\s*(?P<material>[^\r\n?？。！!]{0,40}?)[?？。！!]*",
    r"(?P<material>[^\r\n?？。！!]{1,40}?)\s*(?:去哪刷|在哪(?:里)?刷|去哪里刷|怎么刷)[?？。！!]*",
)


def validate_patterns(patterns: list[str], *, material: bool = False) -> list[str]:
    if len(patterns) > 20:
        raise ValueError("匹配正则最多 20 条。")
    for index, pattern in enumerate(patterns, 1):
        if not isinstance(pattern, str) or not pattern.strip() or len(pattern) > 500 or "\n" in pattern or "\r" in pattern:
            raise ValueError(f"第 {index} 条匹配正则应为 1 至 500 字的单行表达式。")
        try:
            compiled = re.compile(pattern)
        except (re.error, OverflowError, RecursionError) as error:
            raise ValueError(f"第 {index} 条匹配正则无效：{error}") from error
        if material and "material" not in compiled.groupindex:
            raise ValueError(f"第 {index} 条材料正则必须包含命名组 (?P<material>...)。")
    return patterns


def match_patterns(overview: list[str], materials: list[str], text: str) -> tuple[str, str] | None:
    if any(re.fullmatch(pattern, text) for pattern in overview):
        return "这次刷什么", ""
    for pattern in materials:
        match = re.fullmatch(pattern, text)
        if match is not None:
            return "去哪刷", (match.group("material") or "").strip()
    return None


if __name__ == "__main__":
    overview, materials, text = json.load(sys.stdin)
    json.dump(match_patterns(overview, materials, text), sys.stdout, ensure_ascii=False)
