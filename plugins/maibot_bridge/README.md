# MaiBot 群聊桥接

`maibot_bridge` 将已启用群的 Milky/NoneBot 消息转换为 OneBot WebSocket 事件，供 MaiBot 官方
NapCat Adapter 读取，并提供部分 OneBot 接口。QQ 账号只需登录一次，MaiBot 和官方适配器
各自作为独立进程运行。

## 安全边界

- WebSocket 默认只监听 `127.0.0.1`，并要求至少 32 字节的 Bearer Token。
- 同一时刻只允许一个 MaiBot 客户端连接。
- Bot 已加入的群均可单独开启；只有群聊管理与“MaiBot群聊”插件均已开启的群才会转发消息。
- 专用管理群、私聊、Bot 自身消息、被现有命令/问答/验证/游戏/风控处理的消息不会转发。
- 开放登录信息、状态、群/成员查询、消息查询、群消息发送和群内戳一戳接口；拒绝所有私聊及群管理操作。
- 出站发送再次检查群开关、发送速率和消息段类型，并拒绝 `@全体成员`。

## Bot 配置

```dotenv
MAIBOT_BRIDGE_ENABLED=true
MAIBOT_BRIDGE_HOST=127.0.0.1
MAIBOT_BRIDGE_PORT=18082
MAIBOT_BRIDGE_TOKEN=REPLACE_WITH_AT_LEAST_32_RANDOM_BYTES
MAIBOT_BRIDGE_OUTBOUND_ENABLED=true
```

新群的群聊管理和“MaiBot群聊”开关默认关闭。Bot 所有者需逐群开启：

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
私聊名单均保持关闭。桥接服务端仍会检查群开关，只收发已启用群的消息。

群聊发言参与度由 MaiBot `[chat.reply_timing]` 的 `talk_value` 控制；正常档位为
`1.0`，`reply_trigger_mode = "frequency"`。需要更安静时可按群设置频率规则。

启用前请告知群成员：群内会出现 AI 生成内容，聊天内容也可能发送给所配置的第三方模型服务。
