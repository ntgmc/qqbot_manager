# 网站公告与正式版本通知接口

本文档定义网站与 QQ Bot 之间的 V1 集成契约。Bot 只通过 HTTPS 定时读取事件流，
网站不需要访问 Bot，也不需要为 Bot 配置公网 webhook。

## 发布事件模型

网站应在自身数据库中增加 append-only 的通知事件表。字段名称可按网站现有 ORM
约定调整，但必须保留以下语义：

| 字段 | 约束 | 说明 |
| --- | --- | --- |
| `sequence` | 单调递增 `BIGINT` 主键 | 事件顺序和游标来源，不使用时间戳排序 |
| `event_id` | `VARCHAR(128)`、唯一、不可修改 | 例如 `announcement:123`、`release:2026.08.04` |
| `event_type` | 枚举 | `announcement.published` 或 `release.published` |
| `title` | 非空纯文本，最多 120 字符 | 群消息标题 |
| `summary` | 可空纯文本，最多 500 字符 | Bot 最终会压缩空白并截断到 300 字符 |
| `url` | 绝对 HTTPS URL | 已公开、用户可访问的公告或 changelog 页面 |
| `version` | 可空，最多 64 字符 | 正式版本事件必填，公告事件必须为空 |
| `published_at` | 带时区时间 | API 输出 RFC 3339 UTC 时间 |
| `created_at` | 数据库时间 | 事件实际入库时间 |

事件表不做常规清理。`event_id` 永不复用，同一 ID 的公开字段也不得修改；这样 Bot
可以在长期离线后继续读取，并能安全识别网站的幂等重放。

## 生成事件的事务边界

公告仅在草稿第一次转换为公开发布状态时生成 `announcement.published`。编辑已发布
公告不重复通知；确需再次通知时，应创建新的公告发布记录和新的事件 ID。公告状态
更新与事件插入必须处于同一个数据库事务。

正式版本事件只表示已经成功上线的生产版本。生产部署、健康检查和 changelog 公开
全部完成后，才生成 `release.published`。普通 CI 构建、测试或预览部署、失败部署和
尚未对用户开放的版本均不得生成事件。

如果部署由独立 CI/CD 系统完成，流水线应在生产健康检查通过后调用网站内部受保护
的“确认正式发布”操作。该操作在一个事务中写入正式版本状态、公开 changelog 和
通知事件；它不是本文定义的 Bot 读取接口，不应暴露给普通用户。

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
- `limit` 默认为 100，允许范围为 1–100。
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

## 网站端测试与联合验收

网站单元或集成测试至少覆盖：

- 草稿、编辑、测试构建和失败部署不生成事件。
- 并发重复发布只生成一个 `event_id`。
- 发布事务失败时，公开状态和通知事件一起回滚。
- `cursor=latest` 不返回历史事件。
- 普通游标分页无遗漏、无乱序、无重复，并在并发插入时保持快照一致性。
- Bearer 鉴权、限流和错误码符合本文约定。

联合验收顺序：先部署网站事件 API，再启用 Bot；启用后发布一条真实公告，确认所有
配置群在一个轮询周期内各收到一次通知。随后暂停 Bot、发布一个正式版本并恢复 Bot，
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
