from __future__ import annotations

import os
import re

from plugins.bot_core.config import Config


EXPORT_NAME = re.compile(r"messages_[1-9]\d*_-?\d+_-?\d+_(?P<created>\d+)\.csv")
REPORT_NAME = re.compile(r"analysis_[1-9]\d*_-?\d+_-?\d+_(?P<created>\d+)(?:\.md|(?:_[1-9]\d*)?\.png)")


def purge_generated_files(config: Config, *, cutoff: int) -> int:
    """Delete only expired bot-generated files directly inside the configured directories."""
    deleted = 0
    for directory, pattern in (
        (config.export_directory, EXPORT_NAME),
        (config.analysis_report_directory, REPORT_NAME),
    ):
        if directory.is_symlink() or not directory.exists():
            continue
        with os.scandir(directory) as entries:
            for entry in entries:
                match = pattern.fullmatch(entry.name)
                if match is None or int(match["created"]) >= cutoff:
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    # A restored or still-written file gets a full retention window.
                    if entry.stat(follow_symlinks=False).st_mtime >= cutoff:
                        continue
                    os.unlink(entry.path)
                    deleted += 1
                except FileNotFoundError:
                    continue
    return deleted
