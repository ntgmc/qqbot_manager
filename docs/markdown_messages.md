# Markdown 消息渲染

各插件的通用图文通过 `plugins.bot_core.messages.render_message` 构造 Milky 消息，再交给现有发送入口。`Markdown` 标记需要转成图片的内容，普通字符串保持文字；参数顺序就是发送顺序。

## 纯图片

```python
from plugins.bot_core.messages import Markdown, render_message

message = await render_message(Markdown("# 查询结果\n\n**已完成**\n\n- 第一项\n- 第二项"))
await bot.send(event, message)
```

长内容自动分页，同一个消息中会包含多张 PNG。

## 命令回复面板

已有的多行文字回复可使用 `render_text_panel`：首行为标题，其余内容保留换行。图片省略命令标题前的装饰 emoji，避免字体缺字显示为方框；昵称、事项标题等内容中的 Markdown 特殊字符按原文显示。单行提示保持文字，图片渲染失败时回退到完整原文。

```python
from plugins.bot_core.messages import render_text_panel

message = await render_text_panel("群状态\n人数：120/200\n自动清理：关")
await bot.send(event, message)
```

在聊天发送入口选择需要图片展示的回复，业务查询函数仍返回文字，供 Web 后台等入口复用。目前转换范围如下：

| 功能 | 图片回复 |
| --- | --- |
| 管理套件 | 帮助目录和用法、群状态与运行状态、网站状态查询、成员统计与扫描、群设置、违规和审计记录、分组统计、群与黑名单清单；配置、风控、入群验证、管理分组、群别名、超管、违禁词和问答的默认查询，以及问答列表、配置查看 |
| PRTS 作业 | 关卡难度、关卡与活动排行、干员统计与排行、数据同步状态 |
| 明日方舟提醒 | 分类、事项列表、我的订阅、待审候选及详情、来源状态 |
| 请求管理 | 默认规则、待审核请求清单 |
| MAA | 版本摘要、镜像检测状态、上传状态、上传测试结果 |
| 猜干员 | 赛季排行榜、个人积分、资源状态、别名查询、游戏结算明细 |
| 网站排班 | 私聊帮助目录和用法 |

操作确认、错误和进度提示保持文字。群回复保留真正的 QQ 提及；猜干员结束提示和积分保存失败提示保留文字，明细使用图片。下载和后台登录链接、排班查询中的档案 ID、结果 ID 及翻页命令继续使用文字，方便点击和复制。问答自动回复与 MaiBot 转发内容沿用原有消息形式。

## 今日方舟专属卡片

`今日方舟` 使用 `plugins.arknights_reminders.today_renderer` 直接绘制深色方舟风格卡片，不经过 Markdown。`today.py` 先汇总结构化事项和查询入口，图片与失败时的文字回复共用这份数据。

长图使用项目自带的常规与粗体中文字体，固定宽 960 像素，高度按全部内容计算，输出单张 PNG。长标题和备注自动换行，常用查询使用命令与说明两列的紧凑行表，操作提示仅在分区标题处显示一次。`render_today_png` 返回 PNG 字节，Pillow 在线程中绘制，无需保存临时图片；任一步失败时回退完整文字，群回复仍保留真正的 QQ 提及。

## 关键通知保留文字，详情转成图片

```python
from nonebot.adapters.milky import MessageSegment

from plugins.bot_core.messages import Markdown, render_message

message = await render_message(
    MessageSegment.mention(user_id),
    "\n⚠️ 任务需要处理，请先查看截止时间。\n",
    Markdown("## 详细信息\n\n| 项目 | 状态 |\n| --- | --- |\n| 构建 | 失败 |"),
    "\n处理入口：https://example.com/tasks/123",
    fallback="⚠️ 构建失败，请查看 https://example.com/tasks/123",
)
await bot.send_group_message(group_id=group_id, message=message)
```

可以继续交替传入文字和多个 `Markdown` 块，也可以传入现有 `Message` 或 `MessageSegment`。换行由调用方显式写入，接口不会额外添加分隔符。只传普通文字或消息段时，直接构造消息，不执行图片渲染。

返回值也可以交给框架的 `ctx.reply(message)`、`bot.send_private_message(...)` 等现有入口。接口只构造消息，权限校验、目标选择、发送失败和重试由调用方处理。网站通知、Codex / Pi 通知及上述命令面板均使用公共消息渲染接口。

## 排版与失败回退

支持中文、标题、粗体、斜体、删除线、列表、引用、表格、分隔线、代码块和链接；链接地址会显示在图片中。HTML 按文字处理，Markdown 图片语法显示替代文字，不读取本地图片或下载远程图片。需要可点击的链接、可复制的命令或真正的 QQ 提及时，将它们作为文字或消息段传入。

