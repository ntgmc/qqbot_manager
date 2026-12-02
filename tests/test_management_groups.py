from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import nonebot

nonebot.init(driver="~none", management_group_id=1000, owner_user_id=2000)
nonebot.require("plugins.bot_core")

from plugins.bot_core.database import Database, MIGRATION_V27, MIGRATION_V28


class SuperAdminGroupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Database(Path(directory.name) / "groups.sqlite3")
        await self.database.initialize()

    async def test_memberships_persist_and_follow_group_deletion(self) -> None:
        project = await self.database.create_management_group("项目A", 2000)
        await self.database.set_super_admin_management_groups(
            user_id=2001, management_group_ids=[1, project], actor_id=2000,
        )
        await self.database.set_super_admin_management_groups(
            user_id=2002, management_group_ids=[project], actor_id=2000,
        )
        await self.database.initialize()
        self.assertEqual(await self.database.list_super_admin_management_groups(), {
            2001: [1, project], 2002: [project],
        })
        with closing(sqlite3.connect(self.database.path)) as connection:
            self.assertIsNotNone(connection.execute(
                "SELECT version FROM schema_migrations WHERE version = ?", (MIGRATION_V27,),
            ).fetchone())
        await self.database.delete_management_group(project)
        self.assertEqual(await self.database.list_super_admin_management_groups(), {2001: [1]})
        await self.database.set_super_admin_management_groups(
            user_id=2001, management_group_ids=[], actor_id=2000,
        )
        self.assertEqual(await self.database.list_super_admin_management_groups(), {})

    async def test_old_per_group_web_permissions_are_removed_without_changing_memberships(self) -> None:
        await self.database.set_super_admin_management_groups(user_id=2001, management_group_ids=[1], actor_id=2000)
        with closing(sqlite3.connect(self.database.path)) as connection:
            connection.execute("CREATE TABLE web_group_permissions (group_id INTEGER PRIMARY KEY, super_admin_access INTEGER)")
            connection.execute("INSERT INTO web_group_permissions VALUES (2101, 0)")
            connection.commit()
        await self.database.initialize()
        with closing(sqlite3.connect(self.database.path)) as connection:
            self.assertIsNone(connection.execute("SELECT name FROM sqlite_master WHERE name = 'web_group_permissions'").fetchone())
            self.assertIsNotNone(connection.execute("SELECT version FROM schema_migrations WHERE version = ?", (MIGRATION_V28,)).fetchone())
        self.assertEqual(await self.database.list_super_admin_management_groups(), {2001: [1]})

    async def test_failed_replacement_preserves_previous_memberships(self) -> None:
        await self.database.set_super_admin_management_groups(
            user_id=2001, management_group_ids=[1], actor_id=2000,
        )
        for group_ids in ([9999], [1, 1]):
            with self.subTest(group_ids=group_ids), self.assertRaises(sqlite3.IntegrityError):
                await self.database.set_super_admin_management_groups(
                    user_id=2001, management_group_ids=group_ids, actor_id=2000,
                )
            self.assertEqual(await self.database.list_super_admin_management_groups(), {2001: [1]})
