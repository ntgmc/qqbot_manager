# 公开 GitHub 发布与部署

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
Restart=on-failure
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
git push origin main
```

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

依赖安装、编译或测试失败时不要重启服务，也不要直接在服务器修改受 Git 管理的
源码。

## 回滚

首选在公开仓库修复问题并发布新提交。服务器恢复前先确认工作区干净，并定位已经
验证的提交：

```bash
git -C /opt/qqbot-manager status --short
git -C /opt/qqbot-manager log --oneline --decorate -5
```

不要在运行目录执行 `git clean -fdx`，该命令可能删除被忽略的生产配置和数据。
`.env.prod` 与 `data/` 应通过独立且受访问控制的流程备份，备份不得提交到 Git。
