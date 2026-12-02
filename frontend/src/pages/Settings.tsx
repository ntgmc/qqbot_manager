import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { post } from "../api";
import { apiQuery } from "../queries";
import { Button, Field, Loading, SectionHead } from "../components";
import type { ControlState, PageProps } from "../types";
import { CallAdminRules } from "./CallAdminRules";

export function Settings({
  state,
  preview,
  notify,
  confirm,
  refresh,
}: PageProps) {
  const [diagnosticsRequested, setDiagnosticsRequested] = useState(false);
  const { data: control, error: diagnosticsError, refetch: reloadDiagnostics } = useQuery({
    ...apiQuery<ControlState>("/api/control-state", preview),
    enabled: diagnosticsRequested,
  });
  const [name, setName] = useState("");
  const [value, setValue] = useState("");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState("");
  const save = async (action: "set" | "reset") => {
    if (!name.trim()) {
      notify("填写配置项名称后重试。");
      return;
    }
    if (
      action === "reset" &&
      !(await confirm(`确认将 ${name.trim()} 恢复为默认值？`))
    )
      return;
    setBusy(true);
    try {
      const data = await post<{ ok: boolean; restart_required: boolean }>(
        "/api/runtime-config",
        { action, name: name.trim(), ...(action === "set" ? { value } : {}) },
        preview,
      );
      const text = data.restart_required
        ? "设置已保存，重启后生效。"
        : action === "set"
          ? "设置已保存并生效。"
          : "已恢复默认值。";
      setResult(text);
      try {
        await refresh();
      } catch (e) {
        notify(`设置已保存，但刷新状态失败：${(e as Error).message}`);
      }
    } catch (e) {
      setResult((e as Error).message);
      notify((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="settings-page">
      <AISettings preview={preview} notify={notify} />
      <CallAdminRules preview={preview} notify={notify} refresh={refresh} />
      <section className="panel settings-section">
        <SectionHead
          title="修改配置"
          description="填写完整的配置项名称和值。AI 连接请在上方表单设置，其他密钥和连接信息需修改部署环境。"
        />
        <form
          onSubmit={(e) => {
            e.preventDefault();
            void save("set");
          }}
        >
          <fieldset disabled={busy || !!preview} className="grid gap-5">
            <div className="grid gap-4 md:grid-cols-2">
              <Field label="配置项名称">
                <input
                  className="input font-mono"
                  autoComplete="off"
                  value={name}
                  required
                  placeholder="manager.message_retention_days"
                  onChange={(e) => setName(e.target.value)}
                />
              </Field>
              <Field label="配置值">
                <input
                  className="input"
                  value={value}
                  placeholder="30"
                  autoComplete="off"
                  onChange={(e) => setValue(e.target.value)}
                />
              </Field>
            </div>
            <div className="flex flex-wrap gap-3">
              <Button type="submit" variant="primary" busy={busy}>
                保存设置
              </Button>
              <Button busy={busy} onClick={() => save("reset")}>
                恢复默认
              </Button>
            </div>
          </fieldset>
        </form>
        {result && (
          <p className="mt-4 text-sm text-muted" role="status">
            {result}
          </p>
        )}
      </section>
      <section className="panel settings-section">
        <SectionHead
          title="当前全部配置"
          description="查看配置项的当前值、默认值和生效方式。"
        />
        <pre className="max-h-[600px] overflow-auto whitespace-pre-wrap break-words rounded-xl bg-soft p-5 font-mono text-xs leading-7">
          {state.runtime_config || "暂无配置数据。"}
        </pre>
      </section>
      <section className="panel px-5 sm:px-6">
        {diagnosticsError && (
          <p className="py-4 text-sm" role="alert">
            {diagnosticsError.message}
            <Button onClick={() => void reloadDiagnostics()}>重新加载诊断数据</Button>
          </p>
        )}
        <details className="py-5" onToggle={(e) => {
          if (e.currentTarget.open) setDiagnosticsRequested(true);
        }}>
          <summary className="cursor-pointer font-medium">
            管理套件诊断数据
          </summary>
          <pre className="mt-4 max-h-96 overflow-auto whitespace-pre-wrap break-words rounded-xl bg-soft p-4 font-mono text-xs">
            {control ? JSON.stringify(control.manager, null, 2) : diagnosticsError?.message || "正在加载…"}
          </pre>
        </details>
        <details className="border-t border-line py-5" onToggle={(e) => {
          if (e.currentTarget.open) setDiagnosticsRequested(true);
        }}>
          <summary className="cursor-pointer font-medium">
            其他插件诊断数据
          </summary>
          <pre className="mt-4 max-h-96 overflow-auto whitespace-pre-wrap break-words rounded-xl bg-soft p-4 font-mono text-xs">
            {control ? JSON.stringify(control.plugins, null, 2) : diagnosticsError?.message || "正在加载…"}
          </pre>
        </details>
      </section>
    </div>
  );
}

interface AIConnection {
  protocol: "chat" | "responses" | "messages";
  base_url: string;
  model: string;
  has_key: boolean;
}

function AISettings({ preview, notify }: Pick<PageProps, "preview" | "notify">) {
  const queryClient = useQueryClient();
  const options = apiQuery<AIConnection>("/api/ai-settings", preview);
  const { data: connection, error } = useQuery(options);
  const [draft, setSettings] = useState<AIConnection | null>(null);
  const settings = draft ?? connection;
  const [apiKey, setApiKey] = useState("");
  const [clearKey, setClearKey] = useState(false);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState("");

  const save = async () => {
    if (!settings) return;
    setBusy(true);
    setResult("");
    try {
      const data = await post<AIConnection>(
        "/api/ai-settings",
        {
          protocol: settings.protocol,
          base_url: settings.base_url,
          model: settings.model,
          api_key: apiKey,
          clear_key: clearKey,
        },
        preview,
      );
      queryClient.setQueryData(options.queryKey, data);
      setSettings(null);
      setApiKey("");
      setClearKey(false);
      setResult("AI 连接已保存并生效。");
    } catch (e) {
      setResult((e as Error).message);
      notify((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="panel settings-section">
      <SectionHead
        title="AI 分析连接"
        description="选择接口协议并填写地址、模型和密钥，保存后用于后续消息分析。"
      />
      {error ? (
        <p role="alert">{error.message}</p>
      ) : !settings ? (
        <Loading text="正在加载 AI 连接…" />
      ) : (
        <form onSubmit={(e) => { e.preventDefault(); void save(); }}>
          <fieldset disabled={busy || !!preview} className="grid gap-5">
            <div className="grid gap-4 md:grid-cols-2">
              <Field label="接口协议">
                <select
                  className="input"
                  value={settings.protocol}
                  onChange={(e) => setSettings({
                    ...settings, protocol: e.target.value as AIConnection["protocol"],
                  })}
                >
                  <option value="chat">OpenAI · Chat Completions</option>
                  <option value="responses">OpenAI · Responses</option>
                  <option value="messages">Anthropic · Messages</option>
                </select>
              </Field>
              <Field
                label="接口基础地址"
                help="支持基础地址或完整接口地址，自动补全 /v1，并保留网关前缀。"
              >
                <input
                  className="input font-mono"
                  type="url"
                  required
                  maxLength={500}
                  value={settings.base_url}
                  placeholder="https://api.example.com"
                  onChange={(e) => setSettings({ ...settings, base_url: e.target.value })}
                />
              </Field>
              <Field label="模型名称">
                <input
                  className="input"
                  maxLength={150}
                  value={settings.model}
                  placeholder="填写服务商提供的模型名称"
                  onChange={(e) => setSettings({ ...settings, model: e.target.value })}
                />
              </Field>
              <Field
                label="API 密钥"
                help={settings.has_key ? "已保存密钥，留空则保留原值。" : "尚未保存密钥。"}
              >
                <input
                  className="input"
                  type="password"
                  autoComplete="new-password"
                  maxLength={2000}
                  value={apiKey}
                  disabled={clearKey}
                  onChange={(e) => setApiKey(e.target.value)}
                />
              </Field>
            </div>
            <label className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={clearKey}
                onChange={(e) => setClearKey(e.target.checked)}
              />
              清除已保存密钥
            </label>
            <div>
              <Button type="submit" variant="primary" busy={busy}>
                保存 AI 连接
              </Button>
            </div>
          </fieldset>
        </form>
      )}
      {result && <p className="mt-4 text-sm text-muted" role="status">{result}</p>}
    </section>
  );
}