图片默认宽度为 1280 像素，每页最高 4096 像素。可通过 `max_width`、`max_height` 调整；实际范围分别为 640–1600 和 640–8192 像素。渲染和临时文件读写在线程中执行，返回前已将 PNG 读入消息并清理临时目录，无需调用方保留文件。

任一 Markdown 块渲染或图片读取失败时，整个消息回退到文字，不发送残缺的图片。未传 `fallback` 时，用 Markdown 原文替换图片块，保留其他文字和消息段；传入 `fallback` 字符串或 `Message` 时，用它替换整个消息。文字长度限制由调用方根据业务决定，例如通知可传入有长度上限的摘要。

空白 Markdown 块不生成图片。任务取消会正常向外传递，发送异常也由现有发送入口处理。

## 并发预算与缓存

Markdown 消息与分析报告共用一个专用渲染线程，排版、PNG 编码和临时图片读写不占用数据库使用的默认线程池。突发请求依次排队；取消等待不会中断已开始的 Pillow 调用，后续渲染仍受同一个线程上限约束。关闭 Bot 时等待正在渲染的任务完成，并取消尚未开始的任务。

消息图片按完整 Markdown 内容、传入的字体路径、宽度和分页高度缓存 PNG 字节，采用 LRU 淘汰，最多保留 32 项，PNG 合计最多 16 MiB；单项超过预算时正常发送但不缓存。相同内容的突发请求只需首次渲染，后续任务复用全部分页。缓存不包含完整消息、QQ 提及、前后文字或失败回退内容；渲染和读取失败也不会写入缓存。持久报告仍每次生成文件。

帮助等权限相关内容必须在每次请求中完成权限校验，并按当前角色、插件开关及配置重新生成文字，再交给渲染接口。现有帮助入口遵循这一顺序：可见内容变化后自然使用新的缓存键；不同用户只有在最终内容完全相同时才共用图片，不会复用旧角色的帮助消息。字体路径解析另有最多 32 项的 LRU 缓存，不共享 Pillow 字体对象；修改字体路径会使用新键，在原路径替换字体文件后需重启 Bot。

可使用临时 SQLite 数据库和真实 Pillow 图片重测单张及突发负载，不读取生产数据：

```bash
uv run --frozen python scripts/markdown_benchmark.py --runs 3 --burst 32
```

基准比较原默认线程池、专用线程但不缓存、专用线程加缓存三种模式，分别测试重复内容与不同内容的突发请求，并报告图片耗时、实际渲染次数及数据库读写延迟。测试会断言三种模式生成的 PNG 一致，并校验缓存命中次数。

2026-10-31 本机结果：Python 3.14.4、Pillow 12.3.0，默认 I/O 池设为 32 个线程，每张 40 条帮助项，每轮同时请求 32 张，运行 3 轮，每轮清空 PNG 缓存。以下为中位数，数据库探针执行一次 SQLite 写入和一次读取：

| 模式 | 重复内容全部完成 | 期间数据库读写 | 不同内容全部完成 | 期间数据库读写 |
| --- | ---: | ---: | ---: | ---: |
| 默认线程池，无缓存 | 1773.7 ms | 1666.3 ms | 1801.2 ms | 1784.8 ms |
| 专用单线程，无图片缓存 | 3079.1 ms | 12.2 ms | 3125.8 ms | 12.2 ms |
| 专用单线程，有图片缓存 | 109.8 ms | 12.5 ms | 3112.4 ms | 11.6 ms |

重复内容每轮实际渲染由 32 次降为 1 次，未命中图片缓存的单张耗时仍约 95–97 ms。单线程预算保护了数据库工作线程，但会增加不同内容的整批完成时间；它也不能消除 CPU 竞争，空闲数据库探针中位数为 0.29 ms。这些是本机合成负载结果，未测生产负载。

## 字体和文件输出

`font_path` 可指定中文字体路径。默认使用 `plugins/bot_core/resources/fonts/` 中的 Noto Sans SC 常规和粗体，内置字体不可用时尝试系统中文字体。配置了 `ANALYSIS_REPORT_FONT_PATH` 的插件应在调用时传入对应的 `Path`，例如 `font_path=plugin_config.analysis_report_font_path`。

需要持久保存 PNG 时，使用公共底层接口：

```python
from pathlib import Path

from plugins.bot_core.markdown import render_markdown_to_pngs, run_render_job

paths = await run_render_job(
    render_markdown_to_pngs,
    "# 报告\n\n详细内容",
    Path("report.png"),
)
```

输出目录需已存在。第一页使用指定路径，后续页使用 `report_2.png`、`report_3.png` 等文件名。`render_markdown_to_png` 返回第一页路径；长内容需要完整发送时使用复数接口。管理套件原有的 `plugins.manager_suite.report_renderer` 保留这两个函数的兼容导入；`framework.markdown` 和 `framework.messages` 也保留兼容导入。公共能力的版本统一归属 `bot_core`。
