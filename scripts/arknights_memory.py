#!/usr/bin/env python3
"""Prepare Arknights source material and import it into an isolated A_Memorix copy.

The preparation step never calls an LLM. The import step uses MaiBot's own SDK;
it may call the configured embedding endpoint, but never a text-generation model.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from urllib.parse import quote

import tomllib

REPOSITORY = "https://github.com/Kengxxiao/ArknightsGameData.git"
EXCEL = "zh_CN/gamedata/excel"
TABLES = ("character_table.json", "handbook_info_table.json")
KALTSIT_TABLES = (
    "charword_table.json", "skill_table.json", "uniequip_table.json", "skin_table.json",
    "battle_equip_table.json", "building_data.json", "char_meta_table.json",
)
KALTSIT_IDS = ("char_003_kalts", "char_1052_kalts2")
KALTSIT_RELATED_IDS = (
    "char_4179_monstr",
    "token_10002_kalts_mon3tr",
    "token_10068_kalts2_mtship",
    "trap_306_izklst",
    "trap_624_xb2mtr",
)
MON3TR_IDS = (
    "char_4179_monstr",
    "token_10002_kalts_mon3tr",
    "trap_624_xb2mtr",
)
SOURCE_TYPES = ("arknights_game_data",)
MARKUP = re.compile(r"</?(?:[@$a-zA-Z][^>]*)?>")
SPEAKER = re.compile(r'^\[name="([^"]+)"\]\s*(.+)$')
DIRECTIVE = re.compile(r"^\[[^\]]+\]\s*")


def game_text(value: object) -> str:
    return MARKUP.sub("", value if isinstance(value, str) else "").strip()


def chunks(text: str, limit: int) -> list[str]:
    """Split on line boundaries when possible, without dropping long lines."""
    parts: list[str] = []
    current = ""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        while line:
            remaining = limit - len(current) - (1 if current else 0)
            if remaining <= 0:
                parts.append(current)
                current = ""
                continue
            if len(line) <= remaining:
                current = f"{current}\n{line}" if current else line
                break
            if current:
                parts.append(current)
                current = ""
                continue
            parts.append(line[:limit])
            line = line[limit:]
    if current:
        parts.append(current)
    return parts


def records_for_text(
    *, source_type: str, source_key: str, source_url: str, title: str,
    body: str, category: str, limit: int, revision: str = "",
    extra_tags: list[str] | None = None, extra_metadata: dict | None = None,
) -> list[dict]:
    header = f"【明日方舟·{category}】{title}\n"
    parts = chunks(body, limit - len(header) - 18)
    result = []
    for index, part in enumerate(parts, start=1):
        text = f"{header}第{index}/{len(parts)}段\n{part}"
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]
        result.append({
            "external_id": f"arknights:{source_key}:{index}:{digest}",
            "source_type": source_type,
            "text": text,
            "tags": ["明日方舟", category, "可能含剧透", *(extra_tags or [])],
            "metadata": {
                "source_key": source_key, "source_url": source_url,
                "source_revision": revision, "category": category,
                "spoiler": True, "unofficial_interpretation": False,
                **(extra_metadata or {}),
            },
        })
    return result


def load_table(root: Path, name: str) -> dict:
    path = root / EXCEL / name
    with path.open(encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise TypeError(f"Unexpected table structure: {path}")
    return value


def source_checkout(args: argparse.Namespace) -> tuple[Path, str]:
    if args.repo_dir:
        root = args.repo_dir.resolve(strict=True)
    else:
        root = (args.cache_dir or args.output.parent / "arknights-gamedata-cache").resolve()
        if not root.exists():
            subprocess.run([
                "git", "clone", "--filter=blob:none", "--depth=1", "--sparse",
                "--branch", "master", REPOSITORY, str(root),
            ], check=True)
        elif not (root / ".git").exists():
            raise ValueError(f"Cache directory exists but is not a Git checkout: {root}")
        else:
            dirty = subprocess.run(
                ["git", "-C", str(root), "status", "--porcelain"],
                check=True, text=True, capture_output=True,
            ).stdout.strip()
            if dirty:
                raise ValueError(f"Refusing to update a modified cache checkout: {root}")
            subprocess.run(
                ["git", "-C", str(root), "fetch", "--depth=1", "origin", "master"],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(root), "merge", "--ff-only", "FETCH_HEAD"],
                check=True,
            )
        files = [f"/{EXCEL}/{name}" for name in TABLES]
        if args.include_voices or args.include_kaltsit_full:
            files.append(f"/{EXCEL}/charword_table.json")
        if args.include_kaltsit_full:
            files.extend(f"/{EXCEL}/{name}" for name in KALTSIT_TABLES[1:])
        if args.include_stories:
            files.append("/zh_CN/gamedata/story/**")
            files.append(f"/{EXCEL}/story_review_table.json")
        subprocess.run(["git", "-C", str(root), "sparse-checkout", "set", "--no-cone", *files], check=True)
    revision = "local"
    if (root / ".git").exists():
        revision = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=True, text=True, capture_output=True,
        ).stdout.strip()
    return root, revision


def kaltsit_records(root: Path, characters: dict, revision: str, limit: int):
    """Keep complete, source-specific operator data separate from story interpretation."""
    url = f"https://github.com/Kengxxiao/ArknightsGameData/blob/{revision}/{EXCEL}"
    tables = {name: load_table(root, name) for name in KALTSIT_TABLES}
    words = tables["charword_table.json"].get("charWords", {})
    skills = tables["skill_table.json"]
    modules = tables["uniequip_table.json"]
    skins = tables["skin_table.json"].get("charSkins", {})
    entity_ids = (*KALTSIT_IDS, *KALTSIT_RELATED_IDS)
    buildings = tables["building_data.json"]
    module_battles = tables["battle_equip_table.json"]
    for char_id in entity_ids:
        character = characters.get(char_id)
        if not isinstance(character, dict):
            raise ValueError(f"Missing Kal'tsit or Mon3tr related entity: {char_id}")
        name = game_text(character.get("name"))
        if char_id in KALTSIT_IDS:
            relationship = "operator_form"
        elif char_id in MON3TR_IDS:
            relationship = "mon3tr_entity"
        else:
            relationship = "related_entity"
        sources: list[tuple[str, str, str, object]] = [
            ("角色数值与天赋", "character_table.json", char_id, character),
        ]
        if not isinstance(words, dict) or not isinstance(skills, dict):
            raise ValueError("Unexpected voice or skill table structure")
        sources.extend(
            ("完整语音", "charword_table.json", key, value)
            for key, value in sorted(words.items())
            if isinstance(value, dict) and value.get("charId") == char_id
        )
        for skill in character.get("skills") or []:
            skill_id = skill.get("skillId") if isinstance(skill, dict) else None
            if skill_id and skill_id in skills:
                sources.append(("技能等级数据", "skill_table.json", skill_id, skills[skill_id]))
        equip_ids = (modules.get("charEquip") or {}).get(char_id) or []
        for equip_id in equip_ids:
            equipment = (modules.get("equipDict") or {}).get(equip_id)
            if equipment is not None:
                sources.append(("模组数据", "uniequip_table.json", equip_id, equipment))
            battle = module_battles.get(equip_id)
            if battle is not None:
                sources.append(("模组战斗效果", "battle_equip_table.json", equip_id, battle))
        building = (buildings.get("chars") or {}).get(char_id)
        if isinstance(building, dict):
            sources.append(("基建技能", "building_data.json", char_id, {
                "character": building,
                "buffs": {
                    buff_id: buildings.get("buffs", {}).get(buff_id)
                    for group in building.get("buffChar") or []
                    for entry in group.get("buffData") or []
                    if (buff_id := entry.get("buffId"))
                },
            }))
        sources.extend(
            ("皮肤数据", "skin_table.json", key, value)
            for key, value in sorted(skins.items())
            if isinstance(value, dict) and value.get("charId") == char_id
        )
        for category, table_name, key, value in sources:
            yield from records_for_text(
                source_type=SOURCE_TYPES[0],
                source_key=f"kaltsit:{char_id}:{table_name}:{key}",
                source_url=f"{url}/{table_name}", title=f"凯尔希相关实体：{name}（{char_id}）·{category}·{key}",
                body=json.dumps(value, ensure_ascii=False, indent=2),
                category=f"游戏原文凯尔希·{category}", limit=limit, revision=revision,
                extra_tags=[
                    "凯尔希", name, char_id,
                    *(["Mon3tr"] if char_id in MON3TR_IDS else []),
                ],
                extra_metadata={
                    "entity_id": char_id, "entity_name": name,
                    "kaltsit_relationship": relationship,
                },
            )
    associations = {}
    meta_groups = tables["char_meta_table.json"].get("spCharGroups") or {}
    for char_id in KALTSIT_IDS:
        character = characters[char_id]
        references = set((character.get("displayTokenDict") or {}).keys())
        for talent in character.get("talents") or []:
            if not isinstance(talent, dict):
                continue
            for candidate in talent.get("candidates") or []:
                token_id = candidate.get("tokenKey") if isinstance(candidate, dict) else None
                if token_id:
                    references.add(token_id)
        for skill in character.get("skills") or []:
            token_id = skill.get("overrideTokenKey") if isinstance(skill, dict) else None
            if token_id:
                references.add(token_id)
        associations[char_id] = {
            "operator_name": game_text(character.get("name")),
            "direct_game_data_references": sorted(references),
            "operator_forms": meta_groups.get("char_003_kalts", []),
            "mon3tr_related_entities_in_dataset": [
                {"entity_id": related_id, "name": game_text(characters[related_id].get("name"))}
                for related_id in KALTSIT_RELATED_IDS
            ],
        }
    yield from records_for_text(
        source_type=SOURCE_TYPES[0], source_key="kaltsit:association-index",
        source_url=f"{url}/character_table.json", title="凯尔希与Mon3tr关联实体索引",
        body=json.dumps(associations, ensure_ascii=False, indent=2),
        category="游戏原文凯尔希·关联实体索引", limit=limit, revision=revision,
        extra_tags=["凯尔希", "Mon3tr", *KALTSIT_IDS, *KALTSIT_RELATED_IDS],
        extra_metadata={"kaltsit_relationship": "association_index"},
    )


def story_lines(raw: str) -> list[str]:
    lines = []
    for line in raw.splitlines():
        line = line.strip()
        speaker = SPEAKER.match(line)
        if speaker:
            spoken = speaker[2]
            while DIRECTIVE.match(spoken):
                spoken = DIRECTIVE.sub("", spoken, count=1)
            lines.append(f"{speaker[1]}：{game_text(spoken)}")
        elif line.startswith("[") and "]" in line:
            suffix = game_text(line.split("]", 1)[1])
            if suffix:
                lines.append(suffix)
        elif line and not line.startswith("//"):
            lines.append(game_text(line))
    return [line for line in lines if line]


def story_review_index(root: Path) -> dict[str, dict]:
    path = root / EXCEL / "story_review_table.json"
    if not path.is_file():
        return {}
    index = {}
    for group in load_table(root, "story_review_table.json").values():
        if not isinstance(group, dict):
            continue
        for entry in group.get("infoUnlockDatas") or []:
            if not isinstance(entry, dict) or not entry.get("storyTxt"):
                continue
            key = str(entry["storyTxt"]).lower().removesuffix(".txt")
            index[key] = {
                "chapter": group.get("name") or "",
                "story_name": entry.get("storyName") or "",
                "story_code": entry.get("storyCode") or "",
                "story_id": entry.get("storyId") or "",
            }
    return index


def create_story_database(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.executescript("""
        CREATE TABLE stories (
            source_key TEXT PRIMARY KEY,
            source_revision TEXT NOT NULL,
            source_url TEXT NOT NULL,
            title TEXT NOT NULL,
            story_id TEXT NOT NULL,
            raw_script TEXT NOT NULL,
            content TEXT NOT NULL
        );
        CREATE TABLE story_entities (
            source_key TEXT NOT NULL REFERENCES stories(source_key),
            name TEXT NOT NULL,
            PRIMARY KEY (source_key, name)
        );
        CREATE INDEX story_entities_name ON story_entities(name);
        CREATE VIRTUAL TABLE stories_fts USING fts5(
            title, content, content='stories', content_rowid='rowid', tokenize='trigram'
        );
    """)
    return connection


def game_records(
    root: Path, revision: str, limit: int, *, voices: bool, stories: bool,
    kaltsit_full: bool = False, story_database: sqlite3.Connection | None = None,
):
    characters = load_table(root, TABLES[0])
    dossiers = load_table(root, TABLES[1]).get("handbookDict", {})
    if not isinstance(dossiers, dict) or not dossiers:
        raise ValueError("No operator dossiers found")
    url = f"https://github.com/Kengxxiao/ArknightsGameData/blob/{revision}/{EXCEL}"
    for char_id, dossier in sorted(dossiers.items()):
        char = characters.get(char_id, {})
        if not isinstance(char, dict) or not isinstance(dossier, dict):
            continue
        name = game_text(char.get("name")) or game_text(dossier.get("infoName"))
        if not name:
            continue
        identity = "；".join(
            f"{label}：{game_text(char.get(field))}"
            for label, field in (("代号", "appellation"), ("所属地区", "nationId"), ("职业", "profession"))
            if game_text(char.get(field))
        )
        base = f"干员：{name}（{char_id}；不同干员形态分别建档；{identity}）"
        for section_index, section in enumerate(dossier.get("storyTextAudio") or []):
            if not isinstance(section, dict):
                continue
            heading = game_text(section.get("storyTitle")) or f"档案段落{section_index + 1}"
            body = "\n".join(
                game_text(entry.get("storyText"))
                for entry in (section.get("stories") or []) if isinstance(entry, dict)
            ).strip()
            if not body:
                continue
            yield from records_for_text(
                source_type=SOURCE_TYPES[0], source_key=f"operator:{char_id}:{section_index}",
                source_url=f"{url}/handbook_info_table.json", title=f"{base}·{heading}",
                body=body, category="游戏原文干员档案", limit=limit, revision=revision,
            )
    if kaltsit_full:
        yield from kaltsit_records(root, characters, revision, limit)
    if voices:
        words = load_table(root, "charword_table.json").get("charWords", {})
        grouped: dict[str, list[str]] = {}
        for item in words.values():
            if isinstance(item, dict) and item.get("charId") in characters:
                if kaltsit_full and item.get("charId") in KALTSIT_IDS:
                    continue
                line = game_text(item.get("voiceText"))
                if line:
                    grouped.setdefault(item["charId"], []).append(
                        f"{game_text(item.get('voiceTitle'))}：{line}"
                    )
        for char_id, lines in sorted(grouped.items()):
            name = game_text(characters[char_id].get("name"))
            yield from records_for_text(
                source_type=SOURCE_TYPES[0], source_key=f"voice:{char_id}",
                source_url=f"{url}/charword_table.json", title=f"干员：{name}（{char_id}）语音",
                body="\n".join(lines), category="游戏原文语音", limit=limit, revision=revision,
            )
    if stories:
        story_root = root / "zh_CN/gamedata/story"
        paths = sorted(story_root.rglob("*.txt")) if story_root.exists() else []
        if not paths:
            raise ValueError("No story scripts found; check the sparse checkout")
        review_index = story_review_index(root)
        for path in paths:
            relative = path.relative_to(root).as_posix()
            raw = path.read_text(encoding="utf-8")
            content = "\n".join(story_lines(raw))
            source_url = f"https://github.com/Kengxxiao/ArknightsGameData/blob/{revision}/{quote(relative)}"
            lookup = path.relative_to(story_root).as_posix().lower().removesuffix(".txt")
            review = review_index.get(lookup, {})
            title = "·".join(filter(None, (
                game_text(review.get("chapter")), game_text(review.get("story_code")),
                game_text(review.get("story_name")),
            ))) or path.stem
            mentions = [
                name for name in ("凯尔希", "Mon3tr")
                if name.casefold() in content.casefold()
            ]
            if story_database is not None:
                story_database.execute(
                    "INSERT INTO stories VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (relative, revision, source_url, title,
                     str(review.get("story_id", "")), raw, content),
                )
                story_database.executemany(
                    "INSERT INTO story_entities VALUES (?, ?)",
                    [(relative, name) for name in mentions],
                )
            if not content:
                continue
            yield from records_for_text(
                source_type=SOURCE_TYPES[0], source_key=f"story:{relative}",
                source_url=source_url,
                title=f"剧情脚本：{title}（{relative}）", body=content,
                category="游戏原文剧情·重度剧透", limit=limit, revision=revision,
                extra_tags=mentions,
                extra_metadata={"story_id": review.get("story_id", ""), "mentions": mentions},
            )


def prepare(args: argparse.Namespace) -> None:
    if args.story_database and args.story_database.resolve() == args.output.resolve():
        raise ValueError("--story-database and --output must be different files")
    if args.story_database and not args.include_stories:
        raise ValueError("--story-database requires --include-stories")
    if args.output.exists() and not args.overwrite:
        raise FileExistsError(f"Output exists; use --overwrite: {args.output}")
    if args.story_database and args.story_database.exists() and not args.overwrite:
        raise FileExistsError(f"Story database exists; use --overwrite: {args.story_database}")
    root, revision = source_checkout(args)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    summary: Counter[str] = Counter()
    digest = hashlib.sha256()
    story_connection = None
    story_temp = None
    try:
        if args.story_database:
            args.story_database.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                prefix=".arknights-story-", suffix=".sqlite3",
                dir=args.story_database.parent, delete=False,
            ) as story_handle:
                story_temp = Path(story_handle.name)
            story_temp.unlink()
            story_connection = create_story_database(story_temp)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=args.output.parent,
                                         prefix=".arknights-", delete=False) as handle:
            temp_path = Path(handle.name)
            sources = game_records(root, revision, args.chunk_chars,
                                   voices=args.include_voices, stories=args.include_stories,
                                   kaltsit_full=args.include_kaltsit_full,
                                   story_database=story_connection)
            for record in sources:
                line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
                handle.write(line)
                digest.update(line.encode("utf-8"))
                summary[record["metadata"]["category"]] += 1
        if not sum(summary.values()):
            raise ValueError("No records prepared")
        if story_connection is not None:
            story_connection.execute(
                "INSERT INTO stories_fts(rowid, title, content) "
                "SELECT rowid, title, content FROM stories"
            )
            story_connection.commit()
            story_connection.close()
            story_connection = None
            story_temp.replace(args.story_database)
        temp_path.replace(args.output)
    except BaseException:
        if story_connection is not None:
            story_connection.close()
        if story_temp is not None:
            story_temp.unlink(missing_ok=True)
        if "temp_path" in locals():
            temp_path.unlink(missing_ok=True)
        raise
    output = {"records": sum(summary.values()), "by_category": summary,
              "revision": revision, "sha256": digest.hexdigest(), "file": str(args.output)}
    if args.story_database:
        output["story_database"] = str(args.story_database)
    print(json.dumps(output, ensure_ascii=False))


def stage(args: argparse.Namespace) -> None:
    source = args.source.resolve(strict=True)
    target = args.target.resolve()
    if not (source / "metadata/metadata.db").is_file():
        raise ValueError("Source is not an A_Memorix data directory")
    if target == source or source in target.parents or target in source.parents or target.exists():
        raise ValueError("Target must be a new independent directory outside the source")
    shutil.copytree(source, target, ignore=lambda directory, names: {
        name for name in names if Path(directory) == source / "metadata"
        and name.startswith("metadata.db")
    })
    database = target / "metadata/metadata.db"
    with (
        sqlite3.connect(f"file:{source / 'metadata/metadata.db'}?mode=ro", uri=True) as reader,
        sqlite3.connect(database) as writer,
    ):
        reader.backup(writer)
    print(json.dumps({"staged_from": str(source), "target": str(target)}))


def remove_episode_rebuild_tasks(data_dir: Path) -> int:
    """Prevent imported reference material from triggering LLM-generated episodes."""
    database = data_dir / "metadata/metadata.db"
    placeholders = ",".join("?" for _ in SOURCE_TYPES)
    with sqlite3.connect(database) as connection:
        cursor = connection.execute(
            f"DELETE FROM episode_rebuild_sources WHERE source IN ({placeholders})",
            SOURCE_TYPES,
        )
    return max(0, int(cursor.rowcount))


async def import_memories(args: argparse.Namespace) -> None:
    root = args.maibot_root.resolve(strict=True)
    data_dir = args.data_dir.resolve(strict=True)
    live = (root / "data/a-memorix").resolve()
    if data_dir == live or not (data_dir / "metadata/metadata.db").is_file():
        raise ValueError("Import requires a staged A_Memorix copy, never the live directory")
    with (root / "config/bot_config.toml").open("rb") as handle:
        config = tomllib.load(handle).get("a_memorix", {})
    config.setdefault("storage", {})["data_dir"] = str(data_dir)
    config.setdefault("episode", {})["disabled_source_types"] = ["person_fact", *SOURCE_TYPES]
    config["person_profile"] = {**config.get("person_profile", {}), "enabled": False}
    sys.path[:0] = [str(root), str(root / "src")]
    from A_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel

    kernel = SDKMemoryKernel(plugin_root=root / "src/A_memorix", config=config)
    stored = skipped = 0
    removed_episode_tasks = 0
    try:
        await kernel.initialize()
        with args.input.open(encoding="utf-8") as handle:
            for number, line in enumerate(handle, start=1):
                if args.limit and number > args.limit:
                    break
                record = json.loads(line)
                if record.get("source_type") not in SOURCE_TYPES:
                    raise ValueError(f"Unrecognized source type on line {number}")
                result = await kernel.ingest_text(
                    external_id=record["external_id"], source_type=record["source_type"],
                    text=record["text"], tags=record["tags"], metadata=record["metadata"],
                    respect_filter=False,
                )
                if result.get("stored_ids"):
                    stored += 1
                elif result.get("reason") == "exists":
                    skipped += 1
                else:
                    raise RuntimeError(f"Import did not store line {number}: {result.get('reason')}")
                if number % 100 == 0:
                    print(f"processed={number} stored={stored} already_exists={skipped}", flush=True)
    finally:
        await kernel.shutdown()
        removed_episode_tasks = remove_episode_rebuild_tasks(data_dir)
    print(json.dumps({
        "stored": stored, "already_exists": skipped,
        "removed_episode_tasks": removed_episode_tasks, "data_dir": str(data_dir),
    }))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_parser = commands.add_parser("prepare", help="Download/extract source material without LLM calls")
    prepare_parser.add_argument("--output", type=Path, required=True, help="Private JSONL output outside Git")
    prepare_parser.add_argument("--repo-dir", type=Path, help="Use an existing GitHub data checkout")
    prepare_parser.add_argument("--cache-dir", type=Path, help="Where to create/reuse the sparse checkout")
    prepare_parser.add_argument("--chunk-chars", type=int, default=2200)
    prepare_parser.add_argument("--include-voices", action="store_true")
    prepare_parser.add_argument("--include-stories", action="store_true", help="Full scripts: large and spoiler-heavy")
    prepare_parser.add_argument(
        "--include-kaltsit-full", action="store_true",
        help="Include both Kal'tsit forms with character, voice, skill, module, and skin data",
    )
    prepare_parser.add_argument(
        "--story-database", type=Path,
        help="Store raw and normalized full story scripts in a private SQLite FTS5 database",
    )
    prepare_parser.add_argument("--overwrite", action="store_true")
    stage_parser = commands.add_parser("stage", help="Snapshot a running A_Memorix store into a new directory")
    stage_parser.add_argument("--source", type=Path, required=True)
    stage_parser.add_argument("--target", type=Path, required=True)
    import_parser = commands.add_parser("import", help="Import prepared JSONL into an isolated store")
    import_parser.add_argument("--input", type=Path, required=True)
    import_parser.add_argument("--maibot-root", type=Path, required=True)
    import_parser.add_argument("--data-dir", type=Path, required=True)
    import_parser.add_argument("--limit", type=int, default=0, help="First N records; zero imports all")
    args = parser.parse_args(argv)
    if args.command == "prepare":
        if args.chunk_chars < 300 or args.chunk_chars > 10000:
            parser.error("--chunk-chars must be between 300 and 10000")
        prepare(args)
    elif args.command == "stage":
        stage(args)
    else:
        if args.limit < 0:
            parser.error("--limit must be nonnegative")
        asyncio.run(import_memories(args))


if __name__ == "__main__":
    main()
