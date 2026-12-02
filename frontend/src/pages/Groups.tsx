import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { post } from "../api";
import { apiQuery } from "../queries";
import { GroupBatchActions, SelectAll, useSelection } from "../GroupBatchActions";
import { groupLabel, memberCommand, roleAllows, roleLabels } from "../commands";
import {
  Badge,
  Button,
  Empty,
  Field,
  Icon,
  Loading,
  Modal,
  SectionHead,
  Switch,
} from "../components";
import type {
  ControlState,
  Execute,
  Group,
  PageProps,
} from "../types";

type Props = PageProps & {
  execute: Execute;
};
export function Groups(props: Props) {
  const { state, preview, notify, refresh } = props;
  const [query, setQuery] = useState("");
  const [showUnjoined, setShowUnjoined] = useState(false);
  const [scope, setScope] = useState("");
  const [uploadBusy, setUploadBusy] = useState(false);
  const [dialog, setDialog] = useState<{
    kind: "member" | "settings" | "plugins";
    group: Group;
  } | null>(null);
  const groups = state.groups.filter(
    (g) =>
      (showUnjoined || g.joined) && (!scope || String(g.management_group_id) === scope) &&
      `${g.name} ${g.alias} ${g.id}`
        .toLowerCase()
        .includes(query.trim().toLowerCase()),
  );
  const selection = useSelection(groups.filter((group) => !group.management_group).map((group) => group.id));
  const uploadGroups = new Set(state.maa_auto_upload_group_ids);
  const changeUpload = async (groupIds: number[], enabled: boolean) => {
    setUploadBusy(true);
    try {
      await post("/api/groups/batch", {
        action: "set_maa_upload", group_ids: groupIds, enabled, confirmed: true,
      }, preview);
      notify(`已${enabled ? "开启" : "关闭"} ${groupIds.length} 个群的 MAA 自动上传。`, "success");
      try {
        await refresh();
      } catch (e) {
        notify(`设置已生效，但未能刷新页面状态：${(e as Error).message}`);
      }
    } catch (e) {
      notify((e as Error).message);
    } finally {
      setUploadBusy(false);
    }
  };
  const change = async (path: string, body: unknown) => {
    try {
      await post(path, body, preview);
      try {
        await refresh();
      } catch (e) {
        notify(`设置已生效，但未能刷新页面状态：${(e as Error).message}`);
      }
    } catch (e) {
      notify((e as Error).message);
    }
  };
  const active = dialog && state.groups.find((g) => g.id === dialog.group.id);
  return (
    <>
      <section className="panel overflow-hidden">
        <div className="table-toolbar">
          <SectionHead
            title={`群聊列表 · ${groups.length}`}
            description="选择群聊，管理成员或调整群设置。"
          >
            {state.capabilities.configure_groups && <a className="text-link" href="#grouping">管理分组<Icon name="arrow" className="size-4" /></a>}
          </SectionHead>
          <div className="flex flex-wrap items-center gap-4">
            <label className="relative w-full sm:max-w-sm">
              <span className="sr-only">筛选群聊</span>
              <Icon
                name="search"
                className="absolute left-3 top-3 text-muted"
              />
              <input
                className="input pl-10"
                type="search"
                placeholder="搜索群名、群号或别名…"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
              />
            </label>
            {!!state.management_groups.length && <Field label="所属分组"><select className="input" value={scope}
              onChange={(event) => { setScope(event.target.value); selection.clear(); }}>
              <option value="">全部分组</option>{state.management_groups.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
            </select></Field>}
            {state.capabilities.configure_groups && (
              <label className="flex items-center gap-2 text-sm text-muted">
                <input
                  type="checkbox"
                  checked={showUnjoined}
                  onChange={(e) => setShowUnjoined(e.target.checked)}
                  className="size-4 accent-accent"
                />
                显示未加入的预设群
              </label>
            )}
          </div>
          {state.capabilities.configure_groups && <div className="bulk-toolbar">
            <SelectAll count={selection.selected.length} total={groups.filter((group) => !group.management_group).length} change={selection.all} />
            <GroupBatchActions {...props} groups={groups.filter((group) => selection.selected.includes(group.id))} clear={selection.clear} />
          </div>}
        </div>
        {groups.length ? (
          <div className="table-scroll" role="region" aria-label="群聊列表" tabIndex={0}>
            <table className="data-table mobile-table groups-table">
              <thead>
                <tr>
                  <th>群聊</th>
                  <th>成员 / 连接</th>
                  <th>管理状态</th>
                  {!!state.management_groups.length && <th>所属分组</th>}
                  {state.capabilities.runtime_config && <th>MAA 自动上传</th>}
                  <th>你的角色</th>
                  <th>快捷操作</th>
                </tr>
              </thead>
              <tbody>
                {groups.map((group) => {
                  const manageable =
                    group.joined && group.managed && !group.management_group;
                  return (
                    <tr
                      key={group.id}
                      data-selected={selection.selected.includes(group.id) || undefined}
                      onContextMenu={(e) => {
                        if (manageable) {
                          e.preventDefault();
                          setDialog({ kind: "member", group });
                        }
                      }}
                    >
                      <td>
                        {state.capabilities.configure_groups && !group.management_group ? <label className="selection-control">
                          <input type="checkbox" aria-label={`选择群 ${group.id}`} checked={selection.selected.includes(group.id)}
                            onChange={() => selection.toggle(group.id)} /><span className="font-medium">{group.name || group.alias || "未获取群名"}</span>
                        </label> : <p className="font-medium">
                          {group.name || group.alias || "未获取群名"}{" "}
                          {group.management_group && <Badge>管理群</Badge>}
                        </p>}
                        <p className="mt-1 font-mono text-xs text-muted">
                          {group.id}
                          {group.alias ? ` · ${group.alias}` : ""}
                        </p>
                      </td>
                      <td data-label="成员 / 连接" className="whitespace-nowrap">
                        {group.joined ? (
                          <>
                            <span className="tabular-nums">
                              {group.member_count.toLocaleString()}
                            </span>
                            <span className="text-muted">
                              {group.max_member_count
                                ? ` / ${group.max_member_count}`
                                : ""}
                            </span>
                          </>
                        ) : (
                          <Badge tone="warning">未加入</Badge>
                        )}
                      </td>
                      <td data-label="管理状态">
                        {state.capabilities.configure_groups ? (
                          <Switch
                            label={`${group.managed ? "停用" : "启用"}群 ${group.id} 管理`}
                            checked={group.managed}
                            disabled={
                              !!preview ||
                              group.management_group ||
                              (!group.joined && !group.managed)
                            }
                            change={(enabled) =>
                              change("/api/groups", {
                                group_id: group.id,
                                enabled,
                              })
                            }
                          />
                        ) : (
                          <Badge tone={group.managed ? "success" : "neutral"}>
                            {group.managed ? "已启用" : "未启用"}
                          </Badge>
                        )}
                      </td>
                      {!!state.management_groups.length && <td data-label="所属分组">
                        {group.management_group ? "—" : state.management_groups.find((item) => item.id === group.management_group_id)?.name || "默认"}
                      </td>}
                      {state.capabilities.runtime_config && (
                        <td data-label="MAA 自动上传">
                          <Switch
                            label={`群 ${group.id} 的 MAA 自动上传`}
                            checked={uploadGroups.has(group.id)}
                            disabled={!!preview || uploadBusy ||
                              (!uploadGroups.has(group.id) &&
                                (!group.joined || !group.managed || group.management_group || !group.plugins.maa_download))}
                            change={(enabled) => changeUpload([group.id], enabled)}
                          />
                        </td>
                      )}
                      <td data-label="你的角色" className="whitespace-nowrap text-muted">
                        {roleLabels[group.actor_role]}
                      </td>
                      <td>
                        <div className="row-actions flex items-center gap-2">
                          <Button
                            disabled={!manageable}
                            onClick={() => setDialog({ kind: "member", group })}
                          >
                            成员操作
                          </Button>
                          {roleAllows(group.actor_role, "group_owner") && (
                            <Button
                              disabled={!manageable}
                              onClick={() =>
                                setDialog({ kind: "settings", group })
                              }
                            >
                              群配置
                            </Button>
                          )}
                          {state.capabilities.configure_plugins && (
                            <Button
                              variant="ghost"
                              disabled={
                                !group.managed || group.management_group
                              }
                              onClick={() =>
                                setDialog({ kind: "plugins", group })
                              }
                            >
                              插件
                            </Button>
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        ) : (
          <Empty
            title="没有匹配的群聊"
            description="尝试其他群名、群号或别名。"
          />
        )}
      </section>
      {dialog?.kind === "member" && (
        <MemberDialog
          {...props}
          group={dialog.group}
          close={() => setDialog(null)}
        />
      )}
      {dialog?.kind === "settings" && (
        <GroupSettings
          {...props}
          group={dialog.group}
          close={() => setDialog(null)}
        />
      )}
      {dialog?.kind === "plugins" && active && (
        <Modal
          title="群聊插件"
          subtitle={groupLabel(active)}
          onClose={() => setDialog(null)}
        >
          <div className="modal-body">
            {state.plugins.filter((p) => p.configurable).map((p) => (
              <div
                key={p.name}
                className="flex items-center justify-between gap-5 border-b border-line pb-4 last:border-0"
              >
                <div>
                  <p className="font-medium">{p.label}</p>
                  <p className="mt-1 text-xs text-muted">
                    {p.name} · v{p.version}
                  </p>
                </div>
                <Switch
                  label={`${active.plugins[p.name] ? "停用" : "启用"}${p.label}`}
                  checked={!!active.plugins[p.name]}
                  disabled={!!preview || !active.managed}
                  change={(enabled) =>
                    change("/api/plugins", {
                      group_id: active.id,
                      plugin: p.name,
                      enabled,
                    })
                  }
                />
              </div>
            ))}
          </div>
        </Modal>
      )}
    </>
  );
}
function MemberDialog({
  group,
  close,
  execute,
  preview,
  notify,
}: Props & { group: Group; close: () => void }) {
  const [targets, setTargets] = useState("");
  const [action, setAction] = useState("mute");
  const [minutes, setMinutes] = useState("10");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  return (
    <Modal
      title="成员操作"
      subtitle={groupLabel(group)}
      onClose={() => {
        if (!busy) close();
      }}
    >
      <form
        onSubmit={async (e) => {
          e.preventDefault();
          setBusy(true);
          try {
            const command = memberCommand(action, targets, minutes, reason);
            const data = await execute(
              "manager_suite",
              `${group.id} ${command}`,
              null,
              action === "kick"
                ? `确认从 ${groupLabel(group)} 踢出 ${targets}？`
                : "",
            );
            if (data) close();
          } catch (error) {
            notify((error as Error).message);
          } finally {
            setBusy(false);
          }
        }}
      >
        <fieldset disabled={!!preview || busy} className="modal-body">
          <Field
            label="目标 QQ 号"
            help="填写 QQ 号，多个目标用英文逗号分隔，同一成员只填一次。"
          >
            <input
              className="input"
              autoFocus
              value={targets}
              onChange={(e) => setTargets(e.target.value)}
              inputMode="numeric"
              placeholder="123456,789012"
              required
            />
          </Field>
          <Field label="操作">
            <select
              className="input"
              value={action}
              onChange={(e) => setAction(e.target.value)}
            >
              <option value="mute">禁言</option>
              <option value="unmute">解除禁言</option>
              <option value="warn">警告</option>
              <option value="kick">踢出群聊</option>
            </select>
          </Field>
          {action === "mute" && (
            <Field label="禁言分钟数">
              <input
                className="input"
                type="number"
                min="1"
                max="43200"
                step="1"
                value={minutes}
                onChange={(e) => setMinutes(e.target.value)}
                required
              />
            </Field>
          )}
          {action === "warn" && (
            <Field label="警告原因（可选）">
              <input
                className="input"
                maxLength={500}
                placeholder="广告、刷屏等"
                value={reason}
                onChange={(e) => setReason(e.target.value)}
              />
            </Field>
          )}
        </fieldset>
        <div className="modal-actions">
          <Button disabled={busy} onClick={close}>
            取消
          </Button>
          <Button
            variant={action === "kick" ? "danger" : "primary"}
            type="submit"
            busy={busy}
            disabled={!!preview}
          >
            执行操作
          </Button>
        </div>
      </form>
    </Modal>
  );
}
function GroupSettings({
  group,
  close,
  preview,
  execute,
  notify,
}: Props & { group: Group; close: () => void }) {
  const { data: snapshot, error, refetch: reload } = useQuery({
    ...apiQuery<ControlState>(`/api/control-state?section=group&group_id=${group.id}`, preview),
    select: (data) => {
      const found = data.manager.groups.find((g) => g.group_id === group.id);
      if (!found) throw new Error("无法读取此群的当前配置。");
      return found;
    },
  });
  const initializedGroup = useRef<number | null>(null);
  const [welcome, setWelcome] = useState("关");
  const [text, setText] = useState("");
  const [verification, setVerification] = useState("关");
  const [timeout, setTimeoutMinutes] = useState("10");
  const [cleanup, setCleanup] = useState("关");
  const [days, setDays] = useState("30");
  const [level, setLevel] = useState("5");
  const [lockMinutes, setLockMinutes] = useState("10");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    if (!snapshot || initializedGroup.current === group.id) return;
    initializedGroup.current = group.id;
    const s = snapshot.settings;
    setWelcome(
      s?.welcome_enabled == null
        ? "继承"
        : s.welcome_enabled
          ? s.welcome_text ? "text" : "开"
          : "关",
    );
    setText(s?.welcome_text || "");
    setVerification(
      snapshot.verification?.mode === "group" ? "群聊"
        : snapshot.verification?.mode === "private" ? "私聊" : "关",
    );
    setTimeoutMinutes(String(Math.max(1, (snapshot.verification?.timeout_seconds || 600) / 60)));
    setCleanup(s?.auto_cleanup_enabled ? "开" : "关");
    setDays(String(s?.cleanup_inactive_days ?? 30));
    setLevel(String(s?.cleanup_max_level ?? 5));
  }, [snapshot, group.id]);
  const run = async (command: string, confirmation = "") => {
    setBusy(true);
    try {
      await execute(
        "manager_suite",
        `${group.id} ${command}`,
        null,
        confirmation,
      );
    } catch (e) {
      notify((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <Modal
      title="群配置"
      subtitle={groupLabel(group)}
      wide
      onClose={() => {
        if (!busy) close();
      }}
    >
      {error ? (
        <Empty
          title="配置加载失败"
          description={error.message}
          action={<Button onClick={() => void reload()}>重新加载</Button>}
        />
      ) : !snapshot ? (
        <Loading />
      ) : (
        <div className="modal-body">
          <div className="flex flex-wrap gap-2">
            <Badge>问答 {snapshot.qa_count}</Badge>
            <Badge
              tone={snapshot.active_violation_count ? "warning" : "neutral"}
            >
              有效违规 {snapshot.active_violation_count}
            </Badge>
            <Badge>白名单 {snapshot.whitelist.length}</Badge>
            <Badge>验证题 {snapshot.verification_questions.length}</Badge>
          </div>
          <fieldset
            disabled={!!preview || busy}
            className="grid gap-4 sm:grid-cols-2"
          >
            <form
              className="panel grid content-start gap-4 p-5"
              onSubmit={(e) => {
                e.preventDefault();
                const value = welcome === "text" ? text.trim() : welcome;
                if (value) void run(`欢迎 ${value}`);
                else notify("填写欢迎语文本。");
              }}
            >
              <h3 className="font-semibold">欢迎语</h3>
              <p className="text-xs text-muted">设置新成员入群时的欢迎消息。</p>
              <Field label="发送方式">
                <select
                  className="input"
                  value={welcome}
                  onChange={(e) => setWelcome(e.target.value)}
                >
                  <option value="关">关闭</option>
                  <option value="开">开启</option>
                  <option value="继承">继承分组</option>
                  <option value="text">自定义文本</option>
                </select>
              </Field>
              {welcome === "text" && (
                <Field label="欢迎语文本">
                  <textarea
                    className="input min-h-24"
                    value={text}
                    maxLength={2000}
                    required
                    onChange={(e) => setText(e.target.value)}
                  />
                </Field>
              )}
              <Button type="submit" busy={busy}>
                保存欢迎语
              </Button>
            </form>
            <form
              className="panel grid content-start gap-4 p-5"
              onSubmit={(e) => {
                e.preventDefault();
                void run(
                  verification === "关"
                    ? "入群验证 关"
                    : `入群验证 ${verification} ${timeout}`,
                );
              }}
            >
              <h3 className="font-semibold">入群验证</h3>
              <p className="text-xs text-muted">
                选择答题方式和新成员的答题时限。
              </p>
              <Field label="验证方式">
                <select
                  className="input"
                  value={verification}
                  onChange={(e) => setVerification(e.target.value)}
                >
                  <option value="关">关闭验证</option>
                  <option value="群聊">群聊验证</option>
                  <option value="私聊">私聊验证</option>
                </select>
              </Field>
              {verification !== "关" && (
                <Field label="答题时限（分钟）">
                  <input
                    className="input"
                    type="number"
                    min="1"
                    step="1"
                    required
                    value={timeout}
                    onChange={(e) => setTimeoutMinutes(e.target.value)}
                  />
                </Field>
              )}
              <Button type="submit" busy={busy}>
                保存验证设置
              </Button>
            </form>
            <form
              className="panel grid content-start gap-4 p-5"
              onSubmit={(e) => {
                e.preventDefault();
                void run(
                  cleanup === "关"
                    ? "自动清理 关"
                    : `自动清理 开 ${days} ${level}`,
                );
              }}
            >
              <h3 className="font-semibold">自动清理</h3>
              <p className="text-xs text-muted">
                定期清理同时符合未发言天数和等级条件的成员。
              </p>
              <Field label="清理状态">
                <select
                  className="input"
                  value={cleanup}
                  onChange={(e) => setCleanup(e.target.value)}
                >
                  <option value="关">关闭</option>
                  <option value="开">开启</option>
                </select>
              </Field>
              {cleanup === "开" && (
                <div className="grid grid-cols-2 gap-3">
                  <Field label="未发言天数">
                    <input
                      className="input"
                      type="number"
                      min="1"
                      required
                      value={days}
                      onChange={(e) => setDays(e.target.value)}
                    />
                  </Field>
                  <Field label="最高等级">
                    <input
                      className="input"
                      type="number"
                      min="0"
                      required
                      value={level}
                      onChange={(e) => setLevel(e.target.value)}
                    />
                  </Field>
                </div>
              )}
              <Button type="submit" busy={busy}>
                保存清理设置
              </Button>
            </form>
            <form
              className="panel grid content-start gap-4 p-5"
              onSubmit={(e) => {
                e.preventDefault();
                void run(
                  `锁群 ${lockMinutes}`,
                  `确认对 ${groupLabel(group)} 开启全员禁言？`,
                );
              }}
            >
              <h3 className="font-semibold">全员禁言</h3>
              <p className="text-xs text-muted">
                临时开启全员禁言，也可提前解除。
              </p>
              <Field label="锁群分钟数">
                <input
                  className="input"
                  type="number"
                  min="1"
                  required
                  value={lockMinutes}
                  onChange={(e) => setLockMinutes(e.target.value)}
                />
              </Field>
              <Button type="submit" variant="danger" busy={busy}>
                锁群
              </Button>
              <Button busy={busy} onClick={() => run("解锁群")}>
                解除锁群
              </Button>
            </form>
          </fieldset>
        </div>
      )}
      <div className="modal-actions">
        <Button disabled={busy} onClick={close}>
          完成
        </Button>
      </div>
    </Modal>
  );
}
