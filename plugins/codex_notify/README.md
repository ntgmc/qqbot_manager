# Codex / Pi 群通知

`codex_notify` 通过当前 NoneBot/Milky Bot 向指定 QQ 群发送 Codex 和 Pi 的完成、报错、
非手动中断通知，以及 Codex 的操作授权和 Pi 的交互确认提醒。完成通知附带最终回复和本轮耗时。两端共用独立的 Python
转发脚本，不需要安装 NoneBot 或其他第三方依赖。原有插件名“Codex通知”、
`CODEX_NOTIFY_*` 设置和接收地址继续使用。

接收接口由现有 Web 管理后台的 HTTP 服务提供，使用后台域名、HTTPS 反向代理
和 `WEB_ADMIN_HOST` / `WEB_ADMIN_PORT`，无需额外监听端口。

本插件独立实现，参考了 `Kentaczi/tele-codex` 将事件接收与消息发送分开的方式。
它负责单向通知，不提供从 QQ 发起任务、审批或远程执行命令的入口。

## 通知行为

- “本轮处理结束”表示客户端已返回本轮最终回复，不表示需求全部实现或测试全部通过。
- 标题用“Codex”或“Pi”标明通知来源。
- Codex 和 Pi 报错时显示“本轮处理报错”和错误信息，非手动中断时显示“本轮意外中断”。
  手动停止不提醒；自动重试尚未结束时不提醒。Codex 用新输入替换当前轮次和退出审阅也不提醒。
- Codex 请求操作授权、Pi 扩展弹出确认对话框时显示“等待操作授权”，需返回会话确认。群内不能代为授权。
  同一轮次的相同请求只提醒一次；轮次结束后取消尚未开始投递的授权提醒，迟到的请求不再入队。
- Codex 和 Pi 的结果通知附带本轮耗时；旧 Codex 客户端没有提供耗时时不显示。
  Pi 的耗时包括自动重试、压缩、排队的后续执行和等待确认的时间。
- 群消息以文字显示项目名和会话名；读取不到会话名时只显示项目名。最终回复默认排版为 Markdown PNG 图片并自动分页，个人可选择文字或按长度自动选择。
- 将 `CODEX_NOTIFY_DETAIL` 设置为 `full`（完整）时，额外显示会话 ID 和轮次 ID；默认 `simple`（简洁）隐藏这两个标识。
- QQ 文字部分默认最多 3500 个字符，超长文字附带截断提示；图片包含接收到的完整回复。图片生成失败时改发文字，未提供最终回复时发送文字提示。
- 不转发用户输入、过程日志或完整工作目录。
- 个人通知默认接收全部事件，可在后台筛选完成通知的耗时，并分别开关报错、意外中断和授权提醒。
- 个人通知默认在报错、意外中断和等待授权时 @ 本人，完成通知默认不 @。用户可在后台“个人通知设置”逐项调整。
- 所有者为自己和其他 QQ 号指定投递群；每个用户使用个人 Token，只向自己的指定群投递。群号不能通过通知请求修改。
- 原有部署级共享 Token 继续向全部已配置、已开启的目标群投递。
- 普通群从配置数据库读取，必须同时开启群聊和“Codex通知”插件；无需再写入 env。
- 专用管理群可以作为目标，但必须明确写入 `CODEX_NOTIFY_GROUP_IDS`；
  它不使用受管群的插件开关，移除配置或关闭全局服务后停用。

## 配置 Bot

先启用或保留已有的 Web 管理后台配置，例如：

```dotenv
WEB_ADMIN_PUBLIC_URL=https://admin.example.com
WEB_ADMIN_HOST=127.0.0.1
WEB_ADMIN_PORT=8080
```

已有后台时保持原域名、地址和端口，在 Bot 的 `.env.prod` 中增加通知配置：

```dotenv
CODEX_NOTIFY_ENABLED=true
# 可选：补充目标群，例如不使用受管群开关的专用管理群。
# CODEX_NOTIFY_GROUP_IDS=[123456789]
# 可选：保留原有共享 Token 接入；多用户使用后台生成的个人 Token。
# CODEX_NOTIFY_TOKEN=REPLACE_WITH_AT_LEAST_32_RANDOM_BYTES
```

