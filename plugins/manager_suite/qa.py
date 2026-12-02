from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
import unicodedata
import uuid
import warnings
from pathlib import Path
from typing import Any, AsyncIterable, Iterable
from urllib.parse import urlparse

import httpx
from PIL import Image, UnidentifiedImageError
from nonebot import logger, on_type
from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import GroupMessageEvent, MessageEvent
from nonebot.adapters.milky.message import Message, MessageSegment

from plugins.bot_core.database import plugin_config, store
from plugins.bot_core.interaction import InputError, PlatformFailure, role_allows
from plugins.bot_core.permissions import map_group_role, permissions
from plugins.bot_core.plugin_settings import plugin_settings
from plugins.bot_core.response_blocks import response_blocks
from plugins.bot_core.utils import (
    bot_command_handled,
    build_group_user_reply,
    mark_ai_response_suppressed,
)


MATCH_MODES = {"精确": "exact", "模糊": "fuzzy", "正则": "regex"}
MATCH_MODE_LABELS = {value: key for key, value in MATCH_MODES.items()}
ACCESS_MODES = {
    "全员": "all",
    "仅管理": "manager",
    "关闭": "disabled",
}
ACCESS_MODE_LABELS = {
    "all": "全员",
    "manager": "仅管理",
    "disabled": "关闭",
}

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
REGEX_MATCH_TIMEOUT_SECONDS = 0.25
REGEX_MAX_INPUT_LENGTH = 16_384
REGEX_MAX_PENDING = 8
_regex_slots = asyncio.Semaphore(2)
_regex_pending = 0


def normalize_qa_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized.casefold()


def normalize_qa_pattern(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    return re.sub(r"\s+", " ", normalized).strip()


def compile_qa_regex(value: str) -> re.Pattern[str]:
    pattern = normalize_qa_pattern(value)
    compiled = re.compile(pattern)
    if re.search(r"\\(?:[1-9]|g<|k<)|\(\?(?:[=!]|<[=!]|P=)", pattern):
        raise InputError("正则不支持回溯引用或环视结构。")

    stack: list[list[bool]] = []
    escaped = False
    in_class = False
    for index, character in enumerate(pattern):
        if escaped:
            escaped = False
            continue
        if character == "\\":
            escaped = True
            continue
        if character == "[":
            in_class = True
            continue
        if character == "]" and in_class:
            in_class = False
            continue
        if in_class:
            continue
        if character == "(":
            stack.append([False, False])
            continue
        if character == "|" and stack:
            stack[-1][1] = True
            continue
        if character in "*+{" and stack:
            stack[-1][0] = True
            continue
        if character == "?" and stack and pattern[index - 1 : index] != "(":
            stack[-1][0] = True
            continue
        if character != ")" or not stack:
            continue
        repeated_inside, branched_inside = stack.pop()
        suffix = pattern[index + 1 : index + 2]
        repeated_group = suffix in {"*", "+", "?", "{"}
        if repeated_group and (repeated_inside or branched_inside):
            raise InputError("正则包含高风险的嵌套重复或重复分支。")
        if stack:
            stack[-1][0] = stack[-1][0] or repeated_inside or repeated_group
            stack[-1][1] = stack[-1][1] or branched_inside
    return compiled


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


def qa_image_path(filename: str) -> Path:
    return _safe_image_path(filename)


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


def build_answer_blocks(
    answer_text: str,
    filenames: Iterable[str],
) -> list[dict[str, str]]:
    blocks: list[dict[str, str]] = []
    if answer_text:
        blocks.append({"type": "text", "text": answer_text})
    for filename in filenames:
        _safe_image_path(filename)
        blocks.append({"type": "image", "filename": filename})
    return blocks


def answer_blocks(
    value: str | Iterable[dict[str, str]] | None,
    *,
    fallback_text: str = "",
    fallback_images: Iterable[str] = (),
) -> list[dict[str, str]]:
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as error:
            raise ValueError("invalid stored Q&A answer content") from error
    elif value is None:
        parsed = []
    else:
        parsed = list(value)
    if not isinstance(parsed, list):
        raise ValueError("invalid stored Q&A answer content")
    if not parsed:
        return build_answer_blocks(fallback_text, fallback_images)

    blocks: list[dict[str, str]] = []
    for block in parsed:
        if not isinstance(block, dict):
            raise ValueError("invalid stored Q&A answer content")
        block_type = block.get("type")
        if block_type == "text":
            text = block.get("text")
            if not isinstance(text, str) or not text:
                raise ValueError("invalid stored Q&A text block")
            blocks.append({"type": "text", "text": text})
            continue
        if block_type == "image":
            filename = block.get("filename")
            if not isinstance(filename, str):
                raise ValueError("invalid stored Q&A image block")
            _safe_image_path(filename)
            blocks.append({"type": "image", "filename": filename})
            continue
        raise ValueError("invalid stored Q&A answer block type")
    return blocks


def answer_text_from_blocks(blocks: Iterable[dict[str, str]]) -> str:
    return "".join(
        block["text"] for block in blocks if block.get("type") == "text"
    )


def answer_image_filenames(blocks: Iterable[dict[str, str]]) -> list[str]:
    return [
        block["filename"]
        for block in blocks
        if block.get("type") == "image"
    ]


def message_answer_blocks(
    event: MessageEvent,
    filenames: Iterable[str],
) -> list[dict[str, str]]:
    stored = list(filenames)
    image_index = 0
    blocks: list[dict[str, str]] = []
    for segment in getattr(event, "original_message", ()):
        if segment.type == "text":
            text = segment.data.get("text")
            if isinstance(text, str) and text.strip():
                blocks.append({"type": "text", "text": text.strip()})
        elif segment.type == "image":
            if image_index >= len(stored):
                raise ValueError("missing stored Q&A image")
            blocks.append({"type": "image", "filename": stored[image_index]})
            image_index += 1
    if image_index != len(stored):
        raise ValueError("unused stored Q&A image")
    return blocks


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


def _validate_image_file(path: Path, *, max_pixels: int, max_frames: int) -> None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as image:
                width, height = image.size
                frames = int(getattr(image, "n_frames", 1))
                if width * height > max_pixels:
                    raise InputError("问答图片像素尺寸超过限制。")
                if frames > max_frames:
                    raise InputError("问答动图帧数超过限制。")
                image.verify()
    except InputError:
        raise
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError) as error:
        raise InputError("问答图片内容无效或已损坏。") from error


