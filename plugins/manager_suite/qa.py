from __future__ import annotations

import json
import os
import re
import tempfile
import unicodedata
import uuid
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

import httpx
from nonebot import logger, on_type
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import GroupMessageEvent
from nonebot.adapters.milky.message import Message, MessageSegment

from .database import plugin_config, store
from .interaction import InputError, PlatformFailure, role_allows
from .permissions import permissions
from .response_blocks import response_blocks
from .utils import bot_command_handled, build_group_user_reply


MATCH_MODES = {"精确": "exact", "模糊": "fuzzy", "正则": "regex"}
MATCH_MODE_LABELS = {value: key for key, value in MATCH_MODES.items()}
ACCESS_MODES = {"仅管理": "manager", "全员": "all"}
ACCESS_MODE_LABELS = {value: key for key, value in ACCESS_MODES.items()}

_IMAGE_SUFFIXES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/heic": ".heic",
    "image/heif": ".heif",
}
_IMAGE_URL_SUFFIXES = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".heic", ".heif"
}


def normalize_qa_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized.casefold()


def normalize_qa_pattern(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    return re.sub(r"\s+", " ", normalized).strip()


def _image_directory() -> Path:
    directory = Path(plugin_config.qa_image_directory)
    if not directory.is_absolute():
        directory = Path.cwd() / directory
    return directory.resolve()


def _safe_image_path(filename: str) -> Path:
    if not filename or Path(filename).name != filename:
        raise ValueError("invalid stored Q&A image filename")
    directory = _image_directory()
    candidate = (directory / filename).resolve()
    try:
        candidate.relative_to(directory)
    except ValueError as error:
        raise ValueError("stored Q&A image is outside the image directory") from error
    return candidate


def image_filenames(value: str | Iterable[str]) -> list[str]:
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as error:
            raise ValueError("invalid stored Q&A image data") from error
    else:
        parsed = list(value)
    if not isinstance(parsed, list) or not all(
        isinstance(filename, str) for filename in parsed
    ):
        raise ValueError("invalid stored Q&A image data")
    for filename in parsed:
        _safe_image_path(filename)
    return list(parsed)


def cleanup_image_filenames(filenames: Iterable[str]) -> None:
    for filename in filenames:
        try:
            _safe_image_path(filename).unlink(missing_ok=True)
        except (OSError, ValueError):
            logger.warning("清理问答图片失败：filename={}", filename)


def _image_suffix(content_type: str, url: str) -> str | None:
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type:
        if not media_type.startswith("image/"):
            return None
        if media_type in _IMAGE_SUFFIXES:
            return _IMAGE_SUFFIXES[media_type]
    suffix = Path(urlparse(url).path).suffix.lower()
    return suffix if suffix in _IMAGE_URL_SUFFIXES else None


async def save_uploaded_images(bot: Bot, event: GroupMessageEvent) -> list[str]:
    segments = [
        segment
        for segment in getattr(event, "original_message", ())
        if segment.type == "image"
    ]
    if len(segments) > int(plugin_config.qa_max_images):
        raise InputError(f"每条问答最多上传 {plugin_config.qa_max_images} 张图片。")
    if not segments:
        return []

    directory = _image_directory()
    directory.mkdir(parents=True, exist_ok=True)
    stored: list[str] = []
    try:
        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(20.0, connect=10.0),
        ) as client:
            for segment in segments:
                resource_id = str(segment.data.get("resource_id", "")).strip()
                url = str(segment.data.get("temp_url", "")).strip()
                if not url and resource_id:
                    try:
                        url = str(
                            await bot.get_resource_temp_url(resource_id=resource_id)
                        ).strip()
                    except Exception as error:
                        raise PlatformFailure("无法获取问答图片临时链接。") from error
                if not url:
                    raise PlatformFailure("问答图片缺少可下载链接。")

                temporary_path: Path | None = None
                try:
                    async with client.stream("GET", url) as response:
                        response.raise_for_status()
                        suffix = _image_suffix(
                            response.headers.get("content-type", ""), url
                        )
                        if suffix is None:
                            raise InputError("问答图片必须是常见图片格式。")

                        with tempfile.NamedTemporaryFile(
                            mode="wb",
                            prefix=".qa-",
                            suffix=".tmp",
                            dir=directory,
                            delete=False,
                        ) as handle:
                            temporary_path = Path(handle.name)
                            total = 0
                            async for chunk in response.aiter_bytes(64 * 1024):
                                total += len(chunk)
                                if total > int(plugin_config.qa_image_max_bytes):
                                    raise InputError(
                                        "问答图片超过大小限制。"
                                    )
                                handle.write(chunk)

                    filename = f"{uuid.uuid4().hex}{suffix}"
                    final_path = directory / filename
                    os.replace(temporary_path, final_path)
                    temporary_path = None
                    stored.append(filename)
                finally:
                    if temporary_path is not None:
                        temporary_path.unlink(missing_ok=True)
    except InputError:
        cleanup_image_filenames(stored)
        raise
    except PlatformFailure:
        cleanup_image_filenames(stored)
        raise
    except httpx.HTTPError as error:
        cleanup_image_filenames(stored)
        raise PlatformFailure("下载问答图片失败，请稍后重试。") from error
    except Exception as error:
        cleanup_image_filenames(stored)
        raise PlatformFailure("保存问答图片失败，请稍后重试。") from error
    return stored


