# 网站公告与正式版本通知接口

网站与 QQ Bot 通过 V1 接口同步公告和正式版本通知。Bot 通过 HTTPS 定时读取事件流，
网站无需访问 Bot，也无需为 Bot 配置公网 webhook。

## 发布事件模型

网站需在自身数据库中增加只追加记录的通知事件表。字段名称可按网站现有 ORM
约定调整，各字段的含义和约束必须符合下表：

| 字段 | 约束 | 说明 |
| --- | --- | --- |
| `sequence` | 单调递增 `BIGINT` 主键 | 事件顺序和游标来源，不使用时间戳排序 |
| `event_id` | `VARCHAR(128)`、唯一、不可修改 | 例如 `announcement:123`、`release:2026.08.04` |
| `event_type` | 枚举 | `announcement.published` 或 `release.published` |
| `title` | 非空纯文本，最多 120 字符 | 通知图片标题 |
| `summary` | 可空，纯文本或 Markdown，最多 500 字符 | 兼容旧事件与文字回退；使用摘要时限制为 300 字符，超长时以“……（完整内容见网站更新日志）”结尾，提示计入上限 |
| `markdown` | 可选、可空，最多 5000 字符 | 发布时的完整 Markdown 正文快照，保留换行与缩进；图片渲染优先使用且不截断 |
| `url` | 绝对 HTTPS URL | 已公开、用户可访问的公告或 changelog 页面 |
| `version` | 可空，最多 64 字符 | 正式版本事件必填，公告事件必须为空 |
| `published_at` | 带时区时间 | API 输出 RFC 3339 UTC 时间 |
| `created_at` | 数据库时间 | 事件实际入库时间 |

事件表不参与日常清理。`event_id` 永不复用，同一 ID 的公开字段也不得修改；这样 Bot
可以在长期离线后继续读取，并能安全识别网站的幂等重放。

Bot 优先将标题和 `markdown` 正文渲染为 Markdown PNG 图片，长内容自动分页，
不裁切代码块、链接或列表。正文原样持久化，重启和发送重试使用同一快照；SQLite
启动迁移 `0022_website_notification_markdown` 为已有事件增加可空正文，不改变投递状态或游标。

`markdown` 缺失、为 `null` 或为空白时使用 `summary`。版本通知增加“更新内容”
标题。公告和版本的纯文本摘要均按换行、中英文分号拆成独立列表项；`分类：内容`
（也支持英文冒号）和 `【分类】内容` 转为分类标题，后续条目归入该分类。未显式标注
分类时，以“新增”“优化”“修复”“调整”“移除”开头的条目按对应类别分组，其他条目
保留为普通列表。已有 Markdown 排版保留，不拆分代码、链接或列表中的分号。
例如 `新增：批量操作；下载加速；修复：登录异常；通知丢失` 会排成“新增”和“修复”
两个分类，每类各两个条目。

通知类型、版本号、发布时间和详情链接仍以文字发送，方便打开原文。渲染失败时回退
为原有文字通知。

## 生成事件的事务边界

公告仅在草稿第一次转换为公开发布状态时生成 `announcement.published`。编辑已发布
公告不重复通知；确需再次通知时，应创建新的公告发布记录和新的事件 ID。公告状态
更新与事件插入必须处于同一个数据库事务。

正式版本事件只表示已经成功上线的生产版本。生产部署、健康检查和 changelog 公开
全部完成后，才生成 `release.published`。普通 CI 构建、测试或预览部署、失败部署和
尚未对用户开放的版本均不得生成事件。

如果部署由独立 CI/CD 系统完成，流水线应在生产健康检查通过后调用网站内部受保护
的“确认正式发布”操作。该操作在一个事务中写入正式版本状态、公开 changelog 和
通知事件。这个内部操作与 Bot 读取接口分开，不得向普通用户开放。

## 增量读取 API

```http
GET /api/integrations/qqbot/events?cursor={cursor|latest}&limit=100
Authorization: Bearer <token>
Accept: application/json
```

V1 游标来自 `sequence`，在 JSON 中编码为十进制字符串。Bot 会原样保存服务端返回
的 `next_cursor`，不会自行加一或根据发布时间推算游标。

