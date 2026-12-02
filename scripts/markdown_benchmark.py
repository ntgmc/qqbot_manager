#!/usr/bin/env python3
"""Measure Markdown bursts alongside SQLite reads/writes on temporary data.

Run: uv run --frozen python scripts/markdown_benchmark.py --runs 3 --burst 32
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch


CONTENT = "## 命令帮助\n\n" + "\n".join(
    f"- 命令{index} <QQ号|@成员>：查看群设置与成员信息。" for index in range(40)
)


def summary(samples: list[float]) -> dict[str, float]:
    ordered = sorted(samples)
    return {
        "median_ms": round(statistics.median(samples), 3),
        "p95_ms": round(ordered[max(0, (len(ordered) * 95 + 99) // 100 - 1)], 3),
        "max_ms": round(max(samples), 3),
    }


async def benchmark(args: argparse.Namespace, directory: Path) -> dict:
    import nonebot

    nonebot.logger.remove()
    nonebot.init(driver="~none", management_group_id=1000, owner_user_id=2000, log_level="ERROR")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from plugins.bot_core import markdown, messages
    from plugins.bot_core.database import Database
    from PIL import __version__ as pillow_version

    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=args.io_workers))
    database = Database(directory / "probe.sqlite3")
    await database._write(lambda c: c.execute("CREATE TABLE probes (value INTEGER)"))
    original_renderer = messages.render_markdown_to_pngs
    cached_pngs = messages._render_pngs
    uncached_font = markdown._font_path.__wrapped__
    original_pngs = None
    results = {}

    async def database_probe() -> float:
        started = time.perf_counter()
        await database._write(lambda c: c.execute("INSERT INTO probes VALUES (1)"))
        assert await database._read(lambda c: c.execute("SELECT COUNT(*) FROM probes").fetchone()[0]) > 0
        return (time.perf_counter() - started) * 1000

    def uncached_pngs(content, font_path, max_width, max_height):
        with tempfile.TemporaryDirectory(prefix="qqbot-markdown-") as output:
            paths = messages.render_markdown_to_pngs(
                content, Path(output) / "block.png", font_path=font_path,
                max_width=max_width, max_height=max_height,
            )
            return tuple(path.read_bytes() for path in paths)

    results["idle_database"] = summary([await database_probe() for _ in range(20)])
    try:
        for mode in ("shared_uncached", "isolated_uncached", "isolated_cached"):
            results[mode] = {}
            for workload in ("repeated", "unique"):
                render_count = 0

                def render(*positional, **keywords):
                    nonlocal render_count
                    render_count += 1
                    return original_renderer(*positional, **keywords)

                rendering = asyncio.to_thread if mode == "shared_uncached" else markdown.run_render_job
                font_resolver = uncached_font if mode == "shared_uncached" else markdown._font_path
                with (
                    patch.object(messages, "run_render_job", rendering),
                    patch.object(messages, "_render_pngs", cached_pngs if mode == "isolated_cached" else uncached_pngs),
                    patch.object(messages, "render_markdown_to_pngs", side_effect=render),
                    patch.object(markdown, "_font_path", font_resolver),
                ):
                    # Prime fonts/code paths; compare actual PNGs across modes before timing.
                    messages._render_cache.clear()
                    image = await messages.render_message(messages.Markdown(CONTENT))
                    assert image and all(segment.type == "image" for segment in image)
                    if original_pngs is None:
                        original_pngs = image
                    assert image == original_pngs
                    singles, bursts, database_times, completion_times = [], [], [], []
                    for _ in range(args.runs):
                        messages._render_cache.clear()
                        started = time.perf_counter()
                        await messages.render_message(messages.Markdown(CONTENT))
                        singles.append((time.perf_counter() - started) * 1000)
                        messages._render_cache.clear()
                        render_count = 0
                        burst_started = time.perf_counter()

                        async def request(index: int) -> None:
                            content = CONTENT if workload == "repeated" else CONTENT + f"\n\n请求 {index}"
                            result = await messages.render_message(messages.Markdown(content))
                            assert result and all(segment.type == "image" for segment in result)
                            completion_times.append((time.perf_counter() - burst_started) * 1000)

                        tasks = [asyncio.create_task(request(index)) for index in range(args.burst)]
                        await asyncio.sleep(0)
                        database_times.append(await database_probe())
                        await asyncio.gather(*tasks)
                        bursts.append((time.perf_counter() - burst_started) * 1000)
                        expected = 1 if mode == "isolated_cached" and workload == "repeated" else args.burst
                        assert render_count == expected, (mode, workload, render_count, expected)
                    results[mode][workload] = {
                        "cold_single": summary(singles), "burst": summary(bursts),
                        "request_completion": summary(completion_times),
                        "database_during_burst": summary(database_times),
                        "renders_per_burst": render_count,
                    }
    finally:
        await asyncio.to_thread(markdown.RENDER_EXECUTOR.shutdown, wait=True, cancel_futures=True)
        messages._render_cache.clear()
    return {
        "python": sys.version.split()[0], "pillow": pillow_version,
        "help_items": 40, "burst": args.burst, "runs": args.runs,
        "io_workers": args.io_workers, "render_workers": 1, "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--burst", type=int, default=32)
    parser.add_argument("--io-workers", type=int, default=32)
    args = parser.parse_args()
    if min(args.runs, args.burst, args.io_workers) < 1:
        parser.error("--runs, --burst and --io-workers must be positive")
    with tempfile.TemporaryDirectory(prefix="qqbot-markdown-benchmark-") as directory:
        result = asyncio.run(benchmark(args, Path(directory)))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
