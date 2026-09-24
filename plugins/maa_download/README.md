# MAA 下载

> `maa_download` 查询 MAA 官方版本信息，并从动态镜像目录抽样检测第三方节点，为群成员返回当前可用的安装包链接。

本文面向需要查询或下载 MAA 的群成员，以及配置版本 API 和镜像源的部署者。

## 快速使用

Bot 所有者先开启目标群聊和「MAA 下载」插件。插件默认关闭，开关用法见[主文档的运行时命令](../../README.md#运行时命令)。

群成员在已启用插件的群聊中提及或回复 Bot：

```text
@Bot MAA版本 稳定
@Bot MAA下载 公测 linux-x64
@Bot MAA镜像状态
```

`MAA下载` 省略参数时返回稳定版 Windows x64 安装包。镜像链接来自第三方服务，可能随时失效。

## 命令参考

| 命令格式 | 说明 | 权限 |
| --- | --- | --- |
| `MAA版本 [稳定\|公测\|内测]` | 查看版本、发布时间和更新亮点；默认稳定版 | 稳定/公测：群成员；内测：管理及以上 |
| `MAA下载 [稳定\|公测\|内测] [平台]` | 检测镜像并返回安装包链接 | 稳定/公测：群成员；内测：管理及以上 |
| `MAA镜像状态` | 强制刷新稳定版 Windows x64 的目录和节点状态 | 群成员 |

参数命令支持省略命令词后的第一个空格，例如 `MAA版本稳定` 与 `MAA版本 稳定` 等价。无参数的 `MAA镜像状态` 必须完整匹配，`MAA镜像状态123` 不会触发。

可用平台：

| 参数 | 安装包 |
| --- | --- |
| `win-x64` | Windows x64 |
| `win-arm64` | Windows ARM64 |
| `macos` | macOS 通用版 |
| `linux-x64` | Linux x64 AppImage |
| `linux-x64-tar` | Linux x64 压缩包 |
| `linux-arm64` | Linux ARM64 AppImage |
| `linux-arm64-tar` | Linux ARM64 压缩包 |

通道也接受 `稳定版`、`正式版`、`beta`、`alpha` 等实现内置别名；建议文档和日常命令统一使用 `稳定`、`公测`、`内测`。

## 数据来源与检测规则

- 插件优先从 MAA 官方 `api.maa.plus` 版本 API 获取信息，失败后按配置顺序尝试备用 API。
- 默认备用 API 使用 jsDelivr CDN；Bot 不直接请求 GitHub 或 `githubusercontent.com`。
- 插件从 XIU2 的活跃 GitHub 镜像目录读取已启用的 Release 节点，随机抽样后逐个检测。
- 节点检测使用 `Range: bytes=0-0` 的 GET 请求，只读取探测所需内容，不下载完整安装包。
- 下载结果最多返回 `MAA_MIRROR_MAX_LINKS` 个已通过本次检测的节点，并优先展示响应较快的节点。
- `MAA镜像状态` 展示的是 Bot 服务器侧结果，不代表成员本地网络一定可用。
- 镜像目录不可用或抽样节点全部失效时，插件会返回错误，不会回退到硬编码代理。

## 环境变量

该插件只使用部署环境变量，不提供运行时配置项。

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `MAA_VERSION_API_BASE_URLS` | 官方 API + jsDelivr 备用 API | 按顺序尝试的版本 API 列表 |
| `MAA_MIRROR_CATALOG_URLS` | XIU2 ScriptCat 脚本地址 | 按顺序尝试的镜像目录列表 |
| `MAA_REQUEST_TIMEOUT_SECONDS` | `15` | 版本和目录请求超时（秒） |
| `MAA_MIRROR_PROBE_TIMEOUT_SECONDS` | `10` | 单个镜像探测超时（秒） |
| `MAA_VERSION_CACHE_SECONDS` | `300` | 版本结果缓存时间 |
| `MAA_MIRROR_CATALOG_CACHE_SECONDS` | `3600` | 镜像目录缓存时间 |
| `MAA_MIRROR_STATUS_CACHE_SECONDS` | `300` | 镜像探测结果缓存时间 |
| `MAA_MIRROR_PROBE_CANDIDATES` | `8` | 每次抽样检测的节点数 |
| `MAA_MIRROR_MAX_LINKS` | `3` | 单次最多返回的可用链接数 |

版本 API 和镜像目录列表不能为空。所有地址必须使用 HTTPS，且不得包含凭据、查询参数或片段；配置校验会拒绝 GitHub 直连地址。最大返回链接数不能超过抽样候选数。完整格式见 [`.env.example`](../../.env.example)。

## 排查指南

| 现象 | 可能原因 | 检查步骤 |
| --- | --- | --- |
| 群内命令无响应 | 插件未开启；未提及 Bot；命令拼写不完整 | 检查插件开关，并使用 `@Bot MAA版本` 测试 |
| 内测命令提示权限不足 | 操作者不是目标群管理 | 由群管理员、群主、超管或 Bot 所有者执行 |
| 版本查询失败 | 官方和备用 API 均不可用 | 检查网络、HTTPS 地址和请求超时配置 |
| 没有可用镜像 | 目录失效或本次抽样节点不可达 | 稍后重试 `@Bot MAA镜像状态`，必要时更新镜像目录 |
| Bot 显示可用但本地打不开 | Bot 与成员的网络路径不同 | 更换返回的其他节点，或使用 MAA 官方发布渠道 |
| 配置启动失败 | URL 不安全或链接数大于候选数 | 按启动错误核对 URL 约束和两个数量参数 |

## 相关文档

- [项目主文档](../../README.md) — 插件开关、权限体系和部署方式。
- [管理套件](../manager_suite/README.md) — 群聊与插件状态管理。
