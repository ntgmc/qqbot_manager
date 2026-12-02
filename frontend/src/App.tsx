import { lazy, Suspense, useCallback, useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, post } from "./api";
import { apiQuery } from "./queries";
import {
  groupLabel,
  managedGroups,
  resultText,
  roleLabels,
  viewAllowed,
  viewLabels,
} from "./commands";
import {
  Badge,
  Button,
  Empty,
  Field,
  Icon,
  Loading,
  Modal,
  SectionHead,
} from "./components";
import type {
  Confirm,
  ControlResult,
  ControlState,
  Execute,
  Notify,
  PageProps,
  Plugin,
  Preview,
  State,
  View,
} from "./types";

const Groups = lazy(() =>
  import("./pages/Groups").then((m) => ({ default: m.Groups })),
);
const ManagementGroups = lazy(() =>
  import("./pages/ManagementGroups").then((m) => ({ default: m.ManagementGroups })),
);
const Qa = lazy(() => import("./pages/Qa").then((m) => ({ default: m.Qa })));
const Commands = lazy(() =>
  import("./pages/Commands").then((m) => ({ default: m.Commands })),
);
const CommandSearch = lazy(() =>
  import("./pages/Commands").then((m) => ({ default: m.CommandSearch })),
);
const Settings = lazy(() =>
  import("./pages/Settings").then((m) => ({ default: m.Settings })),
);
const Requests = lazy(() =>
  import("./pages/Requests").then((m) => ({ default: m.Requests })),
);
const CodexNotify = lazy(() =>
  import("./pages/CodexNotify").then((m) => ({ default: m.CodexNotify })),
);

const navigation: { label: string; views: View[] }[] = [
  { label: "工作台", views: ["overview", "groups", "qa", "requests"] },
  { label: "工具与集成", views: ["plugins", "commands", "codex"] },
  { label: "系统管理", views: ["grouping", "settings", "permissions"] },
];
const views = Object.keys(viewLabels) as View[];
const currentView = (): View =>
  views.includes(location.hash.slice(1) as View)
    ? (location.hash.slice(1) as View)
    : "overview";

