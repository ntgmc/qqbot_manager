from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import time
from pathlib import Path
from typing import Any


UPDATE_LOG_MAX_BYTES = 256 * 1024
UPDATE_LOG_MAX_FILES = 10
UPDATE_OUTPUT_TAIL_BYTES = 32 * 1024
LOG_NAME = re.compile(r"[0-9A-F]{12}\.jsonl")
SECRET_NAME = re.compile(r"token|password|passwd|secret|credential|api.?key|authorization|cookie|private.?key", re.I)
SECRET_LINE = re.compile(
    r"(?im)^.*(?:authorization|cookie|[\w.-]*(?:token|password|passwd|secret|credential|api[_-]?key|private[_-]?key|signature)[\w.-]*)[\"']?\s*[:=].*$"
)
URL_CREDENTIALS = re.compile(r"(?i)([a-z][a-z0-9+.-]*://)[^/\s]+@")
PRIVATE_KEY = re.compile(
    r"-----BEGIN [^-\r\n]*PRIVATE KEY-----.*?(?:-----END [^-\r\n]*PRIVATE KEY-----|\Z)", re.S,
)


class UpdateDiagnostics:
    """Private, bounded per-operation logs; raw command output never reaches disk."""

    def __init__(self, directory: Path, operation_id: str, *, settings: dict[str, Any]) -> None:
        self.operation_id = operation_id
        self.path = directory.absolute() / f"{operation_id}.jsonl"
        self._file = None
        self._size = 0
        self._secrets: set[str] = set()
        pending = [{**os.environ, **settings}]
        while pending:
            for name, value in pending.pop().items():
                if SECRET_NAME.search(name):
                    self._add_secret(value)
                elif isinstance(value, dict):
                    pending.append(value)

    def _add_secret(self, value: Any) -> None:
        if hasattr(value, "get_secret_value"):
            value = value.get_secret_value()
        if isinstance(value, str):
            self._secrets.update(part for part in (value, *value.splitlines()) if part)
        elif isinstance(value, (list, tuple, set, frozenset)):
            for item in value:
                self._add_secret(item)
        elif isinstance(value, dict):
            for item in value.values():
                self._add_secret(item)

    def redact(self, text: str) -> str:
        text = re.sub(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))", "", text)
        text = PRIVATE_KEY.sub("[REDACTED PRIVATE KEY]", text)
        # A retained tail can start inside a PEM block.
        text = re.sub(
            r"(?m)^(?:[A-Za-z0-9+/=]+\r?\n)+-----END [^-\r\n]*PRIVATE KEY-----",
            "[REDACTED PRIVATE KEY]", text,
        )
        for secret in sorted(self._secrets, key=len, reverse=True):
            text = text.replace(secret, "[REDACTED]")
        text = URL_CREDENTIALS.sub(r"\1[REDACTED]@", text)
        text = SECRET_LINE.sub("[REDACTED CREDENTIAL LINE]", text)
        text = re.sub(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/-]+=*", r"\1 [REDACTED]", text)
        return "".join(char for char in text if char in "\n\t" or ord(char) >= 32)

    def open(self, **before: Any) -> None:
        directory = self.path.parent
        if directory.is_symlink():
            raise OSError("更新日志目录不能是符号链接")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
        descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        self._file = os.fdopen(descriptor, "w", encoding="utf-8")
        self.record("before_update", operation_id=self.operation_id, **before)
        logs = sorted(
            (entry for entry in directory.iterdir()
             if LOG_NAME.fullmatch(entry.name) and not entry.is_symlink() and entry.is_file() and entry != self.path),
            key=lambda entry: (entry.stat().st_mtime_ns, entry.name), reverse=True,
        )
        for entry in logs[UPDATE_LOG_MAX_FILES - 1:]:
            entry.unlink()

    def record(self, event: str, *, output: str | None = None, output_truncated: bool = False, **fields: Any) -> None:
        if self._file is None:
            raise OSError("更新日志未打开")
        record = {"time": int(time.time()), "event": event, **fields}
        # Redact strings before JSON escaping, including exception details and paths.
        record = {key: self.redact(value) if isinstance(value, str) else value for key, value in record.items()}
        if output is not None:
            output = self.redact(output)
            # Reserve room for later step results and the final operation status.
            budget = max(0, UPDATE_LOG_MAX_BYTES - self._size - 32 * 1024)
            while output and len(json.dumps(output, ensure_ascii=False).encode("utf-8")) > budget:
                output = output[len(output) // 2 + 1:]
                output_truncated = True
            record.update(output=output, output_truncated=output_truncated)
        data = json.dumps(record, ensure_ascii=False) + "\n"
        size = len(data.encode("utf-8"))
        if self._size + size > UPDATE_LOG_MAX_BYTES:
            raise OSError("更新日志达到大小上限")
        self._file.write(data)
        self._file.flush()
        self._size += size

    def close(self) -> None:
        if self._file is not None:
            self._file.close()

    async def run(self, *command: str, cwd: Path, label: str, timeout_seconds: float) -> str:
        self.record("step_started", step=label, executable=Path(command[0]).name, timeout_seconds=timeout_seconds)
        process = None
        output = bytearray()
        truncated = False
        collected = None
        spawn = asyncio.ensure_future(asyncio.create_subprocess_exec(
            *command, cwd=cwd, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            start_new_session=os.name == "posix",
        ))

        async def drain() -> None:
            nonlocal truncated
            while chunk := await process.stdout.read(4096):
                output.extend(chunk)
                if len(output) > UPDATE_OUTPUT_TAIL_BYTES:
                    del output[:-UPDATE_OUTPUT_TAIL_BYTES]
                    truncated = True

        async def stop() -> None:
            nonlocal process, collected
            if process is None:
                try:
                    process = await spawn
                except Exception:
                    return
            if collected is None:
                collected = asyncio.gather(process.wait(), drain())
            try:
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGKILL)
                elif process.returncode is None:
                    process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
            if collected is not None:
                await asyncio.gather(collected, return_exceptions=True)

        status = "failed"
        detail = ""
        returncode = None
        failure = None
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        try:
            # Shield spawning as cancellation may arrive after the child was created.
            process = await asyncio.wait_for(asyncio.shield(spawn), timeout=timeout_seconds)
            collected = asyncio.gather(process.wait(), drain())
            returncode, _ = await asyncio.wait_for(
                asyncio.shield(collected), timeout=max(0, deadline - asyncio.get_running_loop().time()),
            )
            status = "success" if returncode == 0 else "nonzero_exit"
            if returncode != 0:
                raise RuntimeError(f"{label}失败（退出码 {returncode}）")
        except BaseException as error:
            failure = error
            if isinstance(error, asyncio.CancelledError):
                status = "cancelled"
            elif isinstance(error, asyncio.TimeoutError):
                status = "timeout"
            elif returncode is None:
                status = "spawn_error" if process is None else "execution_error"
            detail = self.redact(f"{type(error).__name__}: {error}")[:2000]
            # Repeated cancellation must not interrupt killing/reaping the process tree.
            cleanup = asyncio.ensure_future(stop())
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    continue
            cleanup.result()
            raise
        finally:
            if truncated:
                # Do not retain a credential fragment whose prefix was discarded.
                first_line = output.find(b"\n")
                output = output[first_line + 1:] if first_line >= 0 else bytearray()
            text = output.decode("utf-8", errors="replace")
            try:
                self.record(
                    "step_finished", step=label, status=status,
                    exit_code=getattr(process, "returncode", returncode) if process is not None else None,
                    error=detail, output=text, output_truncated=truncated,
                )
            except OSError:
                if failure is None:
                    raise
        return text.strip()
