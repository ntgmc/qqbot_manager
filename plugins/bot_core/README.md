# Bot 公共核心

`bot_core` 为各业务插件提供共用配置、数据库、权限、插件开关、Web 后台和 Markdown 消息渲染，版本独立维护在 `plugins/versions.py`。它随 Bot 常驻运行，不提供群级开关。

## 代码归属

| 位置 | 负责内容 |
| --- | --- |
| `plugins/bot_core/` | 公共配置与数据库、权限、角色与命令帮助、运行时配置、响应屏蔽、通知工具、运行状态、Web HTTP 服务、公开文档和 Markdown 图片 |
| `framework/` | 命令、事件、脚本运行与 Milky 适配等通用框架；与公共核心使用同一版本 |
| `frontend/` | Web 后台的 React 页面与公共组件；与公共核心使用同一版本 |
| `plugins/manager_suite/` | 群管命令、归档、风控、问答、成员统计、入群验证、聊天分析和网站业务 |
| 各业务插件目录 | 对应业务的命令、处理逻辑、配置及后台接口，例如 `plugins/codex_notify/web.py` |

Web 后台中的管理套件功能仍调用管理套件的业务处理函数；其他插件的后台接口仍由各插件实现，公共核心负责承载 HTTP 服务、登录和权限控制。修改公共后台不再要求管理套件跟随升级；同时修改业务处理时，才更新对应业务插件版本。

后台按 Bot、成员和群缓存 QQ 群角色，成功结果保留 5 分钟，查询失败保留 15 秒后重试；刷新时允许使用平台缓存。首次查询并行执行，每项最多等待 5 秒，同一查询的并发请求共用结果。到期刷新失败时拒绝该群访问，不沿用旧权限。Bot 重新连接后重新查询；群开关、管理分组、超管身份和分组授权仍在每次请求时检查。QQ 端角色变更受这段缓存及平台缓存的刷新时间影响。

共用数据库目前集中保留已有表和迁移，避免拆库或改变数据路径。`Config` 中原有环境变量、`manager.*` 运行时配置键、数据库文件、消息接口和后台 URL 均保持兼容。

后台群快照使用批量查询与聚合计数，群配置只读取选中群，完整诊断状态在展开时加载。公共 SQLite 连接统一使用 WAL + NORMAL；断电或系统崩溃可能丢失最近已提交的事务。索引、写入成本、连接复用及 aiosqlite 的评估见 [SQLite 性能记录](../../docs/sqlite-performance.md)。

## 主人直接登录与全局发言开关

配置 `WEB_ADMIN_OWNER_TOKEN`（独立的至少 32 字节随机密钥）后，主人可以直接打开后台并输入密钥，无需 Bot 发送消息。密钥入口固定使用 `OWNER_USER_ID`，沿用现有会话时效、HttpOnly Cookie 和同源检查；不接受客户端指定其他账号。Bot 离线时也可登录并保存全局发言开关，重新连接后继续使用该会话。

`core.message_sending_enabled` 是持久化的全局运行时配置，环境默认由 `MESSAGE_SENDING_ENABLED` 提供，默认开启。主人可使用后台按钮，或通过管理套件命令 `关闭所有发言` / `开启所有发言` 修改。关闭时，`message_sending.py` 在 Milky 的 `_call` 传输入口拒绝所有 `send_*`、`upload_private_file` 和 `upload_group_file`，抛出 `ActionFailed`，避免待发任务误记成功；查询、消息接收和非发送管理 API 不受影响。NoneBot 的 CallingAPI hook 会吞掉普通异常，因此不能用于此处的失败拦截。升级 Milky 适配器时需要运行 `tests.test_message_sending` 验证此入口；已发往协议端的请求不在撤回范围内。

## 插件接入

业务插件在导入公共模块前声明依赖：

```python
from nonebot import require

require("plugins.bot_core")

from plugins.bot_core.database import plugin_config, store
from plugins.bot_core.permissions import permissions
from plugins.bot_core.plugin_settings import plugin_settings
from plugins.bot_core.messages import Markdown, render_message, render_text_panel
```

`require` 保证公共核心先加载，多次声明不会重复注册生命周期。单独导入公共配置、权限、渲染器或 Web 模块不会自动导入管理套件业务。实际调用各业务的后台处理器时，才导入对应业务模块。

