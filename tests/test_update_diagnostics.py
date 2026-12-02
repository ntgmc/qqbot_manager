from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import nonebot


nonebot.init(driver="~none", management_group_id=1000, owner_user_id=2000, managed_group_ids={2101})
nonebot.require("plugins.bot_core")

from plugins.manager_suite import management
from plugins.bot_core.interaction import PlatformFailure
from plugins.bot_core.update_diagnostics import UPDATE_LOG_MAX_BYTES, UPDATE_LOG_MAX_FILES, UpdateDiagnostics


class UpdateDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log_directory = self.root / "update_logs"
        self.processes = []
        self.spawn = asyncio.create_subprocess_exec
        self.enterContext(patch.object(management, "REPOSITORY_ROOT", self.root))
        self.enterContext(patch.object(management.plugin_config, "message_database_path", self.root / "store.sqlite3"))
        self.enterContext(patch.object(management.plugin_config, "web_admin_public_url", ""))
        self.enterContext(patch.object(management, "plugin_update_lock", asyncio.Lock()))
        self.enterContext(patch.object(management, "restart_plugin_task", None))
        self.addAsyncCleanup(self.stop_processes)

    async def stop_processes(self):
        for process in self.processes:
            if os.name == "posix":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            elif process.returncode is None:
                process.kill()
            await process.communicate()

    async def track_spawn(self, *args, **kwargs):
        process = await self.spawn(*args, **kwargs)
        self.processes.append(process)
        return process

    def records(self):
        logs = list(self.log_directory.glob("*.jsonl"))
        self.assertEqual(len(logs), 1)
        return [json.loads(line) for line in logs[0].read_text(encoding="utf-8").splitlines()]

    def assert_feedback_private(self, message):
        self.assertRegex(message, r"update_logs/[0-9A-F]{12}\.jsonl")
        self.assertNotIn(str(self.log_directory), message)

    async def test_missing_command_is_logged_and_returns_only_location(self):
        with self.assertRaises(PlatformFailure) as caught:
            await management._run_plugin_update_step(
                str(self.root / "missing-command"), label="Git 拉取", timeout_seconds=2,
            )
        self.assert_feedback_private(str(caught.exception))
        self.assertNotIn("missing-command", str(caught.exception))
        records = self.records()
        self.assertEqual(records[0]["plugin_versions"], management.PLUGIN_VERSIONS)
        result = next(record for record in records if record["event"] == "step_finished")
        self.assertEqual((result["status"], result["exit_code"]), ("spawn_error", None))
        self.assertIn("FileNotFoundError", result["error"])
        self.assertEqual(records[-1]["status"], "failed")

    async def test_nonzero_exit_captures_both_streams_and_redacts_credentials(self):
        secret = "configured-super-secret-value"
        script = """
import os, sys
print('dependency resolution failed', flush=True)
print(os.environ['UPDATE_TEST_TOKEN'], flush=True)
print('remote https://user:remote-password@example.com/repo', flush=True)
print('Authorization: Bearer request-bearer-secret', flush=True)
print('{"api_key": "json-api-secret"}', flush=True)
print('\\x1b[31mPASSWORD\\x1b[0m=terminal-password', flush=True)
print('-----BEGIN PRIVATE KEY-----\\nprivate-key-material\\n-----END PRIVATE KEY-----', flush=True)
print('package conflict on stderr', file=sys.stderr, flush=True)
sys.exit(23)
"""
        with (
            patch.dict(os.environ, {"UPDATE_TEST_TOKEN": secret}),
            patch.object(asyncio, "create_subprocess_exec", side_effect=self.track_spawn),
            self.assertRaises(PlatformFailure) as caught,
        ):
            await management._run_plugin_update_step(sys.executable, "-c", script, label="依赖同步", timeout_seconds=3)
        self.assert_feedback_private(str(caught.exception))
        records = self.records()
        result = next(record for record in records if record["event"] == "step_finished")
        self.assertEqual((result["status"], result["exit_code"]), ("nonzero_exit", 23))
        self.assertIn("dependency resolution failed", result["output"])
        self.assertIn("package conflict on stderr", result["output"])
        text = json.dumps(records)
        for credential in (secret, "remote-password", "request-bearer-secret", "json-api-secret", "terminal-password", "private-key-material"):
            self.assertNotIn(credential, text)
            self.assertNotIn(credential, str(caught.exception))
        self.assertNotIn("package conflict", str(caught.exception))
        self.assertEqual(self.processes[0].returncode, 23)

    async def test_configured_credentials_are_redacted_before_exception_truncation(self):
        secret = "LONG_CONFIGURED_CREDENTIAL_" + "x" * 4000
        with (
            patch.dict(os.environ, {"UPDATE_TEST_TOKEN": secret}),
            patch.object(asyncio, "create_subprocess_exec", AsyncMock(side_effect=OSError(secret))),
            self.assertRaises(PlatformFailure),
        ):
            await management._run_plugin_update_step("git", label="Git 拉取", timeout_seconds=1)
        self.assertNotIn("LONG_CONFIGURED_CREDENTIAL_", json.dumps(self.records()))
        diagnostics = UpdateDiagnostics(self.log_directory, "012345ABCDEF", settings={"auth": {"api_key": "xyZ", "client_secret": "nested-secret"}})
        self.assertNotIn("xyZ", diagnostics.redact("value xyZ"))
        self.assertNotIn("nested-secret", diagnostics.redact("value nested-secret"))

    async def test_partial_update_preserves_pre_update_revision_and_stage_results(self):
        revision = "1234567890abcdef" * 2 + "12345678"

        async def simulate(*command, **kwargs):
            if command[:2] == ("git", "rev-parse"):
                script = f"print({revision!r})"
            elif command[:2] == ("git", "pull"):
                script = "print('code changed successfully')"
            elif command[:2] == ("uv", "sync"):
                script = "import sys; print('resolver conflict', file=sys.stderr); sys.exit(19)"
            else:
                self.fail(f"unexpected command: {command}")
            return await self.track_spawn(sys.executable, "-c", script, **kwargs)

        with (
            patch.object(asyncio, "create_subprocess_exec", side_effect=simulate),
            patch.object(management, "_schedule_plugin_restart") as restart,
            self.assertRaises(PlatformFailure) as caught,
        ):
            await management.handle_update_plugin(SimpleNamespace(), SimpleNamespace(), SimpleNamespace())
        self.assert_feedback_private(str(caught.exception))
        self.assertNotIn("resolver conflict", str(caught.exception))
        restart.assert_not_called()
        records = self.records()
        self.assertEqual(records[0]["collection_version"], management.COLLECTION_VERSION)
        self.assertEqual(next(record for record in records if record["event"] == "before_revision")["revision"], revision)
        stages = [record for record in records if record["event"] == "step_finished"]
        self.assertEqual([(row["step"], row["exit_code"]) for row in stages], [("更新前提交", 0), ("Git 拉取", 0), ("依赖同步", 19)])
        self.assertFalse(management.plugin_update_lock.locked())

    async def test_output_and_file_size_stay_bounded_without_losing_final_status(self):
        diagnostics = UpdateDiagnostics(self.log_directory, "012345ABCDEF", settings={})
        diagnostics.open(collection_version="before", plugin_versions={"manager_suite": "before"})
        self.addCleanup(diagnostics.close)
        script = "import sys; sys.stdout.write('build line\\n' * 200000); print('LAST DIAGNOSTIC')"
        for index in range(9):
            await diagnostics.run(sys.executable, "-c", script, cwd=self.root, label=f"build {index}", timeout_seconds=3)
        diagnostics.record("update_finished", status="failed")
        self.assertLessEqual(diagnostics.path.stat().st_size, UPDATE_LOG_MAX_BYTES)
        records = self.records()
        stages = [row for row in records if row["event"] == "step_finished"]
        self.assertEqual(len(stages), 9)
        self.assertTrue(all(row["output_truncated"] for row in stages))
        self.assertIn("LAST DIAGNOSTIC", stages[0]["output"])
        self.assertEqual(records[-1]["status"], "failed")

    async def test_private_permissions_and_rotation_only_touch_operation_logs(self):
        self.log_directory.mkdir(mode=0o755)
        (self.log_directory / "keep.txt").write_text("keep", encoding="utf-8")
        outside = self.root / "outside"
        outside.write_text("keep", encoding="utf-8")
        link = self.log_directory / "FFFFFFFFFFFF.jsonl"
        link.symlink_to(outside)
        for index in range(UPDATE_LOG_MAX_FILES + 3):
            diagnostics = UpdateDiagnostics(self.log_directory, f"{index:012X}", settings={})
            try:
                diagnostics.open(collection_version="before")
            finally:
                diagnostics.close()
        files = [entry for entry in self.log_directory.glob("*.jsonl") if not entry.is_symlink()]
        self.assertEqual(len(files), UPDATE_LOG_MAX_FILES)
        if os.name == "posix":
            self.assertEqual(self.log_directory.stat().st_mode & 0o777, 0o700)
            self.assertTrue(all((entry.stat().st_mode & 0o777) == 0o600 for entry in files))
        self.assertEqual((self.log_directory / "keep.txt").read_text(), "keep")
        self.assertTrue(link.is_symlink())
        self.assertEqual(outside.read_text(), "keep")

    async def test_symlink_log_root_is_rejected_before_running_a_command(self):
        outside = self.root / "outside"
        outside.mkdir()
        self.log_directory.symlink_to(outside, target_is_directory=True)
        with patch.object(asyncio, "create_subprocess_exec", AsyncMock()) as spawn, self.assertRaises(PlatformFailure) as caught:
            await management._run_plugin_update_step("git", label="Git 拉取", timeout_seconds=1)
        self.assert_feedback_private(str(caught.exception))
        spawn.assert_not_awaited()
        self.assertEqual(list(outside.iterdir()), [])

    async def test_unwritable_log_stops_update_and_never_exposes_exception(self):
        with (
            patch.object(UpdateDiagnostics, "open", side_effect=OSError("credential=must-not-leak")),
            patch.object(asyncio, "create_subprocess_exec", AsyncMock()) as spawn,
            self.assertRaises(PlatformFailure) as caught,
        ):
            await management.handle_update_plugin(SimpleNamespace(), SimpleNamespace(), SimpleNamespace())
        spawn.assert_not_awaited()
        self.assert_feedback_private(str(caught.exception))
        self.assertNotIn("must-not-leak", str(caught.exception))
        self.assertFalse(management.plugin_update_lock.locked())

    async def test_log_close_error_does_not_replace_private_failure_feedback(self):
        close = UpdateDiagnostics.close

        def close_with_error(diagnostics):
            close(diagnostics)
            raise OSError("credential=must-not-leak")

        with patch.object(UpdateDiagnostics, "close", close_with_error), self.assertRaises(PlatformFailure) as caught:
            await management._run_plugin_update_step(str(self.root / "missing"), label="Git 拉取", timeout_seconds=1)
        self.assert_feedback_private(str(caught.exception))
        self.assertNotIn("must-not-leak", str(caught.exception))
        self.assertEqual(self.records()[-1]["status"], "failed")

    @unittest.skipUnless(os.name == "posix", "process group cleanup requires POSIX")
    async def test_timeout_kills_child_tree_and_reaps_the_direct_child(self):
        script = """
import subprocess, sys, time
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
print('CHILD_PID=' + str(child.pid), flush=True)
time.sleep(30)
"""
        with patch.object(asyncio, "create_subprocess_exec", side_effect=self.track_spawn), self.assertRaises(PlatformFailure) as caught:
            await management._run_plugin_update_step(sys.executable, "-c", script, label="前端构建", timeout_seconds=0.5)
        self.assert_feedback_private(str(caught.exception))
        process = self.processes[0]
        self.assertEqual(process.returncode, -signal.SIGKILL)
        with self.assertRaises(ChildProcessError):
            os.waitpid(process.pid, os.WNOHANG)
        result = next(row for row in self.records() if row["event"] == "step_finished")
        self.assertEqual((result["status"], result["exit_code"]), ("timeout", -signal.SIGKILL))
        child_pid = int(result["output"].split("CHILD_PID=")[1].splitlines()[0])
        child_stat = Path(f"/proc/{child_pid}/stat")
        if child_stat.exists():
            self.assertEqual(child_stat.read_text().split()[2], "Z")

    @unittest.skipUnless(os.name == "posix", "process group cleanup requires POSIX")
    async def test_timeout_also_covers_descendant_holding_output_after_parent_exit(self):
        script = "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); print('parent exited', flush=True)"
        with patch.object(asyncio, "create_subprocess_exec", side_effect=self.track_spawn), self.assertRaises(PlatformFailure):
            await management._run_plugin_update_step(sys.executable, "-c", script, label="前端构建", timeout_seconds=0.5)
        self.assertEqual(self.processes[0].returncode, 0)
        result = next(row for row in self.records() if row["event"] == "step_finished")
        self.assertEqual(result["status"], "timeout")
        self.assertIn("parent exited", result["output"])

    async def test_cancellation_while_running_keeps_partial_output_and_reaps_child(self):
        marker = self.root / "ready"
        script = f"import time; from pathlib import Path; print('partial build diagnostic', flush=True); Path({str(marker)!r}).touch(); time.sleep(30)"

        async def ready():
            while not marker.exists():
                await asyncio.sleep(0.01)

        with patch.object(asyncio, "create_subprocess_exec", side_effect=self.track_spawn):
            task = asyncio.create_task(management._run_plugin_update_step(
                sys.executable, "-c", script, label="前端构建", timeout_seconds=5,
            ))
            try:
                await asyncio.wait_for(ready(), timeout=3)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=3)
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        self.assertIsNotNone(self.processes[0].returncode)
        result = next(row for row in self.records() if row["event"] == "step_finished")
        self.assertEqual(result["status"], "cancelled")
        self.assertIn("partial build diagnostic", result["output"])

    async def test_repeated_cancellation_during_spawn_still_reaps_a_busy_child(self):
        spawned = asyncio.Event()
        release = asyncio.Event()

        async def delayed_spawn(*args, **kwargs):
            process = await self.track_spawn(*args, **kwargs)
            spawned.set()
            await release.wait()
            return process

        with patch.object(asyncio, "create_subprocess_exec", side_effect=delayed_spawn):
            task = asyncio.create_task(management._run_plugin_update_step(
                sys.executable, "-c", "import sys, time; print('busy child', flush=True); sys.stdout.write('x' * 1000000); sys.stdout.flush(); time.sleep(30)",
                label="前端构建", timeout_seconds=5,
            ))
            try:
                await asyncio.wait_for(spawned.wait(), timeout=3)
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=3)
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        self.assertIsNotNone(self.processes[0].returncode)
        records = self.records()
        self.assertEqual(next(row for row in records if row["event"] == "step_finished")["status"], "cancelled")
        self.assertEqual(records[-1]["status"], "cancelled")

    async def test_restart_completion_without_version_changes_only_sends_operation_and_location(self):
        marker = self.root / "restart.json"
        marker.write_text(json.dumps({
            "action": "update", "pid": os.getpid() - 1, "operation_id": "012345ABCDEF",
            "diagnostic_path": str(self.log_directory / "012345ABCDEF.jsonl"),
            "previous_versions": dict(management.PLUGIN_VERSIONS),
        }), encoding="utf-8")
        with (
            patch.object(management, "RESTART_NOTIFICATION_PATH", marker),
            patch.object(management, "send_owner_alert", AsyncMock()) as alert,
        ):
            await management.notify_plugin_restart_completed(SimpleNamespace())
        self.assert_feedback_private(alert.await_args.args[1])
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
