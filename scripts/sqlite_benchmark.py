#!/usr/bin/env python3
"""Compare real database APIs on temporary synthetic data; never opens production data.

Run: uv run --frozen python scripts/sqlite_benchmark.py --runs 5
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import statistics
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch


MEMBER_SQL = (
    "SELECT sender_id, event_time, plaintext, segments_json FROM messages "
    "WHERE group_id = ? AND sender_id = ? AND recalled = 0 "
    "ORDER BY message_seq DESC LIMIT ?"
)


async def measure(operation, runs: int) -> dict[str, float]:
    await operation()
    samples = []
    for _ in range(runs):
        started = time.perf_counter()
        await operation()
        samples.append((time.perf_counter() - started) * 1000)
    return {"median_ms": statistics.median(samples), "min_ms": min(samples), "max_ms": max(samples)}


async def benchmark(args: argparse.Namespace, directory: Path) -> dict:
    import nonebot

    nonebot.init(driver="~none", management_group_id=1000, owner_user_id=2000, log_level="ERROR")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from plugins.bot_core.database import Database
    from plugins.bot_core import web_admin

    baseline = Database(directory / "baseline.sqlite3")
    await baseline.initialize()
    ids = list(range(2101, 2201))

    def seed(connection: sqlite3.Connection) -> None:
        connection.execute("DROP INDEX idx_messages_member_seq")
        connection.execute("DROP INDEX idx_messages_event_time")
        connection.executemany(
            "INSERT INTO messages(bot_id, group_id, sender_id, message_seq, event_time, "
            "plaintext, segments_json, received_at) VALUES (99, ?, ?, ?, ?, 'message', '[]', ?)",
            ((2101 if i % 5 else 2101 + i % 100, 10000 + i % 1000, i, i, i)
             for i in range(args.messages)),
        )
        connection.executemany(
            "INSERT INTO qa_entries(scope_type, scope_id, match_mode, question, normalized_question, "
            "answer_text, answer_images_json, created_by, updated_by, created_at, updated_at) "
            "VALUES ('group', ?, 'fuzzy', 'question', 'question', ?, '[]', 2000, 2000, 1, 1)",
            ((group_id, "answer" * 700) for group_id in ids for _ in range(10)),
        )

    await baseline._write(seed)
    indexed = Database(directory / "indexed.sqlite3")

    def copy_database(connection: sqlite3.Connection) -> None:
        with closing(sqlite3.connect(indexed.path)) as destination:
            connection.backup(destination)

    await baseline._read(copy_database)
    await indexed.initialize()

    async def previous_snapshots():
        async def group(group_id):
            return await asyncio.gather(
                indexed.get_group_setting(group_id), indexed.get_verification_setting(group_id),
                indexed.list_verification_questions(group_id), indexed.list_forbidden_words(group_id),
                indexed.list_whitelist(group_id), indexed.list_qa_entries(scope_type="group", scope_id=group_id),
                indexed.count_active_violations(group_id=group_id),
            )
        return await asyncio.gather(*(group(group_id) for group_id in ids))

    async def manager_state():
        with (
            patch.object(web_admin, "store", indexed),
            patch.object(web_admin.plugin_settings, "allowed_group_ids", return_value=set(ids)),
        ):
            return await web_admin._manager_management_state()

    snapshots = await indexed.list_group_management_snapshots(ids)
    previous = await previous_snapshots()
    assert [row["qa_count"] for row in snapshots] == [len(row[5]) for row in previous] == [10] * 100
    query_counts = {}
    connect = indexed._connect
    for name, operation in (
        ("previous", previous_snapshots),
        ("batch", lambda: indexed.list_group_management_snapshots(ids)),
    ):
        statements = []

        def traced_connect():
            connection = connect()
            connection.set_trace_callback(statements.append)
            return connection

        with patch.object(indexed, "_connect", side_effect=traced_connect) as connections:
            await operation()
        query_counts[name] = {"connections": connections.call_count, "statements": len(statements)}
    assert query_counts == {
        "previous": {"connections": 700, "statements": 900},
        "batch": {"connections": 1, "statements": 7},
    }
    result = {
        "query_counts": query_counts,
        "python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version,
        "messages": args.messages, "senders": 1000, "groups": len(ids), "qa_entries": 1000, "runs": args.runs,
        "old_group_reads": await measure(previous_snapshots, args.runs),
        "batch_100_groups": await measure(lambda: indexed.list_group_management_snapshots(ids), args.runs),
        "selected_group": await measure(lambda: indexed.list_group_management_snapshots(ids[:1]), args.runs),
        "web_manager_100_groups": await measure(manager_state, args.runs),
        "open_thread_select1": await measure(lambda: indexed._read(lambda c: c.execute("SELECT 1").fetchone()), 100),
    }
    loop = asyncio.get_running_loop()
    with ThreadPoolExecutor(max_workers=1) as worker:
        connection = await loop.run_in_executor(worker, indexed._connect)
        try:
            async def persistent_read(operation):
                return await loop.run_in_executor(worker, operation, connection)

            with patch.object(indexed, "_read", persistent_read):
                result["persistent_thread_select1"] = await measure(
                    lambda: indexed._read(lambda c: c.execute("SELECT 1").fetchone()), 100,
                )
                result["persistent_selected_group"] = await measure(
                    lambda: indexed.list_group_management_snapshots(ids[:1]), args.runs,
                )
                result["persistent_batch_100_groups"] = await measure(
                    lambda: indexed.list_group_management_snapshots(ids), args.runs,
                )
                result["persistent_web_manager_100_groups"] = await measure(manager_state, args.runs)
        finally:
            await loop.run_in_executor(worker, connection.close)

    writes = [{
        "bot_id": 99, "group_id": 2101 + i % 100, "sender_id": 10000 + i % 1000,
        "message_seq": args.messages + i, "event_time": args.messages + i,
        "plaintext": "new message", "segments_json": "[]",
    } for i in range((args.runs + 1) * 1000)]
    member_results = []
    for name, database in (("without_indexes", baseline), ("with_indexes", indexed)):
        with closing(database._connect()) as connection:
            parameters = (2101, 10001, 20)
            expected = connection.execute(MEMBER_SQL, parameters).fetchall()
            assert len(expected) == 20
            member_results.append([tuple(row) for row in expected])
            samples = []
            for _ in range(51):
                started = time.perf_counter()
                assert connection.execute(MEMBER_SQL, parameters).fetchall() == expected
                samples.append((time.perf_counter() - started) * 1000)
            plans = {
                "member": [row[3] for row in connection.execute("EXPLAIN QUERY PLAN " + MEMBER_SQL, parameters)],
                "expiry": [row[3] for row in connection.execute(
                    "EXPLAIN QUERY PLAN DELETE FROM messages WHERE event_time < ?", (args.messages // 5,),
                )],
            }
        offset = 0

        async def write_batch():
            nonlocal offset
            batch = writes[offset:offset + 1000]
            offset += 1000
            await database.save_messages(batch)

        result[name] = {
            "member_query_median_ms": statistics.median(samples),
            "query_plans": plans,
            "write_1000_messages": await measure(write_batch, args.runs),
        }
        await database._read(lambda c: c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall())
        result[name]["database_bytes_after_writes"] = database.path.stat().st_size
    assert member_results[0] == member_results[1]
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--messages", type=int, default=100_000)
    args = parser.parse_args()
    if args.runs < 1 or args.messages < 20_000:
        parser.error("--runs must be positive and --messages must be at least 20000")
    with tempfile.TemporaryDirectory(prefix="qqbot-sqlite-benchmark-") as directory:
        result = asyncio.run(benchmark(args, Path(directory)))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