后台选群列表只显示已开启 Codex 通知的群。普通群从配置数据库读取，并要求群聊和
Codex 通知插件均已开启；写入 `CODEX_NOTIFY_GROUP_IDS` 不会绕过普通群的插件开关。
专用管理群仍通过 `CODEX_NOTIFY_GROUP_IDS` 明确启用。
数据库中的群聊或插件设置修改后立即生效，无需修改 env 或重启。
Bot 必须已加入目标群并能够发言。
个人 Token 在后台生成，无需配置 `CODEX_NOTIFY_TOKEN`。如保留共享 Token，两端使用
同一个独立生成的随机 Token，至少为 32 个无空白 ASCII 字符。
通知 Token 与后台登录会话独立，不能用于后台管理 API；后台登录 Cookie 也不能
替代通知 Token。修改部署配置后重启 Bot。启用通知却未配置
`WEB_ADMIN_PUBLIC_URL` 时，服务会在启动阶段报错。

普通群还需由 Bot 所有者在专用管理群开启群聊与插件，并分别确认：

```text
@Bot 配置 群聊 123456789 开
@Bot 确认
@Bot 配置 插件 123456789 Codex通知 开
@Bot 确认
```

如果群聊已开启，只需开启插件。插件名也接受 `codex_notify`。
配置命令属于帮助中的“Bot与网站服务”分类，仅 Bot 所有者可用；例如：

```text
@Bot 帮助 配置
@Bot 配置插件 123456789 Codex通知 开
```

紧凑形式只省略 `配置` 后的第一个分隔，子命令和参数之间仍需保留空格。
关闭群聊或插件会取消该群尚未投递的通知，重新开启后不会补发被取消的内容。

| 环境变量 | 默认值 | 用途 |
| --- | --- | --- |
| `CODEX_NOTIFY_ENABLED` | `false` | 是否启用后台通知接口和投递循环 |
| `CODEX_NOTIFY_TOKEN` | 无 | 可选的旧共享 Bearer Token；向全部已开启目标群投递 |
| `CODEX_NOTIFY_GROUP_IDS` | `[]` | 可选的补充目标群，普通群仍需开启通知插件；专用管理群在此启用；JSON 整数数组，不允许重复 |
| `CODEX_NOTIFY_DATABASE_PATH` | `data/codex_notify.sqlite3` | 通知事件和投递状态数据库 |
| `CODEX_NOTIFY_DETAIL` | `simple` | `simple`（简洁）显示项目名和会话名；`full`（完整）额外显示会话和轮次 ID |
| `CODEX_NOTIFY_MAX_MESSAGE_CHARS` | `3500` | 群消息文字部分的字符上限及自动模式的文字长度门槛，范围 500 至 4000，图片正文不受此限制 |
| `CODEX_NOTIFY_SEND_TIMEOUT_SECONDS` | `15` | 单次 QQ 发送超时，范围大于 0 且不超过 120 秒 |

这些配置属于部署级设置，通过环境变量维护，不使用“配置 设置”修改。
Web 后台的普通群插件列表会显示“Codex通知”，开关权限仍限 Bot 所有者。
通知队列在后台 HTTP 服务开始接收请求前初始化，后台服务关闭时停止投递任务。
图片与聊天分析报告共用字体设置，默认使用项目自带的 Noto Sans SC。也可通过 `ANALYSIS_REPORT_FONT_PATH` 指定中文字体文件。

## 多用户后台接入

1. Bot 所有者私聊发送 `管理后台`，登录后打开 **Codex 通知** 页面。
2. 先开启目标群的群聊和 Codex 通知插件，再在“授权通知用户”填写 QQ 号并选择投递群。
   列表只显示当前已开启通知的群，保存授权时也会重新检查开关；关闭插件后，该群立即
   从可选列表移除，停止投递并取消尚未发送的通知。
3. 授权用户添加 Bot 好友后，私聊发送 `管理后台`，使用一次性链接登录。
   群聊中也可发送 `@Bot 管理后台`，登录链接只通过私聊发送。
4. 在 **Codex 通知** 页面生成个人 Access Token、下载脚本与通知配置，按页面教程配置
   Codex 的轮次通知 hook、仅完成通知的用户级 `notify` 或 Pi 扩展。
