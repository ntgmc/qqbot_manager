# 公开 GitHub 发布与部署

Web 管理后台启用后，同站点 `/docs` 与 `/docs/raw` 分别提供公开使用文档和 Markdown 原文，无需登录。反向代理需转发这两个路径；根路径与 `/api/*` 仍要求登录并检查权限。

发布时保留 `docs/`、各插件 README、项目 README、本部署文档和 `WEBSITE_INTEGRATION.md`。修改文档后，重启服务即可更新页面。不要将整个仓库配置为静态文件根目录。

示例中的个人用户名、主目录、服务器地址、QQ 号、访问令牌和私有仓库路径均使用占位值。
执行命令前，请将 `GITHUB_OWNER` 等全大写占位符替换为实际值。

## 公开前隐私检查

公开仓库只应包含源码和脱敏示例。以下内容必须留在本地或受控服务器上：

- `.env`、`.env.prod` 及其他真实环境配置；
- `data/`、SQLite 数据库、导出文件、备份和日志；
- API Key、访问令牌、SSH 私钥、真实 QQ 号、服务器地址和私有部署路径；
- IDE 配置、虚拟环境及运行时缓存。

仓库的 `.gitignore` 已忽略上述运行时文件。不要使用 `git add -f` 绕过忽略规则。

每次公开推送前检查暂存内容：

```bash
git status --short
git diff --cached --check
git diff --cached
git ls-files | rg '(^|/)(\.env($|\.)|data/|backups/|\.idea/|\.venv/)'
git grep -n -I -E 'BEGIN (RSA |OPENSSH |EC )?PRIVATE KEY|(/home/|/Users/)|access[_-]?token|api[_-]?key'
```

最后两条命令只允许命中脱敏示例字段和本文档中的检查规则，也可能没有输出。
公开前必须逐条检查命中结果，确认没有泄露信息。

Git 提交元数据同样会公开。在新的公开仓库中提交前，建议使用公开显示名和 GitHub
提供的 noreply 邮箱：

```bash
git config user.name "PUBLIC_DISPLAY_NAME"
git config user.email "GITHUB_ID+GITHUB_USERNAME@users.noreply.github.com"
```

## 不携带私有历史进行首次公开

在新提交中删除敏感文本，并不会从旧提交中删除这些内容。首次公开前应在本地检查：

```bash
git log --all --format='%h %an <%ae>'
git log -p --all -- DEPLOYMENT.md
```

仓库曾经包含私有部署信息时，推荐从已审核的当前提交生成无历史快照。
按以下流程创建公开仓库，原私有仓库会保留，旧提交及其作者元数据不会进入公开仓库：

```bash
git status --short
git archive HEAD -o ../qqbot-manager-public.tar
mkdir ../qqbot-manager-public
tar -xf ../qqbot-manager-public.tar -C ../qqbot-manager-public
cd ../qqbot-manager-public
git init --initial-branch=main
git config user.name "PUBLIC_DISPLAY_NAME"
git config user.email "GITHUB_ID+GITHUB_USERNAME@users.noreply.github.com"
git add -A
git diff --cached --check
git commit -m "feat: publish initial QQ bot manager"
git remote add origin https://github.com/GITHUB_OWNER/qqbot_manager.git
git push -u origin main
```

确认公开仓库内容无误后删除临时压缩包。不要复制私有仓库的 `.git/` 或任何未跟踪
文件。

如果必须保留历史，应使用专门的 Git 历史清理工具，并逐个检查全部提交。历史重写
会改变提交 ID；共享仓库未经协商不得执行。

## 服务器约定

示例中的部署账号和路径如下：

```text
公开仓库：https://github.com/GITHUB_OWNER/qqbot_manager.git
运行目录：/opt/qqbot-manager
服务账号：qqbot-manager
systemd 单元：qqbot-manager.service
```

服务器需要 Git、Python 3.10 或更高版本以及 `uv`。systemd 中使用的 `uv` 绝对
路径必须与服务器上 `command -v uv` 的结果一致。

## 首次安装

创建独立的服务账号并克隆公开仓库：

```bash
sudo useradd --system --create-home --home-dir /var/lib/qqbot-manager \
  --shell /usr/sbin/nologin qqbot-manager
sudo git clone --branch main \
  https://github.com/GITHUB_OWNER/qqbot_manager.git \
  /opt/qqbot-manager
sudo chown -R qqbot-manager:qqbot-manager /opt/qqbot-manager
```

使用锁文件安装依赖：

```bash
sudo -u qqbot-manager sh -c \
  'cd /opt/qqbot-manager && uv sync --frozen'
```

