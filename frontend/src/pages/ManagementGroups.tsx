import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api, post } from "../api";
import { apiQuery } from "../queries";
import { groupLabel } from "../commands";
import { GroupBatchActions, SelectAll, useSelection } from "../GroupBatchActions";
import { Badge, Button, Empty, Field, Loading, Modal, SectionHead } from "../components";
import type { CapacityReport, Group, ManagementGroupsData, PageProps, Plugin, Preview } from "../types";

type Editor = { kind: "create" } | { kind: "group"; group: Group } |
  { kind: "admin"; userIds: number[] };

function CapacitySummary({ scope, preview }: { scope: { id: number; name: string }; preview: Preview }) {
  const path = `/api/group-capacity?management_group_id=${scope.id}`;
  const query = useQuery({
    ...apiQuery<CapacityReport>(path, preview),
    queryFn: ({ signal }) => api<CapacityReport>(path, { signal, timeoutMs: 60_000 }, preview),
    enabled: false,
  });
  const report = query.data;
  return <section className="panel overflow-hidden" aria-label="群容量">
    <div className="table-toolbar">
      <SectionHead title="群容量" description={`查询「${scope.name}」已开启群管理且 Bot 已加入的群。`}>
        <Button busy={query.isFetching} onClick={() => void query.refetch()}>查询容量</Button>
      </SectionHead>
      {query.error && <p className="mb-3 text-sm" role="alert">{query.error.message}</p>}
      {query.isFetching && <Loading text="正在查询群容量…" />}
      {report ? <div className="grid gap-3" role="status">
        <p className="text-sm text-muted">查询时间：{new Date(report.queried_at * 1000).toLocaleString("zh-CN")}</p>
        <p className="text-sm">已获取容量 {report.group_count} 个群 · 总人数 {report.total_members.toLocaleString()} · 总空位 {report.total_free_slots.toLocaleString()}</p>
        <ul className="flex flex-wrap gap-x-6 gap-y-2 text-sm" aria-label="群人数分布">
          {report.distribution.map((bucket) => <li key={bucket.start}>{bucket.start}–{bucket.end} 人：{bucket.count} 个群</li>)}
        </ul>
        {!!report.unavailable_group_ids.length && <p className="break-words text-sm">未获取容量：{report.unavailable_group_ids.join("、")}</p>}
        {!!report.unjoined_group_ids.length && <p className="break-words text-sm">未加入的预设群：{report.unjoined_group_ids.join("、")}</p>}
      </div> : !query.isFetching && <p className="text-sm text-muted">点击“查询容量”，查看人数分布与最优接收群。</p>}
    </div>
    {report && (report.recommendations.length ? <>
      <h3 className="px-5 pb-3 text-sm font-medium">最优接收群</h3>
      <table className="data-table mobile-table grouping-table">
        <thead><tr><th>排名 / 群聊</th><th>人数 / 容量</th><th>剩余空位</th></tr></thead>
        <tbody>{report.recommendations.map((group, index) => <tr key={group.group_id}>
          <td><p className="font-medium">{index + 1}. {group.name || group.alias || "未命名群"}</p>
            <p className="text-xs text-muted">{group.group_id}{group.alias && group.alias !== group.name ? ` · ${group.alias}` : ""}</p></td>
          <td data-label="人数 / 容量">{group.member_count} / {group.max_member_count}</td>
          <td data-label="剩余空位">{group.free_slots} 人</td>
        </tr>)}</tbody>
      </table>
    </> : <Empty title="暂无可接收群" />)}
  </section>;
}