5. 所有者点击“设置我的投递群”，勾选目标群并保存，再生成个人 Token。所有者本人也
   显示在授权列表中，可随时编辑投递群；修改后立即生效，已有个人 Token 无需更换。
   生成或重置 Token 都会保留指定群，后续开启其他群的通知插件不会扩大个人投递范围。
   尚未设置投递群时，所有者的个人通知不会发送，也不能生成个人 Token。

所有者的客户端应使用后台生成的个人 Token。旧部署级共享 `CODEX_NOTIFY_TOKEN`
继续按全局范围投递，不使用个人投递群设置。

`管理后台` 必须完整匹配；`管理后台123` 和 `管理后台 现在` 不会触发。
该命令属于“Bot与网站服务”帮助分类，仅向管理角色和通知授权用户展示。
授权用户可发送 `帮助 Bot与网站服务`（也支持 `帮助Bot与网站服务`）查看入口说明。
只有通知授权的普通成员只能查看自己的通知页面，不能获取群管理、问答或运行时配置权限；
管理角色仍按原有范围执行操作，通知权限由所有者单独授权。

个人 Token 仅在生成后显示一次，页面提供复制和配置下载；数据库仅保存 Token 的 SHA-256
摘要，不保存原文。离开页面后需重置 Token 才能再次获取；重置使旧 Token 立即失效，
用户需更新本地配置。每个 QQ 号有一个有效 Token，可供其多台设备使用。
所有者撤销授权后，该用户的 Token 和通知后台访问权限立即失效，待投递通知取消；
移除某个投递群也会取消该用户在该群的待投递通知。所有者移除自己的投递设置后，
个人 Token 失效、待投递通知取消，仍可登录和管理后台。已发送消息不会撤回。
授权、Token 摘要和投递状态均保存在 `CODEX_NOTIFY_DATABASE_PATH`，重启后保留。

## 个人通知设置

授权用户在通知页面的“个人通知设置”中选择需要 @ 自己的事件，保存后用于新接收的
Codex 和 Pi 通知。完成、报错、意外中断和等待授权均可单独勾选；默认仅勾选后三项。
只会 @ Token 所属 QQ 账号，客户端不能指定其他人。共享 Token 没有个人身份，不发送 @ 提醒。

“通知范围”提供三种选择：

- **全部通知**：接收全部完成通知。
- **仅异常和授权**：关闭完成通知。
- **仅接收耗时超过 N 分钟的完成通知**：仅接收耗时严格超过门槛的完成通知，门槛为 1 至 1440 的整数分钟。
  恰好等于门槛或客户端未提供耗时时不发送完成通知。

报错、意外中断和授权提醒分别通过“异常与授权通知”的开关控制，不受上述耗时门槛限制。
关闭事件通知后，即使勾选该事件的 @ 选项也不会发送消息。共享 Token 继续发送全部事件。

“消息显示方式”提供三种选择：

- **文字**：标题与最终回复一起发送，便于搜索和复制。超过文字上限时截断并显示“回复已截断”。
- **图片**：标题用文字，最终回复排版为 Markdown 图片；长回复自动分页。这是默认模式。
- **按长度自动选择**：标题与回复的文字总长度不超过部署设置的文字上限时发送文字，否则发送图片。
  默认上限为 3500 字符，@ 后的换行也计入文字长度。

图片生成失败时自动改发有长度限制的文字。QQ群发送失败仍保留队列并重试。
共享 Token 和升级前已入队的通知使用默认图片模式，也支持图片失败降级。

被过滤的事件仍会确认接收并记录去重；被过滤的结束事件仍清理该轮尚未投递的授权提醒。
修改设置后重新提交同一事件不会补发。

设置保存在数据库中，重启、重置个人 Token 或调整投递群后保留。已入队通知使用接收时的
设置，修改偏好不会改变正在重试的通知。所有者需先设置自己的投递群，才能保存个人设置。

## 配置 Codex 转发脚本

转发脚本为 [`scripts/codex_notify.py`](../../scripts/codex_notify.py)，
要求 Python 3.10+。脚本可以与 Bot 分别运行在不同机器上。

将 [`scripts/codex_notify.example.json`](../../scripts/codex_notify.example.json)
复制到 **Codex 实际执行环境** 的用户配置目录，例如
`~/.codex/qqbot-notify.json`，填写：

