# QQ Bot Manager

> **QQ Bot Manager** 是一个面向游戏社群（以明日方舟为主）的多群管理 Bot，提供群管理、游戏数据查询和娱乐互动能力，适合需要统一维护多个 QQ 群的运营者。

项目基于 NoneBot2 与 Milky，使用本地 SQLite 保存群配置、消息归档、审计记录和定时任务。

## 功能概览

| 功能域 | 包含能力 |
| --- | --- |
| 群管理 | 撤回、禁言、踢人、警告、黑名单、角色调整 |
| 群配置 | 违禁词、白名单、欢迎语、锁群、问答、入群验证 |
| 数据与分析 | 成员统计与清理、消息导出、分析报告、操作审计 |
| Web 管理后台 | 实时权限控制、群聊与插件开关、运行时配置 |
| 游戏与娱乐 | PRTS Plus 关卡难度、干员统计、MAA 下载、截止提醒、猜干员 |
| 网站集成 | 公告与版本通知、服务状态监控、内测注册 |

## 快速开始

### 环境要求

- Python `>=3.10, <4.0`
- [uv](https://docs.astral.sh/uv/)：用于安装依赖和运行项目
- 可用的 QQ/Milky 服务端
- Bot 在目标群中具有所需的平台权限

### 安装与配置

安装锁定版本的依赖，并创建生产环境配置：

```bash
uv sync --frozen
cp .env.example .env.prod
```

启动前编辑 `.env.prod`。以下示例展示项目自身的最小核心配置，QQ 号请替换为实际值：

```dotenv
ENVIRONMENT=prod
MANAGEMENT_GROUP_ID=100000001
OWNER_USER_ID=300000001
SUPER_ADMIN_USER_IDS=[300000002]
```

- `MANAGEMENT_GROUP_ID`：专用管理群群号。
- `OWNER_USER_ID`：唯一 Bot 所有者账号，即 Bot 运行者或最高权限维护者。
- `SUPER_ADMIN_USER_IDS`：初始超管 QQ 号，使用 JSON 数组；不设置初始超管时填写 `[]`。
- 还需按当前 `nonebot-adapter-milky` 版本补充 QQ/Milky 连接配置。
- 启用网站、模型分析或 Web 后台时，再填写 `.env.example` 中对应的可选变量。

配置完成后启动 Bot：

```bash
ENVIRONMENT=prod uv run python bot.py
```

## 使用指南

### 命令入口

三种入口对应不同场景：受管群用于管理当前群；专用管理群用于跨群管理；好友私聊适合不便在群内执行的管理操作。

| 使用场景 | 命令格式 | 示例 |
| --- | --- | --- |
| 在受管群操作当前群 | `@Bot <命令>` | `@Bot 状态` |
| 在专用管理群跨群操作 | `@Bot <群号或别名> <命令>` | `@Bot <群号或别名> 状态` |
| 在专用管理群执行全局命令 | `@Bot <全局命令>` | `@Bot 全局统计` |
| 在好友私聊中管理 | `<群号或别名> <命令>` 或 `<全局命令>` | `<群号或别名> 状态` |

受管群和专用管理群中的命令需要提及或回复 Bot；好友私聊不需要提及。

命令语法约定：

- 参数命令支持省略命令词后的第一个空格，例如 `禁言123456789 10` 与 `禁言 123456789 10` 等价。
- 无参数命令必须完整匹配，`状态123` 等普通文本不会触发命令。
- 单目标成员写作 `<QQ号|@成员>`。
- 批量命令写作 `<QQ号|@成员> [更多目标]`，可使用逗号分隔的多个 QQ 号或连续多个成员提及；两种形式不能混用，目标不能重复。

### 权限体系

权限由低到高为：

```text
管理 < 群主 < 超管 < Bot 所有者
```

| 角色 | 定义方式 | 权限边界 |
| --- | --- | --- |
| 管理 | 实时读取目标 QQ 群的管理员身份 | 执行成员管理和基础群级命令；专用管理群成员从主分组入口操作时也按管理权限处理 |
| 群主 | 实时读取目标 QQ 群的群主身份 | 在管理权限基础上调整群设置、入群验证和成员角色 |
| 超管 | 由 `SUPER_ADMIN_USER_IDS` 初始化，Bot 所有者也可在运行时维护数据库超管 | 跨群管理、分组问答、全局数据和其他超管命令 |
| Bot 所有者 | 由唯一的 `OWNER_USER_ID` 指定 | 拥有全部权限，可维护超管、群聊与插件开关及运行时配置 |

Bot 所有者是部署时指定的唯一最高权限账号；超管可以有多个，但不能修改所有者专属配置。成员操作只能作用于权限更低的账号，Bot、操作者本人、同级和更高权限成员受到保护。

### 常用命令

运行时帮助会根据当前账号、入口和已启用插件显示可用内容：

```text
@Bot 帮助
@Bot 帮助 <分类>
@Bot 帮助 <命令>
```

日常管理：

```text
回复目标消息：@Bot 撤回
@Bot 禁言 <QQ号|@成员> [更多目标] [分钟]
@Bot 警告 <QQ号|@成员> [更多目标] [原因]
@Bot 成员 [未发言天数]
@Bot 清理 [未发言天数] [最高等级]
```

群设置与内容：

```text
@Bot 违禁词 [+|- <词>]
@Bot 问答
@Bot 欢迎 [文本|开|关|继承]
@Bot 入群验证 群聊 [1-60分钟]
```

游戏与查询：

```text
@Bot 关卡难度 <关卡> [综合|普通|突袭]
@Bot MAA下载 [稳定|公测|内测] [平台]
@Bot 提醒 列表 [分类] [页码]
@Bot 猜干员 [立绘|困难立绘|极难立绘|噩梦立绘|技能]
```

系统与跨群管理：

```text
@Bot 状态
@Bot <群号或别名> 状态
@Bot 全局统计 [分组]
@Bot 配置 群聊 <群号或别名> <开|关>
@Bot 管理后台
```

其余命令和完整参数请使用 `@Bot 帮助` 查询。

## 配置说明

### 环境变量

[`.env.example`](./.env.example) 提供可直接复制的部署模板、常用变量和示例值；各插件的高级配置见对应插件文档。

| 配置 | 用途 |
| --- | --- |
| `MANAGEMENT_GROUP_ID`、`OWNER_USER_ID`、`SUPER_ADMIN_USER_IDS` | 管理入口与初始权限 |
| `MESSAGE_DATABASE_PATH`、`EXPORT_DIRECTORY` | SQLite 数据库与导出目录 |
| `TIMEZONE` | 定时任务使用的时区，默认为 `Asia/Shanghai` |
| `LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL` | 启用 OpenAI API 兼容的消息分析服务 |
| `MAIBOT_BRIDGE_*` | 启用独立 MaiBot 的本机鉴权群聊桥接 |
| `WEB_ADMIN_PUBLIC_URL`、`WEB_ADMIN_HOST`、`WEB_ADMIN_PORT` | 启用 Web 管理后台 |
| `WEBSITE_*` | 启用网站通知、状态监控或内测注册 |

默认情况下，核心数据写入 `data/qqbot_manager.sqlite3`，导出、报告、问答图片和插件缓存分别写入 `data/` 下的独立目录。

### 运行时命令

Bot 所有者可在专用管理群或好友私聊中维护业务配置：

```text
@Bot 配置 群聊 [群号或别名]
@Bot 配置 群聊 <群号或别名> <开|关>
@Bot 配置 插件 [群号或别名]
@Bot 配置 插件 <群号或别名> <插件> <开|关>
@Bot 配置 查看 [manager|call_admin|prts|arknights|operator_guess]
@Bot 配置 设置 <模块.键> <值>
@Bot 配置 重置 <模块.键>
```

群聊与插件开关、设置和重置需要二次确认并记录审计。运行时配置保存在管理 SQLite 中，并覆盖对应的环境变量默认值；标记为需要重启的项目会在重启后生效。Token、API 密钥、远程地址、数据目录、Bot 所有者账号和专用管理群等部署级配置仍只能通过环境变量修改。

新群聊默认关闭。开启群聊后，管理套件和管理召唤默认启用，PRTS 查询、MAA 下载、截止提醒、猜干员和 MaiBot 群聊默认关闭。

### Web 管理后台

公开使用文档位于同站点 `/docs`，无需登录；`/docs/raw` 提供 Markdown 原文。文档包含全部内置命令、权限、示例和插件手册。后台根路径和一次性登录流程不变。

配置 Web 后台地址与本机监听地址后，管理及以上权限可在群内发送精确命令 `@Bot 管理后台`，或在好友私聊中发送 `管理后台`，获取绑定本人账号的短时一次性链接。

后台实时复用 Bot 权限：普通管理和群主只能查看有权管理的群，超管可以使用全局能力，群聊总开关、插件开关和运行时配置仍仅 Bot 所有者可改。生产环境必须使用 HTTPS 反向代理，且不要把本机监听端口直接暴露到公网。完整部署方式见 [DEPLOYMENT.md](./DEPLOYMENT.md#web-管理后台)。

## 部署与安全

### 权限前置条件

- 撤回、禁言、踢人和入群验证要求 Bot 是目标群管理员或群主。
- 设置或撤销群管理员要求 Bot 是目标群群主。
- 私聊验证依赖 QQ/Milky 能接收新人主动发起的好友私聊或群临时会话。

### 安全建议

- 使用独立服务账号运行 Bot，并限制生产环境文件的读取权限。
- 定期备份 `data/` 和环境配置；不要提交数据库、导出文件或真实 QQ 号。
- 分别保管 Milky Token、网站 Token 和模型密钥，不要写入源码、日志、Issue 或聊天记录。
- Web 后台仅通过 HTTPS 反向代理开放，不要直接暴露监听端口。

### 部署参考

- [公开发布与 systemd 部署](./DEPLOYMENT.md) — 首次安装、发布、回滚和 Web 反向代理。
- [网站事件接口](./WEBSITE_INTEGRATION.md) — 公告、版本通知和状态事件的接口约定。
- [请求管理](./plugins/request_manager/README.md) — 配置好友请求和 Bot 入群邀请的处理策略。
- [MaiBot 群聊桥接](./plugins/maibot_bridge/README.md) — 复用现有 QQ 会话连接独立 MaiBot，并限制出站能力。

## 开发与文档

### 验证命令

```bash
uv run python -m unittest -v
uv run python -m compileall -q plugins tests
git diff --check
```

### 插件文档

- [管理套件](./plugins/manager_suite/README.md) — 核心群管、配置、审计和 Web 后台。
- [管理召唤](./plugins/call_admin/README.md) — 群成员向专用管理群发起管理通知。
- [PRTS Plus 难度查询](./plugins/prts_difficulty/README.md) — 关卡难度、作业和干员统计。
- [MAA 下载](./plugins/maa_download/README.md) — MAA 版本查询和镜像下载。
- [明日方舟截止提醒](./plugins/arknights_reminders/README.md) — 截止事项同步、订阅与提醒。
- [猜干员](./plugins/operator_guess/README.md) — 多模式群聊竞猜玩法。
- [请求管理](./plugins/request_manager/README.md) — 好友请求和 Bot 入群邀请策略。
- [MaiBot 群聊桥接](./plugins/maibot_bridge/README.md) — 受限 OneBot 兼容层、群范围和部署安全边界。

## 附录

### 版本说明

[`pyproject.toml`](./pyproject.toml) 中的 `project.version` 是插件合集版本，各插件版本维护在 [`plugins/versions.py`](./plugins/versions.py)。`@Bot 运行状态` 会按系统、消息、连接和版本分组显示运行信息。

### 从旧版本升级

数据库迁移会将当前环境变量 `MANAGED_GROUP_IDS` 中的群一次性导入为已开启群聊。迁移完成后，该变量不再参与运行时判断；新部署无需配置。
