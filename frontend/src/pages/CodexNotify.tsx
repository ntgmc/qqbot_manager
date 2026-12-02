import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { post } from "../api";
import { apiQuery } from "../queries";
import { Button, Field, Loading, SectionHead } from "../components";
import type { PageProps } from "../types";

const notificationEvents = [
  ["agent-turn-complete", "本轮处理结束"],
  ["agent-turn-failed", "本轮处理报错"],
  ["agent-turn-interrupted", "本轮意外中断"],
  ["agent-approval-required", "等待操作授权"],
] as const;
type NotificationEvent = typeof notificationEvents[number][0];
type Preferences = {
  mention_events: NotificationEvent[];
  message_mode: "text" | "image" | "auto";
  completion_mode: "all" | "none" | "duration";
  min_duration_minutes: number;
  notify_events: Exclude<NotificationEvent, "agent-turn-complete">[];
};
type User = { user_id: number; group_ids: number[]; has_token: boolean };
type Settings = {
  user_id: number;
  url: string;
  group_ids: number[];
  has_token: boolean;
  preferences: Preferences;
  users: User[];
  available_group_ids: number[];
};
const quote = (value: string) => `'${value.replaceAll("'", "'\\''")}'`;

export function CodexNotify({ state, preview, notify, confirm }: PageProps) {
  const queryClient = useQueryClient();
  const options = apiQuery<Settings>("/api/codex-notify", preview);
  const { data: settings, error } = useQuery(options);
  const [draft, setDraft] = useState<Preferences | null>(null);
  const preferences = draft ?? settings?.preferences;
  const [busy, setBusy] = useState(false);
  const [token, setToken] = useState("");
  const [qq, setQq] = useState("");
  const [groups, setGroups] = useState<number[]>([]);
  const [python, setPython] = useState("python3");
  const [script, setScript] = useState("/home/yourname/qqbot-notify/codex_notify.py");
  const [config, setConfig] = useState("/home/yourname/.codex/qqbot-notify.json");
  const load = () => queryClient.invalidateQueries(
    { queryKey: options.queryKey, exact: true }, { throwOnError: true },
  );
  const copy = async (text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      notify("已复制。", "success");
    } catch {
      notify("复制失败，请手动选择并复制。", "info");
    }
  };
  const generate = async () => {
    if (settings?.has_token && !(await confirm("重置后旧 Token 立即失效，需要更新本地配置。确认继续？"))) return;
    setBusy(true);
    try {
      const data = await post<{ access_token: string }>("/api/codex-notify/token", {});
      setToken(data.access_token);
      queryClient.setQueryData(options.queryKey, (current) => current && {
        ...current,
        has_token: true,
        users: current.users.map((user) => user.user_id === current.user_id ? { ...user, has_token: true } : user),
      });
      notify("个人 Token 已生成，请保存到本地配置。", "success");
    } catch (e) {
      notify((e as Error).message);
    } finally { setBusy(false); }
  };
  const save = async (action: "save" | "revoke", userId = Number(qq)) => {
    if (action === "save" && (!/^[1-9]\d*$/.test(qq) || !Number.isSafeInteger(userId))) {
      notify("请输入有效的 QQ 号。");
      return;
    }
    if (action === "revoke" && !(await confirm(userId === settings?.user_id
      ? "移除自己的投递设置？个人 Token 将立即失效，你仍可登录和管理后台。"
      : `撤销 ${userId} 的通知授权？其 Token 将立即失效。`))) return;
    setBusy(true);
    try {
      await post("/api/codex-notify/users", { action, user_id: userId, group_ids: groups });
      if (action === "revoke" && userId === settings?.user_id) setToken("");
      await load();
      if (action === "save" || qq === String(userId)) { setQq(""); setGroups([]); }
      notify(action === "save" ? "通知授权已保存。" : "通知授权已撤销。", "success");
    } catch (e) { notify((e as Error).message); }
    finally { setBusy(false); }
  };
  const savePreferences = async () => {
    if (!preferences) return;
    setBusy(true);
    try {
      const data = await post<{ preferences: Preferences }>("/api/codex-notify", preferences);
      queryClient.setQueryData(options.queryKey, (current) => current && { ...current, preferences: data.preferences });
      setDraft(null);
      notify("个人通知设置已保存。", "success");
    } catch (e) { notify((e as Error).message); }
    finally { setBusy(false); }
  };
  if (!settings || !preferences) return error ? <p role="alert">{error.message}</p> : <Loading text="正在加载通知配置…" />;
  const command = [python, script, "--config", config];
  const cli = `notify = ${JSON.stringify(command, null, 2)}`;
  const hookCommand = [...command, "--hook"].map(quote).join(" ");
  const hook = JSON.stringify({ hooks: {
    UserPromptSubmit: [{ hooks: [{
      type: "command", command: hookCommand, async: true, timeout: 86400,
      statusMessage: "等待 Codex 轮次结果",
    }] }],
    PermissionRequest: [{ hooks: [{
      type: "command", command: hookCommand, async: true, timeout: 45,
      statusMessage: "发送操作授权提醒",
    }] }],
  } }, null, 2);
  const pi = JSON.stringify({ command }, null, 2);
  const configuration = JSON.stringify({ url: settings.url, token: token || "YOUR_ACCESS_TOKEN", timeout_seconds: 5 }, null, 2);
  const download = () => {
    const url = URL.createObjectURL(new Blob([configuration + "\n"], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = "qqbot-notify.json";
    link.click();
    URL.revokeObjectURL(url);
  };
  const code = (text: string) => <pre className="max-w-full overflow-auto rounded-xl bg-soft p-4 font-mono text-xs leading-6"><code>{text}</code></pre>;
  return (
    <div className="codex-layout">
      {state.actor_role === "owner" && (
        <section className="panel codex-authorization">
          <SectionHead title="授权通知用户" description="填写自己或其他用户的 QQ 号并选择投递群。用户私聊 Bot 发送「管理后台」后，即可领取个人 Token。" />
          <Button className="mb-4" disabled={busy} onClick={() => {
            setQq(String(settings.user_id));
            const current = settings.users.find((user) => user.user_id === settings.user_id);
            setGroups((current?.group_ids || []).filter((id) => settings.available_group_ids.includes(id)));
          }}>设置我的投递群</Button>
          <form onSubmit={(e) => { e.preventDefault(); void save("save"); }}>
            <fieldset disabled={busy} className="grid gap-4">
              <Field label="授权 QQ 号">
                <input className="input" inputMode="numeric" pattern="[1-9][0-9]*" required value={qq} onChange={(e) => setQq(e.target.value)} />
              </Field>
              <fieldset className="grid gap-2">
                <legend className="mb-2 text-sm font-medium">投递群（可多选）</legend>
                {settings.available_group_ids.map((id) => (
                  <label key={id} className="flex items-center gap-3 text-sm">
                    <input type="checkbox" checked={groups.includes(id)} onChange={(e) => setGroups((current) => e.target.checked ? [...current, id] : current.filter((group) => group !== id))} />
                    {state.groups.find((g) => g.id === id)?.name || "群"} · {id}
                  </label>
                ))}
              </fieldset>
              <div><Button type="submit" variant="primary" busy={busy} disabled={!groups.length}>保存授权</Button></div>
            </fieldset>
          </form>
          <div className="mt-5 grid gap-3">
            {settings.users.map((user) => (
              <div key={user.user_id} className="flex flex-wrap items-center justify-between gap-3 border-t border-line pt-3">
                <p className="text-sm"><strong>{user.user_id}{user.user_id === settings.user_id ? "（我）" : ""}</strong> · 群 {user.group_ids.join("、")} · {user.has_token ? "已生成 Token" : "尚未生成 Token"}</p>
                <div className="flex gap-2">
                  <Button disabled={busy} onClick={() => { setQq(String(user.user_id)); setGroups(user.group_ids.filter((id) => settings.available_group_ids.includes(id))); }}>编辑</Button>
                  <Button variant="danger" busy={busy} onClick={() => save("revoke", user.user_id)}>{user.user_id === settings.user_id ? "移除" : "撤销"}</Button>
                </div>
              </div>
            ))}
          </div>
        </section>
      )}
      <section className="panel codex-preferences">
        <SectionHead title="个人通知设置" description="选择通知内容、显示方式和 @ 提醒。设置对你的 Codex 和 Pi 通知都生效。" />
        <form onSubmit={(e) => { e.preventDefault(); void savePreferences(); }}>
          <fieldset disabled={busy} className="grid gap-4">
            <Field label="消息显示方式">
              <select className="input" value={preferences.message_mode} onChange={(e) => {
                const mode = e.target.value as Preferences["message_mode"];
                setDraft({ ...preferences, message_mode: mode });
              }}>
                <option value="text">文字</option>
                <option value="image">图片</option>
                <option value="auto">按长度自动选择</option>
              </select>
              <p className="mt-2 text-sm text-muted">自动模式下，短回复发文字，长回复发图片。文字超过上限会截断。</p>
            </Field>
            <Field label="通知范围">
              <select className="input" value={preferences.completion_mode} onChange={(e) => {
                const mode = e.target.value as Preferences["completion_mode"];
                setDraft({ ...preferences, completion_mode: mode });
              }}>
                <option value="all">全部通知</option>
                <option value="none">仅异常和授权</option>
                <option value="duration">仅接收耗时超过 N 分钟的完成通知</option>
              </select>
            </Field>
            {preferences.completion_mode === "duration" && <Field label="完成通知的耗时下限（分钟）">
              <input className="input" type="number" min={1} max={1440} step={1} required value={preferences.min_duration_minutes} onChange={(e) => {
                const minutes = Number(e.target.value);
                setDraft({ ...preferences, min_duration_minutes: minutes });
              }} />
              <p className="mt-2 text-sm text-muted">仅发送超过该时长的完成通知，需客户端提供耗时。</p>
            </Field>}
            <fieldset className="grid gap-2">
              <legend className="mb-2 text-sm font-medium">异常与授权通知</legend>
              <p className="mb-1 text-sm text-muted">这些通知按各自开关发送，不受完成通知的耗时下限限制。</p>
              {notificationEvents.map(([event, label]) => event !== "agent-turn-complete" && (
                <label key={event} className="flex items-center gap-3 text-sm">
                  <input type="checkbox" checked={preferences.notify_events.includes(event)} onChange={(e) => {
                    const checked = e.target.checked;
                    setDraft({
                      ...preferences,
                      notify_events: checked ? [...preferences.notify_events, event]
                        : preferences.notify_events.filter((value) => value !== event),
                    });
                  }} />
                  接收{label}
                </label>
              ))}
            </fieldset>
            <fieldset className="grid gap-2">
              <legend className="mb-2 text-sm font-medium">@ 我的事件</legend>
              {notificationEvents.map(([event, label]) => (
                <label key={event} className="flex items-center gap-3 text-sm">
                  <input type="checkbox" checked={preferences.mention_events.includes(event)} onChange={(e) => {
                    const checked = e.target.checked;
                    setDraft({
                      ...preferences,
                      mention_events: checked ? [...preferences.mention_events, event]
                        : preferences.mention_events.filter((value) => value !== event),
                    });
                  }} />
                  {label}
                </label>
              ))}
            </fieldset>
            <div><Button type="submit" variant="primary" busy={busy} disabled={!settings.group_ids.length}>保存个人通知设置</Button></div>
          </fieldset>
        </form>
      </section>
      <section className="panel codex-token">
        <SectionHead title="个人 Access Token" description={`你的 QQ：${settings.user_id}。可投递群：${settings.group_ids.join("、") || "暂无已开启的群"}。`} />
        {!settings.group_ids.length && <p className="mb-4 text-sm text-muted">{state.actor_role === "owner"
          ? "请先点击「设置我的投递群」选择并保存目标群；目标群需开启群聊和 Codex 通知插件。"
          : "请联系所有者开启群聊和 Codex 通知插件，或调整你的投递群。"}</p>}
        <p className="mb-4 text-sm text-muted">Token 仅在生成后显示一次，请保存到本地配置文件。离开页面后，需要重置才能再次获取。</p>
        <div className="flex flex-wrap gap-3">
          <Button variant="primary" busy={busy} onClick={generate}>{settings.has_token ? "重置个人 Token" : "生成个人 Token"}</Button>
          {token && <Button onClick={() => copy(token)}>复制 Token</Button>}
          {token && <Button onClick={download}>下载通知配置</Button>}
        </div>
        {token && <div className="mt-4"><Field label="本次生成的 Token"><input className="input font-mono" type="password" readOnly value={token} autoComplete="off" /></Field></div>}
        <div className="mt-4"><Field label="通知接口"><input className="input font-mono" readOnly value={settings.url} /></Field></div>
      </section>
      <section className="panel codex-setup">
        <SectionHead title="设置 Codex / Pi Hook" description="在运行 Codex 或 Pi 的电脑上选择一种接入方式，并完成相应配置。" />
        <ol className="grid grid-cols-1 list-decimal gap-6 pl-5 text-sm">
          <li>
            <p className="mb-3">下载转发脚本和通知配置，把文件放到下面填写的位置。转发脚本需要 Python 3.10+，无需额外依赖。</p>
            <div className="mb-4 flex flex-wrap gap-3">
              <a className="text-link" href="/api/codex-notify/files/codex_notify.py" download>下载 codex_notify.py</a>
              <a className="text-link" href="/api/codex-notify/files/pi_notify.ts" download>下载 Pi 扩展</a>
            </div>
            <div className="grid gap-3 md:grid-cols-3">
              <Field label="Python 命令或路径"><input className="input font-mono" value={python} onChange={(e) => setPython(e.target.value)} /></Field>
              <Field label="脚本绝对路径"><input className="input font-mono" value={script} onChange={(e) => setScript(e.target.value)} /></Field>
              <Field label="配置文件绝对路径"><input className="input font-mono" value={config} onChange={(e) => setConfig(e.target.value)} /></Field>
            </div>
            <p className="my-3">将通知配置保存到指定路径；手动配置时，把 YOUR_ACCESS_TOKEN 替换为你的个人 Token。Linux 下执行 chmod 600 保护该文件。</p>
            {code(JSON.stringify({ url: settings.url, token: "YOUR_ACCESS_TOKEN", timeout_seconds: 5 }, null, 2))}
          </li>
          <li>
            <details>
              <summary className="cursor-pointer font-medium">Codex CLI：仅完成通知</summary>
              <p className="my-3">此方式只发送完成通知。如需报错和非手动中断提醒，使用下方的轮次通知 Hook。在 ~/.codex/config.toml 顶层添加以下内容，放在任何 [section] 之前。</p>
              {code(cli)}
              <Button className="mt-3" onClick={() => copy(cli)}>复制 notify 配置</Button>
            </details>
            <details open className="mt-5">
              <summary className="cursor-pointer font-medium">Codex：轮次结果与授权提醒</summary>
              <p className="my-3">将以下配置合并到当前 CODEX_HOME 下的 hooks.json，替换旧的 QQ 通知 Stop Hook 或 notify 入口，并保留其他 Hook。审阅并信任新 Hook 后，再打开新会话。完成、报错、非手动中断和等待授权时会提醒；授权仍需回到会话操作。以下为 Linux / WSL 示例，Windows 原生环境请参考完整手册。</p>
              {code(hook)}
              <Button className="mt-3" onClick={() => copy(hook)}>复制轮次通知 Hook 配置</Button>
            </details>
            <details className="mt-5">
              <summary className="cursor-pointer font-medium">Pi：轮次结果与确认提醒</summary>
              <p className="my-3">使用 Pi 0.87.0+，把 pi_notify.ts 放在 ~/.pi/agent/extensions/，将以下配置保存为 ~/.pi/agent/qqbot-notify.json，然后重新打开 Pi。完成、报错和非手动中断时会提醒并显示本轮耗时；扩展弹出确认对话框时也会提醒，需返回 Pi 确认。升级时替换原有扩展。Windows + WSL 路径写法见完整手册。</p>
              {code(pi)}
              <Button className="mt-3" onClick={() => copy(pi)}>复制 Pi 配置</Button>
            </details>
          </li>
          <li>
            <p className="mb-3">在终端执行测试，确认目标群收到通知，再打开新会话使用。</p>
            {code([...command, JSON.stringify({ type: "agent-turn-complete", "thread-id": "setup-test", "turn-id": "test-1", cwd: "/tmp/setup-test", "last-assistant-message": "通知接入成功。" })].map(quote).join(" "))}
          </li>
        </ol>
        <a className="text-link mt-5 inline-block" href="/docs#codex-notify">查看完整接入手册 ↗</a>
      </section>
    </div>
  );
}