def validate_qa_payload(
    *,
    match_mode: str,
    question: str,
    answer_text: str,
    image_count: int,
) -> tuple[str, str, str]:
    if match_mode not in MATCH_MODE_LABELS:
        raise InputError("匹配模式必须是精确、模糊或正则。")
    question = question.strip()
    answer_text = answer_text.strip()
    if not question:
        raise InputError("问题不能为空。")
    if len(question) > int(plugin_config.qa_max_question_length):
        raise InputError("问题长度超过限制。")
    if len(answer_text) > int(plugin_config.qa_max_answer_length):
        raise InputError("答案文本长度超过限制。")
    if not answer_text and image_count == 0:
        raise InputError("答案必须包含文字或图片。")
    if image_count > int(plugin_config.qa_max_images):
        raise InputError(f"每条问答最多上传 {plugin_config.qa_max_images} 张图片。")
    if match_mode == "regex":
        if len(question) > int(plugin_config.qa_max_regex_length):
            raise InputError("正则表达式长度超过限制。")
        try:
            re.compile(normalize_qa_pattern(question))
        except re.error as error:
            raise InputError(f"正则表达式无效：{error}") from error
    return match_mode, question, answer_text


def match_entry(entries: Iterable[dict[str, Any]], text: str) -> dict[str, Any] | None:
    normalized_text = normalize_qa_text(text)
    if not normalized_text:
        return None
    candidates = list(entries)

    exact = [
        entry
        for entry in candidates
        if entry.get("match_mode") == "exact"
        and entry.get("normalized_question") == normalized_text
    ]
    if exact:
        return min(exact, key=lambda entry: int(entry["id"]))

    regex_matches: list[dict[str, Any]] = []
    for entry in candidates:
        if entry.get("match_mode") != "regex":
            continue
        try:
            pattern = re.compile(normalize_qa_pattern(str(entry["question"])))
        except re.error:
            logger.warning("跳过无效问答正则：id={}", entry.get("id"))
            continue
        if pattern.search(normalized_text) is not None:
            regex_matches.append(entry)
    if regex_matches:
        return min(regex_matches, key=lambda entry: int(entry["id"]))

    fuzzy_matches = [
        entry
        for entry in candidates
        if entry.get("match_mode") == "fuzzy"
        and str(entry.get("normalized_question", "")) in normalized_text
    ]
    if fuzzy_matches:
        return min(
            fuzzy_matches,
            key=lambda entry: (-len(str(entry["normalized_question"])), int(entry["id"])),
        )
    return None


def build_qa_message(entry: dict[str, Any]) -> Message:
    message = Message()
    answer_text = str(entry.get("answer_text", ""))
    if answer_text:
        message.append(MessageSegment.text(answer_text))
    try:
        filenames = image_filenames(str(entry.get("answer_images_json", "[]")))
    except ValueError:
        logger.warning("问答图片记录无效：id={}", entry.get("id"))
        filenames = []
    for filename in filenames:
        try:
            path = _safe_image_path(filename)
        except ValueError:
            logger.warning("问答图片路径无效：id={}, filename={}", entry.get("id"), filename)
            continue
        try:
            image_bytes = path.read_bytes()
        except OSError as error:
            logger.warning(
                "读取问答图片失败：id={}, filename={}, error_type={}",
                entry.get("id"),
                filename,
                type(error).__name__,
            )
            continue
        if not image_bytes:
            logger.warning("问答图片内容为空：id={}, filename={}", entry.get("id"), filename)
            continue
        message.append(MessageSegment.image(raw=image_bytes))
    return message


async def _can_trigger_entry(
    bot: Bot,
    event: GroupMessageEvent,
    access_mode: str,
) -> tuple[bool, str | None]:
    if access_mode == "all":
        return True, None
    try:
        role = await permissions.role_for_group(
            bot,
            user_id=int(event.get_user_id()),
            group_id=int(event.data.peer_id),
        )
    except Exception:
        logger.exception("读取问答触发者权限失败：group_id={}, user_id={}", event.data.peer_id, event.get_user_id())
        return False, None
    return role_allows(role, "admin"), role


qa_trigger = on_type(GroupMessageEvent, priority=30, block=False)


@qa_trigger.handle()
async def handle_qa_trigger(bot: Bot, event: GroupMessageEvent) -> None:
    if not await response_blocks.allows_response(bot, event):
        return
    if bot_command_handled(event):
        return
    group_id = int(event.data.peer_id)
    if group_id not in {int(value) for value in plugin_config.managed_group_ids}:
        return
    if int(event.get_user_id()) == int(bot.self_id):
        return

    text = event.get_plaintext().strip()
    if not text:
        return

    try:
        management_group_id = await store.management_group_for_group(group_id)
        local_entries = await store.list_qa_entries(
            scope_type="group",
            scope_id=group_id,
        )
        entry = match_entry(local_entries, text)
        if entry is None:
            global_entries = await store.list_qa_entries(
                scope_type="management_group",
                scope_id=management_group_id,
            )
            entry = match_entry(global_entries, text)
        if entry is None:
            return

        setting = await store.get_qa_group_setting(group_id)
        allowed, _ = await _can_trigger_entry(
            bot,
            event,
            str(setting["access_mode"]),
        )
        if not allowed:
            restricted_message = str(setting.get("restricted_message", "")).strip()
            if restricted_message:
                await bot.send(
                    event,
                    build_group_user_reply(int(event.get_user_id()), restricted_message),
                )
            return

        answer = build_qa_message(entry)
        if not answer:
            return
        await bot.send(
            event,
            build_group_user_reply(int(event.get_user_id()), answer),
        )
    except Exception:
        logger.exception(
            "问答触发失败：group_id={}, message_seq={}",
            group_id,
            event.data.message_seq,
        )