export function App({ initialError = "" }: { initialError?: string }) {
  const queryClient = useQueryClient();
  const [preview, setPreview] = useState<Preview>(null);
  const [view, setView] = useState<View>(currentView);
  const [sessionError, setSessionError] = useState(initialError);
  const stateQuery = useQuery(apiQuery<State>("/api/state", preview));
  const error = sessionError || stateQuery.error?.message || "";
  const state = sessionError || (stateQuery.error instanceof ApiError && stateQuery.error.status === 401)
    ? undefined : stateQuery.data;
  const [qaVisited, setQaVisited] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [theme, setTheme] = useState(
    document.documentElement.dataset.theme || "light",
  );
  const [menu, setMenu] = useState(false);
  const [search, setSearch] = useState(false);
  const [selection, setSelection] = useState<{
    target: import("./types").Module;
    index: number;
  } | null>(null);
  const [confirmation, setConfirmation] = useState("");
  const confirmResolve = useRef<((value: boolean) => void) | null>(null);
  const [toasts, setToasts] = useState<
    { id: number; message: string; kind: string }[]
  >([]);
  const toastId = useRef(0);
  const toastTimers = useRef<ReturnType<typeof setTimeout>[]>([]);
  const previewRef = useRef(preview);
  const controlQuery = useQuery({
    ...apiQuery<ControlState>("/api/control-state?section=commands", preview),
    enabled: !!state?.capabilities.group_management && (view === "commands" || search),
  });
  const control = controlQuery.data || null;
  const changePreview = (next: Preview) => {
    void queryClient.cancelQueries({ queryKey: ["api", preview] });
    previewRef.current = next;
    setSessionError("");
    setSelection(null);
    setSearch(false);
    setQaVisited(false);
    setPreview(next);
  };

  const notify: Notify = useCallback((message, kind = "error") => {
    const id = ++toastId.current;
    setToasts((items) => [...items.slice(-3), { id, message, kind }]);
    const timer = setTimeout(
      () => {
        setToasts((items) => items.filter((item) => item.id !== id));
        toastTimers.current = toastTimers.current.filter(
          (item) => item !== timer,
        );
      },
      kind === "error" ? 7000 : 4000,
    );
    toastTimers.current.push(timer);
  }, []);
  useEffect(
    () => () => {
      toastTimers.current.forEach(clearTimeout);
      confirmResolve.current?.(false);
    },
    [],
  );

  const confirm: Confirm = useCallback(
    (message) =>
      new Promise((resolve) => {
        confirmResolve.current?.(false);
        confirmResolve.current = resolve;
        setConfirmation(message);
      }),
    [],
  );
  const settleConfirm = (value: boolean) => {
    confirmResolve.current?.(value);
    confirmResolve.current = null;
    setConfirmation("");
  };

  const refresh = useCallback(async () => {
    await queryClient.invalidateQueries(
      { queryKey: ["api", preview] },
      { throwOnError: true },
    );
  }, [queryClient, preview]);
  const loadControl = useCallback(
    async (force = false) => {
      const options = apiQuery<ControlState>("/api/control-state?section=commands", preview);
      if (force) await queryClient.invalidateQueries({
        queryKey: options.queryKey, exact: true, refetchType: "none",
      });
      return queryClient.fetchQuery(options);
    },
    [queryClient, preview],
  );

  useEffect(() => {
    if (view === "qa" && state?.capabilities.group_management) setQaVisited(true);
  }, [view, state]);
  useEffect(() => {
    const change = () => {
      if (new URLSearchParams(location.hash.slice(1)).has("token")) {
        location.reload();
        return;
      }
      setView(currentView());
      setMenu(false);
    };
    window.addEventListener("hashchange", change);
    return () => window.removeEventListener("hashchange", change);
  }, []);
  useEffect(() => {
    if (state && !viewAllowed(view, state.capabilities))
      location.hash = state.capabilities.group_management ? "overview" : "codex";
  }, [state, view]);

  const openSearch = useCallback(async () => {
    try {
      await loadControl();
      if (previewRef.current === preview) setSearch(true);
    } catch (e) {
      notify((e as Error).message);
    }
  }, [loadControl, notify, preview]);
  useEffect(() => {
    const shortcut = (e: KeyboardEvent) => {
      if (
        (e.ctrlKey || e.metaKey) &&
        e.key.toLowerCase() === "k" &&
        state?.capabilities.group_management
      ) {
        e.preventDefault();
        void openSearch();
      }
    };
    window.addEventListener("keydown", shortcut);
    return () => window.removeEventListener("keydown", shortcut);
  }, [state, openSearch]);
  useEffect(() => {
    if (controlQuery.error && view === "commands") notify(controlQuery.error.message);
  }, [controlQuery.error, view, notify]);

  const execute: Execute = async (
    target,
    command,
    groupId = null,
    confirmMessage = "",
  ) => {
    if (preview) {
      notify("当前正在预览权限，只能查看。", "info");
      return null;
    }
    if (confirmMessage && !(await confirm(confirmMessage))) return null;
    try {
      let data = await post<ControlResult>(
        "/api/control-command",
        {
          target,
          command,
          group_id: groupId,
          confirmed: true,
        },
        null,
        target === "manager_suite" && command.trim() === "更新插件"
          ? 18 * 60_000
          : undefined,
      );
      if (data.confirmation_required) {
        const accepted = await confirm(
          `${resultText(data.result)}\n\n确认继续执行？`,
        );
        const final = await post<ControlResult>("/api/control-confirm", {
          target: data.confirmation_target,
          confirmed: accepted,
        });
        if (!accepted) {
          notify("已取消操作。", "info");
          return null;
        }
        data = final;
      }
      notify("操作已完成。", "success");
      try {
        await refresh();
      } catch (e) {
        notify(`操作已生效，但未能刷新页面状态：${(e as Error).message}`);
      }
      return data;
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) {
        setSessionError(e.message);
        queryClient.clear();
      }
      notify((e as Error).message);
      return null;
    }
  };
  const refreshCurrent = async () => {
    setRefreshing(true);
    try {
      await refresh();
    } catch (e) {
      notify((e as Error).message);
    } finally {
      setRefreshing(false);
    }
  };
  const toggleTheme = () => {
    const next = theme === "light" ? "dark" : "light";
    setTheme(next);
    document.documentElement.dataset.theme = next;
    try {
      localStorage.setItem("qqbot-admin-theme", next);
    } catch {
      /* Storage is optional. */
    }
  };
  const logout = async () => {
    if (!(await confirm("确认退出登录？之后可使用主人访问密钥或新的后台链接登录。"))) return;
    try {
      await post("/api/logout", {}, preview);
      location.reload();
    } catch (e) {
      notify((e as Error).message);
    }
  };
  const nav = (
    <nav className="app-nav" aria-label="后台功能导航">
      {navigation.map((section) => {
        const visible = section.views.filter((v) => state && viewAllowed(v, state.capabilities));
        return visible.length ? (
          <div className="nav-group" key={section.label}>
            <p className="nav-group-label">{section.label}</p>
            {visible.map((v) => (
              <a
                key={v}
                className="nav-link"
                href={`#${v}`}
                aria-current={view === v ? "page" : undefined}
                onClick={() => setMenu(false)}
              >
                <Icon name={v} />
                {viewLabels[v]}
                {v === "groups" && (
                  <span className="nav-count">{state?.groups.filter((g) => g.joined).length}</span>
                )}
              </a>
            ))}
          </div>
        ) : null;
      })}
    </nav>
  );
  const brand = (
    <a className="brand" href={state?.capabilities.group_management === false ? "#codex" : "#overview"} aria-label="QQ Bot 管理控制台首页">
      <span className="brand-mark"><Icon name="bot" /></span>
      <span>QQ Bot<span className="brand-caption">Manager</span></span>
    </a>
  );
  const props = state && { state, preview, notify, confirm, refresh };

  return (
    <>
      <a
        href="#main"
        onClick={(e) => {
          e.preventDefault();
          document.getElementById("main")?.focus();
        }}
        className="skip-link sr-only focus:not-sr-only focus:fixed focus:left-4 focus:top-4 focus:bg-surface focus:p-3"
      >
        跳到主要内容
      </a>
      <aside className="desktop-nav" aria-label="控制台侧栏">
        <div className="sidebar-brand">{brand}</div>
        <div className="sidebar-scroll">{nav}</div>
        <div className="sidebar-footer">
          <a className="nav-link" href="/docs"><Icon name="qa" />使用文档<Icon name="external" className="ml-auto size-4" /></a>
          {state && <div className="sidebar-account">
            <span className="account-avatar"><Icon name="permissions" /></span>
            <div><strong>{roleLabels[state.actor_role]}</strong><span className="font-mono">{state.actor_id}</span></div>
            <Button variant="ghost" aria-label="退出登录" onClick={logout}><Icon name="exit" /></Button>
          </div>}
        </div>
      </aside>
      <header className="app-header">
        <div className="app-header-inner">
          <div className="flex min-w-0 items-center gap-1 sm:gap-3">
            <Button
              variant="ghost"
              className="menu-trigger px-2"
              aria-label="打开导航"
              aria-haspopup="dialog"
              onClick={() => setMenu(true)}
            >
              <Icon name="menu" />
            </Button>
            <div className="header-brand">{brand}</div>
            <div className="header-location" aria-hidden="true">
              <span>管理控制台</span><span className="text-muted">/</span>
              <span>{viewLabels[view]}</span>
            </div>
          </div>
          <div className="header-actions">
            <Button
              variant="ghost"
              className="header-search"
              aria-label="搜索命令"
              disabled={!state?.capabilities.group_management}
              onClick={openSearch}
            >
              <Icon name="search" />
              <span>搜索命令</span>
              <kbd>Ctrl K</kbd>
            </Button>
            <Button
              variant="ghost"
              aria-label={
                theme === "light" ? "切换到深色主题" : "切换到浅色主题"
              }
              onClick={toggleTheme}
            >
              <Icon name={theme === "light" ? "moon" : "sun"} />
            </Button>
            <Button
              variant="ghost"
              aria-label="刷新当前页面"
              busy={refreshing}
              disabled={!state}
              onClick={refreshCurrent}
            >
              <Icon name="refresh" />
            </Button>

          </div>
        </div>
      </header>
      <div className="app-workspace">
        <main id="main" className="app-main" tabIndex={-1}>
          {preview && (
            <div
              className="preview-banner"
              role="status"
            >
              <span>
                正在预览：{roleLabels[preview.role]}
                {preview.groupId ? ` · 群 ${preview.groupId}` : ""}{" "}
                <Badge tone="accent">只读</Badge>
              </span>
              <Button
                onClick={() => {
                  changePreview(null);
                  location.hash = "permissions";
                }}
              >
                退出预览
              </Button>
            </div>
          )}
          {!state ? (
            error ? (
              <OwnerLogin error={error} onLogin={async () => {
                setSessionError("");
                await queryClient.resetQueries({ queryKey: ["api"] });
              }} />
            ) : (
              <Loading text="正在确认权限并加载控制台…" />
            )
          ) : (
            props && (
              <>
                <div className="page-heading">
                  <span className="page-icon" aria-hidden="true"><Icon name={view} /></span>
                  <div>
                    <h1>
                      {view === "overview" ? "管理概览" : viewLabels[view]}
                    </h1>
                    <p>
                      {view === "overview"
                        ? "查看 Bot 状态，管理群聊和日常事务。"
                        : descriptions[view]}
                    </p>
                  </div>
                  <div className="page-status">
                    <Badge tone={state.bot_online ? "success" : "warning"}>
                      <span className="status-dot" />
                      {state.bot_online ? "Bot 在线" : "Bot 离线"}
                    </Badge>
                    <span className="font-mono text-xs text-muted">{state.bot_id}</span>
                  </div>
                </div>
                <MessageSendingControl {...props} />
                <Suspense
                  key={JSON.stringify(preview)}
                  fallback={<Loading text="正在加载页面…" />}
                >
                  {view === "overview" && state.capabilities.group_management && <Overview state={state} />}
                  {view === "groups" && state.capabilities.group_management && (
                    <Groups {...props} execute={execute} />
                  )}
                  {view === "grouping" && state.capabilities.configure_groups && (
                    <ManagementGroups {...props} />
                  )}
                  {state.capabilities.group_management && (view === "qa" || qaVisited) && (
                    <div hidden={view !== "qa"}>
                      <Suspense fallback={<Loading text="正在加载问答页面…" />}>
                        <Qa {...props} active={view === "qa"} />
                      </Suspense>
                    </div>
                  )}
                  {view === "codex" && state.capabilities.codex_notify && (
                    <CodexNotify {...props} />
                  )}
                  {view === "plugins" && state.capabilities.plugin_overview && (
                    <Plugins {...props} />
                  )}
                  {view === "commands" && state.capabilities.group_management && (
                    <Commands
                      {...props}
                      control={control}
                      loadControl={loadControl}
                      execute={execute}
                      selection={selection}
                    />
                  )}
                  {view === "settings" && state.capabilities.runtime_config && (
                    <Settings {...props} />
                  )}
                  {view === "requests" && state.capabilities.request_manager && (
                    <Requests {...props} />
                  )}
                  {view === "permissions" &&
                    state.capabilities.permission_preview && (
                      <PermissionPreview state={state} change={changePreview} />
                    )}
                </Suspense>
              </>
            )
          )}
        </main>
      </div>
      {menu && (
        <Modal title="后台菜单" className="navigation-modal" onClose={() => setMenu(false)}>
          <div className="modal-body">
            {nav}
            <a className="nav-link" href="/docs">
              <Icon name="qa" />
              使用文档<span className="ml-auto">↗</span>
            </a>
            {state && (
              <p className="text-sm text-muted">
                {roleLabels[state.actor_role]} · {state.actor_id}
              </p>
            )}
            <Button variant="ghost" onClick={logout}>
              <Icon name="exit" />
              退出登录
            </Button>
          </div>
        </Modal>
      )}
      {search && control && (
        <Suspense fallback={
          <Modal title="搜索管理命令" onClose={() => setSearch(false)}>
            <Loading text="正在加载命令搜索…" />
          </Modal>
        }>
          <CommandSearch
            control={control}
            close={() => setSearch(false)}
            select={(target, index) => {
              setSelection({ target, index });
              location.hash = "commands";
              setSearch(false);
            }}
          />
        </Suspense>
      )}
      {confirmation && (
        <Modal title="确认操作" onClose={() => settleConfirm(false)}>
          <p className="modal-body whitespace-pre-wrap">{confirmation}</p>
          <div className="modal-actions">
            <Button autoFocus onClick={() => settleConfirm(false)}>
              取消
            </Button>
            <Button variant="primary" onClick={() => settleConfirm(true)}>
              确认继续
            </Button>
          </div>
        </Modal>
      )}
      <div className="toast-stack" aria-live="polite">
        {toasts.map((t) => (
          <div
            key={t.id}
            role={t.kind === "error" ? "alert" : "status"}
            className="panel flex max-w-sm items-start gap-3 p-4"
          >
            <span
              className={`mt-1 size-2 shrink-0 rounded-full ${t.kind === "error" ? "bg-[var(--danger)]" : "bg-[var(--success)]"}`}
            />
            <p className="text-sm">{t.message}</p>
            <button
              className="btn btn-ghost -my-2 -mr-2 p-2 text-muted"
              aria-label="关闭提示"
              onClick={() =>
                setToasts((items) => items.filter((item) => item.id !== t.id))
              }
            >
              <Icon name="close" className="size-4" />
            </button>
          </div>
        ))}
      </div>
    </>
  );
}

