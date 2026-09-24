from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import tempfile
import threading
import unittest
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import httpx
import nonebot
from nonebot.adapters.milky import MessageSegment
from nonebot.adapters.milky.event import GroupMessageEvent
from PIL import Image


nonebot.init(
    driver="~none",
    management_group_id=1_000,
    owner_user_id=2_000,
    super_admin_user_ids={2_001},
    managed_group_ids={2_101, 2_102},
)

from plugins.manager_suite.interaction import PermissionDenied
from plugins.operator_guess.catalog import (
    CatalogError,
    OperatorCatalog,
    normalize_answer,
)
from plugins.operator_guess.commands import (
    _handle_alias_command,
    _handle_member_start_command,
    _parse_alias_command,
    _parse_member_start_command,
    _recognized_command,
    _start_permission_error,
    guess_rule,
    handle_operator_guess,
)
from plugins.operator_guess.config import Config
from plugins.operator_guess.database import GuessDatabase
from plugins.operator_guess.game import (
    DISABLED_CHOICES,
    MODE_CHOICES,
    MODE_RATES,
    GameInput,
    GameSession,
    GuessGameService,
    PendingChoice,
)
from plugins.operator_guess.media import (
    AssetStore,
    ImageCropper,
    JigsawPortrait,
    MediaError,
    MediaNotFoundError,
    NightmarePortrait,
    PixelatedPortrait,
)
from plugins.operator_guess.models import (
    OperatorInfo,
    OperatorAlias,
    PlayerScore,
    PreparedQuestion,
    SeasonIdentity,
    SkillInfo,
)


def png_bytes(*, transparent: bool = False) -> bytes:
    output = io.BytesIO()
    color = (0, 0, 0, 0) if transparent else (220, 80, 40, 255)
    Image.new("RGBA", (100, 120), color).save(output, format="PNG")
    return output.getvalue()


def gradient_png_bytes(width: int = 128, height: int = 96) -> bytes:
    output = io.BytesIO()
    image = Image.new("RGBA", (width, height))
    image.putdata(
        [
            (
                x * 255 // max(1, width - 1),
                y * 255 // max(1, height - 1),
                (x + y) * 255 // max(1, width + height - 2),
                255,
            )
            for y in range(height)
            for x in range(width)
        ]
    )
    image.save(output, format="PNG")
    return output.getvalue()


def silhouette_png_bytes() -> bytes:
    output = io.BytesIO()
    image = Image.new("RGBA", (80, 80), (0, 0, 0, 0))
    patch = Image.new("RGBA", (40, 40))
    patch.putdata(
        [
            (x * 6, y * 6, (x + y) * 3, 255)
            for y in range(40)
            for x in range(40)
        ]
    )
    image.paste(patch, (20, 20))
    image.save(output, format="PNG")
    return output.getvalue()


def quadrant_png_bytes() -> bytes:
    output = io.BytesIO()
    image = Image.new("RGBA", (80, 80))
    image.paste((240, 20, 20, 255), (0, 0, 40, 40))
    image.paste((20, 240, 20, 255), (40, 0, 80, 40))
    image.paste((20, 20, 240, 255), (0, 40, 40, 80))
    image.paste((240, 240, 20, 255), (40, 40, 80, 80))
    image.save(output, format="PNG")
    return output.getvalue()


def operator(
    operator_id: str,
    name: str,
    *,
    portrait: bool = True,
    skill: bool = True,
) -> OperatorInfo:
    return OperatorInfo(
        operator_id=operator_id,
        name=name,
        rarity=6,
        profession="狙击",
        sub_profession="fastshot",
        portrait_urls=("https://example.com/portrait.png",) if portrait else (),
        skills=(
            SkillInfo("skill-1", "测试技能", "https://example.com/skill.png"),
        )
        if skill
        else (),
    )


class FakeCatalog:
    def __init__(self, operators: list[OperatorInfo]) -> None:
        self.operators = tuple(operators)
        self.source_operators = self.operators
        self.canonical_map = {
            normalize_answer(item.name): item for item in operators
        }
        self.operator_id_map = {item.operator_id: item for item in operators}
        self.answer_map = dict(self.canonical_map)
        self.custom_aliases: dict[str, OperatorAlias] = {}
        self.ready = True
        self.last_error = ""
        import random

        self.rng = random.Random(1)

    def resolve(self, text: str) -> OperatorInfo | None:
        answer = self.answer_map.get(normalize_answer(text))
        if answer is not None:
            return answer
        alias = self.custom_alias(text)
        return self.operator_id_map.get(alias.operator_id) if alias else None

    def operator_by_name(self, text: str) -> OperatorInfo | None:
        return self.canonical_map.get(normalize_answer(text))

    def builtin_alias_owner(self, text: str) -> OperatorInfo | None:
        return None

    def custom_alias(self, text: str) -> OperatorAlias | None:
        return self.custom_aliases.get(normalize_answer(text))

    @staticmethod
    def builtin_aliases_for(operator: OperatorInfo) -> tuple[str, ...]:
        return ()

    def custom_aliases_for(
        self,
        operator: OperatorInfo,
    ) -> tuple[str, ...]:
        return tuple(
            alias.alias
            for alias in self.custom_aliases.values()
            if alias.operator_id == operator.operator_id
        )

    def apply_custom_aliases(self, aliases: list[OperatorAlias]) -> None:
        self.custom_aliases = {alias.alias_key: alias for alias in aliases}

    def status_text(self) -> str:
        return "测试资源状态"


class ConfigTests(unittest.TestCase):
    def test_finish_min_cannot_exceed_question_count(self) -> None:
        with self.assertRaisesRegex(ValueError, "不能大于"):
            Config(operator_guess_questions=3, operator_guess_finish_min=4)

    def test_plugin_scope_is_not_environment_configurable(self) -> None:
        self.assertNotIn("operator_guess_enabled", Config.model_fields)
        self.assertNotIn("operator_guess_group_ids", Config.model_fields)

    def test_authenticated_http_proxy_is_masked_and_preserved(self) -> None:
        proxy = "http://proxy-user:proxy-password@127.0.0.1:3128"

        config = Config(operator_guess_http_proxy=proxy)

        self.assertIsNotNone(config.operator_guess_http_proxy)
        assert config.operator_guess_http_proxy is not None
        self.assertEqual(str(config.operator_guess_http_proxy), "**********")
        self.assertEqual(config.operator_guess_http_proxy.get_secret_value(), proxy)

    def test_non_http_proxy_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, r"HTTP\(S\) 代理地址"):
            Config(operator_guess_http_proxy="socks5://127.0.0.1:1080")

    def test_proxy_with_invalid_port_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, r"HTTP\(S\) 代理地址"):
            Config(operator_guess_http_proxy="http://127.0.0.1:not-a-port")


class CommandParsingTests(unittest.TestCase):
    def test_parameterized_command_accepts_spaced_and_compact_forms(self) -> None:
        self.assertEqual(_recognized_command("猜干员 立绘"), "猜干员 立绘")
        self.assertEqual(_recognized_command("猜干员立绘"), "猜干员立绘")
        self.assertEqual(_recognized_command("猜干员 困难"), "猜干员 困难")
        self.assertEqual(
            _recognized_command("猜干员困难立绘"),
            "猜干员困难立绘",
        )
        self.assertEqual(_recognized_command("猜干员 像素"), "猜干员 像素")
        self.assertEqual(
            _recognized_command("猜干员像素立绘"),
            "猜干员像素立绘",
        )
        self.assertEqual(
            _recognized_command("猜干员像素化立绘"),
            "猜干员像素化立绘",
        )
        self.assertEqual(_recognized_command("猜干员 噩梦"), "猜干员 噩梦")
        self.assertEqual(
            _recognized_command("猜干员噩梦立绘"),
            "猜干员噩梦立绘",
        )
        self.assertEqual(_recognized_command("猜干员 极难"), "猜干员 极难")
        self.assertEqual(
            _recognized_command("猜干员极难立绘"),
            "猜干员极难立绘",
        )

    def test_pixel_mode_entry_is_disabled_but_command_remains_recognized(
        self,
    ) -> None:
        self.assertNotIn("像素", MODE_CHOICES)
        self.assertNotIn("像素立绘", MODE_CHOICES)
        self.assertIn("像素", DISABLED_CHOICES)
        self.assertIn("像素立绘", DISABLED_CHOICES)

    def test_no_argument_commands_remain_exact(self) -> None:
        self.assertEqual(_recognized_command("猜干员排行"), "猜干员排行")
        self.assertIsNone(_recognized_command("猜干员排行榜"))
        self.assertIsNone(_recognized_command("猜干员立绘马上开始"))
        self.assertIsNone(_recognized_command("猜干员噩梦立绘马上开始"))
        self.assertIsNone(_recognized_command("猜干员极难立绘马上开始"))

    def test_alias_command_accepts_spaced_and_compact_forms(self) -> None:
        expected = ("添加", ("能天使", "苹果派", "红发天使"))
        self.assertEqual(
            _parse_alias_command("猜干员别名 添加 能天使 苹果派 红发天使"),
            expected,
        )
        self.assertEqual(
            _parse_alias_command("猜干员别名添加 能天使 苹果派 红发天使"),
            expected,
        )
        self.assertIsNone(_parse_alias_command("猜干员别名设置 能天使 苹果派"))

    def test_alias_command_rejects_ambiguous_longer_text(self) -> None:
        self.assertIsNone(_recognized_command("猜干员别名排行榜"))
        self.assertIsNone(_recognized_command("猜干员别名添加能天使 苹果派"))

    def test_member_start_command_accepts_spaced_and_compact_forms(self) -> None:
        self.assertTrue(_parse_member_start_command("猜干员成员开始 开启"))
        self.assertTrue(_parse_member_start_command("猜干员成员开始开启"))
        self.assertFalse(_parse_member_start_command("猜干员成员开始 关闭"))
        self.assertFalse(_parse_member_start_command("猜干员成员开始关闭"))
        self.assertEqual(
            _recognized_command("猜干员成员开始 开启"),
            "猜干员成员开始 开启",
        )

    def test_member_start_command_rejects_ambiguous_longer_text(self) -> None:
        self.assertIsNone(_parse_member_start_command("猜干员成员开始排行榜"))
        self.assertIsNone(_recognized_command("猜干员成员开始排行榜"))


class AliasCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_alias_view_does_not_require_admin(self) -> None:
        service = SimpleNamespace(
            operator_alias_text=lambda name: f"查看 {name}",
        )
        event = ActiveMessageRoutingTests.event("猜干员别名 查看 能天使")
        with patch(
            "plugins.operator_guess.commands.get_service",
            return_value=service,
        ), patch(
            "plugins.operator_guess.commands.permissions.require_role",
            AsyncMock(),
        ) as require_role:
            response = await _handle_alias_command(
                SimpleNamespace(),
                event,
                123,
                "猜干员别名 查看 能天使",
            )

        self.assertEqual(response, "查看 能天使")
        require_role.assert_not_awaited()

    async def test_alias_add_requires_admin(self) -> None:
        service = SimpleNamespace(add_operator_aliases=AsyncMock())
        event = ActiveMessageRoutingTests.event("猜干员别名 添加 能天使 苹果派")
        with patch(
            "plugins.operator_guess.commands.get_service",
            return_value=service,
        ), patch(
            "plugins.operator_guess.commands.permissions.require_role",
            AsyncMock(side_effect=PermissionDenied("此命令需要管理权限。")),
        ):
            response = await _handle_alias_command(
                SimpleNamespace(),
                event,
                123,
                "猜干员别名 添加 能天使 苹果派",
            )

        self.assertEqual(response, "此命令需要管理权限。")
        service.add_operator_aliases.assert_not_awaited()

    async def test_alias_add_uses_actor_and_group_permission(self) -> None:
        service = SimpleNamespace(
            add_operator_aliases=AsyncMock(return_value="已添加"),
        )
        event = ActiveMessageRoutingTests.event("猜干员别名添加 能天使 苹果派")
        with patch(
            "plugins.operator_guess.commands.get_service",
            return_value=service,
        ), patch(
            "plugins.operator_guess.commands.permissions.require_role",
            AsyncMock(return_value="admin"),
        ) as require_role:
            response = await _handle_alias_command(
                SimpleNamespace(),
                event,
                123,
                "猜干员别名添加 能天使 苹果派",
            )

        self.assertEqual(response, "已添加")
        require_role.assert_awaited_once_with(
            unittest.mock.ANY,
            user_id=789,
            minimum_role="admin",
            group_id=123,
        )
        service.add_operator_aliases.assert_awaited_once_with(
            "能天使",
            ("苹果派",),
            789,
        )


class MemberStartCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_admin_can_enable_member_start(self) -> None:
        service = SimpleNamespace(
            set_member_start_enabled=AsyncMock(return_value="已开启"),
        )
        event = ActiveMessageRoutingTests.event("猜干员成员开始开启")
        with patch(
            "plugins.operator_guess.commands.get_service",
            return_value=service,
        ), patch(
            "plugins.operator_guess.commands.permissions.require_role",
            AsyncMock(return_value="admin"),
        ):
            response = await _handle_member_start_command(
                SimpleNamespace(),
                event,
                123,
                "猜干员成员开始开启",
            )

        self.assertEqual(response, "已开启")
        service.set_member_start_enabled.assert_awaited_once_with(123, True)

    async def test_member_cannot_change_member_start_mode(self) -> None:
        service = SimpleNamespace(set_member_start_enabled=AsyncMock())
        event = ActiveMessageRoutingTests.event("猜干员成员开始 关闭")
        with patch(
            "plugins.operator_guess.commands.get_service",
            return_value=service,
        ), patch(
            "plugins.operator_guess.commands.permissions.require_role",
            AsyncMock(side_effect=PermissionDenied("需要管理权限")),
        ):
            response = await _handle_member_start_command(
                SimpleNamespace(),
                event,
                123,
                "猜干员成员开始 关闭",
            )

        self.assertEqual(response, "需要管理权限")
        service.set_member_start_enabled.assert_not_awaited()

    async def test_admin_start_bypasses_member_cooldown(self) -> None:
        service = SimpleNamespace(claim_member_start=AsyncMock())
        event = ActiveMessageRoutingTests.event("猜干员立绘")
        with patch(
            "plugins.operator_guess.commands.get_service",
            return_value=service,
        ), patch(
            "plugins.operator_guess.commands.permissions.require_role",
            AsyncMock(return_value="admin"),
        ):
            error = await _start_permission_error(SimpleNamespace(), event, 123)

        self.assertIsNone(error)
        service.claim_member_start.assert_not_awaited()

    async def test_member_start_uses_message_timestamp(self) -> None:
        service = SimpleNamespace(claim_member_start=AsyncMock(return_value=None))
        event = ActiveMessageRoutingTests.event("猜干员立绘")
        with patch(
            "plugins.operator_guess.commands.get_service",
            return_value=service,
        ), patch(
            "plugins.operator_guess.commands.permissions.require_role",
            AsyncMock(side_effect=PermissionDenied("需要管理权限")),
        ):
            error = await _start_permission_error(SimpleNamespace(), event, 123)

        self.assertIsNone(error)
        service.claim_member_start.assert_awaited_once_with(123, 100)


class ActiveMessageRoutingTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def event(
        text: str = "夏栎",
        *,
        mention_bot: bool = False,
        sender_id: int = 789,
    ) -> GroupMessageEvent:
        segments = [MessageSegment.text(text).dump()]
        if mention_bot:
            segments.insert(0, MessageSegment.mention(9_999).dump())
        return GroupMessageEvent.model_validate(
            {
                "type": "message_receive",
                "self_id": 9_999,
                "time": 100,
                "data": {
                    "message_scene": "group",
                    "peer_id": 123,
                    "message_seq": 456,
                    "sender_id": sender_id,
                    "time": 100,
                    "segments": segments,
                },
            }
        )

    async def test_active_game_rule_accepts_plain_answer_without_mention(self) -> None:
        service = SimpleNamespace(
            is_active=lambda group_id: group_id == 123,
            pending_starter_id=lambda group_id: None,
        )
        bot = SimpleNamespace(self_id="9999")
        with patch(
            "plugins.operator_guess.commands.plugin_settings.is_enabled",
            return_value=True,
        ), patch(
            "plugins.operator_guess.commands.get_service",
            return_value=service,
        ):
            matched = await guess_rule(bot, self.event(), {})

        self.assertTrue(matched)

    async def test_active_game_routes_mentioned_alias_command_as_command(self) -> None:
        event = self.event("猜干员别名 查看 能天使", mention_bot=True)
        state: dict[str, object] = {}
        service = SimpleNamespace(
            is_active=lambda group_id: group_id == 123,
            pending_starter_id=lambda group_id: None,
        )
        bot = SimpleNamespace(self_id="9999")
        with patch(
            "plugins.operator_guess.commands.plugin_settings.is_enabled",
            return_value=True,
        ), patch(
            "plugins.operator_guess.commands.get_service",
            return_value=service,
        ):
            matched = await guess_rule(bot, event, state)

        self.assertTrue(matched)
        self.assertEqual(
            state["operator_guess_command"],
            "猜干员别名 查看 能天使",
        )

    async def test_active_game_routes_mentioned_status_as_command(self) -> None:
        event = self.event("猜干员状态", mention_bot=True)
        state: dict[str, object] = {}
        service = SimpleNamespace(
            is_active=lambda group_id: group_id == 123,
            pending_starter_id=lambda group_id: None,
        )
        bot = SimpleNamespace(self_id="9999")
        with patch(
            "plugins.operator_guess.commands.plugin_settings.is_enabled",
            return_value=True,
        ), patch(
            "plugins.operator_guess.commands.get_service",
            return_value=service,
        ):
            matched = await guess_rule(bot, event, state)

        self.assertTrue(matched)
        self.assertEqual(state["operator_guess_command"], "猜干员状态")

    async def test_pending_rule_accepts_only_starter_selection_message(self) -> None:
        service = SimpleNamespace(
            is_active=lambda group_id: False,
            pending_starter_id=lambda group_id: 789,
        )
        bot = SimpleNamespace(self_id="9999")
        with patch(
            "plugins.operator_guess.commands.plugin_settings.is_enabled",
            return_value=True,
        ), patch(
            "plugins.operator_guess.commands.get_service",
            return_value=service,
        ):
            starter_matched = await guess_rule(
                bot,
                self.event("困难", sender_id=789),
                {},
            )
            member_difficulty_matched = await guess_rule(
                bot,
                self.event("困难", sender_id=790),
                {},
            )
            member_chat_matched = await guess_rule(
                bot,
                self.event("今天吃什么", sender_id=790),
                {},
            )

        self.assertTrue(starter_matched)
        self.assertFalse(member_difficulty_matched)
        self.assertFalse(member_chat_matched)

    async def test_pending_rule_routes_other_member_end_word_for_permission_check(
        self,
    ) -> None:
        service = SimpleNamespace(
            is_active=lambda group_id: False,
            pending_starter_id=lambda group_id: 789,
        )
        bot = SimpleNamespace(self_id="9999")
        with patch(
            "plugins.operator_guess.commands.plugin_settings.is_enabled",
            return_value=True,
        ), patch(
            "plugins.operator_guess.commands.get_service",
            return_value=service,
        ):
            matched = await guess_rule(
                bot,
                self.event("结束", sender_id=790),
                {},
            )

        self.assertTrue(matched)

    async def test_disabled_group_rejects_game_messages(self) -> None:
        with patch(
            "plugins.operator_guess.commands.plugin_settings.is_enabled",
            return_value=False,
        ):
            matched = await guess_rule(
                SimpleNamespace(self_id="9999"),
                self.event("猜干员", mention_bot=True),
                {},
            )

        self.assertFalse(matched)

    async def test_active_game_handler_enqueues_plain_operator_name(self) -> None:
        service = SimpleNamespace(
            is_active=lambda group_id: group_id == 123,
            enqueue=AsyncMock(return_value=True),
        )
        bot = SimpleNamespace(self_id="9999")
        with patch(
            "plugins.operator_guess.commands.get_service",
            return_value=service,
        ), patch(
            "plugins.operator_guess.commands.response_blocks.allows_response",
            AsyncMock(return_value=True),
        ):
            await handle_operator_guess(bot, self.event("黍"), {})

        service.enqueue.assert_awaited_once()
        queued = service.enqueue.await_args.args[1]
        self.assertEqual(queued.text, "黍")
        self.assertEqual(queued.user_id, 789)
        self.assertFalse(queued.can_end)

    async def test_active_game_ignores_member_end_word(self) -> None:
        service = SimpleNamespace(
            is_active=lambda group_id: group_id == 123,
            enqueue=AsyncMock(return_value=True),
        )
        bot = SimpleNamespace(self_id="9999")
        with patch(
            "plugins.operator_guess.commands.get_service",
            return_value=service,
        ), patch(
            "plugins.operator_guess.commands.response_blocks.allows_response",
            AsyncMock(return_value=True),
        ), patch(
            "plugins.operator_guess.commands.permissions.require_role",
            AsyncMock(side_effect=PermissionDenied("需要管理权限")),
        ):
            await handle_operator_guess(bot, self.event("不玩了"), {})

        service.enqueue.assert_not_awaited()

    async def test_active_game_marks_admin_end_word(self) -> None:
        service = SimpleNamespace(
            is_active=lambda group_id: group_id == 123,
            enqueue=AsyncMock(return_value=True),
        )
        bot = SimpleNamespace(self_id="9999")
        with patch(
            "plugins.operator_guess.commands.get_service",
            return_value=service,
        ), patch(
            "plugins.operator_guess.commands.response_blocks.allows_response",
            AsyncMock(return_value=True),
        ), patch(
            "plugins.operator_guess.commands.permissions.require_role",
            AsyncMock(return_value="admin"),
        ):
            await handle_operator_guess(bot, self.event("结束"), {})

        service.enqueue.assert_awaited_once()
        queued = service.enqueue.await_args.args[1]
        self.assertTrue(queued.can_end)

    async def test_pending_game_ignores_member_end_word(self) -> None:
        service = SimpleNamespace(
            is_active=lambda group_id: False,
            is_engaged=lambda group_id: group_id == 123,
            choose_pending=AsyncMock(),
        )
        bot = SimpleNamespace(self_id="9999")
        with patch(
            "plugins.operator_guess.commands.get_service",
            return_value=service,
        ), patch(
            "plugins.operator_guess.commands.response_blocks.allows_response",
            AsyncMock(return_value=True),
        ), patch(
            "plugins.operator_guess.commands.permissions.require_role",
            AsyncMock(side_effect=PermissionDenied("需要管理权限")),
        ):
            await handle_operator_guess(bot, self.event("不玩了"), {})

        service.choose_pending.assert_not_awaited()

    async def test_pending_game_passes_sender_id_to_selection(self) -> None:
        service = SimpleNamespace(
            is_active=lambda group_id: False,
            is_engaged=lambda group_id: group_id == 123,
            choose_pending=AsyncMock(return_value=None),
        )
        bot = SimpleNamespace(self_id="9999")
        with patch(
            "plugins.operator_guess.commands.get_service",
            return_value=service,
        ), patch(
            "plugins.operator_guess.commands.response_blocks.allows_response",
            AsyncMock(return_value=True),
        ):
            await handle_operator_guess(
                bot,
                self.event("困难", sender_id=789),
                {},
            )

        service.choose_pending.assert_awaited_once_with(
            bot,
            123,
            "困难",
            user_id=789,
            can_end=False,
        )