- `cursor=latest` 仅用于首次接入。网站原子读取当前最大 sequence，并返回空事件列表、
  当前高水位和 `has_more=false`；没有事件时游标为 `"0"`。
- 普通 cursor 返回 `sequence > cursor` 的事件，按 sequence 严格升序排列。
- `limit` 默认为 100，允许范围为 1 至 100。
- `next_cursor` 是本页最后一个事件的 sequence；空页必须等于输入 cursor。
- 超过一页时返回 `has_more=true`；Bot 随即使用 `next_cursor` 读取下一页。
- API 查询事件、计算 `next_cursor` 和 `has_more` 必须使用同一个数据库快照。

成功响应固定为：

```json
{
  "schema_version": 1,
  "events": [
    {
      "id": "announcement:123",
      "type": "announcement.published",
      "title": "服务升级公告",
      "summary": "本次升级将改善下载速度与稳定性。",
      "markdown": "## 更新内容\n\n- **优化**下载速度\n- 改善稳定性\n",
      "url": "https://example.com/announcements/123",
      "published_at": "2026-08-04T08:30:00Z",
      "version": null
    },
    {
      "id": "release:2026.08.04",
      "type": "release.published",
      "title": "2026.08.04 正式版",
      "summary": "新增批量操作并修复登录异常。",
      "url": "https://example.com/changelog/2026.08.04",
      "published_at": "2026-08-04T09:00:00Z",
      "version": "2026.08.04"
    }
  ],
  "next_cursor": "842",
  "has_more": false
}
```

错误响应使用不含堆栈、SQL、内部路径或敏感配置的 JSON：

| 状态 | 使用场景 |
| --- | --- |
| `400` | `invalid_cursor` 或 `invalid_limit` |
| `401` | 缺少或无法验证 Bearer Token |
| `403` | Token 有效但无此接口权限 |
| `429` | 限流，并返回 `Retry-After` |
| `503` | 临时服务故障 |

事件和游标不设置过期时间，因此无需 `410 cursor_expired`。所有成功响应设置
`Cache-Control: private, no-store`。

## 鉴权与安全

- 为此接口单独生成至少 32 字节随机 Token，分别存放在网站密钥系统和 Bot 的
  `.env.prod`，不得写入源码、CI 输出或访问日志。
- 网站使用恒定时间比较校验 Token；如需持久化，优先只保存 Token 哈希。
- 生产接口强制 HTTPS，反向代理不得记录 `Authorization` 请求头。
- API 只返回已经公开的内容，不返回草稿、构建日志、提交者邮箱、内部下载地址或
  其他非公开字段。
- 轮换密钥时可短暂同时接受新旧 Token；确认 Bot 已使用新 Token 后立即撤销旧值。

## 服务状态 API

通知群的主动状态查询和自动不可用告警调用网站公开状态接口：

```http
GET /api/status
Accept: application/json
```

该请求不携带事件流 Bearer Token。接口必须设置 `Cache-Control: no-store`，不得接受
查询参数；可用或负载升高时返回 `200`，不可用时返回 `503`。Bot 使用以下字段，其余
字段可向后兼容扩展：

```json
{
  "generated_at": "2026-08-15T10:00:00Z",
  "status": "available",
  "queue": {
    "queued": 0,
    "running": 1,
    "queue_limit": 200,
    "worker_concurrency": 3,
    "worker_instances": 1
  },
  "incidents": []
}
```

`status` 允许 `available`、`scaling`、`busy`、`congested`、`overloaded` 和
`unavailable`。`unavailable` 必须配合 HTTP `503`；其他状态必须配合 HTTP `200`。
不可用时 `queue` 可为 `null`。`generated_at` 必须是带时区的 RFC 3339 时间。

Bot 按 `WEBSITE_POLL_INTERVAL_SECONDS` 定时监测，只有连续三次收到有效的
`unavailable` 状态才向通知群告警。网络错误、超时、无效响应和其他 HTTP 错误只记日志，
并清零连续不可用次数；这些情况只能说明 Bot 暂时无法确认状态。其他有效状态也会
清零连续不可用次数。持续不可用时每群只告警一次，收到其他有效状态后，仅向已收到
告警的群发送一次恢复通知。`WEBSITE_STATUS_ALERTS_ENABLED=false` 关闭群告警和
恢复通知，主动查询网站状态继续可用。

