# Ping 插件

`ping` 提供最小化的消息链路检查，用于确认 NoneBot 进程能够接收消息、匹配插件并发送
响应。

## 使用

在 Bot 可以接收消息的会话中发送完整文本：

```text
/ping
```

Bot 返回：

```text
pong
```

命令使用完整文本匹配，不接受额外参数。匹配器优先级为 `10`，命中后阻止同一事件继续
交给低优先级处理器。

## 适用范围

`/ping` 可以验证：

- QQ/Milky 到 NoneBot 的入站消息链路；
- `plugins/` 本地插件加载；
- NoneBot 消息匹配与处理；
- Bot 的基础消息发送能力。

该命令不检查群成员 API、撤回、禁言、数据库、网站接口、PRTS 数据源或模型服务。
业务能力应使用对应插件的状态命令和日志继续验证。

## 配置

插件没有专用配置项。根目录 `pyproject.toml` 已将 `plugins/` 声明为本地插件目录，
NoneBot 启动时会自动加载该插件。

## 模块结构

| 文件 | 职责 |
| --- | --- |
| `__init__.py` | 注册 `/ping` 完整匹配器并返回 `pong` |
| `config.py` | 空配置模型，为插件结构预留统一入口 |

## 故障排查

- **没有响应**：检查 Bot 账号在线状态、Milky 连接和 NoneBot 启动日志；
- **其他命令可用但 `/ping` 无响应**：确认消息内容只有 `/ping`，没有附加参数；
- **私聊可用但群聊不可用**：检查 Bot 的群成员状态、发言权限和群消息上报配置；
- **返回 `pong` 但管理命令失败**：继续检查管理套件配置、权限和平台 API。

## 验证

```bash
uv run python -m compileall -q plugins/ping
git diff --check
```

## 相关文档

- [项目总览](../../README.md)
- [管理套件](../manager_suite/README.md)
- [管理召唤插件](../call_admin/README.md)
- [PRTS Plus 关卡难度插件](../prts_difficulty/README.md)