class CatalogTests(unittest.TestCase):
    def test_snapshot_builds_portrait_and_skill_candidates(self) -> None:
        config = Config()
        client = httpx.AsyncClient()
        assets = SimpleNamespace()
        catalog = OperatorCatalog(config, client, assets)
        snapshot = {
            "character": {
                "char_001_test": {
                    "name": "测试干员",
                    "profession": "SNIPER",
                    "subProfessionId": "fastshot",
                    "rarity": "TIER_6",
                    "skills": [
                        {"skillId": "skchr_test_1"},
                        {"skillId": "skchr_generic_alpha"},
                        {"skillId": "skchr_generic_beta"},
                        {"skillId": "skchr_generic_gamma"},
                        {"skillId": "skchr_generic_heal"},
                        {"skillId": "skchr_heal_mode"},
                    ],
                },
                "char_002_reserve": {
                    "name": "预备干员-近战",
                    "profession": "WARRIOR",
                    "skills": [],
                },
                "char_003_pact": {
                    "name": "盟约测试干员",
                    "profession": "SUPPORT",
                    "skills": [],
                },
                "char_617_sharp2": {
                    "name": "领主·Sharp",
                    "profession": "WARRIOR",
                    "skills": [],
                },
                "token_001": {
                    "name": "召唤物",
                    "profession": "TOKEN",
                    "skills": [],
                },
            },
            "skill": {
                "skchr_test_1": {
                    "levels": [{"name": "测试技能"}],
                },
                "skchr_generic_alpha": {
                    "levels": [{"name": "攻击力强化·α型"}],
                },
                "skchr_generic_beta": {
                    "levels": [{"name": "强力击·β型"}],
                },
                "skchr_generic_gamma": {
                    "levels": [{"name": "战术咏唱·γ型"}],
                },
                "skchr_generic_heal": {
                    "levels": [{"name": "急救"}],
                },
                "skchr_heal_mode": {
                    "levels": [{"name": "急救模式"}],
                },
            },
            "skin": {
                "charSkins": {
                    "char_001_test_1": {
                        "charId": "char_001_test",
                        "portraitId": "char_001_test#1",
                    }
                }
            },
        }

        catalog._apply_snapshot(snapshot)

        self.assertFalse(catalog.ready)
        self.assertEqual(len(catalog.source_operators), 1)
        self.assertIsNone(catalog.resolve("预备干员-近战"))
        self.assertIsNone(catalog.resolve("盟约测试干员"))
        self.assertIsNone(catalog.resolve("领主·Sharp"))
        item = catalog.resolve(" 测试干员 ")
        self.assertIsNotNone(item)
        assert item is not None
        self.assertIn("char_001_test_1.png", item.portrait_urls[0])
        self.assertNotIn("%23", item.portrait_urls[0])
        self.assertIn(
            "/skills/skill_icon_skchr_test_1.png",
            item.skills[0].icon_url,
        )
        self.assertEqual(
            [skill.name for skill in item.skills],
            ["测试技能", "急救模式"],
        )
        asyncio.run(client.aclose())

    def test_builtin_and_custom_aliases_resolve_to_operator(self) -> None:
        client = httpx.AsyncClient()
        catalog = OperatorCatalog(Config(), client, SimpleNamespace())
        exusiai = operator("char_exusiai", "能天使")
        catalog.source_operators = (exusiai,)
        catalog.operators = catalog.source_operators
        catalog._rebuild_answer_map()

        self.assertIs(catalog.resolve("阿能"), exusiai)
        self.assertIsNone(catalog.operator_by_name("阿能"))

        catalog.apply_custom_aliases(
            [
                OperatorAlias(
                    alias="苹果派",
                    alias_key=normalize_answer("苹果派"),
                    operator_id=exusiai.operator_id,
                    operator_name=exusiai.name,
                    updated_by=123,
                )
            ]
        )

        self.assertIs(catalog.resolve(" 苹 果 派 "), exusiai)
        self.assertEqual(catalog.aliases_for(exusiai), ("阿能", "苹果派"))
        asyncio.run(client.aclose())


class CatalogPreparationTests(unittest.IsolatedAsyncioTestCase):
    def test_cached_operators_deduplicate_names_by_available_assets(self) -> None:
        first = OperatorInfo(
            operator_id="char_first",
            name="Sharp",
            rarity=5,
            profession="近卫",
            sub_profession="fearless",
            portrait_urls=("first-1", "first-2"),
            skills=(SkillInfo("first", "技能一", "first-skill"),),
        )
        second = OperatorInfo(
            operator_id="char_second",
            name="Sharp",
            rarity=6,
            profession="近卫",
            sub_profession="sword",
            portrait_urls=("second-1",),
            skills=(
                SkillInfo("second-1", "技能一", "second-skill-1"),
                SkillInfo("second-2", "技能二", "second-skill-2"),
                SkillInfo("second-3", "技能三", "second-skill-3"),
            ),
        )
        catalog = OperatorCatalog(
            Config(),
            SimpleNamespace(),  # type: ignore[arg-type]
            SimpleNamespace(),  # type: ignore[arg-type]
        )
        catalog.source_operators = (first, second)

        inventory = catalog._publish_cached_operators(
            {
                *first.portrait_urls,
                *second.portrait_urls,
            },
            {
                *(skill.icon_url for skill in first.skills),
                *(skill.icon_url for skill in second.skills),
            },
        )

        self.assertEqual(
            [operator.operator_id for operator in catalog.operators],
            ["char_second"],
        )
        self.assertEqual(inventory, {"char_second": ("second-1",)})

    async def test_hard_portrait_uses_portrait_asset_and_hard_cropper(self) -> None:
        item = operator("char_hard", "困难干员", skill=False)
        catalog = OperatorCatalog(
            Config(),
            SimpleNamespace(),  # type: ignore[arg-type]
            SimpleNamespace(get_cached=AsyncMock(return_value=png_bytes())),
        )
        catalog.operators = (item,)

        question = await catalog.prepare_question("portrait_hard", set())

        self.assertEqual(question.operator, item)
        self.assertEqual(question.mode, "portrait_hard")
        self.assertIsInstance(question.media_state, ImageCropper)
        assert isinstance(question.media_state, ImageCropper)
        self.assertEqual(question.media_state.difficulty, "hard")

    async def test_nightmare_portrait_uses_transformed_portrait_asset(self) -> None:
        item = operator("char_nightmare", "噩梦干员", skill=False)
        catalog = OperatorCatalog(
            Config(),
            SimpleNamespace(),  # type: ignore[arg-type]
            SimpleNamespace(get_cached=AsyncMock(return_value=gradient_png_bytes())),
        )
        catalog.operators = (item,)

        question = await catalog.prepare_question("portrait_nightmare", set())

        self.assertEqual(question.operator, item)
        self.assertEqual(question.mode, "portrait_nightmare")
        self.assertIsInstance(question.media_state, NightmarePortrait)

    async def test_extreme_portrait_uses_jigsaw_portrait_asset(self) -> None:
        item = operator("char_extreme", "极难干员", skill=False)
        catalog = OperatorCatalog(
            Config(),
            SimpleNamespace(),  # type: ignore[arg-type]
            SimpleNamespace(
                get_cached=AsyncMock(return_value=gradient_png_bytes())
            ),
        )
        catalog.operators = (item,)

        question = await catalog.prepare_question("portrait_extreme", set())

        self.assertEqual(question.operator, item)
        self.assertEqual(question.mode, "portrait_extreme")
        self.assertIsInstance(question.media_state, JigsawPortrait)

    async def test_pixel_portrait_uses_portrait_asset_and_pixel_state(self) -> None:
        item = operator("char_pixel", "像素干员", skill=False)
        catalog = OperatorCatalog(
            Config(),
            SimpleNamespace(),  # type: ignore[arg-type]
            SimpleNamespace(get_cached=AsyncMock(return_value=gradient_png_bytes())),
        )
        catalog.operators = (item,)

        question = await catalog.prepare_question("portrait_pixel", set())

        self.assertEqual(question.operator, item)
        self.assertEqual(question.mode, "portrait_pixel")
        self.assertIsInstance(question.media_state, PixelatedPortrait)
        with Image.open(io.BytesIO(question.image)) as image:
            self.assertEqual(image.size, (128, 96))

    async def test_slow_asset_does_not_block_available_candidate(self) -> None:
        class PredictableRng:
            @staticmethod
            def shuffle(items: list[object]) -> None:
                return None

            @staticmethod
            def choice(items: tuple[str, ...] | str) -> str:
                return items[0]

            @staticmethod
            def randint(start: int, end: int) -> int:
                return start

        slow_started = asyncio.Event()
        slow_cancelled = asyncio.Event()

        async def get_cached(url: str) -> bytes:
            if url.endswith("slow.png"):
                slow_started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    slow_cancelled.set()
            return png_bytes()

        slow = OperatorInfo(
            operator_id="char_slow",
            name="慢资源",
            rarity=6,
            profession="狙击",
            sub_profession="fastshot",
            portrait_urls=("https://example.com/slow.png",),
            skills=(),
        )
        available = OperatorInfo(
            operator_id="char_available",
            name="可用资源",
            rarity=6,
            profession="狙击",
            sub_profession="fastshot",
            portrait_urls=("https://example.com/available.png",),
            skills=(),
        )
        catalog = OperatorCatalog(
            Config(),
            SimpleNamespace(),  # type: ignore[arg-type]
            SimpleNamespace(get_cached=get_cached),  # type: ignore[arg-type]
            rng=PredictableRng(),  # type: ignore[arg-type]
        )
        catalog.operators = (slow, available)

        question = await asyncio.wait_for(
            catalog.prepare_question("portrait", set()),
            timeout=1,
        )

        self.assertTrue(slow_started.is_set())
        self.assertTrue(slow_cancelled.is_set())
        self.assertEqual(question.operator.operator_id, "char_available")

    async def test_portrait_processing_does_not_block_event_loop(self) -> None:
        item = operator("char_portrait", "立绘干员", skill=False)
        catalog = OperatorCatalog(
            Config(),
            SimpleNamespace(),  # type: ignore[arg-type]
            SimpleNamespace(get_cached=AsyncMock(return_value=png_bytes())),
        )
        catalog.operators = (item,)
        original_cropper = ImageCropper
        processing_started = threading.Event()
        release_processing = threading.Event()
        processing_timed_out = False

        def slow_cropper(*args: object, **kwargs: object) -> ImageCropper:
            nonlocal processing_timed_out
            processing_started.set()
            processing_timed_out = not release_processing.wait(timeout=1)
            return original_cropper(*args, **kwargs)

        with patch(
            "plugins.operator_guess.catalog.ImageCropper",
            side_effect=slow_cropper,
        ):
            task = asyncio.create_task(catalog.prepare_question("portrait", set()))
            while not processing_started.is_set():
                await asyncio.sleep(0)
            release_processing.set()
            await task

        self.assertFalse(processing_timed_out)