export function ManagementGroups(props: PageProps) {
  const { state, preview, notify, confirm, refresh } = props;
  const query = useQuery(apiQuery<ManagementGroupsData>("/api/management-groups", preview));
  const [selected, setSelected] = useState<string | null>(null);
  const [section, setSection] = useState("groups");
  const [search, setSearch] = useState("");
  const [editor, setEditor] = useState<Editor | null>(null);
  const [destination, setDestination] = useState("");
  const [adminGroups, setAdminGroups] = useState<number[]>([]);
  const [name, setName] = useState("");
  const [busy, setBusy] = useState("");
  const [error, setError] = useState<{ message: string; target: string } | null>(null);
  const data = query.data;
  const scopes = state.management_groups;
  const selectedValue = selected ?? String(scopes.find((item) => item.primary)?.id || "");
  const scope = scopes.find((item) => String(item.id) === selectedValue);
  const assignment = (id: number) => data?.group_assignments[id] ?? data?.default_group_id;
  const members = state.groups.filter((group) => !group.management_group &&
    (!scope || assignment(group.id) === scope.id));
  const groups = members.filter((group) =>
    `${group.name} ${group.alias} ${group.id}`.toLowerCase().includes(search.trim().toLowerCase()));
  const admins = data?.super_admins.filter((admin) =>
    !scope || admin.management_group_ids.includes(scope.id)) || [];
  const groupSelection = useSelection(groups.map((group) => group.id));
  const adminSelection = useSelection(admins.map((admin) => admin.user_id));
  const eligible = members.filter((group) => group.managed);
  const groupName = (id: number | undefined) => scopes.find((item) => item.id === id)?.name || "未知分组";
  const open = (next: Editor) => {
    setError(null);
    setEditor(next);
  };
  const close = async () => {
    if (busy || !editor) return;
    const original = editor.kind === "admin"
      ? editor.userIds.length === 1 ? data?.super_admins.find((admin) => admin.user_id === editor.userIds[0])?.management_group_ids || [] : [] : [];
    const dirty = editor.kind === "create" ? !!name : editor.kind === "group"
      ? destination !== String(assignment(editor.group.id))
      : adminGroups.length !== original.length || adminGroups.some((id) => !original.includes(id));
    if (!dirty || await confirm("放弃尚未保存的分组设置？")) setEditor(null);
  };
  const save = async (body: object, key = "editor") => {
    setBusy(key);
    setError(null);
    try {
      const result = await post<{ management_group_id?: number }>("/api/management-groups", body, preview);
      setEditor(null);
      if (result.management_group_id) setSelected(String(result.management_group_id));
      notify("分组设置已保存。", "success");
    } catch (e) {
      setError({ message: (e as Error).message, target: key });
    } finally {
      try {
        await refresh();
      } catch (e) {
        notify(`未能刷新分组状态：${(e as Error).message}`);
      }
      setBusy("");
    }
  };
  const setPlugin = async (plugin: Plugin, enabled: boolean) => {
    if (!scope) return;
    const changed = eligible.filter((group) => !!group.plugins[plugin.name] !== enabled).length;
    if (!(await confirm(`在「${scope.name}」分组${enabled ? "启用" : "停用"}「${plugin.label}」？\n将调整 ${changed} 个群的开关。范围为该分组已启用群管理的 ${eligible.length} 个群，包含 Bot 未加入的预设群。`))) return;
    await save({ action: "set_plugin", management_group_id: scope.id,
      plugin: plugin.name, enabled, confirmed: true }, plugin.name);
  };

  if (!data) return query.error ? (
    <Empty title="读取分组失败" description={query.error.message}
      action={<Button onClick={() => void query.refetch()}>重试</Button>} />
  ) : <Loading text="正在加载分组归属…" />;

  return (
    <div className="grid gap-6">
      <section className="panel p-5">
        <SectionHead title="管理分组" description="查看分组，勾选群聊或超管批量调整设置。">
          <Button disabled={!!busy || !!preview} onClick={() => { setName(""); open({ kind: "create" }); }}>新建分组</Button>
        </SectionHead>
        <Field label="查看分组">
          <select className="input max-w-sm" value={selectedValue} onChange={(e) => { setSelected(e.target.value); groupSelection.clear(); adminSelection.clear(); }}>
            <option value="">全部分组</option>
            {scopes.map((item) => <option key={item.id} value={item.id}>{item.name}{item.primary ? "（主分组）" : ""}</option>)}
          </select>
        </Field>
        {scope && <div className="mt-4 flex flex-wrap items-center gap-3">
          <Button disabled={!!busy || !!preview || (scope.primary && error?.target !== "primary")}
            busy={busy === "primary"} onClick={async () => {
              if (await confirm(`将「${scope.name}」设为主分组？\n群容量和其他省略分组名的跨群命令将默认作用于此分组。`))
                await save({ action: "set_primary", management_group_id: scope.id, confirmed: true }, "primary");
            }}>{scope.primary ? "当前主分组" : "设为主分组"}</Button>
          <p className="text-sm text-muted">省略分组名时，群容量和其他跨群命令默认使用主分组。</p>
        </div>}
        {error?.target === "primary" && <p className="mt-3 text-sm" role="alert">{error.message}</p>}
        <div className="mt-5 flex flex-wrap gap-2" role="group" aria-label="分组内容">
          {[["groups", "群聊与容量"], ["admins", "超管权限"], ["plugins", "插件状态"]].map(([key, label]) =>
            <Button key={key} aria-pressed={section === key} variant={section === key ? "primary" : "secondary"}
              onClick={() => setSection(key)}>{label}</Button>)}
        </div>
      </section>

      {section === "groups" && <>
      {scope ? <CapacitySummary key={scope.id} scope={scope} preview={preview} />
        : <section className="panel" aria-label="群容量"><Empty title="选择分组后查询群容量" /></section>}

      <section className="panel overflow-hidden" aria-label="群归属">
        <div className="table-toolbar">
          <SectionHead title={`群归属 · ${groups.length}`}
            description="勾选群聊后，可统一调整分组、群管理、插件和自动上传。" />
          <Field label="搜索群聊">
            <input className="input max-w-sm" type="search" value={search}
              placeholder="群名、群号或别名" onChange={(e) => setSearch(e.target.value)} />
          </Field>
          <div className="bulk-toolbar">
            <SelectAll count={groupSelection.selected.length} total={groups.length} change={groupSelection.all} />
            <GroupBatchActions {...props} groups={groups.filter((group) => groupSelection.selected.includes(group.id))} clear={groupSelection.clear} />
          </div>
        </div>
        {groups.length ? <table className="data-table mobile-table grouping-table">
          <thead><tr><th>群聊</th><th>所属分组</th><th>管理状态</th><th>操作</th></tr></thead>
          <tbody>{groups.map((group) => <tr key={group.id} data-selected={groupSelection.selected.includes(group.id) || undefined}>
            <td><label className="selection-control"><input type="checkbox" aria-label={`选择群 ${group.id}`}
              checked={groupSelection.selected.includes(group.id)} onChange={() => groupSelection.toggle(group.id)} />
              <span><span className="block font-medium">{group.name || group.alias || "未获取群名"}</span><span className="block font-mono text-xs text-muted">{group.id}</span></span></label></td>
            <td data-label="所属分组">{groupName(assignment(group.id))}</td>
            <td data-label="管理状态"><div className="flex flex-wrap gap-2"><Badge tone={group.managed ? "success" : "neutral"}>{group.managed ? "已启用" : "未启用"}</Badge>{!group.joined && <Badge tone="warning">未加入</Badge>}</div></td>
            <td><Button aria-label={`调整群 ${group.id} 的归属`} disabled={!!busy || !!preview} onClick={() => {
              setDestination(String(assignment(group.id))); open({ kind: "group", group });
            }}>调整归属</Button></td>
          </tr>)}</tbody>
        </table> : <Empty title="没有匹配的群聊" description="切换分组或调整搜索内容。" />}
      </section>

      </>}
      {section === "admins" && <section className="panel overflow-hidden" aria-label="超管归属">
        <div className="table-toolbar"><SectionHead title={`超管归属 · ${admins.length}`}
          description="超管仅能在后台查看和操作获授权分组的群，可分配多个分组。" />
          <div className="bulk-toolbar">
            <SelectAll count={adminSelection.selected.length} total={admins.length} change={adminSelection.all} label="全选当前超管" />
            <span className="text-sm">已选 {adminSelection.selected.length} 名超管</span>
            <Button disabled={!adminSelection.selected.length || !!preview || !!busy} onClick={() => {
              setAdminGroups([]); open({ kind: "admin", userIds: adminSelection.selected });
            }}>批量分配分组</Button>
            {!!adminSelection.selected.length && <Button variant="ghost" onClick={adminSelection.clear}>清空选择</Button>}
          </div>
        </div>
        {admins.length ? <table className="data-table mobile-table grouping-table">
          <thead><tr><th>超管 QQ</th><th>所属分组</th><th>操作</th></tr></thead>
          <tbody>{admins.map((admin) => <tr key={admin.user_id} data-selected={adminSelection.selected.includes(admin.user_id) || undefined}>
            <td><label className="selection-control"><input type="checkbox" aria-label={`选择超管 ${admin.user_id}`}
              checked={adminSelection.selected.includes(admin.user_id)} onChange={() => adminSelection.toggle(admin.user_id)} />
              <span className="font-mono">{admin.user_id}</span></label></td>
            <td data-label="所属分组"><div className="flex flex-wrap gap-2">{admin.management_group_ids.length
              ? admin.management_group_ids.map((id) => <Badge key={id}>{groupName(id)}</Badge>)
              : <span className="text-muted">未分组</span>}</div></td>
            <td><Button aria-label={`调整超管 ${admin.user_id} 的归属`} disabled={!!busy || !!preview} onClick={() => {
              setAdminGroups([...admin.management_group_ids]); open({ kind: "admin", userIds: [admin.user_id] });
            }}>调整归属</Button></td>
          </tr>)}</tbody>
        </table> : <Empty title="暂无超管" description={scope ? "该分组尚未分配超管，可切换至全部分组查看。" : "可在运行时配置或超管命令中维护超管名单。"} />}
      </section>}

      {section === "plugins" && <section className="panel overflow-hidden" aria-label="分组插件">
        <div className="table-toolbar"><SectionHead title="分组插件"
          description={scope ? `「${scope.name}」有 ${eligible.length} 个群已启用群管理，批量开关会同时保存并生效。` : "先在页面上方选择一个分组，再批量启用或停用插件。"} /></div>
        {scope ? eligible.length ? <table className="data-table mobile-table grouping-table">
          <thead><tr><th>插件</th><th>分组内启用情况</th><th>操作</th></tr></thead>
          <tbody>{state.plugins.filter((plugin) => plugin.configurable).map((plugin) => {
            const enabled = eligible.filter((group) => group.plugins[plugin.name]).length;
            return <tr key={plugin.name}>
              <td><p className="font-medium">{plugin.label}</p><p className="text-xs text-muted">{plugin.loaded ? "已加载" : "未加载"}</p></td>
              <td data-label="启用群聊">{enabled} / {eligible.length}</td>
              <td><div className="row-actions flex flex-wrap gap-2">
                <Button disabled={!!busy || !!preview || (enabled === eligible.length && error?.target !== plugin.name)} busy={busy === plugin.name}
                  onClick={() => void setPlugin(plugin, true)}>全部启用</Button>
                <Button disabled={!!busy || !!preview || (enabled === 0 && error?.target !== plugin.name)}
                  onClick={() => void setPlugin(plugin, false)}>全部停用</Button>
              </div>
                {error?.target === plugin.name && <p className="mt-2 text-sm" role="alert">{error.message}</p>}
              </td>
            </tr>;
          })}</tbody>
        </table> : <Empty title="该分组没有已启用群管理的群" description="先在群聊管理中开启群管理，再调整群归属。" action={<a className="text-link" href="#groups">前往群聊管理</a>} />
          : <Empty title="选择分组后管理插件" />}
      </section>}

      {editor && <Modal title={editor.kind === "create" ? "新建分组" : editor.kind === "group" ? "调整群归属" : "调整超管归属"}
        subtitle={editor.kind === "group" ? groupLabel(editor.group) : editor.kind === "admin" ? `将更新 ${editor.userIds.length} 名超管：${editor.userIds.join("、")}` : undefined} onClose={close}>
        <form onSubmit={(e) => {
          e.preventDefault();
          if (busy) return;
          void save(editor.kind === "create" ? { action: "create", name }
            : editor.kind === "group" ? { action: "assign_group", group_id: editor.group.id, management_group_id: Number(destination) }
              : { action: "assign_super_admin", user_ids: editor.userIds, management_group_ids: adminGroups });
        }}>
          <div className="modal-body grid gap-4">
            {editor.kind === "create" ? <Field label="分组名称" help="1 至 20 个字符，不含空白，不能只用数字或保留词。">
              <input className="input" name="name" required maxLength={20} value={name} onChange={(e) => setName(e.target.value)} />
            </Field> : editor.kind === "group" ? <Field label="移入分组">
              <select className="input" name="destination" value={destination} onChange={(e) => setDestination(e.target.value)}>
                {scopes.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
              </select>
            </Field> : <fieldset><legend className="mb-3 text-sm font-medium">所属分组（可多选）</legend>
              {scopes.map((item) => <label key={item.id} className="flex min-h-11 items-center gap-3 text-sm">
                <input type="checkbox" name="management_group_ids" value={item.id} className="size-4 accent-accent"
                  checked={adminGroups.includes(item.id)} onChange={(e) => setAdminGroups((current) =>
                    e.target.checked ? [...current, item.id] : current.filter((id) => id !== item.id))} />
                {item.name}{item.primary ? "（主分组）" : ""}
              </label>)}
              <p className="mt-3 text-sm text-muted">保存后将替换所选超管的分组权限；清空选择会撤销他们的全部后台群权限。</p>
            </fieldset>}
            {error && <p className="text-sm" role="alert">{error.message}</p>}
          </div>
          <footer className="modal-actions"><Button disabled={!!busy} onClick={close}>取消</Button>
            <Button type="submit" variant="primary" busy={busy === "editor"} disabled={!!preview}>{editor.kind === "create" ? "新建分组" : "保存归属"}</Button></footer>
        </form>
      </Modal>}
    </div>
  );
}
