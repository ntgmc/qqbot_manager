#!/usr/bin/env python3
"""Measure MAA download/ZIP peak RSS in isolated processes, without network access.

Run: .venv/bin/python scripts/maa_resource_benchmark.py --runs 3
Synthetic fixtures model large installer binaries and resource snapshots; they do
not establish production package sizes or a production memory bottleneck.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


SHA = "a" * 40
CASES = ("installer", "resource", "corrupt", "high_ratio", "cancelled")


def make_fixtures(directory: Path, size_mib: int) -> None:
    generator = random.Random(13)
    for case in ("installer", "resource", "high_ratio"):
        with ZipFile(directory / f"{case}.zip", "w", compression=ZIP_DEFLATED) as archive:
            files = 4 if case == "installer" else 32 if case == "resource" else 1
            for index in range(files):
                name = f"MaaResource-{SHA}/resource/{index}.bin" if case == "resource" else f"{index}.bin"
                remaining = size_mib * 1024 * 1024 // files
                with archive.open(name, "w") as output:
                    while remaining:
                        block_size = min(remaining, 256 * 1024)
                        block = b"\0" * block_size if case == "high_ratio" else generator.randbytes(block_size)
                        output.write(block)
                        remaining -= block_size
    with ZipFile(directory / "corrupt.zip", "w") as archive:
        archive.writestr("broken.bin", b"ORIGINAL_CONTENT")
    path = directory / "corrupt.zip"
    path.write_bytes(path.read_bytes().replace(b"ORIGINAL_CONTENT", b"CORRUPT_CONTENT!"))


async def measure(args: argparse.Namespace) -> dict:
    import resource
    import httpx
    import nonebot

    nonebot.init(driver="~none", management_group_id=1000, owner_user_id=2000)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from plugins.maa_download.client import MaaReleaseClient, MaaReleaseError, MirrorStatus, ReleaseAsset, ResourceUpdate
    from plugins.maa_download.config import Config

    root = Path(args.worker)
    path = args.archive.resolve(strict=True) if args.archive else root / ("installer.zip" if args.case == "cancelled" else f"{args.case}.zip")
    progress_bytes = 0
    stream_closed = False

    class FileStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            with path.open("rb") as file:
                while chunk := file.read(64 * 1024):
                    yield chunk
                    if args.case == "cancelled" and progress_bytes >= path.stat().st_size // 2:
                        raise asyncio.CancelledError

        async def aclose(self):
            nonlocal stream_closed
            stream_closed = True

    def progress(stage, host, downloaded, total):
        nonlocal progress_bytes
        progress_bytes = max(progress_bytes, downloaded)

    with tempfile.TemporaryDirectory(prefix="maa-benchmark-", dir=root) as directory:
        temporary_root = Path(directory)
        tempfile.tempdir = directory
        shared = temporary_root / "shared"
        config = Config(
            maa_upload_shared_directory=shared if args.shared else None,
            maa_zip_max_file_bytes=1024 * 1024 if args.case == "high_ratio" else 4 * 1024 ** 3,
        )
        status = MirrorStatus("mirror.example", "", "https://mirror.example/file.zip", True, 1)
        asset = ResourceUpdate(args.resource_sha or SHA, "2026-10-09").asset if args.case == "resource" else ReleaseAsset(
            "MAA-test-win-x64.zip", path.stat().st_size,
            "https://github.com/MaaAssistantArknights/MaaRelease/releases/download/test/MAA-test-win-x64.zip",
        )
        started = time.perf_counter()
        outcome = "success"
        output_bytes = 0
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=FileStream(), headers={"Content-Length": str(path.stat().st_size)}),
        )) as http:
            client = MaaReleaseClient(config, http)

            async def mirrors(_):
                return None, (status,)

            client.resolve_mirrors = mirrors
            try:
                result = await client.download_asset(asset, progress=progress)
                if isinstance(result, Path):
                    output_bytes = result.stat().st_size
                    result.unlink()
                else:
                    output_bytes = len(result)
                    if args.shared:
                        shared.mkdir(parents=True, exist_ok=True)
                        # Match the original shared-upload preparation after a byte download.
                        with tempfile.NamedTemporaryFile(dir=shared) as file:
                            file.write(result)
            except MaaReleaseError:
                outcome = "rejected"
            except asyncio.CancelledError:
                outcome = "cancelled"
        elapsed = time.perf_counter() - started
        temporary_files = sum(entry.is_file() for entry in temporary_root.rglob("*"))
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if sys.platform == "darwin":
            rss /= 1024
        return {
            "case": args.case, "mode": "shared" if args.shared else "binary", "outcome": outcome,
            "input_bytes": path.stat().st_size, "output_bytes": output_bytes,
            "peak_rss_mib": round(rss / 1024, 2), "seconds": round(elapsed, 3),
            "temporary_files_after_cleanup": temporary_files, "response_closed": stream_closed,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--size-mib", type=int, default=64)
    parser.add_argument("--shared", action="store_true")
    parser.add_argument("--archive", type=Path, help="Use a local installer ZIP instead of synthetic fixtures")
    parser.add_argument("--resource-sha", help="Treat --archive as a resource snapshot with this 40-character SHA")
    parser.add_argument("--worker", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--case", choices=CASES, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.runs < 1 or args.size_mib < 1:
        parser.error("runs and size-mib must be positive")
    if args.resource_sha and (not args.archive or len(args.resource_sha) != 40 or any(char not in "0123456789abcdef" for char in args.resource_sha)):
        parser.error("resource-sha requires --archive and a 40-character lowercase hexadecimal SHA")
    if args.worker:
        print(json.dumps(asyncio.run(measure(args))))
        return
    with tempfile.TemporaryDirectory(prefix="maa-fixtures-") as directory:
        root = Path(directory)
        if not args.archive:
            make_fixtures(root, args.size_mib)
        cases = ("resource" if args.resource_sha else "installer",) if args.archive else CASES
        for case in cases:
            samples = []
            for _ in range(args.runs):
                command = [sys.executable, str(Path(__file__).resolve()), "--worker", directory, "--case", case]
                if args.shared:
                    command.append("--shared")
                if args.archive:
                    command.extend(("--archive", str(args.archive.resolve(strict=True))))
                if args.resource_sha:
                    command.extend(("--resource-sha", args.resource_sha))
                process = subprocess.run(command, check=True, capture_output=True, text=True, timeout=60)
                samples.append(json.loads(process.stdout.splitlines()[-1]))
            result = dict(samples[0])
            result.update(
                runs=args.runs, fixture="local_archive" if args.archive else "synthetic",
                fixture_mib=None if args.archive else args.size_mib,
                peak_rss_mib=round(statistics.median(sample["peak_rss_mib"] for sample in samples), 2),
                seconds=round(statistics.median(sample["seconds"] for sample in samples), 3),
                temporary_files_after_cleanup=max(sample["temporary_files_after_cleanup"] for sample in samples),
                response_closed=all(sample["response_closed"] for sample in samples),
            )
            print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