class AssetPreloadTests(unittest.IsolatedAsyncioTestCase):
    class FakeAssets:
        def __init__(self, transient_url: str | None = None) -> None:
            self.cached: set[str] = set()
            self.get_calls: list[str] = []
            self.download_calls: list[str] = []
            self.cached_reads: list[str] = []
            self.pruned_with: set[str] | None = None
            self.transient_url = transient_url
            self.transient_failed = False

        def is_cached(self, url: str) -> bool:
            return url in self.cached

        async def get(self, url: str) -> bytes:
            self.get_calls.append(url)
            if url in self.cached:
                return png_bytes()
            self.download_calls.append(url)
            if url.endswith("missing.png"):
                raise MediaNotFoundError("missing")
            if url == self.transient_url and not self.transient_failed:
                self.transient_failed = True
                raise MediaError("temporary")
            self.cached.add(url)
            return png_bytes()

        async def get_cached(self, url: str) -> bytes:
            self.cached_reads.append(url)
            if url not in self.cached:
                raise AssertionError("question tried to read an uncached asset")
            return png_bytes()

        async def prune(self, keep_urls: set[str]) -> int:
            self.pruned_with = set(keep_urls)
            self.cached.intersection_update(keep_urls)
            return 0

    @staticmethod
    def operators() -> tuple[OperatorInfo, ...]:
        return (
            OperatorInfo(
                operator_id="char_one",
                name="甲",
                rarity=6,
                profession="狙击",
                sub_profession="fastshot",
                portrait_urls=(
                    "https://example.com/one.png",
                    "https://example.com/one-skin.png",
                ),
                skills=(
                    SkillInfo("skill-one", "技能一", "https://example.com/skill-one.png"),
                ),
            ),
            OperatorInfo(
                operator_id="char_two",
                name="乙",
                rarity=5,
                profession="先锋",
                sub_profession="pioneer",
                portrait_urls=("https://example.com/missing.png",),
                skills=(
                    SkillInfo("skill-two", "技能二", "https://example.com/skill-two.png"),
                ),
            ),
        )

    async def test_preload_retries_only_transient_and_skips_missing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Config(operator_guess_cache_directory=Path(directory))
            assets = self.FakeAssets(
                transient_url="https://example.com/skill-two.png"
            )
            catalog = OperatorCatalog(
                config,
                SimpleNamespace(),  # type: ignore[arg-type]
                assets,  # type: ignore[arg-type]
            )
            catalog.source_operators = self.operators()

            with patch("plugins.operator_guess.catalog.asyncio.sleep", AsyncMock()):
                await catalog.preload_assets()

            self.assertTrue(catalog.ready)
            self.assertEqual(catalog.cache_total, 5)
            self.assertEqual(catalog.cache_completed, 4)
            self.assertEqual(catalog.cache_skipped, 1)
            self.assertEqual(
                Counter(assets.download_calls),
                Counter(
                    {
                        "https://example.com/one.png": 1,
                        "https://example.com/one-skin.png": 1,
                        "https://example.com/missing.png": 1,
                        "https://example.com/skill-one.png": 1,
                        "https://example.com/skill-two.png": 2,
                    }
                ),
            )
            self.assertEqual(
                assets.pruned_with,
                {
                    "https://example.com/one.png",
                    "https://example.com/one-skin.png",
                    "https://example.com/skill-one.png",
                    "https://example.com/skill-two.png",
                },
            )
            self.assertIn("2 张立绘、2 个技能图标", catalog.status_text())

            assets.get_calls.clear()
            assets.download_calls.clear()
            restarted = OperatorCatalog(
                config,
                SimpleNamespace(),  # type: ignore[arg-type]
                assets,  # type: ignore[arg-type]
            )
            restarted.source_operators = self.operators()

            await restarted.preload_assets()

            self.assertTrue(restarted.ready)
            self.assertEqual(restarted.cache_skipped, 1)
            self.assertEqual(assets.get_calls, [])
            self.assertEqual(assets.download_calls, [])

    async def test_v1_inventory_reuses_cached_portrait_and_upgrades(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Config(operator_guess_cache_directory=Path(directory))
            operators = self.operators()
            first_portrait, second_portrait = operators[0].portrait_urls
            missing_portrait = operators[1].portrait_urls[0]
            assets = self.FakeAssets()
            assets.cached = {
                first_portrait,
                operators[0].skills[0].icon_url,
                operators[1].skills[0].icon_url,
            }
            config.operator_guess_cache_directory.mkdir(parents=True, exist_ok=True)
            (config.operator_guess_cache_directory / "asset_inventory.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "portraits": {"char_one": first_portrait},
                        "skills": [
                            operators[0].skills[0].icon_url,
                            operators[1].skills[0].icon_url,
                        ],
                        "skipped_portraits": {
                            "char_two": [missing_portrait],
                        },
                        "skipped_skills": [],
                    }
                ),
                encoding="utf-8",
            )
            catalog = OperatorCatalog(
                config,
                SimpleNamespace(),  # type: ignore[arg-type]
                assets,  # type: ignore[arg-type]
            )
            catalog.source_operators = operators

            await catalog.preload_assets()

            self.assertTrue(catalog.ready)
            self.assertNotIn(first_portrait, assets.get_calls)
            self.assertNotIn(operators[0].skills[0].icon_url, assets.get_calls)
            self.assertNotIn(operators[1].skills[0].icon_url, assets.get_calls)
            self.assertEqual(assets.download_calls, [second_portrait])
            self.assertNotIn(missing_portrait, assets.get_calls)
            inventory = json.loads(catalog.asset_inventory_path.read_text("utf-8"))
            self.assertEqual(inventory["version"], 2)
            self.assertEqual(
                inventory["portraits"]["char_one"],
                [first_portrait, second_portrait],
            )
            self.assertEqual(inventory["skipped_portraits"], [missing_portrait])

    async def test_cache_progress_decrements_as_each_item_finishes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            catalog = OperatorCatalog(
                Config(operator_guess_cache_directory=Path(directory)),
                SimpleNamespace(),  # type: ignore[arg-type]
                self.FakeAssets(),  # type: ignore[arg-type]
            )
            slow_started = asyncio.Event()
            release_slow = asyncio.Event()

            async def cache_portrait(url: str) -> tuple[bool, bool]:
                if url == "slow":
                    slow_started.set()
                    await release_slow.wait()
                return True, False

            catalog._cache_portrait = AsyncMock(  # type: ignore[method-assign]
                side_effect=cache_portrait
            )
            catalog.cache_retrying = 2
            task = asyncio.create_task(
                catalog._cache_round({"fast", "slow"}, set())
            )

            await asyncio.wait_for(slow_started.wait(), timeout=1)

            async def wait_for_fast_item() -> None:
                while catalog.cache_completed < 1:
                    await asyncio.sleep(0)

            await asyncio.wait_for(wait_for_fast_item(), timeout=1)
            self.assertEqual(catalog.cache_retrying, 1)

            release_slow.set()
            await task
            self.assertEqual(catalog.cache_retrying, 0)

    async def test_cache_round_creates_only_configured_workers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            catalog = OperatorCatalog(
                Config(
                    operator_guess_cache_directory=Path(directory),
                    operator_guess_asset_cache_concurrency=2,
                ),
                SimpleNamespace(),  # type: ignore[arg-type]
                self.FakeAssets(),  # type: ignore[arg-type]
            )
            catalog._cache_portrait = AsyncMock(  # type: ignore[method-assign]
                return_value=(True, False)
            )
            original_create_task = asyncio.create_task
            created = 0

            def track_task(coroutine):
                nonlocal created
                created += 1
                return original_create_task(coroutine)

            with patch(
                "plugins.operator_guess.catalog.asyncio.create_task",
                side_effect=track_task,
            ):
                await catalog._cache_round(
                    {f"portrait-{index}" for index in range(20)},
                    set(),
                )

            self.assertEqual(created, 2)

    async def test_preload_stops_retrying_and_uses_available_assets(self) -> None:
        class StuckAssets(self.FakeAssets):
            async def get(self, url: str) -> bytes:
                if url.endswith("one-skin.png"):
                    self.download_calls.append(url)
                    raise MediaError("still unavailable")
                return await super().get(url)

        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                operator_guess_cache_directory=Path(directory),
                operator_guess_asset_retry_rounds=1,
            )
            assets = StuckAssets()
            catalog = OperatorCatalog(
                config,
                SimpleNamespace(),  # type: ignore[arg-type]
                assets,  # type: ignore[arg-type]
            )
            catalog.source_operators = self.operators()

            with patch("plugins.operator_guess.catalog.asyncio.sleep", AsyncMock()):
                await catalog.preload_assets()

            self.assertTrue(catalog.ready)
            self.assertEqual(catalog.cache_retrying, 0)
            self.assertEqual(
                assets.download_calls.count("https://example.com/one-skin.png"),
                2,
            )

    async def test_complete_cache_does_not_download_and_questions_read_local(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            assets = self.FakeAssets()
            operators = self.operators()
            assets.cached = {
                *operators[0].portrait_urls,
                operators[0].skills[0].icon_url,
                operators[1].portrait_urls[0],
                operators[1].skills[0].icon_url,
            }
            catalog = OperatorCatalog(
                Config(operator_guess_cache_directory=Path(directory)),
                SimpleNamespace(),  # type: ignore[arg-type]
                assets,  # type: ignore[arg-type]
            )
            catalog.source_operators = operators

            await catalog.preload_assets()
            question = await catalog.prepare_question("skill", set())

            self.assertTrue(catalog.ready)
            self.assertEqual(assets.download_calls, [])
            self.assertIn(question.operator.skills[0].icon_url, assets.cached_reads)
            self.assertTrue(set(assets.cached_reads) <= assets.cached)
            self.assertIn("不再访问远端", catalog.status_text())


class AssetStoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_cached_read_never_uses_http_client(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            client = SimpleNamespace()
            store = AssetStore(
                Config(operator_guess_cache_directory=Path(directory)),
                client,  # type: ignore[arg-type]
            )
            url = "https://example.com/image.png"
            path = store._path_for(url)
            path.parent.mkdir(parents=True)
            path.write_bytes(png_bytes())

            content = await store.get_cached(url)

            self.assertEqual(content, png_bytes())

    async def test_cached_image_is_validated_once_per_process(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = AssetStore(
                Config(operator_guess_cache_directory=Path(directory)),
                SimpleNamespace(),  # type: ignore[arg-type]
            )
            url = "https://example.com/image.png"
            path = store._path_for(url)
            path.parent.mkdir(parents=True)
            path.write_bytes(png_bytes())

            with patch.object(
                store,
                "_validate_image",
                wraps=store._validate_image,
            ) as validate:
                await store.get_cached(url)
                await store.get_cached(url)

            validate.assert_called_once()

    async def test_cache_stops_before_reserved_disk_space_is_used(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                operator_guess_cache_directory=Path(directory),
                operator_guess_cache_min_free_bytes=1024,
            )
            store = AssetStore(config, SimpleNamespace())  # type: ignore[arg-type]
            store._download = AsyncMock(return_value=png_bytes())  # type: ignore[method-assign]

            with patch(
                "plugins.operator_guess.media.shutil.disk_usage",
                return_value=SimpleNamespace(free=1024),
            ), self.assertRaisesRegex(MediaError, "磁盘剩余空间不足"):
                await store.get("https://example.com/image.png")


class CropperTests(unittest.TestCase):
    def test_fully_transparent_image_is_rejected_without_recursion(self) -> None:
        with self.assertRaisesRegex(MediaError, "没有可见内容"):
            ImageCropper(png_bytes(transparent=True))

    def test_expand_stops_at_full_image(self) -> None:
        cropper = ImageCropper(png_bytes())
        expansions = 0
        while cropper.expand():
            expansions += 1
            self.assertLess(expansions, 20)
        self.assertEqual(cropper.size, [100, 120])

    def test_hard_crop_is_smaller_and_avoids_upper_body_core(self) -> None:
        import random

        normal = ImageCropper(png_bytes(), rng=random.Random(0))
        hard = ImageCropper(
            png_bytes(),
            rng=random.Random(0),
            difficulty="hard",
        )

        self.assertLess(
            hard.size[0] * hard.size[1],
            normal.size[0] * normal.size[1] / 2,
        )
        core_box = (20, 10, 80, 74)
        self.assertEqual(hard._intersection_ratio(hard._box(), core_box), 0)

    def test_hard_crop_hints_expand_more_slowly(self) -> None:
        import random

        normal = ImageCropper(png_bytes(), rng=random.Random(0))
        hard = ImageCropper(
            png_bytes(),
            rng=random.Random(0),
            difficulty="hard",
        )
        normal_before = tuple(normal.size)
        hard_before = tuple(hard.size)

        self.assertTrue(normal.expand())
        self.assertTrue(hard.expand())

        self.assertEqual(normal.size[0] - normal_before[0], 20)
        self.assertEqual(normal.size[1] - normal_before[1], 20)
        self.assertEqual(hard.size[0] - hard_before[0], 12)
        self.assertEqual(hard.size[1] - hard_before[1], 12)

    def test_hard_portrait_uses_double_score_rate(self) -> None:
        self.assertEqual(MODE_RATES["portrait_hard"], 2)
        self.assertEqual(MODE_RATES["portrait"], 1)

    def test_nightmare_portrait_uses_quadruple_score_rate(self) -> None:
        self.assertEqual(MODE_RATES["portrait_nightmare"], 4)

    def test_extreme_portrait_uses_triple_score_rate(self) -> None:
        self.assertEqual(MODE_RATES["portrait_extreme"], 3)

    def test_nightmare_crop_is_relaxed_from_hard_but_smaller_than_normal(
        self,
    ) -> None:
        import random

        normal = ImageCropper(png_bytes(), rng=random.Random(0))
        hard = ImageCropper(
            png_bytes(),
            rng=random.Random(0),
            difficulty="hard",
        )
        nightmare = ImageCropper(
            png_bytes(),
            rng=random.Random(0),
            difficulty="nightmare",
        )
        normal_area = normal.size[0] * normal.size[1]
        hard_area = hard.size[0] * hard.size[1]
        nightmare_area = nightmare.size[0] * nightmare.size[1]

        self.assertLess(hard_area, nightmare_area)
        self.assertLess(nightmare_area, normal_area)

    def test_nightmare_false_color_shifts_hues_and_preserves_detail(self) -> None:
        import random

        portrait = NightmarePortrait(
            gradient_png_bytes(),
            rng=random.Random(0),
            effect="false_color",
        )
        original = portrait.cropper.cropped_image()

        with Image.open(io.BytesIO(portrait.render())) as image:
            transformed = image.convert("RGBA")
            transformed_colors = set(transformed.get_flattened_data())

        self.assertNotEqual(
            list(original.get_flattened_data()),
            list(transformed.get_flattened_data()),
        )
        self.assertEqual(
            original.getchannel("A").tobytes(),
            transformed.getchannel("A").tobytes(),
        )
        self.assertGreater(len(transformed_colors), 16)

    def test_nightmare_duotone_recolors_and_expands(self) -> None:
        import random

        portrait = NightmarePortrait(
            gradient_png_bytes(),
            rng=random.Random(0),
            effect="duotone",
        )
        before = tuple(portrait.cropper.size)
        initial = portrait.render()

        with Image.open(io.BytesIO(initial)) as transformed:
            transformed_pixels = list(
                transformed.convert("RGBA").get_flattened_data()
            )
        original_pixels = list(
            portrait.cropper.cropped_image().get_flattened_data()
        )

        self.assertNotEqual(transformed_pixels, original_pixels)
        self.assertGreater(len(set(transformed_pixels)), 1)
        self.assertTrue(portrait.expand())
        self.assertGreater(portrait.cropper.size[0], before[0])
        self.assertGreater(portrait.cropper.size[1], before[1])
        self.assertNotEqual(initial, portrait.render())

    def test_nightmare_outline_is_pure_black_and_white(self) -> None:
        import random

        portrait = NightmarePortrait(
            gradient_png_bytes(),
            rng=random.Random(0),
            effect="outline",
        )

        with Image.open(io.BytesIO(portrait.render())) as image:
            pixels = set(image.convert("RGBA").get_flattened_data())

        self.assertTrue(pixels <= {(0, 0, 0, 255), (255, 255, 255, 255)})
        self.assertIn((0, 0, 0, 255), pixels)
        self.assertIn((255, 255, 255, 255), pixels)

    def test_nightmare_color_bands_remove_silhouette(self) -> None:
        import random

        portrait = NightmarePortrait(
            silhouette_png_bytes(),
            rng=random.Random(0),
            effect="color_bands",
        )
        rendered = portrait.render()

        self.assertEqual(rendered, portrait.render())
        with Image.open(io.BytesIO(rendered)) as image:
            transformed = image.convert("RGBA")
            self.assertEqual(
                transformed.getchannel("A").getextrema(),
                (255, 255),
            )
            self.assertGreater(
                len(set(transformed.get_flattened_data())),
                1,
            )

    def test_nightmare_color_bands_use_full_portrait_as_base(self) -> None:
        import random

        portrait = NightmarePortrait(
            gradient_png_bytes(),
            rng=random.Random(0),
            effect="color_bands",
        )

        with Image.open(io.BytesIO(portrait.render())) as rendered:
            self.assertEqual(rendered.size, portrait.cropper.image.size)
        self.assertNotEqual(
            tuple(portrait.cropper.size),
            portrait.cropper.image.size,
        )

    def test_nightmare_color_bands_preserve_color_regions(self) -> None:
        import random

        expected_colors = (
            (240, 20, 20),
            (20, 240, 20),
            (20, 20, 240),
            (240, 240, 20),
        )
        sample_points = ((20, 20), (60, 20), (20, 60), (60, 60))
        portrait = NightmarePortrait(
            quadrant_png_bytes(),
            rng=random.Random(0),
            effect="color_bands",
        )

        with Image.open(io.BytesIO(portrait.render())) as rendered:
            image = rendered.convert("RGB")
            for expected_index, point in enumerate(sample_points):
                actual = image.getpixel(point)
                distances = [
                    sum(abs(left - right) for left, right in zip(actual, color))
                    for color in expected_colors
                ]
                self.assertEqual(distances.index(min(distances)), expected_index)

    def test_nightmare_color_bands_hints_refine_without_restoring_original(
        self,
    ) -> None:
        import random

        portrait = NightmarePortrait(
            gradient_png_bytes(),
            rng=random.Random(0),
            effect="color_bands",
        )
        initial = portrait.render()

        for expected_level in range(1, 5):
            self.assertTrue(portrait.expand())
            self.assertEqual(portrait.hint_level, expected_level)
        refined = portrait.render()
        self.assertNotEqual(initial, refined)
        with Image.open(io.BytesIO(refined)) as hinted:
            self.assertNotEqual(
                list(hinted.convert("RGBA").get_flattened_data()),
                list(portrait.cropper.image.get_flattened_data()),
            )

    def test_nightmare_rejects_removed_effects(self) -> None:
        for effect in ("color_shuffle", "palette_mosaic"):
            with self.subTest(effect=effect):
                with self.assertRaisesRegex(ValueError, "未知噩梦立绘效果"):
                    NightmarePortrait(
                        gradient_png_bytes(),
                        effect=effect,  # type: ignore[arg-type]
                    )

    def test_jigsaw_portrait_restores_four_tiles_per_hint(self) -> None:
        import random

        portrait = JigsawPortrait(
            gradient_png_bytes(),
            rng=random.Random(0),
        )

        with Image.open(io.BytesIO(portrait.render())) as initial:
            self.assertNotEqual(
                list(initial.convert("RGBA").get_flattened_data()),
                list(
                    portrait.cropper.cropped_image().get_flattened_data()
                ),
            )
        for restored in (4, 8, 12, 16):
            self.assertTrue(portrait.reveal())
            self.assertEqual(len(portrait.restored_tiles), restored)
            self.assertEqual(
                sorted(portrait.permutation),
                list(range(16)),
            )
            self.assertTrue(
                all(
                    portrait.permutation[index] == index
                    for index in portrait.restored_tiles
                )
            )
        self.assertFalse(portrait.reveal())

        with Image.open(io.BytesIO(portrait.render())) as rendered:
            self.assertEqual(
                list(rendered.convert("RGBA").get_flattened_data()),
                list(
                    portrait.cropper.cropped_image().get_flattened_data()
                ),
            )

    def test_pixelated_portrait_refines_to_original(self) -> None:
        pixelated = PixelatedPortrait(gradient_png_bytes())
        initial_size = pixelated.pixel_size
        with Image.open(io.BytesIO(pixelated.render())) as initial:
            initial_colors = len(
                set(initial.convert("RGBA").get_flattened_data())
            )
        original_colors = len(set(pixelated.image.get_flattened_data()))
        rendered = pixelated.render()
        sizes = [pixelated.pixel_size]

        while True:
            refined = pixelated.refine()
            if refined is None:
                break
            rendered = refined
            sizes.append(pixelated.pixel_size)

        self.assertEqual(initial_size, 2)
        self.assertEqual(sizes, sorted(set(sizes)))
        self.assertLess(initial_colors, original_colors)
        self.assertEqual(pixelated.pixel_size, min(pixelated.image.size))
        with Image.open(io.BytesIO(rendered)) as final:
            self.assertEqual(
                list(final.convert("RGBA").get_flattened_data()),
                list(pixelated.image.get_flattened_data()),
            )
        self.assertIsNone(pixelated.refine())

    def test_pixel_portrait_uses_double_score_rate(self) -> None:
        self.assertEqual(MODE_RATES["portrait_pixel"], 2)

    def test_pixelated_portrait_caps_large_output_size(self) -> None:
        pixelated = PixelatedPortrait(gradient_png_bytes(1600, 1200))

        self.assertEqual(pixelated.image.size, (1024, 768))
        self.assertEqual(pixelated.pixel_size, 3)


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def test_member_start_mode_preserves_cooldown_across_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = GuessDatabase(Path(directory) / "guess.sqlite3")
            await database.initialize()

            self.assertEqual(
                await database.claim_member_start(456, 1_000, 1_800),
                (False, 0),
            )
            await database.set_member_start_enabled(456, True)
            self.assertEqual(
                await database.claim_member_start(456, 1_100, 1_800),
                (True, 1_700),
            )
            self.assertEqual(
                await database.claim_member_start(456, 2_800, 1_800),
                (True, 0),
            )
            self.assertEqual(
                await database.list_group_settings(),
                [
                    {
                        "group_id": 456,
                        "member_start_enabled": True,
                        "last_member_start_at": 2_800,
                    }
                ],
            )

    async def test_game_settlement_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = GuessDatabase(Path(directory) / "guess.sqlite3")
            await database.initialize()
            player = PlayerScore(
                user_id=123,
                nickname="博士",
                correct_points=6,
                podium_points=30,
                max_combo=4,
                correct_answers=2,
                wrong_answers=1,
                fastest_correct_ms=1250,
            )
            values = dict(
                game_id="same-game",
                season=SeasonIdentity("2026-08", "测试赛季", 1),
                group_id=456,
                mode="portrait",
                completed_questions=30,
                fully_completed=True,
                players=[player],
                winner_ids={123},
            )

            self.assertTrue(await database.settle_game(**values))
            self.assertFalse(await database.settle_game(**values))

            rows = await database.leaderboard("2026-08", 456)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].points, 36)
            self.assertEqual(rows[0].games, 1)
            self.assertEqual(rows[0].wins, 1)
            self.assertEqual(rows[0].correct_answers, 2)
            self.assertEqual(rows[0].wrong_answers, 1)
            self.assertEqual(rows[0].fastest_correct_ms, 1250)

            values["game_id"] = "next-game"
            values["players"] = [
                PlayerScore(
                    user_id=123,
                    nickname="博士",
                    correct_points=3,
                    correct_answers=1,
                    wrong_answers=2,
                    fastest_correct_ms=750,
                )
            ]
            self.assertTrue(await database.settle_game(**values))

            row = await database.player_score("2026-08", 456, 123)
            self.assertIsNotNone(row)
            assert row is not None
            self.assertEqual(row.points, 39)
            self.assertEqual(row.games, 2)
            self.assertEqual(row.correct_answers, 3)
            self.assertEqual(row.wrong_answers, 3)
            self.assertEqual(row.fastest_correct_ms, 750)

    async def test_existing_score_table_adds_answer_statistics(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "guess.sqlite3"
            with closing(sqlite3.connect(path)) as connection:
                connection.execute(
                    """
                    CREATE TABLE guess_season_scores (
                        season_key TEXT NOT NULL,
                        group_id INTEGER NOT NULL,
                        user_id INTEGER NOT NULL,
                        nickname TEXT NOT NULL,
                        points INTEGER NOT NULL DEFAULT 0,
                        games INTEGER NOT NULL DEFAULT 0,
                        wins INTEGER NOT NULL DEFAULT 0,
                        max_combo INTEGER NOT NULL DEFAULT 1,
                        updated_at INTEGER NOT NULL,
                        PRIMARY KEY(season_key, group_id, user_id)
                    )
                    """
                )
                connection.execute(
                    """
                    INSERT INTO guess_season_scores VALUES
                        ('2026-08', 456, 123, '博士', 36, 1, 1, 4, 1)
                    """
                )
                connection.commit()

            database = GuessDatabase(path)
            await database.initialize()

            row = await database.player_score("2026-08", 456, 123)
            self.assertIsNotNone(row)
            assert row is not None
            self.assertEqual(row.correct_answers, 0)
            self.assertEqual(row.wrong_answers, 0)
            self.assertIsNone(row.fastest_correct_ms)

    async def test_operator_alias_crud_persists_normalized_key(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = GuessDatabase(Path(directory) / "guess.sqlite3")
            await database.initialize()
            await database.set_operator_alias(
                alias="苹果派",
                alias_key=normalize_answer("苹果派"),
                operator_id="char_exusiai",
                operator_name="能天使",
                updated_by=123,
            )

            aliases = await database.list_operator_aliases()

            self.assertEqual(len(aliases), 1)
            self.assertEqual(aliases[0].alias, "苹果派")
            self.assertEqual(aliases[0].operator_name, "能天使")
            self.assertEqual(aliases[0].updated_by, 123)
            self.assertTrue(
                await database.delete_operator_alias(normalize_answer("苹果派"))
            )
            self.assertEqual(await database.list_operator_aliases(), [])

    async def test_group_aliases_migrate_to_latest_global_value(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "guess.sqlite3"
            with closing(sqlite3.connect(path)) as connection:
                connection.executescript(
                    """
                    CREATE TABLE operator_aliases (
                        group_id INTEGER NOT NULL,
                        alias_key TEXT NOT NULL,
                        alias TEXT NOT NULL,
                        operator_id TEXT NOT NULL,
                        operator_name TEXT NOT NULL,
                        updated_by INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL,
                        PRIMARY KEY(group_id, alias_key)
                    );
                    INSERT INTO operator_aliases VALUES
                        (100, '苹果派', '苹果派', 'char_exusiai', '能天使', 1, 10),
                        (200, '苹果派', '苹果派', 'char_mountain', '山', 2, 20),
                        (100, '红发天使', '红发天使', 'char_exusiai', '能天使', 1, 30);
                    """
                )
                connection.commit()

            database = GuessDatabase(path)
            await database.initialize()

            aliases = {
                item.alias: item.operator_name
                for item in await database.list_operator_aliases()
            }
            self.assertEqual(aliases, {"苹果派": "山", "红发天使": "能天使"})
            with closing(sqlite3.connect(path)) as connection:
                columns = {
                    str(row[1])
                    for row in connection.execute(
                        "PRAGMA table_info(operator_aliases)"
                    )
                }
            self.assertNotIn("group_id", columns)


class GameConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.database = GuessDatabase(Path(self.temporary.name) / "guess.sqlite3")
        await self.database.initialize()
        self.answer = operator("char_answer", "能天使")
        self.wrong = operator("char_wrong", "推进之王")
        self.catalog = FakeCatalog([self.answer, self.wrong])
        self.config = Config(
            operator_guess_questions=1,
            operator_guess_finish_min=1,
            operator_guess_burst_window_ms=20,
        )
        self.service = GuessGameService(
            self.config,
            self.database,
            self.catalog,  # type: ignore[arg-type]
        )
        self.bot = SimpleNamespace(send_group_message=AsyncMock())

    async def asyncTearDown(self) -> None:
        self.temporary.cleanup()

    def session(self) -> GameSession:
        session = GameSession(
            game_id="game-1",
            group_id=100,
            mode="portrait",
            started_at=0,
            question=PreparedQuestion(
                operator=self.answer,
                mode="portrait",
                image=png_bytes(),
            ),
            accepting_answers=True,
        )
        self.service.active[100] = session
        return session

    def test_round_ranking_groups_all_non_podium_players_once(self) -> None:
        session = self.session()
        session.players = {
            score: PlayerScore(
                user_id=score,
                nickname=f"玩家{score}",
                round_score=score,
            )
            for score in range(6)
        }

        ranking = self.service._round_ranking_text(session)

        self.assertEqual(ranking.count("未上榜："), 1)
        self.assertLess(ranking.index("未上榜："), ranking.index("- 玩家2"))
        self.assertIn("- 玩家1（1 分，最高 1 连击）", ranking)
        self.assertNotIn("玩家0", ranking)

    async def test_simultaneous_correct_answers_only_reward_first_message(self) -> None:
        session = self.session()
        batch = [
            GameInput(10, 1000, 1, "甲", "能天使"),
            GameInput(11, 1000, 2, "乙", "能天使"),
        ]

        keep_running = await self.service._handle_batch(self.bot, session, batch)

        self.assertFalse(keep_running)
        self.assertEqual(set(session.players), {1})
        rows = await self.database.leaderboard(
            self.service.season_identity().key,
            100,
        )
        self.assertEqual([row.user_id for row in rows], [1])
        self.bot.send_group_message.assert_awaited_once()

    async def test_player_stats_include_accuracy_and_fastest_answer(self) -> None:
        session = self.session()
        session.question_started_at = 100.0

        self.assertTrue(
            await self.service._handle_batch(
                self.bot,
                session,
                [
                    GameInput(
                        10,
                        1000,
                        1,
                        "甲",
                        "推进之王",
                        received_at=101.0,
                    )
                ],
            )
        )
        self.assertFalse(
            await self.service._handle_batch(
                self.bot,
                session,
                [
                    GameInput(
                        11,
                        1001,
                        1,
                        "甲",
                        "能天使",
                        received_at=102.345,
                    )
                ],
            )
        )

        stats = await self.service.player_text(100, 1)
        self.assertIn("答对 1 题｜有效作答 2 次｜正确率 50.0%", stats)
        self.assertIn("最快答对 2.345 秒", stats)

    async def test_custom_alias_is_immediately_used_for_answer_matching(self) -> None:
        response = await self.service.add_operator_alias(
            "能天使", "苹果派", 999
        )
        session = self.session()

        keep_running = await self.service._handle_batch(
            self.bot,
            session,
            [GameInput(10, 1000, 1, "甲", "苹果派")],
        )

        self.assertIn("已将 苹果派 添加为 能天使", response)
        self.assertFalse(keep_running)
        self.assertEqual(set(session.players), {1})
        aliases = await self.database.list_operator_aliases()
        self.assertEqual([item.alias for item in aliases], ["苹果派"])

    async def test_multiple_custom_aliases_can_be_added_and_matched(self) -> None:
        response = await self.service.add_operator_aliases(
            "能天使",
            ("苹果派", "红发天使", "苹果派"),
            999,
        )

        self.assertIn("苹果派、红发天使", response)
        self.assertEqual(self.catalog.resolve("苹果派"), self.answer)
        self.assertEqual(self.catalog.resolve("红发天使"), self.answer)
        self.assertEqual(
            self.catalog.custom_aliases_for(self.answer),
            ("苹果派", "红发天使"),
        )
        aliases = await self.database.list_operator_aliases()
        self.assertEqual([item.alias for item in aliases], ["红发天使", "苹果派"])

    async def test_custom_alias_is_global_across_group_sessions(self) -> None:
        await self.service.add_operator_alias("能天使", "苹果派", 999)
        session = self.session()
        session.group_id = 200
        self.service.active = {200: session}

        keep_running = await self.service._handle_batch(
            self.bot,
            session,
            [GameInput(10, 1000, 1, "甲", "苹果派")],
        )

        self.assertFalse(keep_running)
        self.assertEqual(set(session.players), {1})

    async def test_delete_custom_alias_removes_answer_match(self) -> None:
        await self.service.add_operator_alias("能天使", "苹果派", 999)

        response = await self.service.delete_operator_alias("苹果派")

        self.assertIn("已删除 能天使", response)
        self.assertIsNone(self.catalog.resolve("苹果派"))
        self.assertEqual(await self.database.list_operator_aliases(), [])

    async def test_alias_rejects_formal_name_reserved_word_and_conflict(self) -> None:
        formal = await self.service.add_operator_alias(
            "能天使", "推进之王", 999
        )
        reserved = await self.service.add_operator_alias(
            "能天使", "提示", 999
        )
        await self.service.add_operator_alias("能天使", "苹果派", 999)
        conflict = await self.service.add_operator_alias(
            "推进之王", "苹果派", 999
        )

        self.assertIn("正式干员名", formal)
        self.assertIn("操作词", reserved)
        self.assertIn("已是 能天使", conflict)

    async def test_same_name_operator_form_is_accepted(self) -> None:
        alternate = operator("char_answer_alt", "能天使")
        self.catalog.answer_map["能天使"] = alternate
        session = self.session()

        keep_running = await self.service._handle_batch(
            self.bot,
            session,
            [GameInput(10, 1000, 1, "甲", "能天使")],
        )

        self.assertFalse(keep_running)
        self.assertEqual(set(session.players), {1})

    async def test_wrong_answer_burst_sends_one_consolidated_reply(self) -> None:
        self.config.operator_guess_questions = 2
        session = self.session()
        batch = [
            GameInput(10, 1000, 1, "甲", "推进之王"),
            GameInput(11, 1000, 2, "乙", "推进之王"),
        ]

        keep_running = await self.service._handle_batch(self.bot, session, batch)

        self.assertTrue(keep_running)
        self.assertEqual(session.attempts, 2)
        self.bot.send_group_message.assert_awaited_once()
        message = self.bot.send_group_message.await_args.kwargs["message"]
        self.assertIn("本批有 2 次", str(message))

    async def test_member_end_word_does_not_end_or_consume_attempt(self) -> None:
        self.config.operator_guess_questions = 2
        session = self.session()

        keep_running = await self.service._handle_batch(
            self.bot,
            session,
            [GameInput(10, 1000, 1, "普通成员", "不玩了")],
        )

        self.assertTrue(keep_running)
        self.assertTrue(session.accepting_answers)
        self.assertEqual(session.attempts, 0)
        self.bot.send_group_message.assert_not_awaited()

    async def test_admin_end_word_finishes_game(self) -> None:
        session = self.session()

        keep_running = await self.service._handle_batch(
            self.bot,
            session,
            [GameInput(10, 1000, 1, "管理员", "结束", can_end=True)],
        )

        self.assertFalse(keep_running)
        self.assertNotIn(100, self.service.active)
        message = self.bot.send_group_message.await_args.kwargs["message"]
        self.assertIn("管理员 结束了游戏", str(message))

    async def test_pending_selection_end_requires_admin(self) -> None:
        await self.service.begin_selection(100, 1)

        member_response = await self.service.choose_pending(
            self.bot,
            100,
            "不玩了",
            user_id=2,
        )

        self.assertIsNone(member_response)
        self.assertIn(100, self.service.pending)

        admin_response = await self.service.choose_pending(
            self.bot,
            100,
            "结束",
            user_id=2,
            can_end=True,
        )

        self.assertEqual(admin_response, "管理已结束猜干员游戏。")
        self.assertNotIn(100, self.service.pending)

    async def test_pending_selection_ignores_other_member_messages(self) -> None:
        await self.service.begin_selection(100, 1)

        difficulty_response = await self.service.choose_pending(
            self.bot,
            100,
            "困难",
            user_id=2,
        )
        chat_response = await self.service.choose_pending(
            self.bot,
            100,
            "今天吃什么",
            user_id=2,
        )

        self.assertIsNone(difficulty_response)
        self.assertIsNone(chat_response)
        self.assertIn(100, self.service.pending)

    async def test_pending_selection_starter_can_choose_difficulty(self) -> None:
        await self.service.begin_selection(100, 1)

        with patch.object(
            self.service,
            "start_game",
            AsyncMock(return_value=None),
        ) as start_game:
            response = await self.service.choose_pending(
                self.bot,
                100,
                "困难",
                user_id=1,
            )

        self.assertIsNone(response)
        start_game.assert_awaited_once_with(self.bot, 100, "portrait_hard")

    async def test_pending_selection_starter_can_choose_nightmare(self) -> None:
        selection = await self.service.begin_selection(100, 1)

        with patch.object(
            self.service,
            "start_game",
            AsyncMock(return_value=None),
        ) as start_game:
            response = await self.service.choose_pending(
                self.bot,
                100,
                "噩梦",
                user_id=1,
            )

        self.assertIn("【噩梦】", selection)
        self.assertIsNone(response)
        start_game.assert_awaited_once_with(
            self.bot,
            100,
            "portrait_nightmare",
        )

    async def test_pending_selection_starter_can_choose_extreme(self) -> None:
        selection = await self.service.begin_selection(100, 1)

        with patch.object(
            self.service,
            "start_game",
            AsyncMock(return_value=None),
        ) as start_game:
            response = await self.service.choose_pending(
                self.bot,
                100,
                "极难",
                user_id=1,
            )

        self.assertIn("【极难】", selection)
        self.assertIsNone(response)
        start_game.assert_awaited_once_with(self.bot, 100, "portrait_extreme")

    async def test_pending_selection_reports_disabled_pixel_mode(self) -> None:
        await self.service.begin_selection(100, 1)

        response = await self.service.choose_pending(
            self.bot,
            100,
            "像素",
            user_id=1,
        )

        self.assertEqual(
            response,
            "像素立绘模式已禁用。改选"
            "【初级】、【困难】、【极难】、【噩梦】或【中级】。",
        )
        self.assertIn(100, self.service.pending)

    async def test_pending_selection_starter_invalid_text_cancels(self) -> None:
        await self.service.begin_selection(100, 1)

        response = await self.service.choose_pending(
            self.bot,
            100,
            "今天吃什么",
            user_id=1,
        )

        self.assertEqual(response, "没有识别到难度，游戏取消。")
        self.assertNotIn(100, self.service.pending)

    async def test_correct_result_is_sent_before_slow_next_question(self) -> None:
        self.config.operator_guess_questions = 2
        session = self.session()
        next_question_started = asyncio.Event()
        release_next_question = asyncio.Event()

        async def slow_next_question(*args: object, **kwargs: object) -> bool:
            next_question_started.set()
            await release_next_question.wait()
            return True

        with patch.object(
            self.service,
            "_next_question",
            side_effect=slow_next_question,
        ):
            task = asyncio.create_task(
                self.service._handle_batch(
                    self.bot,
                    session,
                    [GameInput(10, 1000, 1, "甲", "能天使")],
                )
            )
            await asyncio.wait_for(next_question_started.wait(), timeout=1)

            self.bot.send_group_message.assert_awaited_once()
            message = self.bot.send_group_message.await_args.kwargs["message"]
            self.assertIn("回答正确", str(message))
            self.assertIn("下一题准备中", str(message))

            release_next_question.set()
            self.assertTrue(await asyncio.wait_for(task, timeout=1))

    async def test_failed_prefetch_is_replaced_by_fresh_question(self) -> None:
        session = self.session()

        async def failed_prefetch() -> PreparedQuestion:
            raise CatalogError("temporary failure")

        session.prefetch_task = asyncio.create_task(failed_prefetch())
        session.prefetch_started_at = asyncio.get_running_loop().time()
        await asyncio.sleep(0)
        fresh_question = PreparedQuestion(
            operator=self.wrong,
            mode="portrait",
            image=png_bytes(),
        )
        self.catalog.prepare_question = AsyncMock(  # type: ignore[attr-defined]
            return_value=fresh_question
        )

        question = await self.service._prepare_question(session)

        self.assertIs(question, fresh_question)
        self.assertIs(session.question, fresh_question)
        self.catalog.prepare_question.assert_awaited_once()  # type: ignore[attr-defined]

    async def test_duplicate_message_sequence_is_not_enqueued_twice(self) -> None:
        session = self.session()
        item = GameInput(10, 1000, 1, "甲", "能天使")

        self.assertTrue(await self.service.enqueue(100, item))
        self.assertFalse(await self.service.enqueue(100, item))
        self.assertEqual(session.queue.qsize(), 1)

    async def test_hint_is_deduplicated_until_slow_response_finishes(self) -> None:
        session = self.session()
        send_started = asyncio.Event()
        release_send = asyncio.Event()

        async def slow_send_group_message(**kwargs: object) -> None:
            send_started.set()
            await release_send.wait()

        self.bot.send_group_message.side_effect = slow_send_group_message
        self.assertTrue(
            await self.service.enqueue(
                100,
                GameInput(10, 1000, 1, "甲", "提示"),
            )
        )
        self.assertFalse(
            await self.service.enqueue(
                100,
                GameInput(11, 1000, 2, "乙", "提示"),
            )
        )
        queued = await session.queue.get()
        task = asyncio.create_task(
            self.service._handle_batch(self.bot, session, [queued])
        )
        await asyncio.wait_for(send_started.wait(), timeout=1)

        self.assertFalse(
            await self.service.enqueue(
                100,
                GameInput(12, 1000, 3, "丙", "提示"),
            )
        )
        release_send.set()
        self.assertTrue(await asyncio.wait_for(task, timeout=1))
        self.assertTrue(
            await self.service.enqueue(
                100,
                GameInput(13, 1000, 4, "丁", "提示"),
            )
        )

    async def test_queued_answer_is_bound_to_the_current_round(self) -> None:
        session = self.session()
        item = GameInput(10, 1000, 1, "甲", "能天使")

        self.assertTrue(await self.service.enqueue(100, item))
        queued = await session.queue.get()
        session.completed_questions += 1

        self.assertNotEqual(queued.round_token, session.completed_questions)

    async def test_answers_are_rejected_while_next_question_is_preparing(self) -> None:
        session = self.session()
        session.accepting_answers = False

        accepted = await self.service.enqueue(
            100,
            GameInput(10, 1000, 1, "甲", "能天使"),
        )

        self.assertFalse(accepted)
        self.assertTrue(session.queue.empty())

    async def test_start_send_failure_does_not_leave_ghost_session(self) -> None:
        failing_bot = SimpleNamespace(
            send_group_message=AsyncMock(side_effect=RuntimeError("offline"))
        )

        error = await self.service.start_game(failing_bot, 100, "portrait")

        self.assertEqual(error, "开局消息没有送达。稍后再试。")
        self.assertNotIn(100, self.service.active)

    async def test_retain_groups_cancels_disabled_group_sessions(self) -> None:
        task_cancelled = asyncio.Event()
        prefetch_cancelled = asyncio.Event()

        async def wait_until_cancelled(cancelled: asyncio.Event) -> None:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        disabled = self.session()
        disabled.task = asyncio.create_task(wait_until_cancelled(task_cancelled))
        disabled.prefetch_task = asyncio.create_task(
            wait_until_cancelled(prefetch_cancelled)  # type: ignore[arg-type]
        )
        disabled_task = disabled.task
        disabled_prefetch = disabled.prefetch_task
        enabled = GameSession(
            game_id="game-2",
            group_id=200,
            mode="portrait",
            started_at=0,
        )
        self.service.active[200] = enabled
        self.service.pending[201] = PendingChoice(starter_id=1, expires_at=100)
        self.service.pending[300] = PendingChoice(starter_id=1, expires_at=100)
        await asyncio.sleep(0)

        await self.service.retain_groups({200, 201})

        self.assertEqual(self.service.active, {200: enabled})
        self.assertEqual(set(self.service.pending), {201})
        self.assertTrue(task_cancelled.is_set())
        self.assertTrue(prefetch_cancelled.is_set())
        self.assertTrue(disabled_task.cancelled())
        self.assertTrue(disabled_prefetch.cancelled())
        self.assertIsNone(disabled.prefetch_task)

    def test_hard_portrait_round_header_still_calls_it_portrait(self) -> None:
        session = self.session()
        session.mode = "portrait_hard"

        header = self.service._round_header(session)

        self.assertIn("这是哪位干员的立绘？", header)
        self.assertNotIn("困难立绘？", header)

    def test_pixel_portrait_round_header_still_calls_it_portrait(self) -> None:
        session = self.session()
        session.mode = "portrait_pixel"

        header = self.service._round_header(session)

        self.assertIn("这是哪位干员的立绘？", header)
        self.assertNotIn("像素立绘？", header)

    def test_nightmare_portrait_round_header_still_calls_it_portrait(self) -> None:
        session = self.session()
        session.mode = "portrait_nightmare"

        header = self.service._round_header(session)

        self.assertIn("这是哪位干员的立绘？", header)
        self.assertNotIn("噩梦立绘？", header)

    def test_extreme_portrait_round_header_still_calls_it_portrait(self) -> None:
        session = self.session()
        session.mode = "portrait_extreme"

        header = self.service._round_header(session)

        self.assertIn("这是哪位干员的立绘？", header)
        self.assertNotIn("极难立绘？", header)

    async def test_nightmare_portrait_hint_expands_without_changing_effect(
        self,
    ) -> None:
        session = self.session()
        session.mode = "portrait_nightmare"
        nightmare = NightmarePortrait(
            gradient_png_bytes(),
            effect="false_color",
        )
        session.question = PreparedQuestion(
            operator=self.answer,
            mode="portrait_nightmare",
            image=nightmare.render(),
            media_state=nightmare,
        )
        before = tuple(nightmare.cropper.size)

        text, image, changed = await self.service._apply_hint(
            session,
            GameInput(10, 1000, 1, "甲", "提示"),
        )

        self.assertTrue(changed)
        self.assertIsNotNone(image)
        self.assertGreater(nightmare.cropper.size[0], before[0])
        self.assertGreater(nightmare.cropper.size[1], before[1])
        self.assertEqual(nightmare.effect, "false_color")
        self.assertIn("视野扩大", text)

    async def test_nightmare_color_band_hint_refines_color_positions(self) -> None:
        session = self.session()
        session.mode = "portrait_nightmare"
        nightmare = NightmarePortrait(
            gradient_png_bytes(),
            effect="color_bands",
        )
        session.question = PreparedQuestion(
            operator=self.answer,
            mode="portrait_nightmare",
            image=nightmare.render(),
            media_state=nightmare,
        )

        text, image, changed = await self.service._apply_hint(
            session,
            GameInput(10, 1000, 1, "甲", "提示"),
        )

        self.assertTrue(changed)
        self.assertIsNotNone(image)
        self.assertEqual(nightmare.hint_level, 1)
        self.assertIn("色带分区更细", text)
        self.assertIn("颜色位置更精确", text)
        self.assertNotIn("原图细节", text)

    async def test_extreme_portrait_hint_restores_tiles_and_expands(self) -> None:
        session = self.session()
        session.mode = "portrait_extreme"
        jigsaw = JigsawPortrait(gradient_png_bytes())
        session.question = PreparedQuestion(
            operator=self.answer,
            mode="portrait_extreme",
            image=jigsaw.render(),
            media_state=jigsaw,
        )
        before = tuple(jigsaw.cropper.size)

        text, image, changed = await self.service._apply_hint(
            session,
            GameInput(10, 1000, 1, "甲", "提示"),
        )

        self.assertTrue(changed)
        self.assertIsNotNone(image)
        self.assertEqual(len(jigsaw.restored_tiles), 4)
        self.assertGreater(jigsaw.cropper.size[0], before[0])
        self.assertGreater(jigsaw.cropper.size[1], before[1])
        self.assertIn("恢复了部分拼图并扩大视野", text)

    async def test_pixel_portrait_hint_refines_image(self) -> None:
        session = self.session()
        session.mode = "portrait_pixel"
        pixelated = PixelatedPortrait(gradient_png_bytes())
        session.question = PreparedQuestion(
            operator=self.answer,
            mode="portrait_pixel",
            image=pixelated.render(),
            media_state=pixelated,
        )
        before = pixelated.pixel_size

        text, image, changed = await self.service._apply_hint(
            session,
            GameInput(10, 1000, 1, "甲", "提示"),
        )

        self.assertTrue(changed)
        self.assertIsNotNone(image)
        self.assertGreater(pixelated.pixel_size, before)
        self.assertIn("变得更清晰", text)
        self.assertEqual(session.round_penalty, -2)
        self.assertEqual(session.total_penalty, -2)

    def test_default_season_rolls_by_calendar_month(self) -> None:
        identity = self.service.season_identity(
            datetime(2026, 8, 18, 12, tzinfo=ZoneInfo("Asia/Shanghai"))
        )
        self.assertEqual(identity.key, "2026-08")
        self.assertEqual(identity.name, "2026年8月赛季")


if __name__ == "__main__":
    unittest.main()
