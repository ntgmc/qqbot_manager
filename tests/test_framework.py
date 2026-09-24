from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from framework import (
    ChatKind,
    CommandContext,
    CommandDefinition,
    CommandRegistry,
    ConcurrencyMode,
    DispatchStatus,
    Dispatcher,
    EventBus,
    FrameworkAPI,
    InMemoryRateLimiter,
    SQLiteRateLimiter,
    RateLimitPolicy,
    RateWindow,
    ReplyTarget,
    Role,
    ScriptError,
    ScriptLimits,
    ScriptRunner,
    ServiceRegistry,
    StandardEvent,
)


def message(
    text: str,
    *,
    actor_id: int = 10,
    chat_id: int = 20,
    group_id: int | None = 20,
    mentioned: bool = True,
    replying: bool = False,
) -> StandardEvent:
    return StandardEvent(
        kind="message",
        text=text,
        bot_id=1,
        actor_id=actor_id,
        chat_id=chat_id,
        chat_kind=ChatKind.GROUP if group_id is not None else ChatKind.PRIVATE,
        group_id=group_id,
        bot_mentioned=mentioned,
        replying_to_bot=replying,
    )


class FrameworkTests(unittest.IsolatedAsyncioTestCase):
    async def test_script_runner_executes_and_uses_framework_api(self) -> None:
        source = """
async def run(ctx):
    await ctx.store.set('answer', ctx.captures['value'])
    await ctx.reply('脚本回复')
    return await ctx.store.get('answer')
"""
        registry = CommandRegistry()
        runner = ScriptRunner()
        registry.register(
            CommandDefinition(
                "script",
                r"脚本 (?P<value>\d+)",
                runner.handler(source),
                order=1,
            )
        )
        outcome = await Dispatcher(registry).dispatch(message("脚本 42"))

        self.assertEqual(outcome.status, DispatchStatus.EXECUTED)
        self.assertEqual(outcome.result, "42")
        self.assertEqual([reply.payload for reply in outcome.replies], ["脚本回复"])

    async def test_script_runner_reports_syntax_errors_before_starting_process(self) -> None:
        runner = ScriptRunner()
        with self.assertRaises(ScriptError):
            await runner.execute("async def run(ctx)\n    pass", _context_for_test())

    async def test_script_runner_enforces_timeout(self) -> None:
        source = """
import asyncio
async def run(ctx):
    await asyncio.sleep(1)
"""
        runner = ScriptRunner(
            limits=ScriptLimits(timeout_seconds=0.05)
        )
        with self.assertRaises(ScriptError):
            await runner.execute(source, _context_for_test())

    async def test_script_runner_calls_registered_service_through_api(self) -> None:
        class Greeter:
            async def greet(self, name: str) -> str:
                return f"你好，{name}"

        source = """
async def run(ctx):
    return await ctx.api.call('greeter', 'greet', name=ctx.captures['name'])
"""
        services = ServiceRegistry()
        services.register("greeter", Greeter())
        runner = ScriptRunner()
        registry = CommandRegistry()
        registry.register(
            CommandDefinition(
                "service-script",
                r"问候 (?P<name>.+)",
                runner.handler(source),
                order=1,
            )
        )
        outcome = await Dispatcher(registry, services=services).dispatch(
            message("问候 小明")
        )

        self.assertEqual(outcome.result, "你好，小明")

    async def test_event_bus_adapts_platform_events(self) -> None:
        class PlatformMessage:
            def __init__(self, text: str) -> None:
                self.text = text

        async def handler(_ctx: object) -> str:
            return "适配成功"

        registry = CommandRegistry()
        registry.register(
            CommandDefinition("adapted", "测试", handler, order=1, regex=False)
        )
        bus = EventBus(Dispatcher(registry))
        bus.register_adapter(
            PlatformMessage,
            lambda raw: message(raw.text),
        )

        outcome = await bus.publish(PlatformMessage("测试"))

        self.assertEqual(outcome.status, DispatchStatus.EXECUTED)
        self.assertEqual(outcome.replies[0].payload, "适配成功")

    async def test_context_exposes_namespaced_store(self) -> None:
        async def handler(ctx: object) -> str:
            await ctx.store.set("count", 1)
            return str(await ctx.store.get("count"))

        registry = CommandRegistry()
        registry.register(
            CommandDefinition("state", "状态", handler, order=1, regex=False)
        )
        outcome = await Dispatcher(registry).dispatch(message("状态"))

        self.assertEqual(outcome.result, "1")

    async def test_sqlite_rate_limit_survives_a_new_limiter(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "framework.sqlite3"
            policy = RateLimitPolicy(windows=(RateWindow(1, 60),))
            first = SQLiteRateLimiter(path)
            self.assertTrue(await first.acquire("command", "same", policy))
            await first.close()

            second = SQLiteRateLimiter(path)
            try:
                self.assertFalse(await second.acquire("command", "same", policy))
            finally:
                await second.close()
    async def test_matches_in_order_and_blocks_after_first_match(self) -> None:
        calls: list[str] = []

        async def first(_ctx: object) -> str:
            calls.append("first")
            return "ok"

        async def second(_ctx: object) -> str:
            calls.append("second")
            return "wrong"

        registry = CommandRegistry()
        registry.register(CommandDefinition("first", r"状态.*", first, order=1))
        registry.register(CommandDefinition("second", r"状态", second, order=2))
        outcome = await Dispatcher(registry).dispatch(message("状态123"))

        self.assertEqual(outcome.status, DispatchStatus.EXECUTED)
        self.assertEqual(calls, ["first"])

    async def test_permission_failure_intercepts_without_running_handler(self) -> None:
        called = False

        async def handler(_ctx: object) -> None:
            nonlocal called
            called = True

        registry = CommandRegistry()
        registry.register(
            CommandDefinition(
                "admin",
                "管理",
                handler,
                order=1,
                regex=False,
                minimum_role=Role.ADMIN,
                intercept="需要管理员权限。",
            )
        )
        outcome = await Dispatcher(registry).dispatch(
            message("管理"),
            actor_role=Role.MEMBER,
        )

        self.assertEqual(outcome.status, DispatchStatus.INTERCEPTED)
        self.assertEqual(outcome.replies[0].payload, "需要管理员权限。")
        self.assertFalse(called)

    async def test_regex_captures_and_default_reply_target(self) -> None:
        async def handler(ctx: object) -> str:
            return f"用户 {ctx.captures['user_id']}"

        registry = CommandRegistry()
        registry.register(
            CommandDefinition(
                "lookup",
                r"查询 (?P<user_id>\d+)",
                handler,
                order=1,
                default_reply_target=ReplyTarget.current_group(),
            )
        )
        outcome = await Dispatcher(registry).dispatch(message("查询 123"))

        self.assertEqual(outcome.status, DispatchStatus.EXECUTED)
        self.assertEqual(outcome.result, "用户 123")
        self.assertEqual(outcome.replies[0].target.target_id, 20)

    async def test_custom_check_can_return_dynamic_intercept_message(self) -> None:
        async def check(_ctx: object) -> str:
            return "当前群尚未启用。"

        async def handler(_ctx: object) -> None:
            raise AssertionError("must not run")

        registry = CommandRegistry()
        registry.register(
            CommandDefinition(
                "feature",
                "功能",
                handler,
                order=1,
                regex=False,
                check=check,
            )
        )
        outcome = await Dispatcher(registry).dispatch(message("功能"))

        self.assertEqual(outcome.status, DispatchStatus.INTERCEPTED)
        self.assertEqual(outcome.replies[0].payload, "当前群尚未启用。")

    async def test_rolling_windows_and_custom_key(self) -> None:
        current = 100.0

        def clock() -> float:
            return current

        calls = 0

        async def handler(_ctx: object) -> None:
            nonlocal calls
            calls += 1

        registry = CommandRegistry()
        registry.register(
            CommandDefinition(
                "limited",
                "限频",
                handler,
                order=1,
                regex=False,
                rate_limit=RateLimitPolicy(
                    windows=(RateWindow(max_calls=2, seconds=60),),
                    key=lambda ctx: f"actor:{ctx.actor_id}",
                ),
            )
        )
        dispatcher = Dispatcher(
            registry,
            limiter=InMemoryRateLimiter(clock),
        )
        self.assertEqual(
            (await dispatcher.dispatch(message("限频"))).status,
            DispatchStatus.EXECUTED,
        )
        current += 1
        self.assertEqual(
            (await dispatcher.dispatch(message("限频"))).status,
            DispatchStatus.EXECUTED,
        )
        current += 1
        self.assertEqual(
            (await dispatcher.dispatch(message("限频"))).status,
            DispatchStatus.INTERCEPTED,
        )
        self.assertEqual(calls, 2)

    async def test_nested_run_rechecks_permissions_and_detects_cycles(self) -> None:
        async def inner(ctx: object) -> str:
            return f"inner:{ctx.event.text}"

        async def outer(ctx: object) -> str:
            return await ctx.run("内部")

        registry = CommandRegistry()
        registry.register(
            CommandDefinition(
                "outer",
                "外部",
                outer,
                order=1,
                regex=False,
            )
        )
        registry.register(
            CommandDefinition(
                "inner",
                "内部",
                inner,
                order=2,
                regex=False,
                minimum_role=Role.ADMIN,
            )
        )
        outcome = await Dispatcher(registry).dispatch(
            message("外部"),
            actor_role=Role.MEMBER,
        )

        self.assertEqual(outcome.status, DispatchStatus.ERROR)
        self.assertEqual(outcome.replies[0].payload, "命令执行失败，请稍后重试。")

    async def test_nested_run_returns_inner_result_without_duplicate_reply(self) -> None:
        async def inner(_ctx: object) -> str:
            return "inner-result"

        async def outer(ctx: object) -> str:
            return await ctx.run("内部")

        registry = CommandRegistry()
        registry.register(
            CommandDefinition("outer", "外部", outer, order=1, regex=False)
        )
        registry.register(
            CommandDefinition("inner", "内部", inner, order=2, regex=False)
        )
        outcome = await Dispatcher(registry).dispatch(message("外部"))

        self.assertEqual(outcome.status, DispatchStatus.EXECUTED)
        self.assertEqual(outcome.result, "inner-result")
        self.assertEqual(len(outcome.replies), 1)
        self.assertEqual(outcome.replies[0].payload, "inner-result")

    async def test_drop_concurrency_rejects_an_active_execution(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def handler(_ctx: object) -> None:
            started.set()
            await release.wait()

        registry = CommandRegistry()
        registry.register(
            CommandDefinition(
                "slow",
                "慢",
                handler,
                order=1,
                regex=False,
                concurrency=ConcurrencyMode.DROP,
            )
        )
        dispatcher = Dispatcher(registry)
        first = asyncio.create_task(dispatcher.dispatch(message("慢")))
        await started.wait()
        second = await dispatcher.dispatch(message("慢"))
        release.set()
        await first

        self.assertEqual(second.status, DispatchStatus.INTERCEPTED)

    async def test_serial_concurrency_allows_configured_queue_size(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def handler(_ctx: object) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                await release.wait()

        registry = CommandRegistry()
        registry.register(
            CommandDefinition(
                "queued",
                "排队",
                handler,
                order=1,
                regex=False,
                concurrency=ConcurrencyMode.SERIAL,
                queue_limit=1,
            )
        )
        dispatcher = Dispatcher(registry)
        first = asyncio.create_task(dispatcher.dispatch(message("排队")))
        await started.wait()
        second = asyncio.create_task(dispatcher.dispatch(message("排队")))
        await asyncio.sleep(0)
        third = await dispatcher.dispatch(message("排队"))
        release.set()
        await asyncio.gather(first, second)

        self.assertEqual(third.status, DispatchStatus.INTERCEPTED)
        self.assertEqual(calls, 2)


def _context_for_test() -> CommandContext:
    registry = CommandRegistry()

    async def handler(_ctx: object) -> None:
        return None

    registry.register(CommandDefinition("test", "测试", handler, order=1))
    dispatcher = Dispatcher(registry)
    command = dispatcher.registry.get("test")
    assert command is not None
    return CommandContext(
        dispatcher,
        message("测试"),
        command,
        captures={},
        actor_role=Role.MEMBER.value,
        bot_role=Role.MEMBER.value,
        call_stack=(command.name,),
        api=FrameworkAPI(
            command.name,
            dispatcher.state_store,
            dispatcher.services,
        ),
    )
