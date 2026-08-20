# QQ Bot Manager

QQ Bot Manager 是一个基于 [NoneBot2](https://nonebot.dev/) 与 Milky 适配器构建的 QQ 群管理机器人。项目面向同时运营多个 QQ 群的团队，通过专用管理群、受管群和好友私聊提供统一的短命令入口，并将群管理策略、消息归档、操作审计和自动任务集中到同一套服务中。

项目还包含两个可选能力：

- 基于 PRTS Plus 公开作业数据的关卡难度、低配方案和干员统计查询。
- 立绘与技能猜干员多人游戏，以及按自然月累计的赛季积分榜。

## 核心能力

### 多群管理

- 通过管理分组隔离不同项目或社区的群聊策略；
- 在受管群内操作当前群，在专用管理群或好友私聊中跨群操作；
- 支持群号别名、主分组和显式分组作用域；
- 提供普通成员、管理、群主、超管和主人五级权限控制；
- 高风险操作使用 120 秒确认草稿，并在确认时重新校验权限与目标状态。

### 成员与内容治理

- 禁言、解禁、踢出、拉黑、设置管理员、撤销管理员和批量撤回；
- 警告记录、违规查询和达到阈值后的自动踢出；
- 本地违禁词、分组统一违禁词、白名单和标准化文本匹配；
- 活跃成员查询、人工清理、自动清理和最低群人数保护；
- 群头衔申请条件检查与群主私聊通知；
- 群聊或私聊模式的入群验证、自定义题库和超时处理。

### 群运营

- 定时锁群、自动解锁和分组批量控制；
- 分组欢迎语、入口群容量监控和管理群告警；
- 单群问答与分组问答，支持精确、正则、模糊匹配和图片答案；
- 管理召唤关键词转发，自动通知管理群中的超管及以上权限成员；
- 消息归档、时间范围分析、Markdown/PNG 报告和消息导出；
- 成员统计、全群扫描、黑名单查询和可追踪的操作审计。

### 明日方舟数据与游戏

- 定时抓取 PRTS Plus 公开作业，计算关卡难度、可信低配和干员关联数据；
- 本地持久化作业快照和刷新进度；
- 按需缓存干员立绘与技能图标，以单群队列串行处理多人同时作答。

## 运行模型

机器人使用三类会话入口：

| 入口 | 用途 | 命令形式 |
| --- | --- | --- |
| 受管群 | 操作当前群、成员查询、问答和 PRTS 查询 | 管理命令使用 `@Bot <动作>`；问答可直接发送问题 |
| 专用管理群 | 跨群管理和分组级操作 | `@Bot <群号或别名> <动作>` 或 `@Bot <全局动作>` |
| 好友私聊 | 跨群管理、全局命令和验证题库维护 | `<群号或别名> <动作>` 或 `<全局动作>` |

普通群消息需要显式提及 Bot 或回复 Bot 才会进入管理命令解析；问答匹配不受此限制。好友私聊不需要提及 Bot，但群级命令必须指定目标群。解析器只接受文档列出的动作词，不将普通自然语言推断为管理操作。

默认管理权限等级由低到高为：

```text
管理 < 群主 < 超管 < 主人
```

普通成员权限低于管理。成员操作只能作用于权限低于操作者的账号。Bot、操作者本人、同级与更高权限成员会受到保护；成员清理还会保护管理及以上权限成员。

## 技术栈与环境要求

- Python `>=3.10, <4.0`
- NoneBot2 `>=2.5.0`
- `nonebot-adapter-milky >=1.2.0`
- SQLite
- Pillow
- [uv](https://docs.astral.sh/uv/)
- 可用的 QQ/Milky 服务端，并允许 Bot 接收和发送目标会话消息

涉及撤回、禁言、踢人、成员角色调整和入群验证时，Bot 必须具有目标群管理员或群主权限。私聊入群验证还要求当前 QQ/Milky 环境能够接收新人主动发起的好友私聊或群临时会话。

## 项目结构

```text
qqbot_manager/
├── bot.py                         # NoneBot 启动入口
├── pyproject.toml                 # 依赖与插件加载配置
├── uv.lock                        # 锁定依赖
├── .env.example                   # 脱敏配置模板
├── plugins/
│   ├── manager_suite/             # 多群管理、策略、归档与审计
│   ├── call_admin/                # 管理召唤转发
│   ├── prts_difficulty/            # PRTS Plus 难度与干员统计
│   ├── operator_guess/             # 立绘/技能猜干员与赛季积分
│   └── ping/                       # 基础连通性插件
├── tests/                          # unittest 测试套件
└── DEPLOYMENT.md                   # 公开发布与 systemd 部署
```

NoneBot 根据 `pyproject.toml` 中的 `plugin_dirs = ["plugins"]` 加载本地插件。各插件通过自身入口模块注册消息处理器、生命周期钩子和后台任务。

## 快速开始

### 1. 安装依赖

```bash
uv sync --frozen
```

### 2. 创建配置

```bash
cp .env.example .env
```

编辑 `.env`，替换所有 `REPLACE_WITH_...` 占位符，并按实际 Milky 连接方式补充 NoneBot 与适配器配置。配置文件使用 UTF-8 编码；QQ 号填写整数，群号列表使用 JSON 数组格式。

最小管理配置示例：

```dotenv
ENVIRONMENT=prod
MANAGEMENT_GROUP_ID=100000001
MANAGED_GROUP_IDS=[200000001,200000002]
OWNER_USER_ID=300000001
SUPER_ADMIN_USER_IDS=[300000002]
```

`.env`、`.env.prod`、Token、真实 QQ 号和本地数据库均不得提交到 Git。

### 3. 启动机器人

```bash
uv run python bot.py
```

启动后建议依次检查：

1. 发送 `/ping`，确认 Bot 返回 `pong`；
2. `@Bot 帮助` 能返回命令分类；
3. 管理群中的跨群 `状态` 命令能读取目标群；
4. Bot 的实时群角色满足计划启用的管理功能；
5. 可选插件只在配置的目标群中响应。

## 配置

配置项由 NoneBot 从环境变量或环境文件读取。变量名使用大写下划线格式，集合类型使用 JSON 数组。

### 基础管理

| 变量 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `MANAGEMENT_GROUP_ID` | 是 | 无 | 专用管理群 QQ 号 |
| `MANAGED_GROUP_IDS` | 是 | `[]` | 允许 Bot 管理的群号白名单 |
| `OWNER_USER_ID` | 是 | 无 | Bot 主人 QQ 号，拥有最高权限 |
| `SUPER_ADMIN_USER_IDS` | 否 | `[]` | 配置文件中的超管基线 |
| `RECALL_MAX_MESSAGES` | 否 | `100` | 单次批量撤回数量上限 |
| `CLEANUP_MIN_REMAINING_MEMBERS` | 否 | `100` | 清理后必须保留的最低群人数 |
| `CALL_ADMIN_KEYWORDS` | 否 | `管理、举报、来人、召唤管理` | 触发管理召唤的关键词集合 |
| `CALL_ADMIN_COOLDOWN_SECONDS` | 否 | `60` | 同一群成员连续召唤的冷却秒数 |

`SUPER_ADMIN_USER_IDS` 与通过聊天命令写入数据库的超管共同构成有效超管集合。配置文件中的账号不能通过聊天命令删除。

### 本地数据与报告

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MESSAGE_DATABASE_PATH` | `data/qqbot_manager.sqlite3` | 管理数据、消息归档、审计和任务状态数据库 |
| `EXPORT_DIRECTORY` | `data/exports` | 消息导出目录 |
| `ANALYSIS_REPORT_DIRECTORY` | `data/analysis_reports` | 分析报告目录 |
| `ANALYSIS_REPORT_FONT_PATH` | 空 | PNG 报告使用的 CJK 字体路径 |
| `QA_IMAGE_DIRECTORY` | `data/qa_images` | 问答图片存储目录 |
| `QA_IMAGE_MAX_BYTES` | `10485760` | 单张问答图片大小上限 |
| `QA_MAX_IMAGES` | `3` | 单条问答答案最多保存的图片数 |

项目会自动创建所需数据目录。`data/`、SQLite 文件、导出结果和日志已在 `.gitignore` 中排除。

### 运行与容量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `TIMEZONE` | `Asia/Shanghai` | 定时任务、时间范围和报告使用的时区 |
| `MESSAGE_RETENTION_DAYS` | `90` | 本地群消息保留天数 |
| `EXPORT_MAX_MESSAGES` | `100000` | 单次导出允许包含的消息上限 |
| `ANALYSIS_MAX_RANGE_DAYS` | `7` | 单次分析允许覆盖的最长天数 |
| `ANALYSIS_MAX_MESSAGES` | `5000` | 单次分析读取的消息上限 |
| `INACTIVE_DAYS_DEFAULT` | `30` | 成员查询默认未发言天数 |
| `CLEANUP_INACTIVE_DAYS_DEFAULT` | `60` | 人工清理默认未发言天数 |
| `CLEANUP_MAX_LEVEL_DEFAULT` | `10` | 人工清理默认最高群等级 |
| `CLEANUP_ACTION_DELAY_SECONDS` | `1.0` | 连续成员操作之间的等待秒数 |
| `CLEANUP_AUTO_INTERVAL_HOURS` | `24` | 自动清理检查周期 |
| `GROUP_CAPACITY_RESERVE` | `20` | 计算入口群容量阈值时预留的人数 |
| `MEMBER_SCAN_INTERVAL_HOURS` | `24` | 成员扫描周期 |
| `MEMBER_SCAN_INITIAL_DELAY_SECONDS` | `120` | 启动后执行成员扫描前的等待秒数 |
| `CAPACITY_ALERT_COOLDOWN_HOURS` | `12` | 入口群容量告警冷却时间 |

### 消息分析模型

消息分析功能使用遵循 OpenAI API 格式的 HTTP 服务。未配置模型时，群管理、归档、导出和其他功能仍可使用。

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `LLM_API_KEY` | 空 | 模型服务密钥 |
| `LLM_BASE_URL` | `https://api.openai.com/v1` | 模型 API 基础地址 |
| `LLM_MODEL` | 空 | 模型名称 |
| `LLM_TIMEOUT_SECONDS` | `120` | 单次模型请求超时秒数 |
| `LLM_CONNECT_RETRIES` | `2` | 连接失败重试次数 |
| `LLM_CHUNK_CHARS` | `24000` | 长消息分析的分块字符数 |

### PRTS Plus 难度查询

该插件默认关闭。启用后，Bot 每日刷新公开作业数据，并在指定群内提供查询命令。

```dotenv
PRTS_DIFFICULTY_ENABLED=true
PRTS_DIFFICULTY_GROUP_IDS=[200000004]
PRTS_DIFFICULTY_DATABASE_PATH=data/prts_difficulty.sqlite3
PRTS_REFRESH_TIME=04:30
PRTS_STALE_HOURS=36
```

抓取地址、请求超时、重试次数、分页大小和详情请求速率可在 `.env.example` 中配置。插件只接受 HTTPS 远程地址，本机联调地址除外。评分口径和数据刷新机制见 [plugins/prts_difficulty/README.md](plugins/prts_difficulty/README.md)。

### 明日方舟截止提醒

该插件默认关闭。启用后从 PRTS Wiki 和明日方舟国服官网同步活动关卡、活动商店、寻访、交换所、免费寻访、限时物品和售卖截止时间，并生成周常、月常及分别显示标准/中坚具体干员的高级凭证区 180 黄票轮换事项，按群成员订阅批量提醒。

```dotenv
ARKNIGHTS_REMINDERS_ENABLED=true
ARKNIGHTS_REMINDER_GROUP_IDS=[200000004]
ARKNIGHTS_REMINDER_DATABASE_PATH=data/arknights_reminders.sqlite3
```

成员可使用 `@Bot 提醒 列表` 查看事项，通过 `@Bot 提醒 订阅 <分类> [档位...]` 持续订阅，并用 `@Bot 提醒 取消订阅 <分类>` 取消。档位可填写一个或多个，支持 7 天、3 天、1 天、12 小时、3 小时和 1 小时，省略时默认使用 3 天、1 天和 12 小时。完整命令、来源合并和故障处理见 [plugins/arknights_reminders/README.md](plugins/arknights_reminders/README.md)。

### 猜干员

该插件默认关闭。启用后，管理及以上权限可发起 30 题多人竞猜，群成员直接发送干员名作答；当前开放普通立绘、困难立绘、噩梦立绘和技能模式，像素立绘入口已禁用。困难立绘使用更小的外缘视野并避开上半身核心区域；噩梦立绘进一步随机使用伪彩错色、双色转色或黑白勾线。短时间同时到达的答案会合并处理，一题只结算第一条有效正确答案。

```dotenv
OPERATOR_GUESS_ENABLED=true
OPERATOR_GUESS_GROUP_IDS=[200000004]
OPERATOR_GUESS_DATABASE_PATH=data/operator_guess.sqlite3
OPERATOR_GUESS_CACHE_DIRECTORY=data/operator_guess_cache
```

默认按自然月切换赛季，以独立 SQLite 数据库保存对局、积分和全局自定义干员别名。答题支持部分内置社区别名，管理及以上权限可维护全局自定义别名；别名目前只影响猜干员答案匹配。首次启动会在后台缓存全部干员立绘（包括皮肤）和技能图标，并记录已确认缺失的上游资源；已有的单立绘缓存会继续复用，只补齐缺少的皮肤。缓存完成后，出题和重启校验只读取本地资源。完整规则、并发处理与缓存机制见 [plugins/operator_guess/README.md](plugins/operator_guess/README.md)。

## 命令概览

以下示例展示常用入口。完整语法、权限要求、参数范围和确认规则见 [plugins/manager_suite/README.md](plugins/manager_suite/README.md)。

### 当前群操作

```text
@Bot 帮助
@Bot 状态
@Bot 禁言 123456789 10
@Bot 禁言 @成员 10
@Bot 警告 @成员 广告
@Bot 撤回 20
@Bot 违禁词 + 广告
@Bot 问答 加 精确 下载地址 => https://example.com/download
@Bot 入群验证 群聊 5
@Bot 确认
```

### 跨群与分组操作

```text
@Bot 二群 状态
@Bot 二群 禁言 123456789 10
@Bot 管理分组 新建 项目A
@Bot 管理分组 加群 项目A 二群
@Bot 管理分组 主分组 项目A
@Bot 全局统计
@Bot 全局锁群 项目A 10
@Bot 全局欢迎 项目A 欢迎加入项目 A
```

### 管理召唤

受管群成员提及 Bot，并以配置的关键词开头即可通知专用管理群：

```text
@Bot 管理 有人持续发布广告，请协助处理
```

Bot 会转发来源群、召唤者、时间、触发词、说明和消息序号，并提及当前位于管理群中的超管及以上权限成员。

### PRTS 查询

```text
@Bot 关卡难度 CW-10 综合
@Bot 活动难度排行 1
@Bot 低配排行 突袭 活动关卡 1
@Bot 干员排行 关联 综合 1
@Bot 干员统计 能天使 综合
@Bot 作业数据状态
```

群成员可以查询；`刷新作业数据` 仅允许超管及以上权限执行。

### 猜干员

```text
@Bot 猜干员
@Bot 猜干员立绘
@Bot 猜干员困难立绘
@Bot 猜干员噩梦立绘
@Bot 猜干员 技能
@Bot 猜干员排行
@Bot 猜干员积分
@Bot 猜干员状态
@Bot 猜干员别名 查看 能天使
@Bot 猜干员别名 添加 能天使 苹果派 红发天使
@Bot 猜干员别名 删除 苹果派
```

发起游戏和增删自定义别名需要管理及以上权限；每位干员可以有多个全局别名，添加后会在所有猜干员群生效。游戏开始后所有群成员均可直接使用正式名或别名作答。

## 数据、任务与审计

主数据库默认位于 `data/qqbot_manager.sqlite3`，用于保存：

- 群别名、管理分组、群策略和数据库超管；
- 消息归档、违规记录、黑名单、违禁词和问答规则；
- 锁群截止时间、入群验证状态和高风险操作审计。

PRTS 插件使用独立的 `data/prts_difficulty.sqlite3` 保存作业快照、详情缓存和刷新进度。

猜干员插件使用独立的 `data/operator_guess.sqlite3` 保存赛季、幂等对局记录、群内积分和全局自定义干员别名，并在 `data/operator_guess_cache/` 保存游戏数据快照与完整的本地出题资源池。

后台任务包括消息保留清理、锁群到期处理、成员扫描、自动清理和 PRTS 数据刷新。持久化任务在进程重启后根据数据库状态继续处理。

所有已识别管理命令都会生成操作编号并记录操作者、实时角色、目标、结果和脱敏详情。审计记录不保存密钥、验证答案、完整违规消息正文或服务器绝对路径。

## 测试与检查

运行完整测试：

```bash
uv run python -m unittest -v
```

检查 Python 文件能否编译：

```bash
uv run python -m compileall -q plugins tests
```

检查补丁中的空白和冲突标记：

```bash
git diff --check
```

提交前建议依次运行以上三项检查。测试覆盖命令解析、权限、数据库、清理、撤回、问答、入群验证、报告渲染和 PRTS 数据处理。

## 生产部署

推荐使用独立系统账号、固定运行目录、`.env.prod` 和 systemd 管理进程。生产服务应使用锁文件安装依赖，并在每次重启前完成编译与测试检查。

完整的服务账号创建、仓库部署、systemd 单元、日志查看、发布和回滚流程见 [DEPLOYMENT.md](DEPLOYMENT.md)。

生产环境至少应满足以下要求：

- `.env.prod` 权限限制为服务账号可读；
- `data/` 与配置文件由独立流程备份，不纳入 Git；
- Milky Token 和模型 API Key 分别管理，不复用密钥；
- 日志、Issue、PR 和聊天记录中不出现真实 Token、私钥或数据库内容；
- 更新代码时只执行快进拉取，并在验证失败时保留当前运行版本。

## 常见问题

### Bot 在群内没有响应

确认群号位于 `MANAGED_GROUP_IDS`，消息已提及或回复 Bot，并检查 Bot 与 Milky 的连接状态。管理命令还需要操作者具有相应实时角色；跨群命令只能从专用管理群或好友私聊发起。

### 启动时提示配置校验失败

检查必填 QQ 号、JSON 数组格式和所有 `REPLACE_WITH_...` 占位符。开启 PRTS 插件时，必须同时提供该功能要求的全部配置。远程 URL 需要使用 HTTPS。

### 撤回、禁言、踢人或入群验证失败

确认 Bot 在目标群中具有管理员或群主权限，并检查 Milky 服务端是否开放对应 API。私聊验证还需要新人能够主动打开好友私聊或群临时会话。

### 分析报告图片中的中文无法显示

安装可用的 CJK 字体，并通过 `ANALYSIS_REPORT_FONT_PATH` 指定字体文件绝对路径。

### PRTS 查询提示暂无数据

确认插件已启用、当前群位于 `PRTS_DIFFICULTY_GROUP_IDS`，然后使用 `@Bot 作业数据状态` 查看刷新阶段和最近结果。主人或有效超管可以执行 `@Bot 刷新作业数据`。

## 相关文档

- [管理套件命令与策略](plugins/manager_suite/README.md)
- [管理召唤插件](plugins/call_admin/README.md)
- [PRTS Plus 难度插件](plugins/prts_difficulty/README.md)
- [Ping 连通性插件](plugins/ping/README.md)
- [公开发布与服务器部署](DEPLOYMENT.md)
