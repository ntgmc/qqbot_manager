from __future__ import annotations

import ast
import asyncio
import inspect
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from .context import CommandContext
from .models import ReplyTarget


class ScriptError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class ScriptLimits:
    timeout_seconds: float = 10.0
    max_output_bytes: int = 64 * 1024
    cpu_seconds: int | None = None
    memory_bytes: int | None = None

    def __post_init__(self) -> None:
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if self.max_output_bytes <= 0:
            raise ValueError("max_output_bytes must be positive")
        if self.cpu_seconds is not None and self.cpu_seconds <= 0:
            raise ValueError("cpu_seconds must be positive")
        if self.memory_bytes is not None and self.memory_bytes <= 0:
            raise ValueError("memory_bytes must be positive")


SourceProvider = Callable[[], str | Awaitable[str]]


def validate_script(source: str, entrypoint: str = "run") -> None:
    try:
        tree = ast.parse(source, filename="<custom-script>")
    except SyntaxError as error:
        raise ScriptError(f"脚本语法错误：{error}") from error
    definitions = {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
    }
    function = definitions.get(entrypoint)
    if function is None:
        raise ScriptError(f"脚本必须定义 {entrypoint}(ctx)。")
    if not isinstance(function, ast.AsyncFunctionDef):
        raise ScriptError(f"{entrypoint}(ctx) 必须是异步函数。")


class ScriptRunner:
    def __init__(
        self,
        *,
        python: str = sys.executable,
        limits: ScriptLimits | None = None,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self.python = python
        self.limits = limits or ScriptLimits()
        self.cwd = None if cwd is None else str(cwd)
        self.env = env

    def handler(self, source: str | SourceProvider) -> Callable[[CommandContext], Awaitable[Any]]:
        async def execute(context: CommandContext) -> Any:
            return await self.execute(await _resolve_source(source), context)

        return execute

    def checker(self, source: str | SourceProvider) -> Callable[[CommandContext], Awaitable[Any]]:
        async def check(context: CommandContext) -> Any:
            return await self.execute(
                await _resolve_source(source),
                context,
                "check",
            )

        return check

    async def execute(
        self,
        source: str,
        context: CommandContext,
        entrypoint: str = "run",
    ) -> Any:
        validate_script(source, entrypoint)
        request = {
            "source": source,
            "entrypoint": entrypoint,
            "context": _serialize_context(context),
            "limits": {
                "cpu_seconds": self.limits.cpu_seconds,
                "memory_bytes": self.limits.memory_bytes,
            },
        }
        try:
            process = await asyncio.create_subprocess_exec(
                self.python,
                "-m",
                "framework.worker",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.cwd,
                env=self.env,
            )
        except OSError as error:
            raise ScriptError(f"无法启动脚本进程：{error}") from error

        assert process.stdin is not None
        payload = json.dumps(request, ensure_ascii=False).encode() + b"\n"
        process.stdin.write(payload)
        await process.stdin.drain()

        try:
            return await asyncio.wait_for(
                self._serve(process, context),
                timeout=self.limits.timeout_seconds,
            )
        except asyncio.TimeoutError as error:
            await _terminate(process)
            raise ScriptError("脚本执行超时。") from error
        finally:
            if process.returncode is None:
                await _terminate(process)

    async def _serve(
        self,
        process: asyncio.subprocess.Process,
        context: CommandContext,
    ) -> Any:
        assert process.stdout is not None
        assert process.stdin is not None
        output_size = 0
        while True:
            line = await process.stdout.readline()
            if not line:
                break
            output_size += len(line)
            if output_size > self.limits.max_output_bytes:
                await _terminate(process)
                raise ScriptError("脚本输出超过限制。")
            try:
                message = json.loads(line)
            except json.JSONDecodeError as error:
                await _terminate(process)
                raise ScriptError("脚本进程返回了无效协议数据。") from error
            message_type = message.get("type")
            if message_type == "call":
                response = await self._handle_call(message, context)
                process.stdin.write(json.dumps(response, ensure_ascii=False).encode() + b"\n")
                await process.stdin.drain()
                continue
            if message_type == "result":
                await process.wait()
                return message.get("result")
            if message_type == "error":
                await process.wait()
                error_type = str(message.get("error_type", "ScriptError"))
                detail = str(message.get("message", "脚本执行失败。"))
                raise ScriptError(f"{error_type}: {detail}")
            await _terminate(process)
            raise ScriptError("脚本进程返回了未知协议消息。")

        stderr = b""
        if process.stderr is not None:
            stderr = await process.stderr.read(4096)
        await process.wait()
        detail = stderr.decode(errors="replace").strip()
        raise ScriptError(detail or "脚本进程意外退出。")

    async def _handle_call(
        self,
        message: dict[str, Any],
        context: CommandContext,
    ) -> dict[str, Any]:
        request_id = message.get("id")
        method = str(message.get("method", ""))
        args = message.get("args") or {}
        try:
            if method == "store.get":
                result = await context.store.get(
                    str(args["key"]),
                    args.get("default"),
                )
            elif method == "store.set":
                await context.store.set(str(args["key"]), args.get("value"))
                result = None
            elif method == "store.delete":
                result = await context.store.delete(str(args["key"]))
            elif method == "store.list":
                result = dict(await context.store.list())
            elif method == "reply":
                await context.reply(
                    args.get("payload"),
                    _reply_target(args.get("target")),
                )
                result = None
            elif method == "run":
                result = await context.run(str(args["command_text"]))
            elif method == "service.call":
                result = await context.api.call(
                    str(args["service"]),
                    str(args["service_method"]),
                    **dict(args.get("kwargs") or {}),
                )
            else:
                raise ScriptError(f"不支持的框架 API：{method}")
            return {"type": "response", "id": request_id, "ok": True, "result": result}
        except Exception as error:
            return {
                "type": "response",
                "id": request_id,
                "ok": False,
                "error": str(error),
            }


async def _resolve_source(source: str | SourceProvider) -> str:
    if not callable(source):
        return source
    result = source()
    if inspect.isawaitable(result):
        result = await result
    if not isinstance(result, str):
        raise ScriptError("脚本提供器必须返回字符串。")
    return result


def _serialize_context(context: CommandContext) -> dict[str, Any]:
    event = context.event
    payload = {
        "event": {
            "kind": _enum_value(event.kind),
            "text": event.text,
            "bot_id": event.bot_id,
            "actor_id": event.actor_id,
            "chat_id": event.chat_id,
            "chat_kind": (
                _enum_value(event.chat_kind)
                if event.chat_kind is not None
                else None
            ),
            "group_id": event.group_id,
            "target_group_id": event.target_group_id,
            "bot_mentioned": event.bot_mentioned,
            "replying_to_bot": event.replying_to_bot,
            "data": dict(event.data),
        },
        "captures": dict(context.captures),
        "actor_role": context.actor_role,
        "bot_role": context.bot_role,
        "command": context.command.name,
        "call_stack": context.call_stack,
    }
    try:
        json.dumps(payload, ensure_ascii=False)
    except TypeError as error:
        raise ScriptError("事件上下文包含不可传递给脚本的数据。") from error
    return payload


def _enum_value(value: Any) -> Any:
    return getattr(value, "value", value)


def _reply_target(value: Any) -> ReplyTarget | None:
    if value is None:
        return None
    if not isinstance(value, dict) or "kind" not in value:
        raise ScriptError("reply target 格式无效。")
    return ReplyTarget(str(value["kind"]), value.get("target_id"))


async def _terminate(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    process.terminate()
    try:
        await asyncio.wait_for(process.wait(), timeout=1)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