通知事件流拉取失败采用指数退避，仍保留原游标并自动重试。只有连续失败至少 5 次，
且从第一次失败起持续达到 `WEBSITE_FAILURE_ALERT_DELAY_SECONDS`（默认 900 秒）后，
才私聊提醒所有者。恢复后继续从保存的游标同步并补发通知；仅在已成功发送故障提醒时
发送恢复提醒。`WEBSITE_OPERATIONS_ALERTS_ENABLED=false` 关闭这两类私聊以及群通知
投递失败的运维提醒，同步、投递及重试继续运行。

三个配置均可由 Bot 所有者通过 `配置 设置 manager.<小写配置键> <值>` 或 Web 后台
运行时配置修改，确认后即时生效，重启后保留。布尔值使用 `开` 或 `关`；等待时间接受
0 至 86400 秒，设为 0 时仍要求至少连续失败 5 次。关闭对应提醒时清除待发恢复通知。

## 网站端测试与联合验收

网站单元测试或集成测试至少应覆盖这些情况：

- 草稿、编辑、测试构建和失败部署不生成事件。
- 并发重复发布只生成一个 `event_id`。
- 发布事务失败时，公开状态和通知事件一起回滚。
- `cursor=latest` 不返回历史事件。
- 普通游标分页无遗漏、无乱序、无重复，并在并发插入时保持快照一致性。
- Bearer 鉴权、限流和错误码符合本文约定。

联合验收时，先部署网站事件 API，再启用 Bot。发布一条真实公告，确认所有配置群
在一个轮询周期内各收到一次通知。随后暂停 Bot、发布一个正式版本并恢复 Bot，
确认离线事件会补发，已经成功投递的群不会因其他群失败而重复收到消息。

## QQ 群内测注册邀请码

Bot 可使用同一个 `WEBSITE_EVENTS_TOKEN` 请求网站为内测群成员签发个人注册邀请码：

```http
POST /api/integrations/qqbot/registration-invitations
Authorization: Bearer <token>
Content-Type: application/json
```

请求体严格为：

```json
{"qq_number":"123456789"}
```

成功响应的 `status` 为 `created`、`active`、`renewed` 或 `bound`。前三者返回
`invitation_code`、`expires_at` 和带 `#invite=` 片段的 `registration_url`；`bound`
只返回状态，不暴露账号或邀请码。`created` 使用 HTTP 201，其余成功状态使用 HTTP 200。
邀请码有效期为 24 小时；Bot 每次都应将当前响应中的最新注册链接发送给用户。

该接口只接受 QQ 号，不接受邮箱、密码、道具代码或数量。网站负责注册时的 QQ 绑定、
邀请码消费和新人内测道具发放，Bot 不保存邀请码，也不参与奖励参数和发放状态管理。

## 个人排班通知与 MAA JSON

个人排班使用独立的 `WEBSITE_QQBOT_TOKEN`，不使用公告游标或公告凭据。
Bot 通过网站通知统一开启或关闭个人排班功能，共用 `WEBSITE_NOTIFICATIONS_ENABLED` 和
`WEBSITE_NOTIFICATION_GROUP_IDS`，接口根地址从 `WEBSITE_EVENTS_URL` 推导。
只有这些通知群的当前成员可在好友私聊中操作或接收个人排班，成员身份在操作及实际
发送前重新查询；查询失败时先重试，确认已退群则停止旧任务。
网站先执行迁移 `2026-10-04.1`，Bot 部署后再开放网站账号安全页的绑定入口。
Token 至少 32 个 UTF-8 字节，与公告和发布确认 Token 的值不同；所有请求使用
Bearer 鉴权，关闭重定向。QQ 身份只取好友私聊事件发送者，不能从参数指定他人。