```json
{
  "url": "https://admin.example.com/integrations/codex/notify",
  "token": "REPLACE_WITH_THE_SAME_BOT_TOKEN",
  "timeout_seconds": 10
}
```

将示例域名替换为现有 `WEB_ADMIN_PUBLIC_URL`，并追加
`/integrations/codex/notify`。同机联调可使用
`http://127.0.0.1:8080/integrations/codex/notify`，端口应与
实际 `WEB_ADMIN_PORT` 一致。

保护配置文件，Linux 可执行 `chmod 600 ~/.codex/qqbot-notify.json`。
脚本也支持 `CODEX_NOTIFY_URL`、`CODEX_NOTIFY_TOKEN` 和
`CODEX_NOTIFY_TIMEOUT_SECONDS` 环境变量，环境变量优先于 JSON 文件。
桌面端建议使用配置文件，以免桌面应用启动时没有继承所需的环境变量。

如需完成、报错、非手动中断及操作授权提醒，使用下方的轮次通知 Hook。
只需要完成通知时，可在 Codex **用户级** `~/.codex/config.toml` 顶层配置 `notify`：

```toml
notify = [
  "/usr/bin/python3",
  "/absolute/path/qqbot_manager/scripts/codex_notify.py",
  "--config",
  "/home/yourname/.codex/qqbot-notify.json"
]
```

路径必须替换为实际 Python、脚本和配置文件的绝对路径。不要把 `notify` 放在
`[tui]` 等其他表内，也不要覆盖已经存在的其他通知脚本而不保留其功能。
Codex 会将通知 JSON 自动追加为最后一个参数。
项目级 `.codex/config.toml` 中的 `notify` 会被 Codex 忽略。

Windows 原生执行环境的示例：

```toml
notify = [
  "C:/Python313/python.exe",
  "D:/qqbot_manager/scripts/codex_notify.py",
  "--config",
  "C:/Users/YourName/.codex/qqbot-notify.json"
]
```

在 WSL 中运行 Codex 时，使用 WSL 路径和该环境的配置目录；在 Windows 原生环境中
运行时，使用 Windows 路径。请按任务的实际执行环境配置路径，仓库存放位置不能决定执行环境。
配置后重启客户端或新建会话，并运行一个短任务验证该客户端是否触发 `notify`。

### Codex 轮次通知 Hook（CLI / App / WSL）

Windows Codex App 可能将顶层 `notify` 包装为自己的 Windows 桌面回调。
任务在 WSL 中执行时，该 Windows 路径无法直接启动；修改这个路径还可能被
App 再次覆盖。这种执行环境使用原生钩子接入，保留 App 自己的
桌面回调，并移除其中旧的 QQ 转发入口，避免两条通知入口同时启用。