Markdown 消息图片和聊天分析报告随项目提供中文字体，无需额外安装字体包。
也可通过 `ANALYSIS_REPORT_FONT_PATH` 指定中文字体；文件不可用或不支持中文时，
渲染器会自动使用其他可用中文字体。部署时保留
`plugins/bot_core/resources/fonts/` 目录及其中的字体和授权文件。

从脱敏模板创建生产配置：

```bash
sudo -u qqbot-manager cp \
  /opt/qqbot-manager/.env.example \
  /opt/qqbot-manager/.env.prod
sudo chmod 600 /opt/qqbot-manager/.env.prod
sudoedit /opt/qqbot-manager/.env.prod
```

先替换所有 `REPLACE_WITH_...` 占位符，再根据当前 Milky 适配器官方文档补充连接
配置，所有 Token 只保存在 `.env.prod`。不要把完成后的配置粘贴到 Issue、PR、CI
日志或聊天中。

### 网站公告与正式版本通知

网站通知默认关闭。启用前，网站必须先按
[WEBSITE_INTEGRATION.md](WEBSITE_INTEGRATION.md) 部署持久化事件表和增量事件 API。
使用独立生成的至少 32 字节随机 Token，并分别存放在网站的密钥管理系统与 Bot 的
`.env.prod`；不要复用 Milky、GitHub、数据库或其他服务的 Token。

在 `.env.prod` 中配置：

```dotenv
WEBSITE_NOTIFICATIONS_ENABLED=true
WEBSITE_EVENTS_URL=https://example.com/api/integrations/qqbot/events
WEBSITE_EVENTS_TOKEN=REPLACE_WITH_AT_LEAST_32_RANDOM_BYTES
WEBSITE_NOTIFICATION_GROUP_IDS=[REPLACE_WITH_WEBSITE_USER_GROUP_QQ]
WEBSITE_POLL_INTERVAL_SECONDS=60
WEBSITE_REQUEST_TIMEOUT_SECONDS=10
```

网站通知目标群独立于 QQ 群聊及插件开关，且不得包含 `MANAGEMENT_GROUP_ID`。第一次启用
只保存网站当前游标，不发送已有公告或已有版本；此后 Bot 停机期间生成的事件会在
恢复后补发。若要回退，只需关闭 `WEBSITE_NOTIFICATIONS_ENABLED` 并重启服务，不要
删除 SQLite 数据库，否则会丢失游标和待投递状态。

网站内测注册可以独立于网站通知启用。网站接口必须先部署
`POST /api/integrations/qqbot/registration-invitations`，然后在 `.env.prod` 中配置：

```dotenv
WEBSITE_REGISTRATION_ENABLED=true
WEBSITE_REGISTRATION_URL=https://example.com/api/integrations/qqbot/registration-invitations
WEBSITE_REGISTRATION_GROUP_ID=REPLACE_WITH_BETA_TEST_GROUP_QQ
```

内测成员好友私聊发送 `内测注册`。Bot 会实时确认成员仍在指定内测群，随后使用
`WEBSITE_EVENTS_TOKEN` 获取 24 小时有效的一次性注册链接。该 Token 只能注入受控 Bot
运行环境，不得写入日志或仓库。

### 个人网站排班通知

先在网站部署个人排班接口并执行数据库迁移 `2026-10-04.1`，再在上方网站通知配置中增加：

```dotenv
WEBSITE_QQBOT_TOKEN=REPLACE_WITH_A_SEPARATE_32_BYTE_RANDOM_TOKEN
WEBSITE_QQBOT_POLL_INTERVAL_SECONDS=15
```

