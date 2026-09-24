from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from scripts.arknights_memory import (
    game_records,
    kaltsit_records,
    prepare,
    records_for_text,
    remove_episode_rebuild_tasks,
    story_lines,
)


def test_records_are_chunked_with_stable_external_ids() -> None:
    records = records_for_text(
        source_type="arknights_game_data",
        source_key="operator:char_test:0",
        source_url="https://example.invalid/source",
        title="测试干员·基础档案",
        body="第一段资料\n" + "很长的资料" * 100,
        category="游戏原文干员档案",
        limit=300,
        revision="abc123",
    )

    assert len(records) > 1
    assert all(len(record["text"]) <= 300 for record in records)
    assert len({record["external_id"] for record in records}) == len(records)
    assert all(record["metadata"]["source_revision"] == "abc123" for record in records)
    assert all(record["metadata"]["unofficial_interpretation"] is False for record in records)


def test_game_records_separate_operator_forms(tmp_path: Path) -> None:
    excel = tmp_path / "zh_CN/gamedata/excel"
    excel.mkdir(parents=True)
    characters = {
        "char_base": {
            "name": "测试干员",
            "appellation": "Tester",
            "nationId": "rhodes",
            "profession": "MEDIC",
        },
        "char_alter": {
            "name": "测试干员·异格",
            "appellation": "Tester the Alter",
            "nationId": "rhodes",
            "profession": "WARRIOR",
        },
    }
    dossiers = {
        "handbookDict": {
            char_id: {
                "infoName": value["name"],
                "storyTextAudio": [
                    {"storyTitle": "基础档案", "stories": [{"storyText": f"{value['name']}的档案。"}]}
                ],
            }
            for char_id, value in characters.items()
        }
    }
    (excel / "character_table.json").write_text(json.dumps(characters), encoding="utf-8")
    (excel / "handbook_info_table.json").write_text(json.dumps(dossiers), encoding="utf-8")

    records = list(game_records(tmp_path, "revision", 1000, voices=False, stories=False))

    assert len(records) == 2
    external_ids = {record["external_id"] for record in records}
    assert any("char_base" in external_id for external_id in external_ids)
    assert any("char_alter" in external_id for external_id in external_ids)
    assert records[0]["text"] != records[1]["text"]


def test_kaltsit_records_include_both_forms_and_complete_data_tables(tmp_path: Path) -> None:
    excel = tmp_path / "zh_CN/gamedata/excel"
    excel.mkdir(parents=True)
    characters = {
        "char_003_kalts": {
            "name": "凯尔希",
            "displayTokenDict": {"token_10002_kalts_mon3tr": True},
            "skills": [{"skillId": "skchr_kalts_1"}],
        },
        "char_1052_kalts2": {
            "name": "凯尔希·思衡托",
            "skills": [{"skillId": "skchr_kalts2_1"}],
        },
        "char_4179_monstr": {"name": "Mon3tr"},
        "token_10002_kalts_mon3tr": {"name": "Mon3tr"},
        "token_10068_kalts2_mtship": {"name": "战术锚点"},
        "trap_306_izklst": {"name": "变格凯尔希"},
        "trap_624_xb2mtr": {"name": "Mon3tr"},
    }
    tables = {
        "charword_table.json": {
            "charWords": {
                "word_base": {"charId": "char_003_kalts", "voiceText": "原版语音"},
                "word_alter": {"charId": "char_1052_kalts2", "voiceText": "异格语音"},
            }
        },
        "skill_table.json": {
            "skchr_kalts_1": {"levels": [{"name": "原版技能"}]},
            "skchr_kalts2_1": {"levels": [{"name": "异格技能"}]},
        },
        "uniequip_table.json": {
            "charEquip": {
                "char_003_kalts": ["uniequip_003"],
                "char_1052_kalts2": ["uniequip_1052"],
            },
            "equipDict": {
                "uniequip_003": {"uniEquipName": "原版模组"},
                "uniequip_1052": {"uniEquipName": "异格模组"},
            },
        },
        "battle_equip_table.json": {
            "uniequip_003": {"phases": [{"parts": "原版效果"}]},
            "uniequip_1052": {"phases": [{"parts": "异格效果"}]},
        },
        "building_data.json": {
            "chars": {
                "char_003_kalts": {
                    "buffChar": [{"buffData": [{"buffId": "base_buff"}]}],
                },
            },
            "buffs": {"base_buff": {"description": "基建增益"}},
        },
        "char_meta_table.json": {
            "spCharGroups": {
                "char_003_kalts": ["char_003_kalts", "char_1052_kalts2"]
            },
        },
        "skin_table.json": {
            "charSkins": {
                "skin_003": {"charId": "char_003_kalts", "displaySkin": {"skinName": "原版皮肤"}},
                "skin_1052": {
                    "charId": "char_1052_kalts2",
                    "displaySkin": {"skinName": "异格皮肤"},
                },
            }
        },
    }
    for filename, value in tables.items():
        (excel / filename).write_text(json.dumps(value), encoding="utf-8")

    records = list(kaltsit_records(tmp_path, characters, "revision", 10_000))
    source_keys = {record["metadata"]["source_key"] for record in records}

    assert all("游戏原文凯尔希" in record["metadata"]["category"] for record in records)
    for char_id in ("char_003_kalts", "char_1052_kalts2"):
        assert any(f"kaltsit:{char_id}:character_table.json" in key for key in source_keys)
        assert any(f"kaltsit:{char_id}:charword_table.json" in key for key in source_keys)
        assert any(f"kaltsit:{char_id}:skill_table.json" in key for key in source_keys)
        assert any(f"kaltsit:{char_id}:uniequip_table.json" in key for key in source_keys)
        assert any(f"kaltsit:{char_id}:battle_equip_table.json" in key for key in source_keys)
        assert any(f"kaltsit:{char_id}:skin_table.json" in key for key in source_keys)
    assert any("kaltsit:char_003_kalts:building_data.json" in key for key in source_keys)
    for entity_id in characters:
        assert any(f"kaltsit:{entity_id}:character_table.json" in key for key in source_keys)
    association = next(
        record for record in records
        if record["metadata"]["source_key"] == "kaltsit:association-index"
    )
    assert "token_10002_kalts_mon3tr" in association["text"]
    assert "char_4179_monstr" in association["text"]
    assert "char_1052_kalts2" in association["text"]
    assert "Mon3tr" in association["tags"]
    mon3tr = next(
        record for record in records
        if record["metadata"].get("entity_id") == "token_10002_kalts_mon3tr"
    )
    anchor = next(
        record for record in records
        if record["metadata"].get("entity_id") == "token_10068_kalts2_mtship"
    )
    assert mon3tr["metadata"]["kaltsit_relationship"] == "mon3tr_entity"
    assert "Mon3tr" in mon3tr["tags"]
    assert anchor["metadata"]["kaltsit_relationship"] == "related_entity"