function OwnerLogin({ error, onLogin }: { error: string; onLogin: () => Promise<void> }) {
  const [token, setToken] = useState("");
  const [busy, setBusy] = useState(false);
  const [loginError, setLoginError] = useState("");
  return (
    <section className="panel mx-auto w-full max-w-lg p-6 sm:p-8" aria-labelledby="login-title">
      <h1 id="login-title" className="text-xl font-semibold">主人登录</h1>
      <p className="mt-2 text-sm text-muted">使用主人访问密钥直接登录，无需接收 QQ 消息。</p>
      <form className="mt-6 grid gap-4" onSubmit={async (e) => {
        e.preventDefault();
        setBusy(true);
        setLoginError("");
        try {
          await post("/api/session", { owner_token: token });
          setToken("");
          await onLogin();
        } catch (e) {
          setLoginError((e as Error).message);
        } finally {
          setBusy(false);
        }
      }}>
        <Field label="主人访问密钥">
          <input className="input" type="password" autoComplete="current-password" required
            value={token} onChange={(e) => setToken(e.target.value)} disabled={busy} />
        </Field>
        <p className="text-sm text-muted" role={loginError ? "alert" : "status"}>{loginError || error}</p>
        <Button type="submit" variant="primary" busy={busy}>登录后台</Button>
      </form>
      <p className="mt-6 text-sm text-muted">也可向 Bot 发送「管理后台」，使用一次性链接登录。</p>
      <a className="text-link mt-3 underline" href="/docs">查看使用文档</a>
    </section>
  );
}