公共核心启动时初始化数据库，加载 AI 连接、运行时配置和插件开关，初始化响应屏蔽，再启动 Web 服务；关闭时清理 Web 服务。群消息归档队列和维护任务由管理套件维护。群级关闭管理套件不会停止公共后台和其他插件使用的公共能力。

`render_text_panel` 将已有多行回复排成图片面板，单行提示保持文字，失败时回退完整原文；只在聊天发送入口调用，便于其他入口继续复用文字结果。完整渲染示例及已接入的命令范围见 [Markdown 消息渲染](../../docs/markdown_messages.md)。内置中文字体位于 `plugins/bot_core/resources/fonts/`，部署时须保留字体及授权文件。

## 版本管理

- `pyproject.toml` 的 `project.version` 是合集版本，`uv.lock` 中的项目版本同步更新。
- `PLUGIN_VERSIONS["bot_core"]` 是公共核心版本；修改本目录、`framework/` 或 `frontend/` 的代码时更新它。
- 修改业务插件代码时更新该插件版本；仅修改公共核心，无需更新管理套件或其他业务插件版本。
- 同时修改公共核心与业务插件时，分别更新实际受影响的版本。本次拆分调整了所有业务插件的导入与依赖声明，因此它们各自更新一次版本。
- 合集版本随发布变更更新。新增兼容功能升 minor，兼容修复升 patch，不兼容变更按仓库版本规则处理。文档和测试单独修改不要求升版。

`运行状态`、后台“插件概览”和公开文档会展示公共核心版本；群聊插件设置只展示可按群启停的业务插件。

后台“插件”页允许所有者将业务插件在全部已配置群停用，停用持久化后调用一次该插件的 reload 回调。猜干员与 PRTS 通过 `plugin_settings.register_cache_cleanup` 注册缓存清理回调；只有插件已在全部群停用且服务停止成功，才会执行清理。停用、清理与群级开关共用保存锁，避免清理期间重新启用；缓存清理返回释放的字节数，后台记录审计日志。公共核心不提供停用或清理入口。

后台“分组管理”仅向主人开放，分为群聊与容量、超管权限和插件状态。群聊支持多选、全选筛选结果及批量修改分组、管理开关、插件和 MAA 自动上传；超管支持批量替换多分组授权。超管名单包含环境配置和数据库记录，授权存储于 `super_admin_management_groups`，删除分组时级联清除对应授权。

群归属变更复用数据库中的入口群清理规则，并刷新权限、策略和问答缓存。批量插件操作由服务端按当前分组归属和群管理开关确定范围，使用同一保存锁、一个数据库事务和一次插件 reload；Bot 未加入但已开启群管理的预设群也在范围内。保存成功但 reload 失败时，接口返回 `saved: true`，页面刷新实际状态。公共核心不参与群级开关。分组修改和批量插件操作记入审计。

`SessionAccess` 持有本次请求读取的超管分组授权及群归属映射，所有群访问检查按所属分组判断，共享策略按分组授权判断。快照、问答、插件状态、个人通知可见群及待确认操作均使用同一范围。超管权限预览以目标群所属分组为范围；V28 迁移移除旧 `web_group_permissions` 表。聊天命令的 QQ 权限规则保持现有行为。

`POST /api/groups/batch` 接受 `group_ids`、`action`（`set_management`、`set_plugin`、`set_maa_upload`）、`enabled` 和 `confirmed: true`，插件操作还需 `plugin`。写入前统一验证所有目标；群管理和插件批量保存后仅 reload 一次。分组归属与超管授权通过 `/api/management-groups` 的 `assign_group`（`group_ids`）和 `assign_super_admin`（`user_ids`）批量写入单个事务。MAA 操作在运行时配置保存锁内更新选中群，保留其他群配置。

后台支持主人设置主分组，并刷新权限缓存；群容量和其他省略分组参数的跨群命令共用主分组。`GET /api/group-capacity` 仅主人可用，可用 `management_group_id` 指定分组，省略时查询主分组。接口调用管理套件的容量服务，与 QQ 命令共用统计及推荐。容量服务复用 `group_snapshots` 保存查询结果，实时读取失败时回退到最近有效快照；无需新增迁移。后台每次点击查询都会重新请求数据。

## 验证

```bash
uv run --frozen python -m unittest -q tests.test_bot_core tests.test_markdown_messages tests.test_report_renderer
uv run --frozen python -m unittest -q
cd frontend
npm test
npm run build
```