async def save_qa_image(
    chunks: AsyncIterable[bytes],
    *,
    content_type: str,
    source_name: str,
) -> str:
    suffix = _image_suffix(content_type, source_name)
    if suffix is None:
        raise InputError("问答图片必须是常见图片格式。")

    directory = _image_directory()
    directory.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=".qa-",
            suffix=".tmp",
            dir=directory,
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            total = 0
            async for chunk in chunks:
                total += len(chunk)
                if total > int(plugin_config.qa_image_max_bytes):
                    raise InputError("问答图片超过大小限制。")
                handle.write(chunk)

        await asyncio.to_thread(
            _validate_image_file,
            temporary_path,
            max_pixels=int(plugin_config.qa_image_max_pixels),
            max_frames=int(plugin_config.qa_image_max_frames),
        )
        filename = f"{uuid.uuid4().hex}{suffix}"
        os.replace(temporary_path, directory / filename)
        temporary_path = None
        return filename
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


async def save_uploaded_images(bot: Bot, event: MessageEvent) -> list[str]:
    segments = [
        segment
        for segment in getattr(event, "original_message", ())
        if segment.type == "image"
    ]
    if len(segments) > int(plugin_config.qa_max_images):
        raise InputError(f"每条问答最多上传 {plugin_config.qa_max_images} 张图片。")
    if not segments:
        return []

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
                async with client.stream("GET", url) as response:
                    response.raise_for_status()
                    stored.append(
                        await save_qa_image(
                            response.aiter_bytes(64 * 1024),
                            content_type=response.headers.get("content-type", ""),
                            source_name=url,
                        )
                    )
    except InputError:
        cleanup_image_filenames(stored)
        raise
    except PlatformFailure:
        cleanup_image_filenames(stored)
        raise
    except httpx.HTTPError as error:
        cleanup_image_filenames(stored)
        raise PlatformFailure("下载问答图片失败。稍后重试。") from error
    except Exception as error:
        cleanup_image_filenames(stored)
        raise PlatformFailure("保存问答图片失败。稍后重试。") from error
    return stored


def validate_qa_question(match_mode: str, question: str) -> tuple[str, str]:
    if match_mode not in MATCH_MODE_LABELS:
        raise InputError("匹配模式必须是精确、模糊或正则。")
    question = question.strip()
    if not question:
        raise InputError("问题不能为空。")
    if len(question) > int(plugin_config.qa_max_question_length):
        raise InputError("问题长度超过限制。")
    if match_mode == "regex":
        if len(question) > int(plugin_config.qa_max_regex_length):
            raise InputError("正则表达式长度超过限制。")
        try:
            compile_qa_regex(question)
        except re.error as error:
            raise InputError(f"正则表达式无效：{error}") from error
    return match_mode, question