所用版本需支持异步 `UserPromptSubmit` 钩子，并在轮次结束记录中提供错误信息；
已使用 Codex CLI 0.162.0-alpha.17.2 验证完成、失败和手动停止。
在用户配置的 `[features]` 中启用 `hooks = true`，
在实际 `CODEX_HOME` 下的 `hooks.json` 中添加以下配置。
替换旧的 QQ 通知 `Stop` 项或 `notify` 入口，保留其他钩子和 App 桌面回调。
Python、脚本和配置路径均使用实际执行环境的绝对路径；以下为 WSL 示例。

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "/usr/bin/python3 /absolute/path/qqbot_manager/scripts/codex_notify.py --config /mnt/c/Users/YourName/.codex/qqbot-notify.json --hook",
            "async": true,
            "timeout": 86400,
            "statusMessage": "等待 Codex 轮次结果"
          }
        ]
      }
    ],
    "PermissionRequest": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "/usr/bin/python3 /absolute/path/qqbot_manager/scripts/codex_notify.py --config /mnt/c/Users/YourName/.codex/qqbot-notify.json --hook",
            "async": true,
            "timeout": 45,
            "statusMessage": "发送操作授权提醒"
          }
        ]
      }
    ]
  }
}
```

`--hook` 收到 `UserPromptSubmit` 后，由 Codex 在后台运行，只读该会话的
`transcript_path`，等待对应 `turn_id` 的结束记录，再提交一次结果。
不转发用户输入、工具输出或中间错误；有终态错误才发报错提醒。
手动停止等无需提醒的结束记录只提交静默结束事件，用于清理排队中的授权提醒。
`PermissionRequest` 同样在后台提交提醒，发送操作名称，不发送命令、工具参数或用户输入。
请求标识由工具和参数计算摘要，同一轮次的相同请求重复触发时不会重复提醒。
脚本不返回授权决定、继续任务或阻止结束的指令，
提交失败会报钩子错误。现有 `Stop` 接入仍可发送完成通知，但不支持异常提醒，
不要与新的轮次通知 Hook 同时使用。

技术说明：兼容 `task_complete` / `turn_complete` 的 `error` 字段以及
`turn_aborted` 记录。忽略 `interrupted`、`replaced`、`review_ended` 中断原因，
其余中断原因发送提醒。记录文件尚未创建时会短暂重试，被截断后会重新读取。
后台 Hook 最长等待 24 小时，收到结束记录即退出，
会话关闭时由 Codex 取消。应用被强制结束、没有写入结束记录时无法发送提醒。
会话记录格式可能随 Codex 更新变化，升级后需验证实际完成和失败事件。

Codex 的接入方式都会自动补充会话名：只读查询 `CODEX_SQLITE_HOME`（未设置时使用
`CODEX_HOME`，默认 `~/.codex`）下的 `state_*.sqlite`，优先使用会话 `name`，
其次使用 `title`；数据库不可用或没有对应记录时，读取 `CODEX_HOME` 下的
`session_index.jsonl` 中该会话最新的 `thread_name`。读取失败仍照常提交通知。

新建或修改的钩子必须通过 Codex 的钩子信任检查后才会执行。在 CLI 的
`/hooks` 中检查、审阅并信任这个具体钩子，再用新会话验证实际轮次结束事件。
手动调用脚本成功说明通知可以提交；App 是否会自动触发，还需用实际轮次结束事件验证。

## 配置 Pi

Pi 0.87.0+（需支持 `agent_before_settle`、`agent_settled` 和 `ui_prompt_start`）通过扩展 [`scripts/pi_notify.ts`](../../scripts/pi_notify.ts) 接入。
将它复制到 `~/.pi/agent/extensions/qqbot-notify.ts`，或在 Pi 用户级
`settings.json` 的 `extensions` 数组中追加该文件的绝对路径。保留已有扩展和设置。
使用 `PI_CODING_AGENT_DIR` 时，以下文件放在该目录下。

在 `~/.pi/agent/qqbot-notify.json` 配置转发命令，Python、脚本及通知配置均使用
实际执行环境的绝对路径：

```json
{
  "command": [
    "/usr/bin/python3",
    "/absolute/path/qqbot_manager/scripts/codex_notify.py",
    "--config",
    "/home/yourname/.codex/qqbot-notify.json"
  ]
}
```

`--config` 指向前文包含 `url`、`token` 和 `timeout_seconds` 的通知配置文件，
可以复用已有 Codex 配置，也可以使用 Pi 自己的文件。无需另配置接口、Token 或目标群。
Windows 原生 Pi 可使用 Windows Python 和脚本路径；如果转发脚本保存在 WSL，
则将 `command` 设为以下形式，并替换发行版名称及路径：

```json
{
  "command": [
    "C:/Windows/System32/wsl.exe", "--distribution", "Ubuntu", "--exec",
    "/usr/bin/python3",
    "/home/yourname/qqbot_manager/scripts/codex_notify.py",
    "--config", "/mnt/c/Users/YourName/.codex/qqbot-notify.json"
  ]
}
```

扩展通过标准输入传递通知，转发命令不经 shell 执行。Pi 在 `agent_settled`
事件触发后发送结果：自动重试、压缩和排队的后续执行结束后，才投递最终回复、
报错或意外中断提醒，并附带从本轮开始到结束的耗时。失败和中断不转发未完成的回复；
工具调用消息、思考内容和用户输入不转发。手动停止保持静默。

Pi 扩展在本轮运行中使用 `ctx.ui.confirm()` 等待确认时，立即发送操作授权提醒。
提醒只包含工具名称；没有唯一的正在运行工具时显示“交互确认”，不转发对话框标题、命令或工具参数。
选项、输入框、编辑器和自定义界面不发送授权提醒。确认仍在 Pi 中完成。

会话名直接从 Pi 读取，未命名时只显示项目名。每轮生成独立轮次 ID，自动重试和后续执行
沿用该 ID，授权提醒与最终结果也使用同一个 ID；相同确认请求按请求标识去重。
手动停止或工具结束且未提供最终回复时，仅在已有授权提醒的情况下提交静默结束事件，
清理尚未投递的授权提醒。重复触发结束事件不会重新提交通知。
提交失败在 Pi 中显示提示；转发子进程最多运行 45 秒。

技术说明：`agent_before_settle` 的结果区分正常完成、报错和非主动中断；显式取消会跳过
该边界，因此只清理授权提醒。每次底层 `agent_start` 保留整轮起始时间，最终在
`agent_settled` 计算耗时。会话切换、重新加载或关闭时清理扩展状态，不发送旧回复。
强制结束进程、没有触发结束事件时无法发送提醒。

升级时替换原有 Pi 扩展并重新启动 Pi；已使用绝对路径加载仓库脚本时可重新加载扩展。
Bot 端需升级到支持 Pi 的版本并重启，群消息才能正确显示
“Pi”及项目名、会话名。原有 `Codex通知` 群开关同时控制两种来源。

## 复用现有后台站点

现有后台的 `location /` 代理可以直接处理 `/integrations/codex/notify`，
继续转发到现有后台服务，配置示例见 [部署手册](../../DEPLOYMENT.md#web-管理后台)。
若代理只允许部分路径，将该通知路径加入原站点的代理范围，并保留
`Authorization` 请求头。不同机器之间使用后台现有 HTTPS 地址，无需增加
域名、证书或对外开放的端口。

脚本只允许 HTTPS 或本机 HTTP，不跟随重定向；不要把 Token 放在 URL 中。
此前独立通知监听已移除；升级时将发送地址改为后台域名下的新路径，并清理旧的
独立监听配置和代理规则。

## 手动验证

先启动 Bot、配置目标群和开关，再在 Codex 执行环境运行：

```bash
python3 /absolute/path/qqbot_manager/scripts/codex_notify.py \
  --config "$HOME/.codex/qqbot-notify.json" \
  '{"type":"agent-turn-complete","thread-id":"manual-test","turn-id":"1","cwd":"/tmp/demo","last-assistant-message":"通知链路测试。"}'
