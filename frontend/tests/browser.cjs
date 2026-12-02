// Uses an existing Playwright installation, like tests/public_docs_browser.cjs.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || "playwright");
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const path = require("node:path");
const { mkdir } = require("node:fs/promises");

const root = path.resolve(__dirname, "../..");
const base = process.env.ADMIN_BASE_URL || "http://127.0.0.1:8766";
const pluginGroupIds = Array.from({ length: 12 }, (_, i) => 1124515000 + i);
const owner = {
  bot_online: true,
  message_sending_enabled: true,
  bot_id: 10001,
  actor_id: 2000,
  actor_role: "owner",
  capabilities: {
    group_management: true,
    codex_notify: true,
    configure_groups: true,
    configure_plugins: true,
    runtime_config: true,
    request_manager: true,
    management_qa: true,
    qa_permission: true,
    plugin_overview: true,
    permission_preview: true,
  },
  groups: [
    {
      id: 2101,
      name: "罗德岛 · 日常交流",
      alias: "主群",
      member_count: 326,
      max_member_count: 500,
      joined: true,
      managed: true,
      management_group: false,
      actor_role: "owner",
      plugins: { manager_suite: true, operator_guess: true, maa_download: true },
    },
    {
      id: 2102,
      name: "明日方舟攻略讨论",
      alias: "",
      member_count: 178,
      max_member_count: 500,
      joined: true,
      managed: true,
      management_group: false,
      actor_role: "owner",
      plugins: { manager_suite: true, operator_guess: false, maa_download: true },
    },
    {
      id: 1000,
      name: "Bot 管理组",
      alias: "",
      member_count: 8,
      max_member_count: 200,
      joined: true,
      managed: false,
      management_group: true,
      actor_role: "owner",
      plugins: {},
    },
    {
      id: 2103,
      name: "未加入预设群",
      alias: "",
      member_count: 0,
      max_member_count: 0,
      joined: false,
      managed: true,
      management_group: false,
      actor_role: "owner",
      plugins: {},
    },
    ...pluginGroupIds.map((id) => ({
      id,
      name: `插件测试群 ${id}`,
      alias: "",
      member_count: 20,
      max_member_count: 200,
      joined: true,
      managed: false,
      management_group: false,
      actor_role: "owner",
      plugins: { maa_download: true },
    })),
  ],
  plugins: [
    {
      name: "bot_core",
      label: "Bot 公共核心",
      version: "0.1.0",
      loaded: true,
      configurable: false,
      description: "公共配置、存储、权限、Web 后台和 Markdown 渲染。",
      enabled_group_ids: [],
      enabled_group_count: 0,
    },
    {
      name: "manager_suite",
      label: "管理套件",
      version: "0.32.0",
      loaded: true,
      configurable: true,
      description: "群聊管理、权限控制、入群验证与自动清理。",
      enabled_group_ids: [2101, 2102, 2103],
      enabled_group_count: 3,
    },
    {
      name: "operator_guess",
      label: "猜干员",
      version: "0.8.0",
      loaded: true,
      configurable: true,
      cache_clearable: true,
      description: "一起猜干员，管理赛季、别名与群内玩法。",
      enabled_group_ids: [2101],
      enabled_group_count: 1,
    },
    {
      name: "prts_difficulty",
      label: "PRTS 难度",
      version: "0.7.0",
      loaded: true,
      configurable: true,
      cache_clearable: true,
      description: "关卡难度查询与数据管理。",
      enabled_group_ids: [],
      enabled_group_count: 0,
    },
    {
      name: "maa_download",
      label: "MAA 下载",
      version: "0.2.2",
      loaded: true,
      configurable: true,
      description:
        "查询 MAA 最新版本并动态筛选无需直连 GitHub 的镜像下载链接。",
      enabled_group_ids: pluginGroupIds,
      enabled_group_count: pluginGroupIds.length,
    },
  ],
  management_groups: [
    { id: 1, name: "罗德岛", primary: true, assigned_count: 2 },
    { id: 2, name: "项目B", primary: false, assigned_count: 1 },
  ],
  maa_auto_upload_group_ids: [2102, 9999],
  runtime_config:
    "manager.message_retention_days = 30\nmanager.web_footer_icp = \nmanager.web_footer_police = ",
  permission_preview_role: null,
  permission_preview_group_id: null,
};
owner.groups.forEach((group) => { group.management_group_id = group.id === 2102 ? 2 : 1; });
const commands = {
  manager_suite: [
    {
      word: "状态",
      scope: "group",
      usage: "状态",
      description: "查看群状态",
      minimum_role: "admin",
      confirmation: false,
      direct_management_entry: false,
    },
    {
      word: "禁言",
      scope: "group",
      usage: "禁言 <QQ号|@成员> [更多目标] <分钟>",
      description: "禁言目标成员",
      minimum_role: "admin",
      confirmation: false,
      direct_management_entry: false,
    },
    {
      word: "拉黑",
      scope: "group",
      usage: "拉黑 <QQ号>",
      description: "跨群黑名单",
      minimum_role: "super_admin",
      confirmation: true,
      direct_management_entry: true,
    },
  ],
  operator_guess: [{ usage: "状态", description: "猜干员状态" }],
};
const control = {
  commands,
  manager: {
    groups: [2101, 2102].map((group_id) => ({
      group_id,
      settings: {
        welcome_enabled: 1,
        welcome_text: "欢迎来到罗德岛！",
        auto_cleanup_enabled: 1,
        cleanup_inactive_days: 45,
        cleanup_max_level: 4,
      },
      verification: { mode: "private", timeout_seconds: 420 },
      qa_count: 3,
      active_violation_count: 2,
      whitelist: [],
      verification_questions: [],
    })),
  },
  plugins: { operator_guess: { running: true } },
};

