# QQ Bot Manager

基于 NoneBot 和 Milky 适配器的 QQ 群管理插件，提供按项目分组的多群统一短命令、
分组策略与批量操作、消息归档、批量撤回、违规与违禁词、双模式入群验证、定时
锁群、成员清理、分析导出和审计查询，以及基于 PRTS Plus 公开作业的关卡难度与
可信低配排行。

管理套件的使用说明见
[plugins/manager_suite/README.md](plugins/manager_suite/README.md)，公开发布与服务器部署
说明见 [DEPLOYMENT.md](DEPLOYMENT.md)。
PRTS 作业抓取、评分方式、命令和配置见
[plugins/prts_difficulty/README.md](plugins/prts_difficulty/README.md)。

## 本地启动

安装锁定依赖：

```bash
uv sync --frozen
```

复制 `.env.example` 并替换全部占位符，再根据当前 Milky 适配器文档补充连接配置。
真实 `.env`、Token、QQ 号和数据库不得提交到 Git。

```bash
cp .env.example .env
uv run python bot.py
```

## 验证

```bash
uv run python -m compileall -q plugins tests
uv run python -m unittest -v
git diff --check
```