个人排班归入网站通知，共用 `WEBSITE_NOTIFICATIONS_ENABLED` 和
`WEBSITE_NOTIFICATION_GROUP_IDS`，网站根地址从 `WEBSITE_EVENTS_URL` 推导。
`WEBSITE_QQBOT_TOKEN` 至少 32 字节，与网站侧相同，独立于公告 `WEBSITE_EVENTS_TOKEN`
和网站发布确认 Token；未配置时仍可只使用群公告和状态监控。Bot 部署成功后才开放
网站绑定入口。具体接口约定见 [网站集成文档](WEBSITE_INTEGRATION.md#个人排班通知与-maa-json)。

网站通知群的当前成员先在网站活动页或账号设置生成群内验证消息，在指定群发送一次并返回网站确认绑定。领取奖励无需加好友或私聊；需要排班私聊通知时再添加 Bot 为好友，
再发送 `开启排班通知`。已有内测资格关联也需要主动完成本功能绑定。
发送 `帮助 网站排班` 查看账号、结果查询、下载和解绑操作。个人功能只支持好友私聊，
群临时会话不能接收文件。每次操作及实际推送前重新检查成员身份；退出网站通知群后
停止个人推送。自动导出不会消耗体验券，手动用券下载必须先确认消耗 1 张券。

投递记录存入管理 SQLite，文字、文件和网站 ACK 分别保存状态；重启后继续重试未完成
步骤。公告和个人排班共用 HTTP 客户端，由网站通知统一启停。一个网站部署只运行
一个个人排班轮询实例，并保留数据库中的去重记录。
每轮分页扫描未 ACK 通知，不永久保存分页游标；共享请求额度，并遵守 `Retry-After`。
通知和本地投递记录保留 7 天。文件直接以内存字节上传，不生成公开链接或临时文件。

### Codex / Pi 群通知

Codex 通知插件接收 Codex 和 Pi 的完成、报错、非手动中断事件，以及 Codex 操作授权和 Pi 交互确认请求，默认关闭，复用当前 Milky Bot 向指定群投递提醒和最终回复，
接收接口复用下方 Web 管理后台的域名、HTTPS 代理和 HTTP 服务，不另开端口。
需要在 Bot 端配置 `CODEX_NOTIFY_ENABLED`、`CODEX_NOTIFY_TOKEN` 和
`CODEX_NOTIFY_GROUP_IDS`，普通群还需开启群聊及“Codex通知”插件。
专用管理群可直接写入目标列表，无需受管群开关。

在 Codex 实际执行环境中配置 `scripts/codex_notify.py` 的地址与 Token，并在
用户级 `config.toml` 顶层设置 `notify`。发送地址为已有 `WEB_ADMIN_PUBLIC_URL`
追加 `/integrations/codex/notify`；同机联调可直接使用后台本机地址。
启用通知必须先配置 `WEB_ADMIN_PUBLIC_URL`，接口使用独立通知 Token，不复用后台
登录 Cookie。现有后台 `location /` 代理可直接转发通知，无需新增监听或代理端口。
Pi 0.87.0+ 使用 `scripts/pi_notify.ts` 扩展，在整个执行结束后通过同一转发脚本提交结果及耗时，
等待扩展确认对话框时发送提醒，直接读取 Pi 会话名。升级时替换原有扩展并重新加载或重启 Pi。
Bot 需升级到支持 Pi 的版本后才能正确显示来源并隔离去重记录。
完整配置、Windows/WSL 路径、手动验证及离线投递限制见
[Codex / Pi 通知手册](plugins/codex_notify/README.md)。

### Web 管理后台

后台默认关闭。启用时，为备案域名配置独立 HTTPS 站点，并反向代理到 Bot 的本机监听端口。

后台前端使用 TypeScript、React、Tailwind CSS 和 Vite。安装 Node.js 22.18+（推荐 24 LTS），在服务启动前构建静态资源：

```bash
sudo -u qqbot-manager sh -c \
  'cd /opt/qqbot-manager/frontend && npm ci --include=dev && npm run build'
```

`frontend/dist/` 不纳入 Git，部署时必须构建或上传该目录。缺少构建产物时，根页面会返回 503 并说明原因。Python 服务提供 `/assets/*`，无需运行 Vite 或另起 Node 服务；反向代理继续转发所有路径。开发、类型检查和浏览器回归见 [前端说明](./frontend/README.md)。

```dotenv
WEB_ADMIN_PUBLIC_URL=https://admin.example.com
WEB_ADMIN_HOST=127.0.0.1
WEB_ADMIN_PORT=8080
WEB_ADMIN_LINK_TTL_SECONDS=300
WEB_ADMIN_SESSION_TTL_SECONDS=43200
# 可选：主人直接登录，使用独立的至少 32 字节随机密钥。
WEB_ADMIN_OWNER_TOKEN=REPLACE_WITH_A_SEPARATE_RANDOM_TOKEN
# 可选：尚无数据库覆盖时的发言默认值。
MESSAGE_SENDING_ENABLED=false
```

`WEB_ADMIN_OWNER_TOKEN` 由部署者生成并仅交给主人，不能复用 Milky、通知或框架 Token。配置后重启，直接访问站点根地址并填写密钥，即以 `OWNER_USER_ID` 登录，无需 Bot 私聊发送链接；密钥只在登录请求中传输，后续沿用 HttpOnly 会话 Cookie，前端不保存密钥。未设置此项时不接受密钥登录。

后台顶部的“关闭所有发言”立即保存全局开关；关闭后不再调用消息、文件及其他发送接口，接收、归档和非发送管理操作继续运行。好友私聊命令 `关闭所有发言` / `开启所有发言` 同样仅主人可用，群内需提及或回复 Bot。开关重启后保留；如数据库已有 `core.message_sending_enabled` 覆盖，环境变量仅作为重置时的默认值。关闭前已交给协议端的请求无法撤回，恢复后待发通知沿用各服务原有重试和过期规则。

配置 Nginx 代理时，将以下示例中的证书配置和域名替换为实际值：

```nginx
server {
    listen 443 ssl http2;
    server_name admin.example.com;

    location /assets/ {
        gzip on;
        gzip_vary on;
        gzip_proxied any;
        gzip_min_length 1024;
        gzip_types application/javascript text/javascript text/css;

        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
    }

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header Authorization $http_authorization;
        proxy_read_timeout 18m;
    }
}
```

`/assets/` 单独启用 gzip，压缩拆分后的 JS/CSS；API 和包含会话信息的页面沿用原代理设置。上线后可用 `curl -sS -D - -o /dev/null -H 'Accept-Encoding: gzip' https://admin.example.com/assets/实际构建文件.js` 检查 `Content-Encoding: gzip` 与 `Vary: Accept-Encoding`。

`proxy_read_timeout 18m` 为 Web 后台执行 `更新插件` 预留构建时间，前端该请求也使用
18 分钟超时。已有站点需更新代理配置，执行 `sudo nginx -t` 验证后通过
`sudo systemctl reload nginx` 生效；其他代理也需设置相应超时。QQ 命令不依赖此代理等待。

不要直接将 `WEB_ADMIN_PORT` 暴露到公网。部署完成后，Bot 所有者在好友私聊中向 Bot 发送
`管理后台` 获取一次性链接，命令必须完整匹配。非敏感查询参数仅用于强制浏览器加载新页面，访问令牌所在的
链接片段不会随 HTTP 请求发送，应用也关闭了 aiohttp 访问日志。
页脚备案信息默认留空，由 Bot 所有者在后台“运行时配置”中设置 `manager.web_footer_icp`（ICP 备案文字）和 `manager.web_footer_police`（地区名 + 公网安备 + 14 位数字 + 号）。保存后刷新后台或公开文档页即生效，无需重启；使用 `-` 清空对应项。公安备案图标仅在公安备案信息已配置时展示，链接由编号自动生成。

若要启用入群验证，Bot 必须是每个目标群的管理员，才能撤回验证问答、禁言和踢出
超时成员。私聊验证还依赖 QQ/Milky 能接收新人主动发起的好友私聊或群临时会话；
上线前应使用测试账号分别验证这两种私聊入口。Bot 无法替用户撤回私聊答案。

启动前执行验证：

```bash
sudo -u qqbot-manager sh -c \
  'cd /opt/qqbot-manager && uv run python -m compileall -q plugins tests'
sudo -u qqbot-manager sh -c \
  'cd /opt/qqbot-manager && uv run python -m unittest -v'
```

## systemd 服务

创建 `/etc/systemd/system/qqbot-manager.service`。如果 `command -v uv` 返回其他
位置，请替换下面的 `/usr/local/bin/uv`：

```ini
[Unit]
Description=QQ Bot Manager
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=qqbot-manager
Group=qqbot-manager
WorkingDirectory=/opt/qqbot-manager
Environment=ENVIRONMENT=prod
ExecStart=/usr/local/bin/uv run --frozen python bot.py
Restart=always
RestartSec=5
UMask=0077

[Install]
WantedBy=multi-user.target
```

加载并启动服务：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now qqbot-manager.service
sudo systemctl is-active qqbot-manager.service
```

检查日志：

```bash
sudo journalctl -u qqbot-manager.service -n 100 --no-pager
```

如果日志包含 Token、QQ 号、消息正文、服务器地址或本地路径，必须脱敏后才能对外
分享。

## 日常发布

V3 首次启动会不可逆删除旧事件表、旧清理审批表及其专属审计记录，并从群设置中
移除双人审批字段。应用不会保留影子副本。升级前若可能需要回滚，必须先停止服务并
通过独立流程备份 `data/qqbot_manager.sqlite3`；代码回滚不能恢复已经删除的数据。

开发环境先验证再推送公开仓库：

```bash
uv run python -m compileall -q plugins tests
uv run python -m unittest -v
npm --prefix frontend ci
npm --prefix frontend test
npm --prefix frontend run build
git diff --check
git status --short
```

本地 `main` 跟踪私有生产仓库，公开检出位于同级目录 `qqbot_manager_public`。
两者历史分叉，不要从私有仓库直接推送或合并到公开仓库。确认工作区干净、当前提交
的文件符合上文的隐私检查后，从私有提交导出受 Git 管理的文件，再在公开检出中
复核差异、提交并推送。不要复制私有仓库的 `.git/` 或运行时数据：

```bash
git archive HEAD | tar -xf - -C ../qqbot_manager_public
cd ../qqbot_manager_public
git status --short
git diff --check
git diff
git add -A
git diff --cached --check
git diff --cached
git commit -m "chore: sync reviewed public source"
git push origin main
```

归档不会删除公开检出中私有仓库已删除的文件；提交前还要检查 `git ls-files`
并移除过时文件。提交元数据应使用公开显示名和 GitHub noreply 邮箱。

服务器仅接受快进更新，并在重启前完成验证：

```bash
sudo -u qqbot-manager git -C /opt/qqbot-manager pull --ff-only origin main
sudo -u qqbot-manager sh -c \
  'cd /opt/qqbot-manager && uv sync --frozen'
sudo -u qqbot-manager sh -c \
  'cd /opt/qqbot-manager/frontend && npm ci --include=dev && npm test && npm run build'
sudo -u qqbot-manager sh -c \
  'cd /opt/qqbot-manager && uv run python -m compileall -q plugins tests'
sudo -u qqbot-manager sh -c \
  'cd /opt/qqbot-manager && uv run python -m unittest -v'
sudo systemctl restart qqbot-manager.service
sudo systemctl is-active qqbot-manager.service
```

Bot 所有者执行的 `更新插件` 和 `重启插件` 依赖 `Restart=always`：Bot 回复命令后向自身发送
终止信号，由 systemd 重新启动，无需 sudoers 授权。`更新插件` 执行
`git pull --ff-only` 和 `uv sync --frozen`；Web 后台启用时还会执行前端
`npm ci --include=dev`（生产环境也安装 TypeScript、Vite 等构建依赖），然后将
`npm run build` 的产物写入临时目录。构建成功后复制散列资源到 `frontend/dist/assets/`，
保留旧资源供已打开的页面使用，最后原子替换 `index.html` 并触发重启。构建或部署失败
会保留原页面入口且不重启；更新期间拒绝重复更新和重启，临时构建目录会自动清理。
失败不会自动回滚已拉取的代码或已同步的依赖。`重启插件` 只触发重启。

服务环境的 PATH 必须能找到 `git`、`uv`、`npm` 和 `node`。生产 Git 远程仓库必须
位于启用 `ProtectHome=true` 后仍可访问的路径，例如
`/path/to/accessible/repos/qqbot_manager.git`，且工作树与 `.git` 应由运行账号或其有效组持有。
重启后的 Bot 连接成功后，会私聊通知所有者更新或重启已完成。

手工部署时，依赖安装、编译或测试失败不要重启服务，也不要直接在服务器修改受 Git
管理的源码。

## MaiBot 群聊桥接

MaiBot 使用独立进程和独立运行目录，但继续复用本项目现有的 Milky QQ 会话。不要让
同一 QQ 账号再登录 NapCat，也不需要在 LLBot 中开启额外 WebSocket。桥接端口默认只
监听 `127.0.0.1`，MaiBot 官方 NapCat Adapter 作为客户端连接该端口。

在 Bot 的生产环境文件中配置独立的至少 32 字节 Token，并用双重群范围限制测试：

```dotenv
MAIBOT_BRIDGE_ENABLED=true
MAIBOT_BRIDGE_HOST=127.0.0.1
MAIBOT_BRIDGE_PORT=18082
MAIBOT_BRIDGE_TOKEN=REPLACE_WITH_AT_LEAST_32_RANDOM_BYTES
MAIBOT_BRIDGE_GROUP_IDS=[REPLACE_WITH_TEST_GROUP_QQ]
MAIBOT_BRIDGE_OUTBOUND_ENABLED=true
```

MaiBot 官方适配器还应使用群白名单、关闭主动私聊工具并清空私聊白名单。服务端会再次
拒绝私聊、管理群、未启用群、`@全体成员` 和所有群管理动作。上线前应告知测试群成员
群内包含 AI 生成内容，且消息可能发送至所配置的第三方模型服务。

## 回滚

出现问题时，建议先在公开仓库修复并发布新提交。需要恢复服务器版本时，先确认工作区干净，
再找到已验证的提交：

```bash
git -C /opt/qqbot-manager status --short
git -C /opt/qqbot-manager log --oneline --decorate -5
```

不要在运行目录执行 `git clean -fdx`，该命令可能删除被忽略的生产配置和数据。
`.env.prod` 与 `data/` 应通过独立且受访问控制的流程备份，备份不得提交到 Git。
