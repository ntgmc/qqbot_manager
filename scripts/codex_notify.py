"""Forward Codex and Pi turn outcomes to QQ Bot Manager using stdlib."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import time
from contextlib import closing
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NotificationError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def read_thread_name(thread_id: str) -> str:
    codex_home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
    sqlite_home = Path(os.environ.get("CODEX_SQLITE_HOME", str(codex_home)))
    try:
        databases = sorted(
            sqlite_home.glob("state_*.sqlite"),
            key=lambda path: int(path.stem[6:]) if path.stem[6:].isdigit() else -1,
            reverse=True,
        )
    except OSError:
        databases = []
    for path in databases:
        try:
            with closing(sqlite3.connect(
                path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2
            )) as connection:
                columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(threads)")
                }
                title = (
                    "COALESCE(NULLIF(TRIM(name), ''), title)"
                    if "name" in columns else "title"
                )
                row = connection.execute(
                    f"SELECT {title} FROM threads WHERE id = ?", (thread_id,)
                ).fetchone()
                if row and isinstance(row[0], str) and row[0].strip():
                    return " ".join(row[0].split())[:256]
        except (OSError, sqlite3.Error):
            continue
    name = ""
    try:
        with (codex_home / "session_index.jsonl").open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("id") == thread_id:
                    value = row.get("thread_name")
                    if isinstance(value, str) and value.strip():
                        name = " ".join(value.split())[:256]
    except (OSError, UnicodeError):
        pass
    return name


def normalize_notification(payload: object) -> dict[str, object] | None:
    if not isinstance(payload, dict):
        raise NotificationError("通知参数必须是 JSON 对象")
    event_type = payload.get("type")
    if event_type not in (
        "agent-turn-complete", "agent-turn-failed", "agent-turn-interrupted",
        "agent-approval-required", "agent-turn-cancelled",
    ):
        return None
    result: dict[str, object] = {"type": event_type}
    agent = payload.get("source", "codex")
    if agent not in ("codex", "pi"):
        raise NotificationError("通知来源必须是 codex 或 pi")
    if "source" in payload:
        result["source"] = agent
    identifiers = ("thread-id", "turn-id", "request-id") if event_type == "agent-approval-required" else ("thread-id", "turn-id")
    for key in identifiers:
        value = payload.get(key)
        if (
            not isinstance(value, str)
            or not value
            or len(value) > 256
            or any(char.isspace() or not char.isprintable() for char in value)
        ):
            raise NotificationError("通知缺少有效的会话或轮次标识")
        result[key] = value
    cwd = payload.get("cwd", "")
    message = payload.get("last-assistant-message")
    if not isinstance(cwd, str) or len(cwd) > 4096:
        raise NotificationError("通知工作目录格式无效")
    if message is not None and not isinstance(message, str):
        raise NotificationError("通知最终回复格式无效")
    if message is not None and len(message) > 40_000:
        message = message[:40_000] + "\n（回复已截断）"
    result["cwd"] = cwd
    result["last-assistant-message"] = message
    thread_name = payload.get("thread-name", "")
    if not isinstance(thread_name, str) or len(thread_name) > 256:
        raise NotificationError("通知会话名称格式无效")
    if thread_name.strip():
        result["thread-name"] = " ".join(thread_name.split())
    if "error-message" in payload:
        error = payload["error-message"]
        if not isinstance(error, str):
            raise NotificationError("通知错误信息格式无效")
        error = re.sub(r"https?://\S+", "[服务地址]", error, flags=re.IGNORECASE)
        error = re.sub(r"(?i)\bBearer\s+\S+", "Bearer [已隐藏]", error)
        result["error-message"] = error[:4000]
    duration = payload.get("duration-ms")
    if duration is not None:
        if type(duration) is not int or not 0 <= duration <= 2**63 - 1:
            raise NotificationError("通知耗时必须是非负整数毫秒")
        result["duration-ms"] = duration
    if event_type == "agent-approval-required":
        tool_name = payload.get("tool-name")
        if not isinstance(tool_name, str) or not tool_name.strip() or len(tool_name) > 128:
            raise NotificationError("授权提醒缺少有效的操作名称")
        result["tool-name"] = " ".join(tool_name.split())
    return result


def watch_turn(event: dict[str, object]) -> dict[str, object] | None:
    notification = normalize_notification({
        "type": "agent-turn-complete",
        "thread-id": event.get("session_id"),
        "turn-id": event.get("turn_id"),
        "cwd": event.get("cwd", ""),
    })
    assert notification is not None
    transcript = event.get("transcript_path")
    if not isinstance(transcript, str) or not transcript or not Path(transcript).is_absolute():
        raise NotificationError("轮次通知需要有效的 transcript_path，请检查 Codex 版本")
    try:
        for attempt in range(5):
            try:
                stream = Path(transcript).open("rb")
                break
            except FileNotFoundError:
                if attempt == 4:
                    raise
                time.sleep(0.2)
        with stream:
            deadline = time.monotonic() + 86400
            while True:
                if time.monotonic() >= deadline:
                    raise NotificationError("等待本轮结果超时，请返回会话检查状态")
                offset = stream.tell()
                line = stream.readline()
                if not line.endswith(b"\n"):
                    stream.seek(0 if os.fstat(stream.fileno()).st_size < offset else offset)
                    time.sleep(0.5)
                    continue
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(row, dict) or row.get("type") != "event_msg":
                    continue
                outcome = row.get("payload")
                if not isinstance(outcome, dict) or outcome.get("turn_id") != notification["turn-id"]:
                    continue
                kind = outcome.get("type")
                if kind not in ("task_complete", "turn_complete", "turn_aborted"):
                    continue
                if kind == "turn_aborted":
                    # Settle queued approvals without notifying on a manual stop.
                    if outcome.get("reason") in ("interrupted", "replaced", "review_ended"):
                        notification["type"] = "agent-turn-cancelled"
                    else:
                        notification["type"] = "agent-turn-interrupted"
                elif outcome.get("error") is not None:
                    notification["type"] = "agent-turn-failed"
                notification["last-assistant-message"] = outcome.get("last_agent_message")
                notification["duration-ms"] = outcome.get("duration_ms")
                error = outcome.get("error")
                if isinstance(error, dict) and isinstance(error.get("message"), str):
                    notification["error-message"] = error["message"]
                return normalize_notification(notification)
    except OSError:
        raise NotificationError("无法读取 Codex 轮次记录，请检查 transcript_path 和读取权限") from None


def load_settings(path: Path | None) -> tuple[str, str, float]:
    values: dict[str, object] = {}
    if path is not None:
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise NotificationError("无法读取通知配置文件") from None
        if not isinstance(document, dict):
            raise NotificationError("通知配置文件必须是 JSON 对象")
        values = document
    url = os.environ.get("CODEX_NOTIFY_URL", values.get("url", ""))
    token = os.environ.get("CODEX_NOTIFY_TOKEN", values.get("token", ""))
    timeout = os.environ.get(
        "CODEX_NOTIFY_TIMEOUT_SECONDS", values.get("timeout_seconds", 10)
    )
    if not isinstance(url, str) or not isinstance(token, str):
        raise NotificationError("通知地址和 Token 必须是字符串")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise NotificationError("通知地址格式无效") from None
    if (
        not parsed.hostname
        or (port is not None and not 1 <= port <= 65_535)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or (
            parsed.scheme != "https"
            and not (
                parsed.scheme == "http"
                and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
            )
        )
    ):
        raise NotificationError("通知地址必须使用 HTTPS；本机 HTTP 地址除外")
    if len(token) < 32 or not token.isascii() or any(
        char.isspace() or not char.isprintable() for char in token
    ):
        raise NotificationError("通知 Token 至少需要 32 个无空白 ASCII 字符")
    try:
        seconds = float(timeout)
    except (ValueError, TypeError):
        raise NotificationError("通知超时必须是 0 至 120 秒之间的数值") from None
    if not math.isfinite(seconds) or not 0 < seconds <= 120:
        raise NotificationError("通知超时必须是 0 至 120 秒之间的数值")
    return url, token, seconds


def send_notification(
    payload: dict[str, object], url: str, token: str, timeout: float
) -> None:
    request = Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    opener = build_opener(NoRedirect())
    for attempt in range(3):
        try:
            with opener.open(request, timeout=timeout) as response:
                result = json.loads(response.read(4096))
                if (
                    response.status not in {200, 202}
                    or not isinstance(result, dict)
                    or result.get("status") not in {"accepted", "duplicate"}
                ):
                    raise NotificationError("通知服务未确认接收")
                return
        except HTTPError as error:
            error.close()
            if error.code < 500:
                raise NotificationError(
                    f"通知服务拒绝请求（HTTP {error.code}）"
                ) from None
        except (HTTPException, URLError, TimeoutError, OSError):
            pass
        except ValueError:
            raise NotificationError("通知服务返回无效 JSON") from None
        if attempt < 2:
            time.sleep(0.5 * 2 ** attempt)
    raise NotificationError("通知服务暂时不可用，三次提交均未成功")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("payload", nargs="?", help="Codex 提供的 JSON 通知参数")
    source.add_argument("--hook", action="store_true", help="从标准输入读取 Codex 钩子事件")
    source.add_argument("--stdin", action="store_true", help="从标准输入读取通知")
    parser.add_argument("--config", type=Path, help="包含 url 和 token 的 JSON 配置")
    args = parser.parse_args(argv)
    try:
        if args.hook:
            event = json.load(sys.stdin)
            if not isinstance(event, dict):
                raise NotificationError("钩子参数必须是 JSON 对象")
            if event.get("hook_event_name") == "UserPromptSubmit" and not event.get("agent_id"):
                # Validate settings before waiting for a potentially long turn.
                load_settings(args.config)
                notification = watch_turn(event)
            elif event.get("hook_event_name") == "PermissionRequest":
                request_key = json.dumps(
                    [event.get("agent_id"), event.get("tool_name"), event.get("tool_input")],
                    sort_keys=True, ensure_ascii=False,
                )
                notification = normalize_notification({
                    "type": "agent-approval-required",
                    "thread-id": event.get("session_id"),
                    "turn-id": event.get("turn_id"),
                    "cwd": event.get("cwd", ""),
                    "tool-name": event.get("tool_name"),
                    "request-id": hashlib.sha256(request_key.encode("utf-8")).hexdigest(),
                })
            else:
                notification = (
                    normalize_notification(
                        {
                            "type": "agent-turn-complete",
                            "thread-id": event.get("session_id"),
                            "turn-id": event.get("turn_id"),
                            "cwd": event.get("cwd", ""),
                            "last-assistant-message": event.get("last_assistant_message"),
                        }
                    )
                    if event.get("hook_event_name") == "Stop"
                    else None
                )
        elif args.stdin:
            notification = normalize_notification(json.load(sys.stdin))
        else:
            notification = normalize_notification(json.loads(args.payload))
        if notification is None:
            return 0
        url, token, timeout = load_settings(args.config)
        if notification.get("source", "codex") == "codex" and not notification.get("thread-name"):
            thread_name = read_thread_name(str(notification["thread-id"]))
            if thread_name:
                notification["thread-name"] = thread_name
        send_notification(notification, url, token, timeout)
    except NotificationError as error:
        # These messages contain no payloads, URLs, credentials, or error bodies.
        print(f"群通知提交失败：{error}", file=sys.stderr)
        return 1
    except ValueError:
        print("群通知提交失败：通知参数不是有效 JSON。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