| 方法与路径（相对于网站根地址） | 用途 |
| --- | --- |
| `POST /api/integrations/qqbot/binding` | 历史集成使用的绑定码接口；当前网站绑定通过群内静默验证完成 |
| `GET /api/integrations/qqbot/verifications` | 读取待核验的已绑定活动领取申请，返回 `{schema_version: 1, checks: [{id, qq_number, group_id}]}` |
| `POST /api/integrations/qqbot/verifications` | 上报群内验证消息或后台成员核验；结果只在网站显示 |
| `GET /api/integrations/qqbot/account` | 查询参数 `qq_number`，返回绑定 ID、通知状态与档案列表 |
| `PATCH /api/integrations/qqbot/account` | `{qq_number, notifications_enabled}` 开关通知 |
| `DELETE /api/integrations/qqbot/binding` | `{qq_number}` 解绑，Bot 先取得用户确认 |
| `GET /api/integrations/qqbot/notifications` | `limit=50`，可选 `cursor`，返回待发送通知 |
| `POST /api/integrations/qqbot/notifications/ack` | `{qq_number, notification_id}` 确认完成投递 |
| `GET /api/integrations/qqbot/results` | `qq_number`、`profile_id`、`limit=10`、可选 `cursor`，返回 `{items, next_cursor, has_more}` |
| `POST /api/integrations/qqbot/maa-export` | 按当前绑定和结果导出 MAA 执行 JSON |

网站通知统一管理公告和个人排班的 HTTP 客户端及生命周期。个人排班默认每 15 秒轮询，
所有个人接口共用本地 100 次/分钟的请求预算，为网站
120 次/分钟的限额预留余量。遇到 `429` 按 `Retry-After` 暂停请求；HTTP、QQ 和
文件上传故障指数退避。一条失败不停止其他任务。分页游标只用于本轮扫描，扫描完成
后回到第一页；进程重启也从第一页开始，不遗漏未 ACK 通知。

新通知先以通知 ID 去重存入管理 SQLite。文字发送、文件发送、提醒降级原因和 ACK
分别保存状态。发送前核对当前绑定 ID、通知开关及档案是否可用；旧绑定或关闭通知时
取消本地任务。应发送的文字和文件全部发出后才提交 ACK；ACK 失败时只重试 ACK。记录保留 7 天。
该协议至少投递一次，QQ 接受发送后、本地状态落库前崩溃仍可能重发。

自动导出请求如下，其中幂等键始终为同一通知 ID：

```json
{
  "qq_number": "123456789",
  "binding_id": "当前绑定ID",
  "profile_id": "档案ID",
  "result_id": "结果ID",
  "idempotency_key": "notify:通知ID",
  "automatic": true
}
```

成功响应包含 `{result, result_id, filename, consumed_coupon}`。Bot 只把 `result`
对象序列化成 UTF-8 JSON，使用响应的 `filename` 私聊上传文件，不发送响应外壳、
公开链接或完整网站计算数据。自动导出不携带 `use_coupon`。

需要券返回 `403 maa_export_coupon_required`；Bot 只推送完成提醒及主动下载命令。
轮班制、JSON 校验失败、结果删除也只提醒并 ACK。手动下载取得用户确认消耗 1 张
体验券后，才提交 `use_coupon: true`；同一确认有效期内的重试保留原幂等键。
当前绑定流程由网站保存一次性验证申请，群内消息为 `网站绑定确认 A1B2C3-D4E5F6`，QQ、群号来自真实消息事件。
Bot 上报 `{action: "message", code, qq_number, group_id, joined_at}` 后保持静默，用户回网站确认；不再处理私聊绑定或群内领取命令。
已绑定领取由 Bot 读取待核验申请，上报 `{action: "membership", verification_id, qq_number, group_id, member, joined_at}`。
网站按群活动和 QQ 保留永久领取回执，库存、账本、通知和回执在同一事务内提交。两端升级前先完成网站迁移 `2026-11-05.1`，Bot SQLite 自动增加 `0026_website_verifications`。

绑定码、凭据和 JSON 文件内容不进入插件日志。`error` 字符串与 `code` 均可能出现，
Bot 对没有 `code` 的轮班制错误也能提示用户到网站查看。

本地验收使用模拟网站 HTTP、真实临时 SQLite 和模拟 Milky Bot，覆盖私聊身份、
紧凑输入、帮助可见性、通知开关、分页、分步重试、重新绑定、用券确认和限流。
上线后需再用真实账号完成“绑定、开启、生成排班、收到提醒与 JSON”的联合验收。
