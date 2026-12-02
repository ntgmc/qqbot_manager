# Web 管理控制台

控制台归属 [Bot 公共核心](../plugins/bot_core/README.md)，与 `bot_core` 共用版本，前端代码变化无需单独增加管理套件版本。控制台使用 TypeScript、React、Tailwind CSS 和 Vite，构建产物由 aiohttp 后台提供。用户通过主人访问密钥或一次性链接登录，之后使用 HttpOnly 会话。后台复用 5 分钟的 QQ 群角色缓存，逐次检查本地权限设置并记录审计，API 路径沿用原有约定。

## 开发

使用 Node.js 22.18+（推荐 Node.js 24 LTS），先启动监听 `127.0.0.1:8080` 的 Python Web 后台：

```bash
cd frontend
npm ci --include=dev
WEB_ADMIN_PUBLIC_URL=https://你的后台域名 npm run dev
```

Vite 将 `/api`、`/docs` 和备案图标请求转发到 Python 服务。`WEB_ADMIN_PUBLIC_URL` 必须与后端配置一致，开发代理会用它填写 API 所需的 Origin。联调登录功能时，需为本地 Vite 配置 HTTPS 反向代理，才能使用后端的 Secure 会话 Cookie。不要将开发代理开放到公网。

## 构建与验证

```bash
npm test
npm run build
```

构建命令先执行严格 TypeScript 检查，再生成 `frontend/dist/`。该目录不提交 Git，部署时必须构建或上传。Vite 保留历史散列资源，供已打开的页面使用；需要清理旧资源时，安排一次不保留旧构建产物的部署。

Web 后台启用后，Bot 所有者执行 `更新插件` 会自动安装构建依赖，在临时目录构建，成功后部署散列资源并原子替换页面入口，然后重启 Bot。构建或部署失败保留原入口且不重启。Web 更新请求等待最多 18 分钟，反向代理须配置对应超时（见 [部署说明](../DEPLOYMENT.md)）；重启后重新发送 `管理后台` 登录。

浏览器回归使用本机已有的 Playwright 和 Chromium，无需新增前端依赖：

```bash
PLAYWRIGHT_MODULE=/绝对路径/playwright \
PLAYWRIGHT_EXECUTABLE=/绝对路径/chrome \
npm run test:browser
```

浏览器检查使用模拟 API 数据，会自动启动本机测试服务，并在结束后关闭。检查范围包括十个页面的浅深主题、登录、各角色入口、只读预览、群操作、分组归属、主分组切换、群容量查询、群聊多选与统一批量操作、超管批量分组授权、按分组批量开关插件、图文问答、操作确认，以及 320、375、414、768、1024、1280、1440px 布局，其中笔记本视口为 1280×800。另外检查 1920px 长群名、200% 字体放大、低高度窗口的导航焦点和跳到主要内容的键盘操作。

用 `ADMIN_SCREENSHOTS=/输出目录` 保存截图；如已有测试服务，可通过 `ADMIN_BASE_URL` 指定地址。本地验收产物可放在已忽略的 `.cache/` 目录。

## 页面加载与数据刷新

群聊、分组、问答、命令、设置、请求和通知页面通过 React `lazy()`、`Suspense` 按需加载。问答页面首次访问后保留编辑器，切换导航不会丢失尚未关闭的草稿；其他页面沿用离开后卸载的行为。

所有 GET 接口由 TanStack Query 管理请求去重和内存缓存，缓存键包含接口路径与权限预览身份，默认 30 秒内复用数据。不会因切回浏览器窗口自动刷新，也不自动重试失败请求。保存操作会更新或使相关查询失效，顶部刷新按钮重新获取当前身份下已启用的查询，并将其他缓存标记为失效。编辑草稿和新生成的 Token 仅保存在组件状态中，不写入查询缓存或浏览器存储。

生产环境请按 [部署说明](../DEPLOYMENT.md#web-管理后台) 在反向代理开启静态 JS/CSS 的 gzip 压缩。

## 代码

- `src/App.tsx`：导航、登录后状态、权限预览、主题和全局确认。
- `src/components.tsx`：按钮、输入标签、弹窗、开关、徽章与状态。
- `src/pages/`：群聊、分组、问答、命令和运行时配置；`ManagementGroups.tsx` 提供主人专用的群聊与容量、超管权限及插件状态切换区，支持主分组设置、群容量查询与超管批量授权。`GroupBatchActions.tsx` 复用到群聊页和分组页，统一多选、全选及分组、管理开关、插件、MAA 上传批量操作。
- `src/api.ts`、`src/types.ts`：接口请求与类型。
- `src/queries.ts`：TanStack Query 客户端、缓存策略和统一 GET 查询定义。
- `tokens.css`：Coral 主题的 OKLCH 配色、字体、间距与交互令牌。
- `src/styles.css`：Tailwind 主题映射、分组侧栏、响应式列表和公共组件样式。
- [`../design.md`](../design.md)：全站布局、页面模式、设计参考与验收约定。
- `.hallmark/`：设计预检与主题选择记录。

公开文档 `/docs` 和自定义命令框架的独立编辑器仍由原有页面提供。