function MessageSendingControl({ state, preview, notify, refresh }: PageProps) {
  const [busy, setBusy] = useState(false);
  const enabled = state.message_sending_enabled;
  if (state.actor_role !== "owner" && enabled) return null;
  return (
    <section className="panel mb-6 flex flex-wrap items-center justify-between gap-4 p-5" aria-label="全局发言控制">
      <div className="min-w-0">
        <h2 className="font-semibold">{enabled ? "消息发送已开启" : "所有发言已关闭"}</h2>
        <p className="mt-1 text-sm text-muted">{enabled
          ? "可一键停止全部群聊、私聊、通知和文件发送。"
          : "继续接收消息和执行管理操作；关闭状态在重启后保留。"}</p>
      </div>
      {state.actor_role === "owner" && <Button busy={busy} disabled={!!preview}
        onClick={async () => {
          setBusy(true);
          try {
            await post("/api/message-sending", { enabled: !enabled }, preview);
            notify(enabled ? "已关闭所有发言。" : "已开启所有发言。", "success");
            try { await refresh(); } catch (e) {
              notify(`开关已保存，但刷新失败：${(e as Error).message}`);
            }
          } catch (e) {
            notify((e as Error).message);
          } finally {
            setBusy(false);
          }
        }}>{enabled ? "关闭所有发言" : "开启所有发言"}</Button>}
    </section>
  );
}

