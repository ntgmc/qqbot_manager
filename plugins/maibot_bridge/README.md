# MaiBot 群聊桥接

本插件把现有 Milky/NoneBot QQ 会话中的受控群消息转换为 MaiBot 官方
NapCat Adapter 可消费的 OneBot WebSocket 子集。QQ 仍只登录一次；MaiBot 与其官方
适配器作为独立进程运行。

## 安全边界

- WebSocket 默认只监听 `127.0.0.1`，并要求至少 32 字节的 Bearer Token。
- 同一时刻只允许一个 MaiBot 客户端连接。
- Bot 已加入的群均可单独开启；仅群聊管理与“MaiBot群聊”插件都已开启的群会转发消息。
- 专用管理群、私聊、Bot 自身消息、被现有命令/问答/验证/游戏/风控处理的消息不会转发。
- 只开放登录信息、状态、群/成员查询、消息查询、群消息发送和群内戳一戳；所有私聊及群管理动作拒绝。
- 出站发送再次检查群开关、发送速率和消息段类型，并拒绝 `@全体成员`。

## Bot 配置

```dotenv
MAIBOT_BRIDGE_ENABLED=true
MAIBOT_BRIDGE_HOST=127.0.0.1
MAIBOT_BRIDGE_PORT=18082
MAIBOT_BRIDGE_TOKEN=REPLACE_WITH_AT_LEAST_32_RANDOM_BYTES
MAIBOT_BRIDGE_OUTBOUND_ENABLED=true
```

新群的群聊管理和“MaiBot群聊”开关默认关闭。由主人在需要使用的群单独开启：

```text
@Bot 配置 群聊 <群QQ> 开
@Bot 确认
@Bot 配置 插件 <群QQ> MaiBot群聊 开
@Bot 确认
```

群聊管理已开启时只需执行第二组命令。关闭“MaiBot群聊”后，该群的消息不会再
转发给 MaiBot，MaiBot 也不能通过桥接向该群发送消息。专用管理群始终排除。

## MaiBot 官方适配器配置

在 MaiBot WebUI 安装并启用 `MaiBot-Napcat-Adapter`，将适配器的主机、端口和
Token 指向本插件。群名单使用空黑名单，允许 Bot 已加入群通过适配器；主动私聊工具和
私聊名单均保持关闭。群消息是否最终可用仍由桥接服务端按群开关强制校验。

群聊发言参与度由 MaiBot `[chat.reply_timing]` 的 `talk_value` 控制；正常档位为
`1.0`，`reply_trigger_mode = "frequency"`。需要更安静时可按群设置频率规则。

群成员应被告知群内包含 AI 生成内容，且聊天内容可能发送给所配置的第三方模型服务。