def validate_qa_payload(
    *,
    match_mode: str,
    question: str,
    answer_text: str,
    image_count: int,
) -> tuple[str, str, str]:
    match_mode, question = validate_qa_question(match_mode, question)
    answer_text = answer_text.strip()
    if len(answer_text) > int(plugin_config.qa_max_answer_length):
        raise InputError("答案文本长度超过限制。")
    if not answer_text and image_count == 0:
        raise InputError("答案必须包含文字或图片。")
    if image_count > int(plugin_config.qa_max_images):
        raise InputError(f"每条问答最多上传 {plugin_config.qa_max_images} 张图片。")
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
            pattern = entry.get("_compiled_pattern") or compile_qa_regex(
                str(entry["question"])
            )
        except (InputError, re.error):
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


class QACache:
    def __init__(self) -> None:
        self._snapshots: dict[
            tuple[int, int],
            tuple[tuple[dict[str, Any], ...], tuple[dict[str, Any], ...], dict[str, Any]],
        ] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def _prepare(entries: Iterable[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
        prepared: list[dict[str, Any]] = []
        for source in entries:
            entry = dict(source)
            if entry.get("match_mode") == "regex":
                try:
                    entry["_compiled_pattern"] = compile_qa_regex(
                        str(entry["question"])
                    )
                except (InputError, re.error):
                    logger.warning("跳过无效问答正则：id={}", entry.get("id"))
                    continue
            prepared.append(entry)
        return tuple(prepared)

    async def get(
        self,
        database: Any,
        group_id: int,
    ) -> tuple[tuple[dict[str, Any], ...], tuple[dict[str, Any], ...], dict[str, Any]]:
        key = (id(database), group_id)
        cached = self._snapshots.get(key)
        if cached is not None:
            return cached
        async with self._lock:
            cached = self._snapshots.get(key)
            if cached is not None:
                return cached
            management_group_id = await database.management_group_for_group(group_id)
            local_entries, global_entries, setting = await asyncio.gather(
                database.list_qa_entries(scope_type="group", scope_id=group_id),
                database.list_qa_entries(
                    scope_type="management_group",
                    scope_id=management_group_id,
                ),
                database.get_qa_group_setting(group_id),
            )
            snapshot = (
                self._prepare(local_entries),
                self._prepare(global_entries),
                dict(setting),
            )
            self._snapshots[key] = snapshot
            return snapshot

    def clear(self) -> None:
        self._snapshots.clear()


qa_cache = QACache()


async def match_entry_async(
    entries: Iterable[dict[str, Any]],
    text: str,
) -> dict[str, Any] | None:
    global _regex_pending

    candidates = tuple(entries)
    plain_entries = tuple(entry for entry in candidates if entry.get("match_mode") != "regex")
    if len(plain_entries) == len(candidates):
        return match_entry(candidates, text)
    if len(text) > REGEX_MAX_INPUT_LENGTH:
        return None
    normalized = normalize_qa_text(text)
    if not normalized:
        return None
    exact = match_entry(
        (entry for entry in plain_entries if entry.get("match_mode") == "exact"), text
    )
    if exact is not None:
        return exact
    if _regex_pending >= REGEX_MAX_PENDING:
        return None
    _regex_pending += 1
    try:
        return await asyncio.wait_for(
            _match_in_process(candidates, text),
            timeout=REGEX_MATCH_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning("问答正则匹配超时，已终止匹配进程")
        return None
    finally:
        _regex_pending -= 1


async def match_answer_regex(pattern: str, text: str) -> bool:
    global _regex_pending

    if len(text) > REGEX_MAX_INPUT_LENGTH or _regex_pending >= REGEX_MAX_PENDING:
        raise PlatformFailure("加群答案匹配暂不可用，申请留待人工审核。")
    _regex_pending += 1
    try:
        result = await asyncio.wait_for(
            _match_in_process(
                ({"id": 0, "match_mode": "regex", "question": pattern},),
                text.strip(),
                fullmatch=True,
            ),
            timeout=REGEX_MATCH_TIMEOUT_SECONDS,
        )
        return result is not None
    except asyncio.TimeoutError as error:
        raise PlatformFailure("加群答案匹配超时，申请留待人工审核。") from error
    finally:
        _regex_pending -= 1


async def _match_in_process(
    candidates: tuple[dict[str, Any], ...], text: str, *, fullmatch: bool = False,
) -> dict[str, Any] | None:
    async with _regex_slots:
        patterns = []
        for index, entry in enumerate(candidates):
            if entry.get("match_mode") != "regex":
                continue
            try:
                pattern = entry.get("_compiled_pattern") or compile_qa_regex(str(entry["question"]))
            except (InputError, re.error):
                if fullmatch:
                    raise PlatformFailure("加群答案正则无效，申请留待人工审核。")
                continue
            patterns.append((index, pattern.pattern, pattern.flags))
        # The worker imports only the standard library, without bootstrapping the bot.
        spawn = asyncio.create_task(asyncio.create_subprocess_exec(
            sys.executable, "-I", str(Path(__file__).with_name("qa_regex_worker.py")),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        ))
        process = None
        try:
            process = await asyncio.shield(spawn)
            output, _ = await process.communicate(
                json.dumps(
                    [patterns, text if fullmatch else normalize_qa_text(text), fullmatch],
                    ensure_ascii=True,
                ).encode("ascii")
            )
            if process.returncode != 0:
                logger.warning("问答正则匹配进程异常退出：{}", process.returncode)
                if fullmatch:
                    raise PlatformFailure("加群答案匹配失败，申请留待人工审核。")
                return None
            indexes = json.loads(output)
            if indexes:
                return min((candidates[index] for index in indexes), key=lambda entry: int(entry["id"]))
            return match_entry(
                (entry for entry in candidates if entry.get("match_mode") != "regex"), text
            )
        finally:
            # Cancellation can also arrive while the child is being created.
            if process is None:
                process = await spawn
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.wait()


def build_qa_message(entry: dict[str, Any]) -> Message:
    message = Message()
    answer_text = str(entry.get("answer_text", ""))
    try:
        filenames = image_filenames(str(entry.get("answer_images_json", "[]")))
    except ValueError:
        logger.warning("问答图片记录无效：id={}", entry.get("id"))
        filenames = []
    try:
        blocks = answer_blocks(
            entry.get("answer_content_json"),
            fallback_text=answer_text,
            fallback_images=filenames,
        )
    except ValueError:
        logger.warning("问答内容块记录无效：id={}", entry.get("id"))
        blocks = build_answer_blocks(answer_text, filenames)
    for block in blocks:
        if block["type"] == "text":
            message.append(MessageSegment.text(block["text"]))
            continue
        filename = block["filename"]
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
    if access_mode != "manager":
        return False, None
    user_id = int(event.get_user_id())
    member = getattr(event.data, "group_member", None)
    if member is not None and int(member.user_id) == user_id:
        role = map_group_role(member.role)
        if user_id == int(plugin_config.owner_user_id):
            role = "owner"
        elif role == "member" and user_id in await permissions.effective_super_admin_ids():
            role = "super_admin"
    else:
        try:
            role = await permissions.role_for_group(
                bot, user_id=user_id, group_id=int(event.data.peer_id)
            )
        except Exception:
            logger.exception(
                "读取问答触发者权限失败：group_id={}, user_id={}",
                event.data.peer_id, user_id,
            )
            return False, None
    return role_allows(role, "admin"), role


async def qa_trigger_will_respond(
    bot: Bot, event: GroupMessageEvent
) -> bool:
    """Return whether the Q&A matcher will send a response for this event."""

    if not plugin_settings.is_enabled("manager_suite", int(event.data.peer_id)):
        return False
    if int(event.get_user_id()) == int(bot.self_id):
        return False

    text = event.get_plaintext().strip()
    if not text:
        return False

    try:
        group_id = int(event.data.peer_id)
        local_entries, global_entries, setting = await qa_cache.get(store, group_id)
        if str(setting["access_mode"]) == "disabled":
            return False
        entry = await match_entry_async(local_entries, text)
        if entry is None:
            entry = await match_entry_async(global_entries, text)
        if entry is None:
            return False

        allowed, _ = await _can_trigger_entry(
            bot,
            event,
            str(setting["access_mode"]),
        )
        if not allowed:
            return bool(str(setting.get("restricted_message", "")).strip())
        return bool(build_qa_message(entry))
    except Exception:
        logger.exception(
            "检查问答触发失败：group_id={}, message_seq={}",
            event.data.peer_id,
            event.data.message_seq,
        )
        return False


qa_trigger = on_type(GroupMessageEvent, priority=30, block=False)


@qa_trigger.handle()
async def handle_qa_trigger(bot: Bot, event: GroupMessageEvent) -> None:
    if not await response_blocks.allows_response(bot, event):
        return
    if bot_command_handled(event):
        return
    group_id = int(event.data.peer_id)
    if not plugin_settings.is_enabled("manager_suite", group_id):
        return
    if int(event.get_user_id()) == int(bot.self_id):
        return

    text = event.get_plaintext().strip()
    if not text:
        return

    try:
        local_entries, global_entries, setting = await qa_cache.get(store, group_id)
        if str(setting["access_mode"]) == "disabled":
            return
        entry = await match_entry_async(local_entries, text)
        if entry is None:
            entry = await match_entry_async(global_entries, text)
        if entry is None:
            return

        allowed, _ = await _can_trigger_entry(
            bot,
            event,
            str(setting["access_mode"]),
        )
        if not allowed:
            restricted_message = str(setting.get("restricted_message", "")).strip()
            if restricted_message:
                mark_ai_response_suppressed(event)
                await bot.send(
                    event,
                    build_group_user_reply(int(event.get_user_id()), restricted_message),
                )
            return

        answer = build_qa_message(entry)
        if not answer:
            return
        mark_ai_response_suppressed(event)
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