async function main() {
  let server;
  let serverLogs = "";
  if (!process.env.ADMIN_BASE_URL) {
    server = spawn(
      "uv",
      [
        "run",
        "--frozen",
        "python",
        "-c",
        "import tests.test_manager_suite; from aiohttp import web; from plugins.bot_core.web_admin import create_app; web.run_app(create_app(), host='127.0.0.1', port=8766, access_log=None)",
      ],
      { cwd: root, stdio: ["ignore", "pipe", "pipe"] },
    );
    for (const stream of [server.stdout, server.stderr])
      stream.on("data", (data) => {
        serverLogs = (serverLogs + data).slice(-2000);
      });
  }
  let browser;
  let page;
  try {
    for (let attempt = 0; ; attempt++) {
      try {
        if ((await fetch(base)).ok) break;
      } catch {}
      if (attempt > 100)
        throw new Error(`Preview did not start: ${serverLogs}`);
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
    browser = await chromium.launch({
      headless: true,
      executablePath: process.env.PLAYWRIGHT_EXECUTABLE || undefined,
    });
    page = await browser.newPage({
      viewport: { width: 1440, height: 1000 },
      reducedMotion: "reduce",
    });
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    const calls = [];
    const scripts = [];
    page.on("request", (request) => {
      if (request.resourceType() === "script") scripts.push(new URL(request.url()).pathname);
    });
    let role = "owner";
    let expired = false;
    let finalConfirmation = false;
    let failMutation = false;
    let failGroupingRead = false;
    let failGroupingApply = false;
    let failCapacity = false;
    let capacityMode = "normal";
    const grouping = { default_group_id: 1, group_assignments: { 2102: 2 }, super_admins: [
      { user_id: 2001, management_group_ids: [1, 2] },
      { user_id: 2002, management_group_ids: [] },
    ] };
    let qaEntries = [
      {
        id: 1,
        match_mode: "exact",
        question: "群规是什么",
        answer_text: "友善交流，不要刷屏。",
        answer_content: [{ type: "text", text: "友善交流，不要刷屏。" }],
        image_count: 0,
        updated_at: 1790985600,
      },
    ];
    let notificationUsers = [];
    const notificationPreferences = {};
    const defaultNotificationPreferences = {
      mention_events: ["agent-turn-failed", "agent-turn-interrupted", "agent-approval-required"],
      completion_mode: "all", min_duration_minutes: 5, message_mode: "image",
      notify_events: ["agent-turn-failed", "agent-turn-interrupted", "agent-approval-required"],
    };
    const personalTokens = new Set();
    let aiConnection = { protocol: "chat", base_url: "https://api.openai.com/v1", model: "", has_key: false };
    const callAdminRules = {
      fixed_keyword: "呼叫管理", keywords: ["管理", "举报", "呼叫管理"],
      reminder_patterns: ["再说群要没了$", "管理呢管一下$"],
      keyword_pattern: "(呼叫管理|管理|举报)(?=$|\\s)",
    };
    const requestSettings = {
      friend: { action: "ignore", notify: true },
      invitation: { action: "review", notify: true },
    };
    let pendingRequests = [
      { id: 1, kind: "friend", group_id: null, initiator_id: 123456, comment: "申请添加好友", created_at: 1790985600 },
      { id: 2, kind: "invitation", group_id: 2102, initiator_id: 789012, comment: "邀请 Bot 加入讨论群", created_at: 1790985600 },
    ];
    await page.route("**/api/**", async (route) => {
      const request = route.request();
      const url = new URL(request.url());
      const body = request.postData() || "";
      calls.push({
        path: url.pathname,
        method: request.method(),
        query: url.search,
        body,
      });
      const response = async (data, status = 200) =>
        route.fulfill({
          status,
          contentType: "application/json",
          body: JSON.stringify(data),
        });
      if (url.pathname === "/api/session" && JSON.parse(body).owner_token !== undefined) {
        if (JSON.parse(body).owner_token !== "owner-browser-test-token") {
          return response({ error: "主人访问密钥无效或未配置。" }, 401);
        }
        expired = false;
        role = "owner";
        return response({ ok: true });
      }
      if (url.pathname === "/api/message-sending") {
        if (failMutation) return response({ error: "保存发言开关失败，请重试。" }, 500);
        owner.message_sending_enabled = JSON.parse(body).enabled;
        return response({ ok: true, enabled: owner.message_sending_enabled });
      }
      if (url.pathname === "/api/state") {
        if (expired)
          return response(
            { error: "访问会话已失效。重新向 Bot 获取链接。" },
            401,
          );
        const data = structuredClone(owner);
        const actorRole = url.searchParams.get("preview_role") || role;
        data.actor_role = actorRole;
        const isOwner = actorRole === "owner";
        const global = isOwner || actorRole === "super_admin";
        data.capabilities = {
          group_management: actorRole !== "member",
          codex_notify: !url.searchParams.has("preview_role"),
          configure_groups: isOwner,
          configure_plugins: isOwner,
          runtime_config: isOwner,
          request_manager: isOwner,
          management_qa: global,
          qa_permission: true,
          plugin_overview: global,
          permission_preview: role === "owner",
        };
        data.groups.forEach((g) => {
          g.actor_role = actorRole;
          if (!isOwner) g.plugins = {};
        });
        if (actorRole === "super_admin") {
          const groupId = Number(url.searchParams.get("preview_group_id"));
          const scopes = url.searchParams.has("preview_role")
            ? [owner.groups.find((group) => group.id === groupId)?.management_group_id || 1]
            : grouping.super_admins.find((admin) => admin.user_id === 2001).management_group_ids;
          data.groups = data.groups.filter((group) => !group.management_group && scopes.includes(group.management_group_id));
          data.management_groups = data.management_groups.filter((group) => scopes.includes(group.id));
          data.plugins.forEach((plugin) => {
            plugin.enabled_group_ids = plugin.enabled_group_ids.filter((id) => data.groups.some((group) => group.id === id));
            plugin.enabled_group_count = plugin.enabled_group_ids.length;
          });
        }
        if (!global) data.groups = data.groups.filter((g) => g.id === 2101);
        if (!global) {
          data.plugins = [];
          data.management_groups = [];
        }
        if (!isOwner) {
          data.runtime_config = "";
          data.maa_auto_upload_group_ids = [];
        }
        if (actorRole === "member") { data.groups = []; data.actor_id = 3001; }
        data.permission_preview_role = url.searchParams.get("preview_role");
        data.permission_preview_group_id =
          Number(url.searchParams.get("preview_group_id")) || null;
        return response(data);
      }
      if (url.pathname === "/api/codex-notify" && request.method() === "POST") {
        notificationPreferences[role] = JSON.parse(body);
        return response({ preferences: notificationPreferences[role] });
      }
      if (url.pathname === "/api/codex-notify") return response({
        user_id: role === "member" ? 3001 : 2000,
        url: `${base}/integrations/codex/notify`,
        group_ids: role === "owner"
          ? notificationUsers.find((user) => user.user_id === 2000)?.group_ids || []
          : [2101],
        has_token: personalTokens.has(role),
        preferences: notificationPreferences[role] || defaultNotificationPreferences,
        users: role === "owner" ? notificationUsers.map((user) => ({
          ...user, has_token: user.user_id === 2000 && personalTokens.has("owner"),
        })) : [],
        available_group_ids: role === "owner" ? [2101, 2102] : [],
      });
      if (url.pathname === "/api/codex-notify/token") {
        if (role === "owner" && !notificationUsers.some((user) => user.user_id === 2000))
          return response({ error: "请先设置并保存自己的投递群，再生成个人 Token。" }, 400);
        personalTokens.add(role);
        return response({ access_token: "p".repeat(43) });
      }
      if (url.pathname === "/api/codex-notify/users") {
        const value = JSON.parse(body);
        notificationUsers = notificationUsers.filter((user) => user.user_id !== value.user_id);
        if (value.action === "save") notificationUsers.push({ ...value, has_token: false });
        if (value.action === "revoke" && value.user_id === 2000) personalTokens.delete("owner");
        return response({ ok: true });
      }
      if (url.pathname === "/api/group-capacity") {
        if (failCapacity) return response({ error: "查询群容量失败，请重试。" }, 503);
        const selectedId = Number(url.searchParams.get("management_group_id"));
        const second = selectedId === 2;
        const available = capacityMode !== "empty";
        return response({
          management_group_id: selectedId,
          name: owner.management_groups.find((group) => group.id === selectedId)?.name || "罗德岛",
          queried_at: Math.floor(Date.now() / 1000), group_count: available ? 1 : 0,
          total_members: available ? (second ? 178 : 326) : 0,
          total_free_slots: capacityMode === "normal" ? (second ? 322 : 174) : 0,
          distribution: available ? [{ start: second ? 0 : 300, end: second ? 299 : 599, count: 1 }] : [],
          recommendations: capacityMode === "normal" ? [{ group_id: second ? 2102 : 2101,
            name: owner.groups[second ? 1 : 0].name, alias: second ? "" : "主群",
            member_count: second ? 178 : 326, max_member_count: 500, free_slots: second ? 322 : 174 }] : [],
          unavailable_group_ids: capacityMode === "empty" ? [second ? 2102 : 2101] : [],
          unjoined_group_ids: second ? [] : [2103],
        });
      }
      if (url.pathname === "/api/management-groups") {
        if (request.method() === "GET") return failGroupingRead
          ? response({ error: "读取分组失败，请重试。" }, 503) : response(grouping);
        if (failMutation) return response({ error: "保存分组失败，请重试。" }, 500);
        const value = JSON.parse(body);
        if (value.action === "create") {
          if (owner.management_groups.some((group) => group.name === value.name))
            return response({ error: "管理分组已存在。" }, 400);
          const id = Math.max(...owner.management_groups.map((group) => group.id)) + 1;
          owner.management_groups.push({ id, name: value.name, primary: false, assigned_count: 0 });
          return response({ ok: true, management_group_id: id });
        }
        if (value.action === "set_primary") {
          assert.equal(value.confirmed, true);
          owner.management_groups.forEach((group) => { group.primary = group.id === value.management_group_id; });
          if (failGroupingApply) return response({ error: "配置已保存，但应用失败。请重新保存以重试。", saved: true }, 500);
        }
        if (value.action === "assign_group") for (const id of value.group_ids || [value.group_id]) {
          grouping.group_assignments[id] = value.management_group_id;
          owner.groups.find((group) => group.id === id).management_group_id = value.management_group_id;
        }
        if (value.action === "assign_super_admin") for (const id of value.user_ids || [value.user_id])
          grouping.super_admins.find((admin) => admin.user_id === id).management_group_ids = value.management_group_ids;
        if (value.action === "set_plugin") {
          assert.equal(value.confirmed, true);
          const ids = owner.groups.filter((group) => group.managed && !group.management_group &&
            (grouping.group_assignments[group.id] || 1) === value.management_group_id).map((group) => group.id);
          const plugin = owner.plugins.find((plugin) => plugin.name === value.plugin);
          for (const id of ids) owner.groups.find((group) => group.id === id).plugins[value.plugin] = value.enabled;
          plugin.enabled_group_ids = [...new Set(value.enabled ? [...plugin.enabled_group_ids, ...ids]
            : plugin.enabled_group_ids.filter((id) => !ids.includes(id)))];
          plugin.enabled_group_count = plugin.enabled_group_ids.length;
          if (failGroupingApply) return response({ error: "配置已保存，但应用失败。请重新保存以重试。", saved: true }, 500);
        }
        return response({ ok: true });
      }
      if (url.pathname === "/api/plugins/maintenance") {
        const value = JSON.parse(body);
        assert.equal(value.confirmed, true);
        if (failMutation) return response({ error: "缓存清理失败，请重试。" }, 500);
        const plugin = owner.plugins.find((plugin) => plugin.name === value.plugin);
        plugin.enabled_group_ids = [];
        plugin.enabled_group_count = 0;
        return response({ ok: true, freed_bytes: value.action === "disable" ? 0 : 1024 ** 3 });
      }
      if (url.pathname === "/api/groups/batch") {
        if (failMutation) return response({ error: "暂时无法保存设置。" }, 500);
        const value = JSON.parse(body);
        assert.equal(value.confirmed, true);
        if (value.action === "set_maa_upload") {
          owner.maa_auto_upload_group_ids = [...new Set(value.enabled
            ? [...owner.maa_auto_upload_group_ids, ...value.group_ids]
            : owner.maa_auto_upload_group_ids.filter((id) => !value.group_ids.includes(id)))].sort((a, b) => a - b);
        }
        for (const id of value.group_ids) {
          const group = owner.groups.find((group) => group.id === id);
          if (value.action === "set_management") group.managed = value.enabled;
          if (value.action === "set_plugin") group.plugins[value.plugin] = value.enabled;
        }
        if (failGroupingApply) return response({ error: "配置已保存，但应用失败。请重新保存以重试。", saved: true }, 500);
        return response({ ok: true });
      }
      if (url.pathname === "/api/request-manager") {
        if (request.method() === "POST") {
          const value = JSON.parse(body);
          const [, kind, action, enabled] = value.command.split(" ");
          if (kind === "同意" || kind === "拒绝") {
            assert.equal(value.confirmed, true);
            pendingRequests = pendingRequests.filter((row) => row.id !== Number(action));
          } else {
            const key = kind === "好友" ? "friend" : "invitation";
            if (action === "通知") requestSettings[key].notify = enabled === "开";
            else requestSettings[key].action = { 不处理: "ignore", 同意: "accept", 审核: "review", 拒绝: "reject" }[action];
          }
          return response({ ok: true, result: "请求管理设置已保存。" });
        }
        return response({ settings: requestSettings, pending: pendingRequests });
      }
      if (url.pathname === "/api/control-state") {
        const section = url.searchParams.get("section");
        if (section === "commands") return response({ commands, manager: { groups: [] }, plugins: {} });
        if (section === "group") return response({
          commands: {},
          manager: { groups: control.manager.groups.filter((g) => g.group_id === Number(url.searchParams.get("group_id"))) },
          plugins: {},
        });
        return response(control);
      }
      if (url.pathname === "/api/qa" && request.method() === "GET")
        return response({
          entries: qaEntries,
          setting:
            url.searchParams.get("scope_type") === "group"
              ? { access_mode: "manager", restricted_message: "仅管理可用。" }
              : null,
          limits: { max_images: 3, max_image_bytes: 10485760 },
        });
      if (url.pathname === "/api/qa" && request.method() === "POST")
        return response({ ok: true });
      if (url.pathname === "/api/qa/1" && request.method() === "DELETE") {
        qaEntries = [];
        return response({ ok: true });
      }
      if (url.pathname === "/api/control-command")
        return response({
          ok: true,
          result: finalConfirmation ? "即将执行最终操作。" : "操作完成",
          confirmation_required: finalConfirmation,
          confirmation_target: finalConfirmation ? "manager_suite" : null,
        });
      if (url.pathname === "/api/ai-settings") {
        if (request.method() === "POST") {
          const value = JSON.parse(body);
          aiConnection = {
            protocol: value.protocol, base_url: value.base_url, model: value.model,
            has_key: value.clear_key ? false : !!value.api_key || aiConnection.has_key,
          };
        }
        return response(aiConnection);
      }
      if (url.pathname === "/api/call-admin-rules") return response(callAdminRules);
      if (url.pathname === "/api/runtime-config") {
        const value = JSON.parse(body);
        if (value.name === "maa.maa_auto_upload_group_ids") {
          if (failMutation) return response({ error: "暂时无法保存设置。" }, 500);
          owner.maa_auto_upload_group_ids = value.value === "-" ? [] : value.value.split(",").map(Number);
          return response({ ok: true, restart_required: false });
        }
        if (value.name === "call_admin.call_admin_keywords") {
          callAdminRules.keywords = value.value.split(",");
          callAdminRules.keyword_pattern = `(${[...new Set(["呼叫管理", ...callAdminRules.keywords])].join("|")})(?=$|\\s)`;
          return response({ ok: true, restart_required: false });
        }
        if (value.name === "call_admin.call_admin_reminder_patterns") {
          const patterns = JSON.parse(value.value);
          if (patterns.includes("[")) return response({ error: "第 1 条提示正则无效。" }, 400);
          callAdminRules.reminder_patterns = patterns;
          return response({ ok: true, restart_required: false });
        }
        return response({ ok: true, restart_required: true });
      }
      if (failMutation && url.pathname === "/api/groups")
        return response({ error: "暂时无法保存设置。" }, 500);
      if (url.pathname === "/api/groups") {
        const value = JSON.parse(body);
        owner.groups.find((g) => g.id === value.group_id).managed =
          value.enabled;
      }
      return response({
        ok: true,
        result: "操作完成",
        confirmation_required: false,
        confirmation_target: null,
      });
    });
    await page.goto(`${base}/?login=preview#token=browser-test-one-time-token`);
    await page.getByRole("heading", { name: "管理概览" }).waitFor();
    assert.equal(new URL(page.url()).hash, "");
    assert.equal(calls.filter((c) => c.path === "/api/session").length, 1);
    assert.equal(
      await page
        .locator(".desktop-nav")
        .getByRole("link", { name: "运行时配置" })
        .count(),
      1,
    );

    await page.waitForLoadState("networkidle");
    assert.equal(scripts.filter((path) => /\/(Qa|Settings|CodexNotify|Requests|Groups|ManagementGroups|Commands)-/.test(path)).length, 0);
    assert.deepEqual(calls.filter((call) => call.method === "GET").map((call) => call.path), ["/api/state"]);

    let releaseQa;
    const qaChunkReady = new Promise((resolve) => { releaseQa = resolve; });
    await page.route("**/assets/Qa-*.js", async (route) => {
      await qaChunkReady;
      await route.continue();
    });
    await page.goto(`${base}/#qa`);
    await page.getByText("正在加载问答页面…", { exact: true }).waitFor();
    assert.equal(await page.getByRole("button", { name: "切换到深色主题" }).count(), 1);
    assert.equal(calls.filter((call) => call.path === "/api/qa").length, 0);
    releaseQa();
    await page.getByRole("cell", { name: /群规是什么/ }).waitFor();
    await page.unroute("**/assets/Qa-*.js");
    const qaLoads = () => calls.filter((call) => call.path === "/api/qa" && call.method === "GET").length;
    const initialQaLoads = qaLoads();
    await page.goto(`${base}/#overview`);
    await page.getByRole("heading", { name: "管理概览" }).waitFor();
    await page.goto(`${base}/#qa`);
    await page.getByRole("cell", { name: /群规是什么/ }).waitFor();
    assert.equal(qaLoads(), initialQaLoads);
    await Promise.all([
      page.waitForResponse((response) => response.url().includes("/api/qa?") && response.url().includes("scope_id=2102")),
      page.getByLabel("群聊或分组").selectOption("group:2102"),
    ]);
    await page.getByRole("cell", { name: /群规是什么/ }).waitFor();
    await page.getByLabel("群聊或分组").selectOption("group:2101");
    await page.getByRole("cell", { name: /群规是什么/ }).waitFor();
    assert.equal(qaLoads(), initialQaLoads + 1);
    await Promise.all([
      page.waitForResponse((response) => response.url().includes("/api/qa?") && response.url().includes("scope_id=2101")),
      page.getByRole("button", { name: "刷新当前页面" }).click(),
    ]);
    await page.waitForLoadState("networkidle");
    assert.equal(qaLoads(), initialQaLoads + 2);
    await page.goto(`${base}/#overview`);
    await page.getByRole("heading", { name: "管理概览" }).waitFor();

    const checkContrast = async () => {
      const contrasts = await page.evaluate(() => {
        const canvas = document.createElement("canvas");
        canvas.width = canvas.height = 1;
        const ctx = canvas.getContext("2d", { willReadFrequently: true });
        const tokens = getComputedStyle(document.documentElement);
        const luminance = (token) => {
          ctx.clearRect(0, 0, 1, 1);
          ctx.fillStyle = tokens.getPropertyValue(`--color-${token}`).trim();
          ctx.fillRect(0, 0, 1, 1);
          const rgb = [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3);
          const linear = rgb.map((value) => {
            const channel = value / 255;
            return channel <= 0.04045
              ? channel / 12.92
              : ((channel + 0.055) / 1.055) ** 2.4;
          });
          return linear[0] * 0.2126 + linear[1] * 0.7152 + linear[2] * 0.0722;
        };
        const pairs = [
          ["ink", "paper", 4.5],
          ["ink", "raised", 4.5],
          ["muted", "paper", 4.5],
          ["muted", "raised", 4.5],
          ["muted", "paper-2", 4.5],
          ["accent", "raised", 4.5],
          ["accent", "accent-soft", 4.5],
          ["accent-ink", "accent", 4.5],
          ["button-ink", "button", 4.5],
          ["button-ink", "button-hover", 4.5],
          ["success", "success-soft", 4.5],
          ["warning", "warning-soft", 4.5],
          ["error", "error-soft", 4.5],
          ["focus", "paper", 3],
          ["focus", "raised", 3],
          ["focus", "paper-2", 3],
          ["focus", "button", 3],
          ["control-rule", "raised", 3],
          ["knob", "success", 3],
          ["knob", "muted", 3],
        ];
        const results = pairs.map(([front, back, minimum]) => {
          const a = luminance(front);
          const b = luminance(back);
          return {
            pair: `${front}/${back}`,
            ratio: (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05),
            minimum,
          };
        });
        return results;
      });
      for (const { pair, ratio, minimum } of contrasts)
        assert.ok(
          ratio >= minimum,
          `${await page.locator("html").getAttribute("data-theme")} ${pair}: ${ratio.toFixed(2)} < ${minimum}`,
        );
    };
    await checkContrast();
    for (const testedTheme of ["light", "dark"]) {
      await page.evaluate((theme) => {
        localStorage.setItem("qqbot-admin-theme", theme);
      }, testedTheme);
      await page.reload();
      await page.locator("main h1").waitFor();
      assert.equal(
        await page.locator("html").getAttribute("data-theme"),
        testedTheme,
      );
      for (const width of [320, 375, 414, 768, 1024, 1280, 1440]) {
        await page.setViewportSize({
          width,
          height: width === 1280 ? 800 : 1000,
        });
        for (const view of [
          "overview",
          "groups",
          "grouping",
          "qa",
          "plugins",
          "commands",
          "settings",
          "requests",
          "permissions",
          "codex",
        ]) {
          await page.goto(`${base}/#${view}`);
          await page.locator("main h1").waitFor();
          await page.evaluate(() => document.fonts.ready);
          await page.waitForFunction(() => ![...document.querySelectorAll("main .loading-state")].some((el) => el.getClientRects().length));
          if (view === "grouping") {
            await page.getByLabel("查看分组").selectOption("2");
            await page.getByRole("button", { name: "查询容量", exact: true }).click();
            await page.getByRole("region", { name: "群容量", exact: true }).getByText("最优接收群", { exact: true }).waitFor();
            assert.equal(await page.locator(".grouping-table").first().evaluate((el) => getComputedStyle(el).display), width >= 960 ? "table" : "block");
          }
          await page.waitForFunction(
            () => document.documentElement.scrollWidth <= innerWidth,
            { timeout: 5000 },
          );
          assert.ok(
            await page.evaluate(
              () => document.documentElement.scrollWidth <= innerWidth,
            ),
            `${view} overflow at ${width}: ${await page.evaluate(() =>
              [...document.querySelectorAll("body *")]
                .filter((el) => {
                  const box = el.getBoundingClientRect();
                  return (
                    box.right > innerWidth &&
                    getComputedStyle(el).overflowX !== "auto"
                  );
                })
                .slice(0, 8)
                .map((el) => `${el.tagName}.${el.className}`)
                .join(", "),
            )}`,
          );
          assert.ok(
            await page.evaluate(() =>
              [...document.querySelectorAll(".btn, .nav-link, .text-link")]
                .filter((el) => el.getClientRects().length)
                .every((el) => {
                  const style = getComputedStyle(el);
                  const rect = el.getBoundingClientRect();
                  return (
                    rect.height >= 44 &&
                    rect.width >= 44 &&
                    style.whiteSpace === "nowrap"
                  );
                }),
            ),
            `${view} has a wrapping label or small target at ${width}`,
          );
          assert.ok(await page.evaluate(() => {
            const header = document.querySelector(".app-header-inner");
            const [location, actions] = header.children;
            return location.getBoundingClientRect().right <= actions.getBoundingClientRect().left;
          }), `Header overlaps at ${width}`);
          if (process.env.ADMIN_SCREENSHOTS) {
            await mkdir(process.env.ADMIN_SCREENSHOTS, { recursive: true });
            await page.screenshot({ path: path.join(process.env.ADMIN_SCREENSHOTS, `${view}-${testedTheme}-${width}.png`) });
          }
          if (view === "plugins") {
            await page.locator(".plugin-row").first().waitFor();
            const groups = page.getByRole("list", { name: "MAA 下载启用群聊" });
            assert.equal(await groups.locator("li").count(), 12);
            assert.ok(
              await groups.locator("li").evaluateAll((items) =>
                items.every((item) => {
                  const range = document.createRange();
                  range.selectNodeContents(item);
                  return (
                    range.getClientRects().length === 1 &&
                    item.scrollWidth <= item.clientWidth
                  );
                }),
              ),
              `Plugin group IDs wrap at ${width}px`,
            );
            assert.equal(
              await page
                .getByRole("article", { name: "PRTS 难度" })
                .locator(".plugin-group-list")
                .count(),
              0,
            );
            if (process.env.ADMIN_SCREENSHOTS) {
              await mkdir(process.env.ADMIN_SCREENSHOTS, { recursive: true });
              await page.screenshot({
                path: path.join(
                  process.env.ADMIN_SCREENSHOTS,
                  `plugins-${testedTheme}-${width}.png`,
                ),
                fullPage: true,
              });
            }
          }
          if (view === "grouping") {
            if (process.env.ADMIN_SCREENSHOTS) await page.screenshot({
              path: path.join(process.env.ADMIN_SCREENSHOTS, `grouping-${testedTheme}-${width}.png`), fullPage: true,
            });
            for (const label of ["超管权限", "插件状态"]) {
              await page.getByRole("button", { name: label, exact: true }).press("Enter");
              assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `${label} overflows at ${width}`);
              if (process.env.ADMIN_SCREENSHOTS) await page.screenshot({
                path: path.join(process.env.ADMIN_SCREENSHOTS, `grouping-${label}-${testedTheme}-${width}.png`), fullPage: true,
              });
            }
            await page.getByRole("button", { name: "群聊与容量", exact: true }).click();
          }
          if (view === "requests" && process.env.ADMIN_SCREENSHOTS) {
            await page.getByLabel("好友请求", { exact: true }).waitFor();
            await page.screenshot({
              path: path.join(process.env.ADMIN_SCREENSHOTS, `requests-${testedTheme}-${width}.png`),
              fullPage: true,
            });
          }
          if (view === "overview" && process.env.ADMIN_SCREENSHOTS) {
            await mkdir(process.env.ADMIN_SCREENSHOTS, { recursive: true });
            await page.screenshot({
              path: path.join(
                process.env.ADMIN_SCREENSHOTS,
                `coral-${testedTheme}-${width}.png`,
              ),
              fullPage: false,
            });
          }
        }
        if (width < 1280) {
          const menuTrigger = page.getByRole("button", { name: "打开导航" });
          await menuTrigger.press("Enter");
          await page.getByRole("dialog").getByRole("link", { name: /群聊管理/ }).waitFor();
          await page.keyboard.press("Escape");
          assert.ok(await menuTrigger.evaluate((el) => el === document.activeElement));
          await menuTrigger.click();
          if (width === 375 && process.env.ADMIN_SCREENSHOTS) await page.screenshot({
            path: path.join(process.env.ADMIN_SCREENSHOTS, `navigation-${testedTheme}-375.png`),
          });
          await page
            .getByRole("dialog")
            .getByRole("link", { name: /问答管理/ })
            .click();
          assert.equal(await page.getByRole("dialog").count(), 0);
        }
      }
      await checkContrast();
    }
    await page.setViewportSize({ width: 768, height: 375 });
    await page.getByRole("button", { name: "打开导航" }).click();
    const mobileMenu = page.getByRole("dialog", { name: "后台菜单" });
    await mobileMenu.getByRole("button", { name: "退出登录" }).focus();
    assert.ok(await mobileMenu.getByRole("button", { name: "退出登录" }).evaluate((el) => {
      const rect = el.getBoundingClientRect();
      return rect.top >= 0 && rect.bottom <= innerHeight;
    }));
    await page.keyboard.press("Escape");
    await page.setViewportSize({ width: 1440, height: 375 });
    const sidebarPermission = page.locator(".desktop-nav").getByRole("link", { name: "权限预览", exact: true });
    await sidebarPermission.focus();
    assert.ok(await sidebarPermission.evaluate((el) => {
      const rect = el.getBoundingClientRect();
      const region = document.querySelector(".sidebar-scroll").getBoundingClientRect();
      return rect.top >= region.top && rect.bottom <= region.bottom;
    }));
    await page.goto(`${base}/#settings`);
    await page.getByRole("heading", { name: "运行时配置", exact: true }).waitFor();
    const skipLink = page.getByRole("link", { name: "跳到主要内容" });
    await skipLink.focus();
    await skipLink.press("Enter");
    assert.equal(new URL(page.url()).hash, "#settings");
    assert.ok(await page.locator("main").evaluate((el) => el === document.activeElement));
    const originalName = owner.groups[0].name;
    owner.groups[0].name = "长群名测试中文与Unicode🌿".repeat(12);
    for (const width of [320, 768, 1440, 1920]) {
      await page.setViewportSize({ width, height: 1000 });
      await page.goto(`${base}/#groups`);
      await page.reload();
      await page.getByRole("heading", { name: /群聊列表/ }).waitFor();
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `Long group name overflows at ${width}`);
      if (width < 960) assert.ok(await page.locator(".groups-table").evaluate((el) => el.scrollWidth <= el.clientWidth), `Mobile group list scrolls horizontally at ${width}`);
      await page.goto(`${base}/#grouping`);
      await page.getByRole("button", { name: "查询容量", exact: true }).click();
      await page.getByRole("region", { name: "群容量", exact: true }).getByText("最优接收群", { exact: true }).waitFor();
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `Capacity recommendation overflows at ${width}`);
      if (process.env.ADMIN_SCREENSHOTS && width === 320) await page.screenshot({
        path: path.join(process.env.ADMIN_SCREENSHOTS, "capacity-long-320.png"), fullPage: true,
      });
    }
    owner.groups[0].name = originalName;
    const originalScopeName = owner.management_groups[1].name;
    owner.management_groups[1].name = "长分组名称用于检查手机端多分组归属显示效果".slice(0, 20);
    for (const width of [320, 768, 1440]) {
      await page.setViewportSize({ width, height: 1000 });
      await page.goto(`${base}/#grouping`);
      await page.reload();
      await page.getByLabel("查看分组").waitFor();
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `Long grouping name overflows at ${width}`);
      assert.ok(await page.locator(".grouping-table").evaluateAll((tables) => tables.every((el) => el.scrollWidth <= el.clientWidth)), `Grouping table overflows at ${width}`);
    }
    owner.management_groups[1].name = originalScopeName;
    await page.setViewportSize({ width: 768, height: 1000 });
    await page.evaluate(() => { document.documentElement.style.fontSize = "200%"; });
    for (const view of ["overview", "groups", "grouping", "qa", "plugins", "commands", "settings", "requests", "permissions", "codex"]) {
      await page.goto(`${base}/#${view}`);
      await page.waitForFunction(() => ![...document.querySelectorAll("main .loading-state")].some((el) => el.getClientRects().length));
      if (view === "grouping") {
        await page.getByRole("button", { name: "查询容量", exact: true }).click();
        await page.getByRole("region", { name: "群容量", exact: true }).getByText("最优接收群", { exact: true }).waitFor();
      }
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `${view} overflows with 200% text`);
    }
    await page.evaluate(() => { document.documentElement.style.removeProperty("font-size"); });
    await page.evaluate(() =>
      localStorage.setItem("qqbot-admin-theme", "light"),
    );
    await page.setViewportSize({ width: 1440, height: 1000 });
    await page.goto(`${base}/#grouping`);
    failGroupingRead = true;
    await page.reload();
    await page.getByRole("heading", { name: "分组管理", exact: true }).waitFor();
    await page.getByText("读取分组失败", { exact: true }).waitFor();
    failGroupingRead = false;
    await page.getByRole("button", { name: "重试", exact: true }).click();
    await page.getByLabel("查看分组").waitFor();
    assert.equal(await page.getByLabel("查看分组").inputValue(), "1");
    assert.ok(await page.getByRole("button", { name: "当前主分组", exact: true }).isDisabled());
    const capacityRegion = page.getByRole("region", { name: "群容量", exact: true });
    const capacityCalls = () => calls.filter((call) => call.path === "/api/group-capacity").length;
    const beforeCapacity = capacityCalls();
    failCapacity = true;
    await capacityRegion.getByRole("button", { name: "查询容量", exact: true }).click();
    await capacityRegion.getByRole("alert").getByText("查询群容量失败，请重试。", { exact: true }).waitFor();
    failCapacity = false;
    await capacityRegion.getByRole("button", { name: "查询容量", exact: true }).press("Enter");
    await capacityRegion.getByText("300–599 人：1 个群", { exact: true }).waitFor();
    await capacityRegion.getByText("最优接收群", { exact: true }).waitFor();
    assert.equal(capacityCalls(), beforeCapacity + 2);
    assert.ok(calls.filter((call) => call.path === "/api/group-capacity").at(-1).query.includes("management_group_id=1"));
    capacityMode = "full";
    await capacityRegion.getByRole("button", { name: "查询容量", exact: true }).click();
    await capacityRegion.getByText("暂无可接收群", { exact: true }).waitFor();
    capacityMode = "empty";
    await capacityRegion.getByRole("button", { name: "查询容量", exact: true }).click();
    await capacityRegion.getByText("未获取容量：2101", { exact: true }).waitFor();
    await capacityRegion.getByText("未加入的预设群：2103", { exact: true }).waitFor();
    await page.getByLabel("查看分组").selectOption("");
    await page.getByText("选择分组后查询群容量", { exact: true }).waitFor();
    await page.getByLabel("查看分组").selectOption("2");
    capacityMode = "normal";
    await capacityRegion.getByRole("button", { name: "查询容量", exact: true }).click();
    await capacityRegion.getByText("0–299 人：1 个群", { exact: true }).waitFor();
    assert.ok(calls.filter((call) => call.path === "/api/group-capacity").at(-1).query.includes("management_group_id=2"));
    const primaryCalls = () => calls.filter((call) => call.path === "/api/management-groups" && call.method === "POST" && JSON.parse(call.body).action === "set_primary").length;
    const beforePrimary = primaryCalls();
    await page.getByRole("button", { name: "设为主分组", exact: true }).click();
    await page.getByRole("dialog", { name: "确认操作" }).getByText(/其他省略分组名的跨群命令/).waitFor();
    await page.keyboard.press("Escape");
    assert.equal(primaryCalls(), beforePrimary);
    failMutation = true;
    await page.getByRole("button", { name: "设为主分组", exact: true }).click();
    await page.getByRole("dialog", { name: "确认操作" }).getByRole("button", { name: "确认继续", exact: true }).click();
    await page.getByRole("alert").getByText("保存分组失败，请重试。", { exact: true }).waitFor();
    failMutation = false;
    failGroupingApply = true;
    await page.getByRole("button", { name: "设为主分组", exact: true }).click();
    await page.getByRole("dialog", { name: "确认操作" }).getByRole("button", { name: "确认继续", exact: true }).click();
    await page.getByRole("alert").getByText(/配置已保存，但应用失败/).waitFor();
    assert.ok(await page.getByRole("button", { name: "当前主分组", exact: true }).isEnabled());
    failGroupingApply = false;
    await page.getByRole("button", { name: "当前主分组", exact: true }).click();
    await page.getByRole("dialog", { name: "确认操作" }).getByRole("button", { name: "确认继续", exact: true }).click();
    await page.waitForFunction(() => !document.querySelector("main [role=alert]"));
    assert.ok(await page.getByRole("button", { name: "当前主分组", exact: true }).isDisabled());
    await page.reload();
    await page.getByLabel("查看分组").waitFor();
    assert.equal(await page.getByLabel("查看分组").inputValue(), "2");
    await page.getByLabel("查看分组").selectOption("1");
    await page.getByRole("button", { name: "设为主分组", exact: true }).click();
    await page.getByRole("dialog", { name: "确认操作" }).getByRole("button", { name: "确认继续", exact: true }).click();
    await page.getByRole("button", { name: "当前主分组", exact: true }).waitFor();
    await page.getByLabel("查看分组").selectOption("");
    await page.getByRole("checkbox", { name: "选择群 2101", exact: true }).check();
    await page.getByRole("checkbox", { name: "选择群 2102", exact: true }).check();
    assert.ok(await page.getByRole("checkbox", { name: "全选当前列表", exact: true }).evaluate((input) => input.indeterminate));
    await page.getByRole("button", { name: "批量修改", exact: true }).click();
    const batchDialog = page.getByRole("dialog", { name: "批量修改群设置", exact: true });
    await batchDialog.getByLabel("移入分组", { exact: true }).selectOption("2");
    if (process.env.ADMIN_SCREENSHOTS) {
      await batchDialog.screenshot({ path: path.join(process.env.ADMIN_SCREENSHOTS, "bulk-group-desktop.png") });
      await page.setViewportSize({ width: 375, height: 900 });
      await batchDialog.screenshot({ path: path.join(process.env.ADMIN_SCREENSHOTS, "bulk-group-mobile.png") });
      assert.ok(await batchDialog.evaluate((dialog) => dialog.scrollWidth <= dialog.clientWidth));
      await page.setViewportSize({ width: 1440, height: 1000 });
    }
    failMutation = true;
    await batchDialog.getByRole("button", { name: "确认修改 2 个群", exact: true }).click();
    await batchDialog.getByRole("alert").getByText("保存分组失败，请重试。", { exact: true }).waitFor();
    assert.equal(await batchDialog.getByLabel("移入分组", { exact: true }).inputValue(), "2");
    failMutation = false;
    await batchDialog.getByRole("button", { name: "确认修改 2 个群", exact: true }).click();
    await batchDialog.waitFor({ state: "hidden" });
    assert.equal(grouping.group_assignments[2101], 2);
    assert.equal(grouping.group_assignments[2102], 2);
    await page.getByRole("button", { name: "批量修改", exact: true }).click();
    await batchDialog.getByLabel("移入分组", { exact: true }).selectOption("1");
    await batchDialog.getByRole("button", { name: "确认修改 2 个群", exact: true }).click();
    await batchDialog.waitFor({ state: "hidden" });
    assert.equal(grouping.group_assignments[2101], 1);
    await page.getByRole("button", { name: "清空选择", exact: true }).click();
    await page.getByRole("button", { name: "新建分组", exact: true }).click();
    await page.getByLabel("分组名称").fill("项目B");
    await page.getByRole("dialog").getByRole("button", { name: "新建分组", exact: true }).click();
    await page.getByRole("dialog").getByRole("alert").getByText("管理分组已存在。", { exact: true }).waitFor();
    await page.getByLabel("分组名称").fill("新项目");
    await page.getByRole("dialog").getByRole("button", { name: "新建分组", exact: true }).click();
    await page.waitForFunction(() => !document.querySelector("dialog"));
    await page.getByText("没有匹配的群聊", { exact: true }).waitFor();
    await page.getByLabel("查看分组").selectOption("");
    await page.getByRole("button", { name: "调整群 2102 的归属", exact: true }).click();
    await page.getByLabel("移入分组").selectOption("1");
    failMutation = true;
    await page.getByRole("button", { name: "保存归属", exact: true }).click();
    await page.getByRole("dialog").getByRole("alert").getByText("保存分组失败，请重试。", { exact: true }).waitFor();
    assert.equal(await page.getByLabel("移入分组").inputValue(), "1");
    failMutation = false;
    await page.getByRole("button", { name: "保存归属", exact: true }).click();
    await page.waitForFunction(() => !document.querySelector("dialog"));
    await page.reload();
    const movedGroup = page.getByRole("region", { name: "群归属", exact: true }).getByRole("row").filter({ hasText: "2102" });
    await movedGroup.getByRole("cell", { name: "罗德岛", exact: true }).waitFor();
    await page.getByRole("button", { name: "调整群 2102 的归属", exact: true }).click();
    await page.getByLabel("移入分组").selectOption("2");
    await page.getByRole("button", { name: "保存归属", exact: true }).click();
    await page.waitForFunction(() => !document.querySelector("dialog"));
    await page.getByLabel("查看分组").selectOption("");
    await page.getByRole("button", { name: "超管权限", exact: true }).click();
    await page.getByRole("button", { name: "调整超管 2002 的归属", exact: true }).click();
    await page.getByRole("checkbox", { name: "罗德岛（主分组）", exact: true }).check();
    await page.getByRole("checkbox", { name: "项目B", exact: true }).check();
    await page.keyboard.press("Escape");
    await page.getByRole("dialog", { name: "确认操作" }).getByRole("button", { name: "取消", exact: true }).click();
    await page.getByRole("button", { name: "保存归属", exact: true }).click();
    await page.waitForFunction(() => !document.querySelector("dialog"));
    await page.reload();
    await page.getByRole("button", { name: "超管权限", exact: true }).click();
    const adminRow = page.getByRole("region", { name: "超管归属", exact: true }).getByRole("row").filter({ hasText: "2002" });
    await adminRow.getByText("罗德岛", { exact: true }).waitFor();
    await adminRow.getByText("项目B", { exact: true }).waitFor();
    await page.getByRole("button", { name: "调整超管 2002 的归属", exact: true }).click();
    for (const label of ["罗德岛（主分组）", "项目B"]) await page.getByRole("checkbox", { name: label, exact: true }).uncheck();
    await page.getByRole("button", { name: "保存归属", exact: true }).click();
    await page.waitForFunction(() => !document.querySelector("dialog"));
    await page.getByLabel("查看分组").selectOption("");
    await adminRow.getByText("未分组", { exact: true }).waitFor();
    const adminRegion = page.getByRole("region", { name: "超管归属", exact: true });
    await adminRegion.getByRole("checkbox", { name: "全选当前超管", exact: true }).check();
    await adminRegion.getByRole("button", { name: "批量分配分组", exact: true }).click();
    await page.getByRole("checkbox", { name: "罗德岛（主分组）", exact: true }).check();
    await page.getByRole("checkbox", { name: "项目B", exact: true }).check();
    if (process.env.ADMIN_SCREENSHOTS) await page.getByRole("dialog").screenshot({
      path: path.join(process.env.ADMIN_SCREENSHOTS, "bulk-admin-desktop.png"),
    });
    await page.getByRole("button", { name: "保存归属", exact: true }).click();
    await page.waitForFunction(() => !document.querySelector("dialog"));
    assert.deepEqual(grouping.super_admins.map((admin) => admin.management_group_ids), [[1, 2], [1, 2]]);
    await page.getByRole("button", { name: "群聊与容量", exact: true }).click();
    await page.getByLabel("查看分组").selectOption("2");
    assert.equal(await page.getByRole("button", { name: "调整群 2101 的归属", exact: true }).count(), 0);
    await page.getByLabel("搜索群聊", { exact: true }).fill("不存在的群");
    await page.getByText("没有匹配的群聊", { exact: true }).waitFor();
    await page.getByLabel("搜索群聊", { exact: true }).fill("");
    await page.getByRole("button", { name: "插件状态", exact: true }).click();
    const pluginScope = page.getByRole("region", { name: "分组插件", exact: true });
    const scopeGuess = pluginScope.getByRole("row").filter({ hasText: "猜干员" });
    const groupMutationCount = () => calls.filter((call) => call.path === "/api/management-groups" && call.method === "POST").length;
    const beforePluginCancel = groupMutationCount();
    await scopeGuess.getByRole("button", { name: "全部启用", exact: true }).click();
    await page.getByRole("dialog", { name: "确认操作" }).getByText(/将调整 1 个群/).waitFor();
    await page.keyboard.press("Escape");
    assert.equal(groupMutationCount(), beforePluginCancel);
    failMutation = true;
    await scopeGuess.getByRole("button", { name: "全部启用", exact: true }).click();
    await page.getByRole("dialog", { name: "确认操作" }).getByRole("button", { name: "确认继续", exact: true }).click();
    await page.getByRole("alert").getByText("保存分组失败，请重试。", { exact: true }).waitFor();
    failMutation = false;
    failGroupingApply = true;
    await scopeGuess.getByRole("button", { name: "全部启用", exact: true }).click();
    await page.getByRole("dialog", { name: "确认操作" }).getByRole("button", { name: "确认继续", exact: true }).click();
    await scopeGuess.getByRole("alert").getByText(/配置已保存，但应用失败/).waitFor();
    await scopeGuess.getByRole("cell", { name: "1 / 1", exact: true }).waitFor();
    assert.ok(await scopeGuess.getByRole("button", { name: "全部启用", exact: true }).isEnabled());
    failGroupingApply = false;
    await scopeGuess.getByRole("button", { name: "全部启用", exact: true }).click();
    await page.getByRole("dialog", { name: "确认操作" }).getByRole("button", { name: "确认继续", exact: true }).click();
    await scopeGuess.getByRole("button", { name: "全部启用", exact: true }).waitFor({ state: "visible" });
    await page.waitForFunction(() => !document.querySelector("main [role=alert]"));
    const bulk = JSON.parse(calls.filter((call) => call.path === "/api/management-groups" && call.method === "POST").at(-1).body);
    assert.deepEqual(bulk, { action: "set_plugin", management_group_id: 2, plugin: "operator_guess", enabled: true, confirmed: true });
    await scopeGuess.getByRole("button", { name: "全部停用", exact: true }).click();
    await page.getByRole("dialog", { name: "确认操作" }).getByRole("button", { name: "确认继续", exact: true }).click();
    await scopeGuess.getByRole("cell", { name: "0 / 1", exact: true }).waitFor();
    await page.goto(`${base}/#plugins`);
    const guessPlugin = page.getByRole("article", { name: "猜干员", exact: true });
    const prtsPlugin = page.getByRole("article", { name: "PRTS 难度", exact: true });
    await guessPlugin.waitFor();
    assert.ok(await guessPlugin.getByRole("button", { name: "清理缓存", exact: true }).isDisabled());
    const maintenanceCount = () => calls.filter((call) => call.path === "/api/plugins/maintenance").length;
    const beforeCancel = maintenanceCount();
    await guessPlugin.getByRole("button", { name: "停用并清理", exact: true }).click();
    await page.getByRole("dialog").getByText(/保留成绩、赛季和自定义别名/).waitFor();
    await page.keyboard.press("Escape");
    assert.equal(maintenanceCount(), beforeCancel);
    assert.ok(await guessPlugin.getByRole("button", { name: "停用并清理", exact: true }).evaluate((el) => el === document.activeElement));
    await guessPlugin.getByRole("button", { name: "停用并清理", exact: true }).press("Enter");
    await page.getByRole("dialog").getByRole("button", { name: "确认继续" }).click();
    await guessPlugin.getByRole("status").getByText("缓存已清理，释放 1.00 GB。插件已停用。", { exact: true }).waitFor();
    assert.equal(maintenanceCount(), beforeCancel + 1);
    assert.equal(await guessPlugin.getByRole("button", { name: "停用并清理", exact: true }).count(), 0);
    assert.ok(await guessPlugin.getByRole("button", { name: "清理缓存", exact: true }).isEnabled());
    await page.reload();
    await guessPlugin.waitFor();
    assert.ok(await guessPlugin.getByRole("button", { name: "清理缓存", exact: true }).isEnabled());
    failMutation = true;
    await prtsPlugin.getByRole("button", { name: "清理缓存", exact: true }).click();
    await page.getByRole("dialog").getByRole("button", { name: "确认继续" }).click();
    await prtsPlugin.getByRole("alert").getByText("缓存清理失败，请重试。", { exact: true }).waitFor();
    failMutation = false;
    await prtsPlugin.getByRole("button", { name: "清理缓存", exact: true }).click();
    await page.getByRole("dialog").getByRole("button", { name: "确认继续" }).click();
    await prtsPlugin.getByRole("status").getByText(/缓存已清理/).waitFor();
    const managerPlugin = page.getByRole("article", { name: "管理套件", exact: true });
    await managerPlugin.getByRole("button", { name: "全部群停用", exact: true }).click();
    await page.getByRole("dialog").getByRole("button", { name: "确认继续" }).click();
    await managerPlugin.getByRole("status").getByText("已在全部群停用插件。", { exact: true }).waitFor();
    role = "super_admin";
    await page.reload();
    await page.locator(".plugin-row").first().waitFor();
    assert.equal(await page.getByRole("button", { name: "清理缓存", exact: true }).count(), 0);
    assert.equal(await page.getByRole("button", { name: "全部群停用", exact: true }).count(), 0);
    role = "owner";
    await page.goto(`${base}/#groups`);
    await page.reload();
    await page.getByRole("heading", { name: /群聊列表/ }).waitFor();
    assert.equal(
      await page.getByRole("cell", { name: "未加入预设群" }).count(),
      0,
    );
    const uploadSwitch = (id) => page.getByRole("switch", { name: `群 ${id} 的 MAA 自动上传`, exact: true });
    const waitUpload = (id, enabled) => page.waitForFunction(
      ([groupId, checked]) => document.querySelector(`[aria-label="群 ${groupId} 的 MAA 自动上传"]`)?.getAttribute("aria-checked") === String(checked),
      [id, enabled],
    );
    assert.equal(await uploadSwitch(2102).getAttribute("aria-checked"), "true");
    assert.ok(await uploadSwitch(1000).isDisabled());
    assert.ok(await uploadSwitch(pluginGroupIds[0]).isDisabled());
    failMutation = true;
    await uploadSwitch(2101).click();
    await page.getByRole("alert").filter({ hasText: "暂时无法保存设置。" }).waitFor();
    assert.deepEqual(owner.maa_auto_upload_group_ids, [2102, 9999]);
    assert.equal(await uploadSwitch(2101).getAttribute("aria-checked"), "false");
    failMutation = false;
    await uploadSwitch(2101).click();
    await waitUpload(2101, true);
    assert.deepEqual(owner.maa_auto_upload_group_ids, [2101, 2102, 9999]);
    assert.equal(await page.getByText("批量设置 MAA 自动上传", { exact: true }).count(), 0);
    assert.equal(await page.getByRole("columnheader", { name: "超管后台权限", exact: true }).count(), 0);
    await page.getByRole("searchbox", { name: "筛选群聊" }).fill("罗德岛");
    await page.getByRole("checkbox", { name: "全选当前列表", exact: true }).check();
    assert.ok(await page.getByRole("checkbox", { name: "选择群 2101", exact: true }).isChecked());
    const bulkGroupChange = async (action, enabled, plugin) => {
      await page.getByRole("button", { name: "批量修改", exact: true }).click();
      const dialog = page.getByRole("dialog", { name: "批量修改群设置", exact: true });
      await dialog.getByLabel("批量操作", { exact: true }).selectOption(action);
      if (plugin) await dialog.getByLabel("插件", { exact: true }).selectOption(plugin);
      await dialog.getByLabel("设置为", { exact: true }).selectOption(String(enabled));
      await dialog.getByRole("button", { name: /确认修改 \d+ 个群/ }).click();
      await dialog.waitFor({ state: "hidden" });
    };
    await bulkGroupChange("set_maa_upload", false);
    await waitUpload(2101, false);
    assert.deepEqual(owner.maa_auto_upload_group_ids, [2102, 9999]);
    await page.getByRole("searchbox", { name: "筛选群聊" }).fill("");
    await page.getByRole("checkbox", { name: "选择群 2102", exact: true }).check();
    await bulkGroupChange("set_maa_upload", false);
    await waitUpload(2102, false);
    assert.deepEqual(owner.maa_auto_upload_group_ids, [9999]);
    await bulkGroupChange("set_maa_upload", true);
    await waitUpload(2102, true);
    assert.deepEqual(owner.maa_auto_upload_group_ids, [2101, 2102, 9999]);
    await bulkGroupChange("set_management", false);
    await bulkGroupChange("set_management", true);
    await bulkGroupChange("set_plugin", false, "maa_download");
    await page.getByRole("button", { name: "批量修改", exact: true }).click();
    await page.getByRole("dialog").getByLabel("批量操作", { exact: true }).selectOption("set_maa_upload");
    await page.getByRole("dialog").getByLabel("设置为", { exact: true }).selectOption("true");
    assert.ok(await page.getByRole("dialog").getByRole("button", { name: "确认修改 2 个群", exact: true }).isDisabled());
    await page.getByRole("dialog").getByRole("button", { name: "取消", exact: true }).click();
    await bulkGroupChange("set_plugin", true, "maa_download");
    await uploadSwitch(2101).click();
    await waitUpload(2101, false);
    assert.deepEqual(owner.maa_auto_upload_group_ids, [2102, 9999]);
    owner.maa_auto_upload_group_ids = [2102];
    await page.reload();
    await page.getByRole("heading", { name: /群聊列表/ }).waitFor();
    await uploadSwitch(2102).click();
    await waitUpload(2102, false);
    const uploadConfigCall = calls.filter((c) => c.path === "/api/groups/batch").at(-1);
    assert.deepEqual(JSON.parse(uploadConfigCall.body).group_ids, [2102]);
    assert.equal(JSON.parse(uploadConfigCall.body).enabled, false);
    grouping.super_admins.find((admin) => admin.user_id === 2001).management_group_ids = [1];
    role = "super_admin";
    await page.reload();
    await page.getByRole("heading", { name: /群聊列表/ }).waitFor();
    assert.equal(await page.getByRole("cell", { name: "明日方舟攻略讨论" }).count(), 0);
    assert.equal(await page.getByRole("columnheader", { name: "MAA 自动上传", exact: true }).count(), 0);
    assert.equal(await page.getByRole("button", { name: "批量修改", exact: true }).count(), 0);
    assert.equal(await page.locator(".desktop-nav").getByRole("link", { name: "请求管理", exact: true }).count(), 0);
    role = "owner";
    await page.reload();
    grouping.super_admins.find((admin) => admin.user_id === 2001).management_group_ids = [1, 2];
    await page.goto(`${base}/#requests`);
    await page.getByLabel("好友请求", { exact: true }).selectOption("review");
    await page.waitForFunction(() => document.querySelector('[aria-label="好友请求"]')?.value === "review");
    await page.getByRole("switch", { name: "好友请求私聊通知" }).click();
    await page.waitForFunction(() => document.querySelector('[aria-label="好友请求私聊通知"]').getAttribute("aria-checked") === "false");
    await page.getByRole("article").filter({ hasText: "#1" }).getByRole("button", { name: "同意", exact: true }).click();
    await page.getByRole("dialog").getByRole("button", { name: "确认继续", exact: true }).click();
    await page.getByRole("article").filter({ hasText: "#1" }).waitFor({ state: "hidden" });
    await page.getByRole("article").filter({ hasText: "#2" }).getByRole("button", { name: "拒绝", exact: true }).click();
    await page.getByLabel("拒绝理由（可选）").fill("不接受陌生群邀请");
    await page.getByRole("button", { name: "确认拒绝", exact: true }).click();
    await page.getByText("没有待审核请求", { exact: true }).waitFor();
    assert.equal(requestSettings.friend.action, "review");
    assert.equal(requestSettings.friend.notify, false);
    assert.ok(calls.some((c) => c.path === "/api/request-manager" && c.body.includes("不接受陌生群邀请")));
    await page.goto(`${base}/#groups`);
    await page.getByLabel("显示未加入的预设群").check();
    assert.equal(
      await page.getByRole("cell", { name: /未加入预设群/ }).count(),
      1,
    );
    await page.getByRole("searchbox", { name: "筛选群聊" }).fill("罗德岛");
    assert.equal(await page.locator("tbody tr:visible").count(), 1);
    await page.getByRole("button", { name: "成员操作" }).click();
    let dialog = page.getByRole("dialog");
    await dialog.getByLabel("目标 QQ 号").fill("123,123");
    await dialog.getByRole("button", { name: "执行操作" }).click();
    await page
      .getByRole("alert")
      .filter({ hasText: "目标成员不能重复" })
      .waitFor();
    await dialog.getByLabel("目标 QQ 号").fill("123,456");
    await dialog.getByRole("button", { name: "执行操作" }).click();
    await dialog.waitFor({ state: "hidden" });
    assert.equal(
      JSON.parse(
        calls.filter((c) => c.path === "/api/control-command").at(-1).body,
      ).command,
      "2101 禁言 123,456 10",
    );
    const beforeGroupSettings = calls.length;
    await page.getByRole("button", { name: "群配置", exact: true }).click();
    dialog = page.getByRole("dialog");
    await dialog.getByLabel("欢迎语文本").waitFor();
    assert.deepEqual(
      calls.slice(beforeGroupSettings).filter((c) => c.path === "/api/control-state").map((c) => c.query),
      ["?section=group&group_id=2101"],
    );
    assert.equal(
      await dialog.getByLabel("欢迎语文本").inputValue(),
      "欢迎来到罗德岛！",
    );
    assert.equal(await dialog.getByLabel("答题时限（分钟）").inputValue(), "7");
    assert.equal(await dialog.getByLabel("未发言天数").inputValue(), "45");
    await page.setViewportSize({ width: 320, height: 900 });
    assert.ok(
      await dialog.evaluate(
        (element) => element.scrollWidth <= element.clientWidth,
      ),
      "Group settings dialog overflows at 320px",
    );
    if (process.env.ADMIN_SCREENSHOTS)
      await page.screenshot({
        path: path.join(
          process.env.ADMIN_SCREENSHOTS,
          "coral-mobile-dialog.png",
        ),
      });
    await page.setViewportSize({ width: 1440, height: 1000 });
    await dialog.getByRole("button", { name: "锁群", exact: true }).click();
    await page
      .getByRole("dialog", { name: "确认操作" })
      .getByRole("button", { name: "取消", exact: true })
      .click();
    await dialog.getByRole("button", { name: "完成", exact: true }).click();
    failMutation = true;
    await page.getByRole("switch", { name: "停用群 2101 管理" }).click();
    await page
      .getByRole("alert")
      .filter({ hasText: "暂时无法保存设置" })
      .waitFor();
    assert.equal(
      await page
        .getByRole("switch", { name: "停用群 2101 管理" })
        .getAttribute("aria-checked"),
      "true",
    );
    failMutation = false;

    await page.goto(`${base}/#qa`);
    await page.getByRole("cell", { name: /群规是什么/ }).waitFor();
    await page.getByRole("button", { name: "新增问答", exact: true }).click();
    dialog = page.getByRole("dialog", { name: "新增问答" });
    await dialog.getByLabel("上传答案图片").dispatchEvent("cancel", {
      bubbles: true,
    });
    assert.ok(
      await dialog.isVisible(),
      "Canceling image selection closed the editor",
    );
    assert.equal(await page.getByRole("dialog", { name: "确认操作" }).count(), 0);
    await dialog.getByLabel("上传答案图片").setInputFiles([]);
    assert.equal(await dialog.getByRole("img").count(), 0);
    for (const width of [320, 1440]) {
      await page.setViewportSize({ width, height: 900 });
      await page.mouse.click(1, 1);
      assert.ok(
        await dialog.isVisible(),
        "Backdrop click closed the empty editor",
      );
      assert.equal(await page.getByRole("dialog", { name: "确认操作" }).count(), 0);
    }
    await dialog.getByRole("button", { name: "关闭弹窗" }).click();
    await dialog.waitFor({ state: "hidden" });
    assert.equal(await page.getByRole("dialog", { name: "确认操作" }).count(), 0);
    await page.getByRole("button", { name: "新增问答", exact: true }).click();
    await dialog.getByLabel("问题", { exact: true }).fill("图片与文字");
    await dialog.getByLabel("第 1 段答案文字").fill("第一段");
    await dialog.getByLabel("上传答案图片").dispatchEvent("cancel", {
      bubbles: true,
    });
    assert.equal(await page.getByRole("dialog", { name: "确认操作" }).count(), 0);
    for (const width of [320, 1440]) {
      await page.setViewportSize({ width, height: 900 });
      await page.mouse.click(1, 1);
      assert.ok(
        await dialog.isVisible(),
        "Backdrop click closed the edited draft",
      );
      assert.equal(await page.getByRole("dialog", { name: "确认操作" }).count(), 0);
    }
    await dialog.getByRole("button", { name: "关闭弹窗" }).click();
    await page
      .getByRole("dialog", { name: "确认操作" })
      .getByRole("button", { name: "取消", exact: true })
      .click();
    await page.keyboard.press("Escape");
    await page
      .getByRole("dialog", { name: "确认操作" })
      .getByRole("button", { name: "取消", exact: true })
      .click();
    assert.equal(
      await dialog.getByLabel("问题", { exact: true }).inputValue(),
      "图片与文字",
    );
    assert.equal(
      await dialog.getByLabel("第 1 段答案文字").inputValue(),
      "第一段",
    );
    await dialog.getByRole("button", { name: "添加文字" }).click();
    await dialog.getByLabel("第 2 段答案文字").fill("第二段");
    await dialog.getByLabel("上传答案图片").setInputFiles({
      name: "answer.png",
      mimeType: "image/png",
      buffer: Buffer.from(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jv1sAAAAASUVORK5CYII=",
        "base64",
      ),
    });
    await dialog.getByAltText("第 3 段答案图片预览").waitFor();
    await dialog.getByRole("button", { name: "上移第 3 段" }).click();
    await dialog.getByRole("button", { name: "取消", exact: true }).click();
    await page
      .getByRole("dialog", { name: "确认操作" })
      .getByRole("button", { name: "取消", exact: true })
      .click();
    assert.ok(await dialog.isVisible());
    await page.evaluate(() => {
      location.hash = "overview";
    });
    assert.ok(await dialog.isVisible());
    await dialog.getByRole("button", { name: "新增规则", exact: true }).click();
    await dialog.waitFor({ state: "hidden" });
    const upload = calls
      .filter((c) => c.path === "/api/qa" && c.method === "POST")
      .at(-1).body;
    assert.ok(upload.includes('"upload_index":0'));
    assert.ok(
      upload.indexOf('"text":"第一段"') < upload.indexOf('"upload_index":0'),
    );
    assert.ok(
      upload.indexOf('"upload_index":0') < upload.indexOf('"text":"第二段"'),
    );
    await page.goto(`${base}/#qa`);
    await page.getByRole("cell", { name: /群规是什么/ }).waitFor();
    await page.getByRole("button", { name: "编辑", exact: true }).click();
    dialog = page.getByRole("dialog", { name: "编辑问答 #1" });
    await dialog.getByLabel("上传答案图片").dispatchEvent("cancel", {
      bubbles: true,
    });
    await dialog.getByLabel("上传答案图片").setInputFiles([]);
    await page.mouse.click(1, 1);
    assert.ok(await dialog.isVisible());
    assert.equal(await page.getByRole("dialog", { name: "确认操作" }).count(), 0);
    await page.keyboard.press("Escape");
    await dialog.waitFor({ state: "hidden" });
    await page.getByRole("button", { name: "删除", exact: true }).click();
    await page
      .getByRole("dialog", { name: "确认操作" })
      .getByRole("button", { name: "确认继续" })
      .click();
    await page.getByText("还没有问答规则").waitFor();

    await page.keyboard.press("Control+k");
    dialog = page.getByRole("dialog", { name: "搜索管理命令" });
    await page.mouse.click(1, 1);
    await dialog.waitFor({ state: "hidden" });
    await page.keyboard.press("Control+k");
    await dialog.getByRole("combobox").fill("状态");
    await dialog.getByRole("combobox").press("Enter");
    await page
      .getByRole("heading", { name: "高级命令", exact: true })
      .waitFor();
    await page.getByLabel("目标群").selectOption("2101");
    finalConfirmation = true;
    await page.getByRole("button", { name: "执行命令" }).click();
    await page
      .getByRole("dialog", { name: "确认操作" })
      .getByRole("button", { name: "取消", exact: true })
      .click();
    await page.getByText("操作已取消或未完成").waitFor();
    assert.equal(
      JSON.parse(
        calls.filter((c) => c.path === "/api/control-confirm").at(-1).body,
      ).confirmed,
      false,
    );
    finalConfirmation = false;

    await page.goto(`${base}/#permissions`);
    await page.getByRole("button", { name: /^普通管理/ }).click();
    await page.getByText(/正在预览：普通管理/).waitFor();
    await page.getByRole("heading", { name: "管理概览" }).waitFor();
    assert.equal(
      await page.getByRole("link", { name: "运行时配置", exact: true }).count(),
      0,
    );
    assert.equal(
      await page.getByRole("link", { name: "插件应用", exact: true }).count(),
      0,
    );
    await page.getByRole("link", { name: /群聊管理/ }).click();
    await page.getByRole("button", { name: "成员操作" }).click();
    assert.ok(
      await page
        .getByRole("dialog")
        .getByRole("button", { name: "执行操作" })
        .isDisabled(),
    );
    await page
      .getByRole("dialog")
      .getByRole("button", { name: "取消", exact: true })
      .click();
    await page.getByRole("button", { name: "退出预览" }).click();
    await page
      .getByRole("heading", { name: "权限预览", exact: true })
      .waitFor();

    for (role of ["admin", "group_owner", "super_admin"]) {
      await page.goto(`${base}/#grouping`);
      await page.reload();
      await page.getByRole("heading", { name: "管理概览" }).waitFor();
      assert.equal(await page.getByRole("link", { name: "分组管理", exact: true }).count(), 0);
      assert.equal(
        await page
          .getByRole("link", { name: "运行时配置", exact: true })
          .count(),
        0,
      );
      assert.equal(
        await page.getByRole("link", { name: "插件应用", exact: true }).count(),
        role === "super_admin" ? 1 : 0,
      );
    }
    role = "owner";
    await page.goto(`${base}/#overview`);
    await page.reload();
    await page.getByRole("heading", { name: "管理概览" }).waitFor();
    const beforeSettings = calls.length;
    await page.goto(`${base}/#settings`);
    const rulesPanel = page.getByRole("region", { name: "管理召唤匹配规则" });
    await rulesPanel.getByRole("heading", { name: "管理召唤匹配规则" }).waitFor();
    assert.equal(calls.slice(beforeSettings).filter((c) => c.path === "/api/control-state").length, 0);
    await page.getByText("管理套件诊断数据", { exact: true }).click();
    await page.locator("details").filter({ hasText: "管理套件诊断数据" }).locator("pre").filter({ hasText: '"groups"' }).waitFor();
    assert.deepEqual(calls.slice(beforeSettings).filter((c) => c.path === "/api/control-state").map((c) => c.query), [""]);
    assert.ok(calls.some((c) => c.path === "/api/control-state" && c.query === "?section=commands"));
    assert.equal(await rulesPanel.getByLabel(/^召唤关键词/).inputValue(), "管理\n举报\n呼叫管理");
    assert.equal(await rulesPanel.getByLabel(/^冲突提示正则/).inputValue(), "再说群要没了$\n管理呢管一下$");
    await rulesPanel.getByLabel(/^冲突提示正则/).fill("不要刷屏[！!]*$");
    await rulesPanel.getByLabel(/^召唤关键词/).fill("值班\n举报");
    await rulesPanel.getByRole("button", { name: "保存召唤关键词", exact: true }).click();
    await rulesPanel.getByRole("status").filter({ hasText: "召唤关键词已保存并生效。" }).waitFor();
    assert.equal(await rulesPanel.getByLabel(/^冲突提示正则/).inputValue(), "不要刷屏[！!]*$");
    await rulesPanel.getByText("查看关键词的完整匹配表达式").click();
    assert.ok((await rulesPanel.locator("pre").innerText()).includes("值班"));
    await rulesPanel.getByLabel(/^冲突提示正则/).fill("[");
    await rulesPanel.getByRole("button", { name: "保存冲突提示正则", exact: true }).click();
    await rulesPanel.getByRole("alert").filter({ hasText: "第 1 条提示正则无效。" }).waitFor();
    assert.equal(await rulesPanel.getByLabel(/^冲突提示正则/).inputValue(), "[");
    await rulesPanel.getByLabel(/^冲突提示正则/).fill("不要刷屏[！!]*$");
    await rulesPanel.getByRole("button", { name: "保存冲突提示正则", exact: true }).click();
    await rulesPanel.getByRole("status").filter({ hasText: "冲突提示正则已保存并生效。" }).waitFor();
    await page.reload();
    await rulesPanel.getByLabel(/^冲突提示正则/).waitFor();
    assert.equal(await rulesPanel.getByLabel(/^冲突提示正则/).inputValue(), "不要刷屏[！!]*$");
    await page.setViewportSize({ width: 390, height: 844 });
    await page.waitForFunction(() => document.documentElement.scrollWidth <= innerWidth);
    await page.setViewportSize({ width: 1440, height: 1000 });
    for (const protocol of ["chat", "responses", "messages"]) {
      await page.getByLabel("接口协议").selectOption(protocol);
      await page.getByLabel("接口基础地址").fill("https://ai.example.com/v1");
      await page.getByLabel("模型名称").fill("test-model");
      if (protocol === "chat") await page.getByLabel("API 密钥").fill("browser-test-key");
      await page.getByRole("button", { name: "保存 AI 连接", exact: true }).click();
      await page.getByRole("status").filter({ hasText: "AI 连接已保存并生效。" }).waitFor();
      const saved = JSON.parse(calls.filter((c) => c.path === "/api/ai-settings" && c.method === "POST").at(-1).body);
      assert.equal(saved.protocol, protocol);
      assert.equal(saved.api_key, protocol === "chat" ? "browser-test-key" : "");
      assert.equal(await page.getByLabel("API 密钥").inputValue(), "");
      assert.equal(aiConnection.has_key, true);
    }
    await page.reload();
    assert.equal(await page.getByLabel("接口协议").inputValue(), "messages");
    assert.equal(await page.getByLabel("模型名称").inputValue(), "test-model");
    await page.getByLabel("清除已保存密钥").check();
    assert.equal(await page.getByLabel("API 密钥").isDisabled(), true);
    await page.getByRole("button", { name: "保存 AI 连接", exact: true }).click();
    await page.getByRole("status").filter({ hasText: "AI 连接已保存并生效。" }).waitFor();
    assert.equal(aiConnection.has_key, false);
    await page.getByLabel("配置项名称").fill("manager.message_retention_days");
    await page.getByLabel("配置值", { exact: true }).fill("30");
    await page.getByRole("button", { name: "保存设置", exact: true }).click();
    await page
      .getByRole("status")
      .filter({ hasText: "设置已保存，重启后生效。" })
      .first()
      .waitFor();
    await page.getByRole("button", { name: "恢复默认", exact: true }).click();
    await page
      .getByRole("dialog", { name: "确认操作" })
      .getByRole("button", { name: "取消", exact: true })
      .click();
    await page.goto(`${base}/#overview`);
    await page.getByRole("heading", { name: "管理概览" }).waitFor();
    for (const toast of await page
      .getByRole("button", { name: "关闭提示" })
      .all())
      await toast.click();
    if (process.env.ADMIN_SCREENSHOTS) {
      await mkdir(process.env.ADMIN_SCREENSHOTS, { recursive: true });
      await page.screenshot({
        path: path.join(process.env.ADMIN_SCREENSHOTS, "admin-desktop.png"),
        fullPage: true,
      });
    }
    await page.getByRole("button", { name: "切换到深色主题" }).click();
    assert.equal(await page.locator("html").getAttribute("data-theme"), "dark");
    await page.reload();
    await page.getByRole("heading", { name: "管理概览" }).waitFor();
    assert.equal(await page.locator("html").getAttribute("data-theme"), "dark");
    await checkContrast();
    assert.ok(
      await page
        .locator(".btn")
        .first()
        .evaluate(
          (button) =>
            parseFloat(getComputedStyle(button).transitionDuration) <= 0.15,
        ),
    );
    if (process.env.ADMIN_SCREENSHOTS)
      await page.screenshot({
        path: path.join(process.env.ADMIN_SCREENSHOTS, "admin-dark.png"),
        fullPage: true,
      });
    await page.setViewportSize({ width: 375, height: 900 });
    await page.evaluate(() => document.fonts.ready);
    await page.waitForFunction(
      () => document.documentElement.scrollWidth <= innerWidth,
    );
    if (process.env.ADMIN_SCREENSHOTS)
      await page.screenshot({
        path: path.join(process.env.ADMIN_SCREENSHOTS, "admin-mobile.png"),
        fullPage: false,
      });
    await page.setViewportSize({ width: 1280, height: 800 });
    await page.goto(`${base}/#codex`);
    await page.getByRole("heading", { name: "授权通知用户" }).waitFor();
    const checkNotificationLayout = async () => page.waitForFunction(() =>
      [...document.querySelectorAll("main pre, main .input")]
        .filter((element) => element.getClientRects().length)
        .every((element) => {
          const rect = element.getBoundingClientRect();
          return rect.left >= 0 && rect.right <= innerWidth;
        })
    );
    await checkNotificationLayout();
    await page.getByLabel("授权 QQ 号").fill("3001");
    await page.getByRole("checkbox", { name: /2101/ }).check();
    await page.getByRole("button", { name: "保存授权" }).click();
    await page.getByText("3001 · 群 2101 · 尚未生成 Token").waitFor();
    await page.getByRole("button", { name: "设置我的投递群" }).click();
    assert.equal(await page.getByLabel("授权 QQ 号").inputValue(), "2000");
    assert.equal(await page.getByRole("checkbox", { name: /2101/ }).isChecked(), false);
    await page.getByRole("checkbox", { name: /2102/ }).check();
    await page.getByRole("button", { name: "保存授权" }).click();
    await page.getByText("2000（我） · 群 2102 · 尚未生成 Token").waitFor();
    await page.getByRole("button", { name: "生成个人 Token" }).click();
    await page.getByLabel("本次生成的 Token").waitFor();
    assert.equal(await page.getByLabel("本次生成的 Token").inputValue(), "p".repeat(43));
    await page.getByRole("button", { name: "重置个人 Token" }).click();
    await page.getByRole("dialog").getByRole("button", { name: "取消", exact: true }).click();
    await page.getByRole("button", { name: "重置个人 Token" }).click();
    await page.getByRole("dialog").getByRole("button", { name: "确认继续" }).click();
    await page.getByLabel("本次生成的 Token").waitFor();
    await page.getByRole("button", { name: "设置我的投递群" }).click();
    assert.equal(await page.getByRole("checkbox", { name: /2101/ }).isChecked(), false);
    assert.equal(await page.getByRole("checkbox", { name: /2102/ }).isChecked(), true);
    await page.getByRole("checkbox", { name: /2102/ }).uncheck();
    await page.getByRole("checkbox", { name: /2101/ }).check();
    await page.getByRole("button", { name: "保存授权" }).click();
    await page.getByText("2000（我） · 群 2101 · 已生成 Token").waitFor();
    await page.getByRole("button", { name: "撤销", exact: true }).click();
    await page.getByRole("dialog").getByRole("button", { name: "确认继续" }).click();
    await page.getByText("3001 · 群 2101 · 尚未生成 Token").waitFor({ state: "hidden" });
    await page.evaluate(() => window.scrollTo(0, 0));
    if (process.env.ADMIN_SCREENSHOTS) await page.screenshot({
      path: path.join(process.env.ADMIN_SCREENSHOTS, "codex-owner.png"), fullPage: true,
    });
    await page.getByRole("button", { name: "移除", exact: true }).click();
    await page.getByRole("dialog").getByRole("button", { name: "确认继续" }).click();
    await page.getByLabel("本次生成的 Token").waitFor({ state: "hidden" });
    assert.equal(await page.getByRole("button", { name: "设置我的投递群" }).count(), 1);
    role = "member";
    const memberCalls = calls.length;
    for (const blockedView of ["groups", "commands", "qa"]) {
      await page.goto(`${base}/#${blockedView}`);
      await page.reload();
      await page.getByRole("heading", { name: "个人 Access Token" }).waitFor();
      assert.equal(new URL(page.url()).hash, "#codex");
    }
    for (const name of ["群聊管理", "问答管理", "高级命令", "授权通知用户"]) {
      assert.equal(await page.getByRole("link", { name, exact: true }).count(), 0);
    }
    assert.equal(await page.getByRole("heading", { name: "授权通知用户" }).count(), 0);
    assert.equal(calls.slice(memberCalls).filter((call) => ["/api/control-state", "/api/qa"].includes(call.path)).length, 0);
    assert.equal(await page.getByRole("checkbox", { name: "本轮处理结束", exact: true }).isChecked(), false);
    assert.equal(await page.getByRole("checkbox", { name: "本轮处理报错", exact: true }).isChecked(), true);
    await page.getByRole("checkbox", { name: "本轮处理报错", exact: true }).uncheck();
    await page.getByRole("checkbox", { name: "本轮处理结束", exact: true }).check();
    assert.equal(await page.getByLabel("消息显示方式").inputValue(), "image");
    await page.getByLabel("消息显示方式").selectOption("text");
    await page.getByLabel("消息显示方式").selectOption("auto");
    assert.equal(await page.getByLabel("通知范围").inputValue(), "all");
    await page.getByLabel("通知范围").selectOption("none");
    assert.equal(await page.getByLabel("完成通知的耗时下限（分钟）").count(), 0);
    await page.getByLabel("通知范围").selectOption("duration");
    await page.getByLabel("完成通知的耗时下限（分钟）").fill("7");
    await page.getByRole("checkbox", { name: "接收本轮处理报错", exact: true }).uncheck();
    await page.getByRole("checkbox", { name: "接收本轮意外中断", exact: true }).uncheck();
    await page.getByRole("button", { name: "保存个人通知设置" }).click();
    await page.getByText("个人通知设置已保存。", { exact: true }).waitFor();
    assert.deepEqual(notificationPreferences.member.mention_events, [
      "agent-turn-interrupted", "agent-approval-required", "agent-turn-complete",
    ]);
    assert.equal(notificationPreferences.member.completion_mode, "duration");
    assert.equal(notificationPreferences.member.min_duration_minutes, 7);
    assert.equal(notificationPreferences.member.message_mode, "auto");
    assert.deepEqual(notificationPreferences.member.notify_events, ["agent-approval-required"]);
    assert.equal(notificationPreferences.owner, undefined);
    await page.reload();
    await page.getByRole("heading", { name: "个人通知设置" }).waitFor();
    assert.equal(await page.getByRole("checkbox", { name: "本轮处理报错", exact: true }).isChecked(), false);
    assert.equal(await page.getByRole("checkbox", { name: "本轮处理结束", exact: true }).isChecked(), true);
    assert.equal(await page.getByLabel("消息显示方式").inputValue(), "auto");
    assert.equal(await page.getByLabel("通知范围").inputValue(), "duration");
    assert.equal(await page.getByLabel("完成通知的耗时下限（分钟）").inputValue(), "7");
    assert.equal(await page.getByRole("checkbox", { name: "接收本轮处理报错", exact: true }).isChecked(), false);
    assert.equal(await page.getByRole("checkbox", { name: "接收等待操作授权", exact: true }).isChecked(), true);
    await page.getByRole("button", { name: "生成个人 Token" }).click();
    const configurationDownload = page.waitForEvent("download");
    await page.getByRole("button", { name: "下载通知配置" }).click();
    assert.equal((await configurationDownload).suggestedFilename(), "qqbot-notify.json");
    for (const width of [375, 768]) {
      await page.setViewportSize({ width, height: 900 });
      await checkNotificationLayout();
    }
    await page.evaluate(() => window.scrollTo(0, 0));
    if (process.env.ADMIN_SCREENSHOTS) await page.screenshot({
      path: path.join(process.env.ADMIN_SCREENSHOTS, "codex-member.png"), fullPage: true,
    });
    expired = true;
    await page.reload();
    await page.getByRole("heading", { name: "主人登录" }).waitFor();
    assert.equal(
      await page.getByRole("link", { name: "群聊管理", exact: true }).count(),
      0,
    );
    await page.getByLabel("主人访问密钥").fill("invalid-token");
    await page.getByRole("button", { name: "登录后台" }).click();
    await page.getByRole("alert").filter({ hasText: "主人访问密钥无效或未配置。" }).waitFor();
    assert.equal(await page.getByLabel("主人访问密钥").inputValue(), "invalid-token");
    for (const width of [375, 1440]) {
      await page.setViewportSize({ width, height: 900 });
      for (const theme of ["light", "dark"]) {
        await page.evaluate((value) => document.documentElement.dataset.theme = value, theme);
        await page.waitForFunction(() => document.documentElement.scrollWidth <= innerWidth);
        if (process.env.ADMIN_SCREENSHOTS) await page.screenshot({
          path: path.join(process.env.ADMIN_SCREENSHOTS, `owner-login-${theme}-${width}.png`), fullPage: true,
        });
      }
    }
    await page.evaluate(() => location.hash = "overview");
    await page.getByLabel("主人访问密钥").fill("owner-browser-test-token");
    await page.getByLabel("主人访问密钥").press("Enter");
    await page.getByRole("heading", { name: "管理概览" }).waitFor();
    assert.equal(await page.getByLabel("主人访问密钥").count(), 0);
    failMutation = true;
    await page.getByRole("button", { name: "关闭所有发言", exact: true }).click();
    await page.getByText("保存发言开关失败，请重试。", { exact: true }).waitFor();
    assert.equal(owner.message_sending_enabled, true);
    failMutation = false;
    await page.getByRole("button", { name: "关闭所有发言", exact: true }).click();
    await page.getByRole("heading", { name: "所有发言已关闭", exact: true }).waitFor();
    await page.reload();
    await page.getByRole("heading", { name: "所有发言已关闭", exact: true }).waitFor();
    for (const width of [375, 1440]) {
      await page.setViewportSize({ width, height: 900 });
      await page.waitForFunction(() => document.documentElement.scrollWidth <= innerWidth);
      if (process.env.ADMIN_SCREENSHOTS) await page.screenshot({
        path: path.join(process.env.ADMIN_SCREENSHOTS, `message-sending-closed-${width}.png`), fullPage: true,
      });
    }
    await page.getByRole("button", { name: "开启所有发言", exact: true }).click();
    await page.getByRole("heading", { name: "消息发送已开启", exact: true }).waitFor();
    assert.equal(await page.evaluate(() => Object.values(localStorage).some((value) => value.includes("owner-browser-test-token"))), false);
    const docs = await browser.newPage({
      viewport: { width: 375, height: 900 },
    });
    docs.on("pageerror", (error) => errors.push(error.message));
    await docs.goto(`${base}/docs`);
    assert.ok((await docs.locator(".command").count()) > 0);
    await docs.locator("#search").fill("no-such-command");
    assert.equal(await docs.locator(".command:visible").count(), 0);
    assert.ok(await docs.locator("#empty").isVisible());
    await docs.close();
    assert.deepEqual(errors, []);
    console.log(
      "Browser checks passed: unified selected-group batch operations, management/plugin/MAA toggles, multi-group moves, super-admin batch permissions, corrected modal footer layout, group-scoped super-admin views, capacity query, 300-member distribution, primary scope default, full/empty capacity states and retry, owner-only primary selection with confirmation and persistence, owner-only grouping, group moves and reload persistence, super-admin multi-group assignment and clearing, grouping errors and retry, scoped plugin enable/disable with cancel and saved-reload failure retry, grouped navigation, mobile menu keyboard dismissal and focus return, short viewport navigation, skip link without route changes, 200% text, long group names, deferred page chunks, lazy loading fallback, cached navigation and scopes, manual query refresh, responsive layout, plugin column alignment and group labels, plugin disable and cache cleanup with cancel, retry and keyboard focus, login, role visibility, preview, groups, member validation, settings, image selection cancellation, Q&A dismissal protection, image ordering, confirmation, theme, Codex user authorization, personal tokens, notification-only access, configuration download, expired sessions, owner direct login with keyboard and retry, global sending toggle and refresh persistence.",
    );
  } catch (error) {
    if (page && !page.isClosed()) {
      console.log("Layout overflow:", await page.evaluate(() => ({
        viewport: innerWidth, scrollWidth: document.documentElement.scrollWidth,
        elements: [...document.querySelectorAll("body *")].filter((el) => {
          const box = el.getBoundingClientRect();
          return box.width && (box.right > innerWidth + 1 || box.left < -1);
        }).slice(0, 15).map((el) => ({ tag: el.tagName, class: String(el.className), text: el.textContent.slice(0, 50), width: el.getBoundingClientRect().width })),
      })));
      console.log(
        "Open dialogs:",
        await page.getByRole("dialog").allTextContents(),
      );
      await page.screenshot({
        path: "/tmp/qqbot-admin-failure.png",
        fullPage: true,
      });
    }
    throw error;
  } finally {
    await browser?.close();
    if (server) {
      server.kill("SIGTERM");
      await new Promise((resolve) => {
        if (server.exitCode !== null) resolve();
        else server.once("exit", resolve);
      });
    }
  }
}
main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