```

脚本退出码 `0` 表示服务已接收或已接收过相同事件，不表示 QQ 已发送成功。
再次使用相同会话和轮次不会重新投递；再次测试时换一个 `turn-id`。
脚本最多向服务提交三次，网络错误或 HTTP 5xx 会短暂退避后重试；
配置错误、其他 HTTP 错误或最终提交失败返回非零退出码。
未知事件类型直接忽略，不发送网络请求。

## 接口与持久化

接口为 `POST /integrations/codex/notify`，要求 `Content-Type: application/json` 和
`Authorization: Bearer <Token>`，请求体上限为 256 KiB。
接口不要求后台登录 Cookie 或浏览器 Origin，其他后台 `/api/*` 仍执行原有的
会话鉴权与来源检查，普通后台 API 的 16 KiB 请求体上限保持不变。

| 字段 | 含义 |
| --- | --- |
| `type` | `agent-turn-complete`、`agent-turn-failed`、`agent-turn-interrupted`、`agent-approval-required` 或静默的 `agent-turn-cancelled` |
| `source` | 可选，`codex` 或 `pi`，默认 `codex` |
| `thread-id` | 必填，会话标识，1 至 256 个字符，不得包含空白或控制字符 |
| `turn-id` | 必填，轮次标识，约束同上 |
| `thread-name` | 可选，会话名称，最多 256 个字符；转发脚本从本地会话元数据补充 |
| `cwd` | 可选，工作目录，仅使用末级名称生成项目名 |
| `last-assistant-message` | 可选，最终回复，可以为 `null` |
| `error-message` | 可选，错误信息，最多 4000 字符；转发脚本和服务端都会隐藏其中的 URL 和 Bearer 凭证 |
| `duration-ms` | 可选，本轮耗时，非负整数毫秒 |
| `request-id` | 授权提醒必填，请求摘要或唯一标识，约束与轮次标识相同 |
| `tool-name` | 授权提醒必填，操作名称，最多 128 字符 |

其他字段不参与消息生成或群路由。转发脚本只提交上述字段，并将超过
40000 字符的最终回复截断；Bot 接收的最终回复最多为 64000 字符，并受请求体大小限制。

| HTTP 状态 | 含义 |
| --- | --- |
| `202`，`status=accepted` | 事件已写入 SQLite；未被个人设置过滤的通知已创建各群投递记录，等待投递 |
| `200`，`status=duplicate` | 同一用户、来源、会话和轮次已接收，不重新选择群或重新投递 |
| `400` | JSON 或事件字段无效 |
| `401` | Token 不匹配、已重置或授权已撤销 |
| `409` | 没有已配置且已开启的目标群 |
| `413` / `415` | 请求体过大 / 请求格式不是 JSON |
| `503` | 服务关闭、存储暂时不可用或待投递记录达到 1000 条上限 |

已接收的完整回复保存在通知数据库中，Bot 重启后继续生成图片并投递。
升级前已经被截断的待投递回复会按保存的内容生成图片。
Milky Bot 离线时保留队列，恢复后继续发送；
发送失败采用指数退避，首次等待 5 秒，最长等待 30 分钟，投递循环每 5 秒检查。
每个群独立记录结果，重试某个群不会重新发送到已成功的其他群。
日志只记录目标群、尝试次数和错误类型，不记录 Token、最终回复或用户输入。

默认情况下，同一用户、来源、会话和轮次的接收去重记录持续保存在数据库中；启用下述保留策略后，去重保障覆盖配置的保留窗口。用户之间分别去重；
个人 Token 重置不会改变该 QQ 号的去重记录。Pi 使用内部会话前缀隔离，
原有 Codex 去重记录保持有效。授权提醒额外按请求标识去重，与本轮最终结果分别保存。
结束事件会清理对应用户、来源、会话及轮次的待发授权提醒；静默结束事件不创建群投递。
去重记录保留期间，已结束轮次的迟到授权请求也返回 `200`、`status=duplicate`，不再投递。
QQ 发送与本地数据库提交无法在同一事务中完成。若 QQ 已收到消息，但请求超时，或进程在保存成功状态前退出，重试可能重复发送。因此，通知会持久保存并重试，但无法保证 QQ 只收到一次。
删除数据库会丢失用户授权、Token 摘要、去重和待投递状态。

Bot 整个进程停止时无法接收新事件；转发脚本三次提交失败后不会在后台无限重试。
只有已经收到 `accepted` 的事件才有恢复后补发保障。

### 保留策略与备份

新增的数据清理默认关闭。确认保留期限并完成备份后，在部署环境中设置 `DATA_RETENTION_CLEANUP_ENABLED=true` 并重启。管理套件每天统一维护；即使通知投递开关关闭，已有通知数据库也会参与清理。

- `CODEX_NOTIFY_CONTENT_RETENTION_DAYS=7`：整条通知的所有目标群都已发送或取消后，保留正文和投递明细 7 天；之后清除这些内容，继续保留接收去重键。
- `CODEX_NOTIFY_DEDUP_RETENTION_DAYS=30`：从相同完成时间起保留去重键 30 天，不得短于正文保留期。过滤后的通知、静默结束事件和已取消的授权提醒也使用此策略。
- 仍有待投递目标的通知不参与清理，包括已成功发送到部分群的通知。服务端继续按原退避规则重试；客户端自动提交最多三次，远短于至少一天的去重窗口。窗口到期后，手工重放相同事件会被作为新事件接收。
- 升级时无法确定完成时间的历史已完成记录，从升级时开始计算保留期。用户授权、个人偏好和 Token 摘要持续保留。

启用或缩短期限前，使用 SQLite 在线备份或停机备份 `CODEX_NOTIFY_DATABASE_PATH`，备份放在清理目录之外，并由运维设置独立保留期、验证恢复。导出、分析报告和主数据库的保留与备份规则见[管理套件的数据存储与备份](../manager_suite/README.md#数据存储与备份)。

本接口仅接收结果和授权提醒。是否授权或确认，仍需回到 Codex 或 Pi 会话决定；通知也不代表任务目标已达成。
客户端接入方式以 OpenAI 的
[通知文档](https://developers.openai.com/codex/config-advanced#notifications)
和[配置参考](https://developers.openai.com/codex/config-reference)为准。
异步钩子的配置与运行规则见 [Hooks 文档](https://learn.chatgpt.com/docs/hooks)。
