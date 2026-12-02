import { useState } from "react";
import { post } from "./api";
import { Button, Field, Modal } from "./components";
import type { Group, PageProps } from "./types";

export function useSelection(ids: number[]) {
  const [values, setValues] = useState<number[]>([]);
  const selected = ids.filter((id) => values.includes(id));
  return {
    selected,
    toggle: (id: number) => setValues((current) => current.includes(id)
      ? current.filter((value) => value !== id) : [...current, id]),
    all: () => setValues(selected.length === ids.length ? [] : ids),
    clear: () => setValues([]),
  };
}

export function SelectAll({ count, total, change, label = "全选当前列表" }: {
  count: number; total: number; change: () => void; label?: string;
}) {
  return <label className="selection-control">
    <input type="checkbox" checked={total > 0 && count === total} disabled={!total}
      ref={(input) => { if (input) input.indeterminate = count > 0 && count < total; }}
      onChange={change} />{label}
  </label>;
}

export function GroupBatchActions({ groups, clear, state, preview, notify, refresh }: PageProps & {
  groups: Group[]; clear: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [openedGroups, setOpenedGroups] = useState<Group[]>([]);
  const targets = openedGroups.map((group) => state.groups.find((current) => current.id === group.id) || group);
  const [action, setAction] = useState("assign_group");
  const [destination, setDestination] = useState(String(state.management_groups.find((scope) => scope.primary)?.id || ""));
  const [plugin, setPlugin] = useState("manager_suite");
  const [enabled, setEnabled] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const problem = action === "set_management" && enabled && targets.some((group) => !group.joined)
    ? "启用群管理前，Bot 需要加入所有选中群。"
    : action === "set_plugin" && targets.some((group) => !group.managed)
      ? "请先为所有选中群开启群管理。"
      : action === "set_maa_upload" && enabled && targets.some((group) => !group.joined || !group.managed || !group.plugins.maa_download)
        ? "开启自动上传前，请为所有选中群开启群管理和 MAA 下载插件，并确认 Bot 已加入。" : "";
  const submit = async () => {
    setBusy(true); setError("");
    try {
      const group_ids = targets.map((group) => group.id);
      await post(action === "assign_group" ? "/api/management-groups" : "/api/groups/batch", {
        action, group_ids, confirmed: true,
        ...(action === "assign_group" ? { management_group_id: Number(destination) } : { enabled }),
        ...(action === "set_plugin" ? { plugin } : {}),
      }, preview);
      setOpen(false);
      notify(`已更新 ${group_ids.length} 个群。`, "success");
    } catch (e) {
      setError((e as Error).message);
    } finally {
      try { await refresh(); } catch (e) { notify(`未能刷新群状态：${(e as Error).message}`); }
      setBusy(false);
    }
  };
  return <>
    <span className="text-sm" role="status">已选 {groups.length} 个群</span>
    <Button disabled={!groups.length || !!preview} onClick={() => { setError(""); setOpenedGroups(groups); setOpen(true); }}>批量修改</Button>
    {!!groups.length && <Button variant="ghost" onClick={clear}>清空选择</Button>}
    {open && <Modal title="批量修改群设置" subtitle={`将更新所选 ${targets.length} 个群`} onClose={() => { if (!busy) setOpen(false); }}>
      <form onSubmit={(event) => { event.preventDefault(); if (!busy && !problem) void submit(); }}>
        <fieldset className="modal-body" disabled={busy || !!preview}>
          <p className="text-sm text-muted break-words">{targets.slice(0, 5).map((group) => group.alias || group.name || String(group.id)).join("、")}{targets.length > 5 ? ` 等 ${targets.length} 个群` : ""}</p>
          <Field label="批量操作"><select className="input" aria-label="批量操作" value={action} onChange={(event) => { setAction(event.target.value); setError(""); }}>
            <option value="assign_group">调整所属分组</option><option value="set_management">设置群管理</option>
            <option value="set_plugin">设置插件</option><option value="set_maa_upload">设置 MAA 自动上传</option>
          </select></Field>
          {action === "assign_group" ? <Field label="移入分组"><select className="input" aria-label="移入分组" value={destination} onChange={(event) => setDestination(event.target.value)} required>
            {state.management_groups.map((scope) => <option key={scope.id} value={scope.id}>{scope.name}</option>)}
          </select></Field> : <>
            {action === "set_plugin" && <Field label="插件"><select className="input" aria-label="插件" value={plugin} onChange={(event) => setPlugin(event.target.value)}>
              {state.plugins.filter((item) => item.configurable).map((item) => <option key={item.name} value={item.name}>{item.label}</option>)}
            </select></Field>}
            <Field label="设置为"><select className="input" aria-label="设置为" value={String(enabled)} onChange={(event) => setEnabled(event.target.value === "true")}>
              <option value="true">开启</option><option value="false">关闭</option>
            </select></Field>
          </>}
          {action === "assign_group" && <p className="text-sm text-muted">移入后，选中群将使用目标分组的共享设置，超管后台访问范围也随之改变。</p>}
          {action === "set_management" && !enabled && <p className="text-sm text-muted">关闭后，选中群的群管理与相关插件将停止运行。</p>}
          {problem && <p className="text-sm" role="status">{problem}</p>}
          {error && <p className="text-sm" role="alert">{error}</p>}
        </fieldset>
        <footer className="modal-actions"><Button disabled={busy} onClick={() => setOpen(false)}>取消</Button>
          <Button type="submit" variant="primary" busy={busy} disabled={!!preview || !!problem || !targets.length}>确认修改 {targets.length} 个群</Button></footer>
      </form>
    </Modal>}
  </>;
}