def test_prepare_builds_searchable_full_story_database(tmp_path: Path) -> None:
    excel = tmp_path / "source/zh_CN/gamedata/excel"
    story = tmp_path / "source/zh_CN/gamedata/story/activities/test/story"
    excel.mkdir(parents=True)
    story.mkdir(parents=True)
    (excel / "character_table.json").write_text(
        json.dumps({"char_test": {"name": "测试干员"}}), encoding="utf-8"
    )
    (excel / "handbook_info_table.json").write_text(
        json.dumps({
            "handbookDict": {
                "char_test": {
                    "storyTextAudio": [{
                        "storyTitle": "基础档案",
                        "stories": [{"storyText": "测试档案"}],
                    }]
                }
            }
        }),
        encoding="utf-8",
    )
    (excel / "story_review_table.json").write_text(
        json.dumps({"main_0": {
            "name": "主线·序章",
            "infoUnlockDatas": [{
                "storyTxt": "activities/test/story/test", "storyCode": "0-1",
                "storyName": "初次行动", "storyId": "main_0_test",
            }],
        }}),
        encoding="utf-8",
    )
    raw_story = '[name="凯尔希"]<i>保持谨慎。</i>\n[dialog]Mon3tr，行动现在开始。\n// 注释'
    story_path = story / "test.txt"
    story_path.write_text(raw_story, encoding="utf-8")
    output = tmp_path / "memory.jsonl"
    database = tmp_path / "stories.sqlite3"

    prepare(SimpleNamespace(
        output=output,
        overwrite=False,
        story_database=database,
        repo_dir=tmp_path / "source",
        cache_dir=None,
        include_voices=False,
        include_kaltsit_full=False,
        include_stories=True,
        chunk_chars=1_000,
    ))

    assert output.is_file()
    with sqlite3.connect(database) as connection:
        stored_raw, content, title, story_id = connection.execute(
            "SELECT raw_script, content, title, story_id FROM stories"
        ).fetchone()
        hits = connection.execute(
            "SELECT count(*) FROM stories_fts WHERE stories_fts MATCH ?",
            ("行动现在",),
        ).fetchone()[0]
        mentions = {
            row[0] for row in connection.execute("SELECT name FROM story_entities")
        }
    assert stored_raw == raw_story
    assert "凯尔希：保持谨慎。" in content
    assert "行动现在开始。" in content
    assert title == "主线·序章·0-1·初次行动"
    assert story_id == "main_0_test"
    assert mentions == {"凯尔希", "Mon3tr"}
    assert hits == 1


def test_story_lines_remove_directives_markup_and_comments() -> None:
    assert story_lines(
        '[name="凯尔希"]<i>结论明确。</i>\n[dialog]继续观察。\n// internal note'
    ) == ["凯尔希：结论明确。", "继续观察。"]


def test_import_cleanup_preserves_unrelated_episode_tasks(tmp_path: Path) -> None:
    metadata = tmp_path / "metadata"
    metadata.mkdir()
    database = metadata / "metadata.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE episode_rebuild_sources (source TEXT PRIMARY KEY)")
        connection.executemany(
            "INSERT INTO episode_rebuild_sources(source) VALUES (?)",
            [("note",), ("arknights_game_data",), ("other_external_source",)],
        )

    assert remove_episode_rebuild_tasks(tmp_path) == 1
    with sqlite3.connect(database) as connection:
        sources = connection.execute("SELECT source FROM episode_rebuild_sources").fetchall()
    assert sources == [("note",), ("other_external_source",)]
