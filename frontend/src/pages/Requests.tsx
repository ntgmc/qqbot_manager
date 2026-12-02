import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { post } from "../api";
import { apiQuery } from "../queries";
import { Button, Empty, Field, Loading, Modal, SectionHead, Switch } from "../components";
import type { PageProps } from "../types";

type Kind = "friend" | "invitation";
type Action = "ignore" | "accept" | "review" | "reject";
const kinds: Record<Kind, string> = { friend: "好友", invitation: "入群" };
const actions: Record<Action, string> = {
  ignore: "不处理", accept: "同意", review: "审核", reject: "拒绝",
};
interface PendingRequest {
  id: number;
  kind: Kind;
  group_id: number | null;
  initiator_id: number;
  comment: string;
  created_at: number;
}
interface RequestState {
  settings: Record<Kind, { action: Action; notify: boolean | number }>;
  pending: PendingRequest[];
}

export function Requests({ state, preview, notify, confirm }: PageProps) {
  const queryClient = useQueryClient();
  const options = apiQuery<RequestState>("/api/request-manager", preview);
  const { data, error } = useQuery(options);
  const [busy, setBusy] = useState(false);
  const [reject, setReject] = useState<PendingRequest | null>(null);
  const [reason, setReason] = useState("");
  const execute = async (command: string, confirmed = false) => {
    setBusy(true);
    try {
      const result = await post<{ result: string }>("/api/request-manager", { command, confirmed }, preview);
      notify(result.result, "info");
      setReject(null);
      try {
        await queryClient.invalidateQueries(
          { queryKey: options.queryKey, exact: true }, { throwOnError: true },
        );
      } catch (e) {
        notify(`已收到操作结果，但未能刷新请求列表：${(e as Error).message}`);
      }
    } catch (e) {
      notify((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  if (error) return <Empty title="请求管理加载失败" description={error.message} />;
  if (!data) return <Loading />;
  return (
    <div className="settings-page">
      <section className="panel p-5 sm:p-6">
        <SectionHead title="处理规则" description="好友请求与 Bot 入群邀请分别设置。选择“审核”后，可在下方逐条处理。" />
        <fieldset disabled={!!preview || busy} className="request-rules" aria-busy={busy}>
          {(Object.keys(kinds) as Kind[]).map((kind) => (
            <div key={kind} className="request-rule">
              <Field label={kind === "friend" ? "好友请求" : "Bot 入群邀请"}>
                <select className="input" aria-label={kind === "friend" ? "好友请求" : "Bot 入群邀请"} value={data.settings[kind].action}
                  onChange={async (e) => {
                    const action = e.target.value as Action;
                    if ((action === "accept" || action === "reject") && !(await confirm(
                      `将后续${kinds[kind]}请求自动${actions[action]}？`,
                    ))) return;
                    await execute(`请求管理 ${kinds[kind]} ${actions[action]}`);
                  }}>
                  {(Object.keys(actions) as Action[]).map((action) => (
                    <option key={action} value={action}>{actions[action]}</option>
                  ))}
                </select>
              </Field>
              <label className="flex items-center justify-between gap-4 text-sm">
                私聊通知 Bot 所有者
                <Switch label={`${kinds[kind]}请求私聊通知`} checked={!!data.settings[kind].notify}
                  disabled={!!preview || busy}
                  change={(enabled) => execute(`请求管理 ${kinds[kind]} 通知 ${enabled ? "开" : "关"}`)} />
              </label>
            </div>
          ))}
        </fieldset>
      </section>
      <section className="panel p-5 sm:p-6">
        <SectionHead title={`待审核 · ${data.pending.length}`} description="显示最近 50 条待审请求。修改处理规则后，已有请求仍需逐条审核。" />
        {!state.bot_online && <p className="mb-4 text-sm text-muted">Bot 当前离线，恢复连接后可审核请求。</p>}
        {data.pending.length ? <div className="grid gap-4">
          {data.pending.map((row) => (
            <article key={row.id} className="request-row">
              <div className="min-w-0 flex-1 break-words">
                <p className="font-medium">#{row.id} · {row.kind === "friend" ? "好友请求" : `Bot 加入群 ${row.group_id}`}</p>
                <p className="mt-1 text-sm text-muted">{row.kind === "friend" ? "申请人" : "邀请人"}：{row.initiator_id} · {new Date(row.created_at * 1000).toLocaleString()}</p>
                {row.comment && <p className="mt-2 whitespace-pre-wrap text-sm">{row.comment}</p>}
              </div>
              <div className="flex gap-2">
                <Button disabled={!!preview || busy || !state.bot_online} onClick={async () => {
                  if (await confirm(`同意待审请求 #${row.id}？`)) await execute(`请求管理 同意 ${row.id}`, true);
                }}>同意</Button>
                <Button disabled={!!preview || busy || !state.bot_online} onClick={() => { setReason(""); setReject(row); }}>拒绝</Button>
              </div>
            </article>
          ))}
        </div> : <Empty title="没有待审核请求" description="将处理方式设为“审核”后，新请求会显示在这里。" />}
      </section>
      {reject && <Modal title={`拒绝待审请求 #${reject.id}`} closeOnBackdrop={false} onClose={() => { if (!busy) setReject(null); }}>
        <form onSubmit={async (e) => {
          e.preventDefault();
          await execute(`请求管理 拒绝 ${reject.id}${reason.trim() ? ` ${reason.trim()}` : ""}`, true);
        }}>
          <fieldset className="modal-body" disabled={busy || !!preview}>
            <Field label="拒绝理由（可选）" help="最多 200 字；Bot 入群邀请不支持向平台附带拒绝理由。">
              <textarea className="input" maxLength={200} value={reason} onChange={(e) => setReason(e.target.value)} />
            </Field>
            <Button type="submit" variant="primary" busy={busy}>确认拒绝</Button>
          </fieldset>
        </form>
      </Modal>}
    </div>
  );
}
