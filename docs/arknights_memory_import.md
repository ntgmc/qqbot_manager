# 明日方舟资料导入

`scripts/arknights_memory.py` 从现成数据源生成私有 JSONL，再通过 MaiBot 的
A_Memorix SDK 写入隔离的记忆库副本。生成与导入过程不调用文本生成模型；如果
配置的 embedding 接口可用，A_Memorix 仍会为段落生成向量。

默认导入 `Kengxxiao/ArknightsGameData` 中文服 `handbook_info_table.json` 中的全部干员档案。
语音和剧情全文需单独启用；加入这些内容会大幅增加数据量和剧透范围。

完整资料模式还可以生成：

- 全部剧情脚本的逐段记忆；
- 同一批剧情的原始文本、规范化文本和 SQLite FTS5 全文索引；
- 原版凯尔希、凯尔希·思衡托、Mon3tr 及其召唤物/关联单位的角色表、完整语音、
  技能等级、模组和皮肤数据；
- 凯尔希形态与游戏数据中直接引用单位的关联索引。剧情索引包含游戏内章节和关卡
  标题，以及哪些脚本出现了凯尔希或 Mon3tr；不同形态和关联单位始终按游戏
  内部 ID 分开存储，不把推测或玩家整理内容写成官方资料。

每条记录都保留上游 URL、修订版本、类别和剧透标记。不同干员形态按游戏内部
`char_id` 分开建档。

## 生成数据

生成文件必须放在 Git 工作区外，避免提交游戏文本：

```bash
python3 scripts/arknights_memory.py prepare \
  --output /path/to/private/arknights-memory.jsonl
```

可选参数：

- `--include-voices`：同时加入全部干员语音；
- `--include-stories`：同时加入剧情脚本全文，数据量和剧透范围都会显著增大；
- `--include-kaltsit-full`：加入两个凯尔希形态、Mon3tr 及相关单位的完整结构化数据；
- `--story-database PATH`：保存剧情原始脚本、规范化文本和可检索的 SQLite FTS5
  数据库，必须与 `--include-stories` 一起使用；
- `--repo-dir PATH`：使用已有的上游仓库检出；
- `--cache-dir PATH`：指定自动维护的稀疏检出缓存。

输出存在时默认拒绝覆盖；确认需要重新生成后使用 `--overwrite`。

生成全量剧情和凯尔希资料的示例：

```bash
python3 scripts/arknights_memory.py prepare \
  --output /path/to/private/arknights-memory.jsonl \
  --story-database /path/to/private/arknights-stories.sqlite3 \
  --include-stories \
  --include-kaltsit-full
```

全文数据库的 `stories` 表保留原始和规范化剧情，`stories_fts` 提供中文子串检索，
`story_entities` 仅标记脚本中出现的名字（不推断剧情人物关系）。
例如在服务器上查询包含“Mon3tr”的剧情：

```bash
sqlite3 /path/to/private/arknights-stories.sqlite3 \
  "SELECT source_key FROM stories_fts JOIN stories ON stories.rowid=stories_fts.rowid WHERE stories_fts MATCH 'Mon3tr' LIMIT 20;"
```

## 隔离导入

先把当前 A_Memorix 数据复制到一个全新的目录：

```bash
python3 scripts/arknights_memory.py stage \
  --source /path/to/maibot/data/a-memorix \
  --target /path/to/staging/a-memorix-arknights
```

然后使用 MaiBot 自带的 Python 环境导入。脚本拒绝直接写入线上目录：

```bash
cd /path/to/maibot
.venv/bin/python /path/to/scripts/arknights_memory.py import \
  --input /path/to/private/arknights-memory.jsonl \
  --maibot-root /path/to/maibot \
  --data-dir /path/to/staging/a-memorix-arknights
```

可先加 `--limit 20` 做小批量验证。脚本通过 `external_id` 识别已有记录，重复运行时
会跳过这些记录。正式切换前，检查段落数量、来源分布和典型检索结果，并保留旧记忆目录，
以便需要时恢复。

生成的游戏文本不会进入本仓库；部署与使用时需遵守上游声明和相关内容权利要求。