const descriptions: Partial<Record<View, string>> = {
  groups: "管理群聊和成员，调整各群的插件开关。",
  grouping: "批量管理群聊、插件和超管分组权限。",
  qa: "编辑群聊和管理分组的问答规则，设置回复内容和触发权限。",
  plugins: "查看插件状态，一键停用并清理缓存。",
  commands: "按模块查找命令，查询状态或执行高级管理操作。",
  settings: "查看和修改运行参数，确认配置是否生效。",
  permissions: "查看不同管理角色能看到的群聊和功能。",
  requests: "设置好友请求和入群邀请规则，处理待审请求。",
  codex: "领取个人 Access Token，设置通知与投递群。",
};
function Overview({ state }: { state: State }) {
  const groups = state.groups.filter((g) => g.joined);
  return (
    <div>
      <section className="overview-summary" aria-label="群管理运行概况">
        <dl className="metric-card">
          <dt><span>已启用群管理</span><Icon name="permissions" /></dt>
          <dd>{managedGroups(groups).length.toLocaleString()}<span>个群聊</span></dd>
          <dd className="metric-caption">当前可见、已加入的群聊</dd>
        </dl>
        <dl className="metric-card">
          <dt><span>已加入群聊</span><Icon name="groups" /></dt>
          <dd>{groups.length.toLocaleString()}<span>个群聊</span></dd>
          <dd className="metric-caption">Bot 已加入的可见群聊</dd>
        </dl>
        <dl className="metric-card">
          <dt><span>{state.capabilities.plugin_overview ? "已加载插件" : "当前角色"}</span><Icon name={state.capabilities.plugin_overview ? "plugins" : "permissions"} /></dt>
          <dd>{state.capabilities.plugin_overview
            ? <>{state.plugins.filter((p) => p.loaded).length}<span>/ {state.plugins.length}</span></>
            : <span className="metric-role">{roleLabels[state.actor_role]}</span>}</dd>
          <dd className="metric-caption">{state.capabilities.plugin_overview ? "公共核心与业务插件" : "按当前账号权限展示功能"}</dd>
        </dl>
      </section>
      <div className="overview-body">
        <section className="panel overview-groups overflow-hidden">
          <SectionHead title="群聊概况">
            <a className="text-link" href="#groups">
              查看全部
              <Icon name="arrow" className="size-4" />
            </a>
          </SectionHead>
          {groups.length ? (
            <div className="overflow-x-auto">
              <table className="data-table mobile-table overview-table">
                <thead>
                  <tr>
                    <th>群聊</th>
                    <th>成员</th>
                    <th>管理状态</th>
                    <th>你的角色</th>
                  </tr>
                </thead>
                <tbody>
                  {groups.slice(0, 5).map((g) => (
                    <tr key={g.id}>
                      <td>
                        <div className="font-medium">
                          {g.name || g.alias || "未命名群"}
                        </div>
                        <div className="font-mono text-xs text-muted">
                          {g.id}
                        </div>
                      </td>
                      <td data-label="成员">
                        {g.member_count.toLocaleString()}
                      </td>
                      <td>
                        <Badge tone={g.managed ? "success" : "neutral"}>
                          {g.management_group
                            ? "管理群"
                            : g.managed
                              ? "已启用"
                              : "未启用"}
                        </Badge>
                      </td>
                      <td
                        data-label="你的角色"
                        className="whitespace-nowrap text-muted"
                      >
                        {roleLabels[g.actor_role]}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <Empty title="暂无可见群聊" />
          )}
        </section>
        <section className="panel overview-actions">
          <SectionHead title="常用操作" />
          <div className="action-list">
            {(
              [
                ["groups", "管理群聊", "成员操作、群配置与插件开关"],
                ["qa", "维护问答", "编辑答案内容与触发权限"],
                ["commands", "执行命令", "查询状态与高级管理"],
              ] as const
            ).map(([v, title, desc]) => (
              <a key={v} className="action-link" href={`#${v}`}>
                <span className="action-icon"><Icon name={v} /></span>
                <div>
                  <strong>{title}</strong>
                  <p>{desc}</p>
                </div>
                <Icon name="arrow" className="size-4 text-muted" />
              </a>
            ))}
          </div>
          <div className="session-info">
            <Icon name="permissions" className="size-4" />
            <span>{roleLabels[state.actor_role]}</span>
            <span className="font-mono">{state.actor_id}</span>
          </div>
          <p className="text-xs text-muted">
            操作记录可通过“审计”命令查询。
          </p>
        </section>
      </div>
    </div>
  );
}
function Plugins({ state, preview, confirm, notify, refresh }: PageProps) {
  const joined = new Set(state.groups.filter((g) => g.joined).map((g) => g.id));
  const [busy, setBusy] = useState("");
  const [result, setResult] = useState<{ plugin: string; text: string; error: boolean } | null>(null);
  const maintain = async (plugin: Plugin, action: "disable" | "clear_cache" | "disable_and_clear") => {
    const clear = action !== "disable";
    const verb = action === "disable" ? "全部群停用" : action === "clear_cache" ? "清理缓存" : "停用并清理";
    const scope = action === "clear_cache"
      ? "插件将保持停用，同时关闭所有已配置群的开关。"
      : `将在所有已配置群停用，包括群聊已关闭或 Bot 未加入的群。${plugin.name === "operator_guess" ? "进行中的游戏将结束。" : ""}`;
    const cache = !clear ? "" : plugin.name === "operator_guess"
      ? "\n删除立绘、技能图标和资源快照，保留成绩、赛季和自定义别名。"
      : "\n删除作业详情、评分快照和下载的元数据，并回收数据库空间。";
    if (!(await confirm(`${verb}「${plugin.label}」？\n${scope}${cache}${clear ? "\n重新启用后需要重新下载资源。" : ""}`))) return;
    setBusy(plugin.name);
    setResult(null);
    try {
      const data = await post<{ freed_bytes: number }>(
        "/api/plugins/maintenance",
        { plugin: plugin.name, action, confirmed: true },
        preview,
        5 * 60_000,
      );
      const bytes = data.freed_bytes;
      const size = bytes >= 1024 ** 3 ? `${(bytes / 1024 ** 3).toFixed(2)} GB`
        : bytes >= 1024 ** 2 ? `${(bytes / 1024 ** 2).toFixed(2)} MB`
        : bytes >= 1024 ? `${(bytes / 1024).toFixed(2)} KB` : `${bytes} B`;
      const text = clear ? `缓存已清理，释放 ${size}。插件已停用。` : "已在全部群停用插件。";
      setResult({ plugin: plugin.name, text, error: false });
      notify(text, "success");
    } catch (e) {
      const text = (e as Error).message;
      setResult({ plugin: plugin.name, text, error: true });
      notify(text);
    } finally {
      try {
        await refresh();
      } catch (e) {
        notify(`刷新插件状态失败：${(e as Error).message}`);
      }
      setBusy("");
    }
  };
  return (
    <div className="plugin-list">
      {state.capabilities.configure_plugins && <a className="text-link justify-self-start" href="#grouping">按分组批量管理插件<Icon name="arrow" className="size-4" /></a>}
      {state.plugins.map((p: Plugin) => {
        const ids = p.enabled_group_ids.filter((id) => joined.has(id));
        return (
          <article
            className="panel plugin-row"
            key={p.name}
            aria-labelledby={`plugin-${p.name}`}
          >
            <div className="plugin-identity">
              <h2 id={`plugin-${p.name}`}>{p.label}</h2>
              <p className="plugin-meta">
                <span>{p.name}</span>
                <span>v{p.version}</span>
              </p>
              <p className="plugin-loaded">
                <Badge tone={p.loaded ? "success" : "warning"}>
                  {p.loaded ? "已加载" : "未加载"}
                </Badge>
              </p>
            </div>
            <div className="plugin-description">
              <p className="plugin-label">功能说明</p>
              <p className="plugin-copy">{p.description || "暂无插件说明"}</p>
            </div>
            <div className="plugin-groups">
              <p className="plugin-label plugin-group-heading">
                {p.configurable ? "启用群聊" : "运行范围"}
                {p.configurable && <strong>{ids.length} 个</strong>}
              </p>
              {!p.configurable ? (
                <p className="plugin-copy text-muted">常驻运行，为所有插件提供公共能力</p>
              ) : ids.length ? (
                <ul
                  className="plugin-group-list"
                  aria-label={`${p.label}启用群聊`}
                >
                  {ids.map((id) => (
                    <li key={id}>{id}</li>
                  ))}
                </ul>
              ) : (
                <p className="plugin-copy text-muted">尚未在已加入的群聊启用</p>
              )}
            </div>
            {state.capabilities.configure_plugins && p.configurable && (
              <footer className="col-span-full grid gap-3 border-t border-line pt-4">
                {p.cache_clearable && (
                  <p className="text-sm text-muted">
                    {p.name === "operator_guess"
                      ? "清理立绘、技能图标和资源快照，保留成绩与自定义别名。"
                      : "清理作业详情、评分快照与下载的元数据，回收数据库空间。"}
                    重新启用后需重新下载。
                  </p>
                )}
                <div className="flex flex-wrap gap-3">
                  <Button
                    disabled={!!preview || !!busy}
                    busy={busy === p.name}
                    onClick={() => maintain(p, "disable")}
                  >
                    全部群停用
                  </Button>
                  {p.cache_clearable && <>
                    <Button
                      disabled={!!preview || !!busy || !!p.enabled_group_count}
                      onClick={() => maintain(p, "clear_cache")}
                    >
                      清理缓存
                    </Button>
                    {!!p.enabled_group_count && (
                      <Button
                        variant="danger"
                        disabled={!!preview || !!busy}
                        onClick={() => maintain(p, "disable_and_clear")}
                      >
                        停用并清理
                      </Button>
                    )}
                  </>}
                </div>
                {p.cache_clearable && !!p.enabled_group_count && (
                  <p className="text-sm text-muted">清理缓存需先停用，也可直接选择“停用并清理”。</p>
                )}
                {result?.plugin === p.name && (
                  <p className="text-sm" role={result.error ? "alert" : "status"}>{result.text}</p>
                )}
              </footer>
            )}
          </article>
        );
      })}
    </div>
  );
}
function PermissionPreview({
  state,
  change,
}: {
  state: State;
  change: (p: Preview) => void;
}) {
  const groups = managedGroups(state.groups);
  const [groupId, setGroupId] = useState(String(groups[0]?.id || ""));
  return (
    <section className="permission-page">
      <div className="panel permission-scope">
        <label className="field">
          <span>权限预览的目标群</span>
          <select
            className="input"
            value={groupId}
            onChange={(e) => setGroupId(e.target.value)}
            disabled={!groups.length}
          >
            {groups.map((g) => (
              <option key={g.id} value={g.id}>
                {groupLabel(g)}
              </option>
            ))}
          </select>
          <small>预览为只读；超管视图仅包含目标群所属分组。</small>
        </label>
      </div>
      <div className="permission-roles">
        {(["admin", "group_owner", "super_admin"] as const).map((role) => (
          <button
            type="button"
            key={role}
            className="panel permission-role text-left hover:border-accent disabled:opacity-50"
            disabled={!groupId}
            onClick={() => {
              change({
                role,
                groupId: Number(groupId),
              });
              location.hash = "overview";
            }}
          >
            <h2 className="flex items-center gap-3 font-semibold">
              <Icon name="permissions" className="text-muted" />
              {roleLabels[role]}
            </h2>
            <p className="my-3 text-sm text-muted">
              {role === "admin"
                ? "群内成员操作、问答和基础插件命令。"
                : role === "group_owner"
                  ? "群配置、入群验证与群内管理功能。"
                  : "所选分组内的跨群管理、问答和高级命令。"}
            </p>
            <span className="flex items-center gap-2 text-sm text-accent">
              进入预览
              <Icon name="arrow" className="size-4" />
            </span>
          </button>
        ))}
      </div>
    </section>
  );
}
