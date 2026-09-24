# 公开 GitHub 发布与部署

Web 管理后台启用后，同站点 `/docs` 与 `/docs/raw` 公开提供使用文档和 Markdown 原文，不需要登录。反向代理应转发这两个路径；根路径与 `/api/*` 保持现有登录和权限机制。发布时保留 `docs/`、各插件 README、项目 README、本部署文档和 `WEBSITE_INTEGRATION.md`；文档更新随服务重启生效，不能将整个仓库配置为静态文件根目录。

本文档不包含个人用户名、个人主目录、真实服务器地址、真实 QQ 号、访问令牌或私有
仓库路径。执行命令前，请替换 `GITHUB_OWNER` 等全大写占位符。

## 公开前隐私检查

公开仓库只应包含源码和脱敏示例。以下内容必须留在本地或服务器：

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

最后两条命令应不输出内容，或者只命中经过脱敏的示例字段和本文档中的检查规则。
公开前必须人工确认每一条命中结果。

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

对于曾经包含私有部署信息的仓库，推荐从已经审核的当前提交生成一个无历史快照。
以下流程保留原私有仓库，但不会把旧提交及其作者元数据带入公开仓库：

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

以下示例统一使用不包含个人信息的部署身份和路径：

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

从脱敏模板创建生产配置：

```bash
sudo -u qqbot-manager cp \
  /opt/qqbot-manager/.env.example \
  /opt/qqbot-manager/.env.prod
sudo chmod 600 /opt/qqbot-manager/.env.prod
sudoedit /opt/qqbot-manager/.env.prod
```

必须替换所有 `REPLACE_WITH_...` 占位符。再根据当前 Milky 适配器官方文档补充连接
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

### Web 管理后台

后台默认关闭。为备案域名配置独立 HTTPS 站点并反向代理到 Bot 的本机监听端口：

```dotenv
WEB_ADMIN_PUBLIC_URL=https://admin.example.com
WEB_ADMIN_HOST=127.0.0.1
WEB_ADMIN_PORT=8080
WEB_ADMIN_LINK_TTL_SECONDS=300
WEB_ADMIN_SESSION_TTL_SECONDS=43200
```

Nginx 最小代理配置如下；将证书配置和域名替换为实际值：

```nginx
server {
    listen 443 ssl http2;
    server_name admin.example.com;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
    }
}
```

不要直接将 `WEB_ADMIN_PORT` 暴露到公网。部署完成后，主人在好友私聊向 Bot 发送精确命令
`管理后台` 获取一次性链接；非敏感查询参数仅用于强制浏览器加载新页面，访问令牌所在的
链接片段不会随 HTTP 请求发送，应用也关闭了 aiohttp 访问日志。
页脚备案信息默认留空，由主人在后台“运行时配置”在线设置 `manager.web_footer_icp`（ICP 备案文字）和 `manager.web_footer_police`（地区名 + 公网安备 + 14 位数字 + 号）。保存后刷新后台或公开文档页即生效，无需重启；使用 `-` 清空对应项。公安备案图标仅在公安备案信息已配置时展示，链接由编号自动生成。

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
  'cd /opt/qqbot-manager && uv run python -m compileall -q plugins tests'
sudo -u qqbot-manager sh -c \
  'cd /opt/qqbot-manager && uv run python -m unittest -v'
sudo systemctl restart qqbot-manager.service
sudo systemctl is-active qqbot-manager.service
```

主人命令 `更新插件` 和 `重启插件` 依赖 `Restart=always`：命令响应后进程向自身发送
终止信号，由 systemd 重新拉起，无需 sudoers 授权。`更新插件` 执行
`git pull --ff-only` 和 `uv sync --frozen`，两步成功后触发重启；任一步失败都保留
当前进程并返回错误。`重启插件` 只触发重启。生产 Git 远程仓库必须
位于 `ProtectHome=true` 仍可访问的路径，例如
`/path/to/accessible/repos/qqbot_manager.git`，且工作树与 `.git` 应由运行账号或其有效组持有。
新进程的 Bot 连接成功后会私聊主人提示更新或重启完成。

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

首选在公开仓库修复问题并发布新提交。服务器恢复前先确认工作区干净，并定位已经
验证的提交：

```bash
git -C /opt/qqbot-manager status --short
git -C /opt/qqbot-manager log --oneline --decorate -5
```

不要在运行目录执行 `git clean -fdx`，该命令可能删除被忽略的生产配置和数据。
`.env.prod` 与 `data/` 应通过独立且受访问控制的流程备份，备份不得提交到 Git。
