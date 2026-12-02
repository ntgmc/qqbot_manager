import { useEffect, useRef, useState } from "react";
import {
  buildCommand,
  groupLabel,
  managedGroups,
  moduleLabels,
  needsConfirmation,
  needsGroup,
  resultText,
} from "../commands";
import {
  Badge,
  Button,
  Empty,
  Field,
  Icon,
  Loading,
  Modal,
} from "../components";
import type { ControlState, Execute, Module, PageProps } from "../types";

export function Commands({
  state,
  preview,
  control,
  loadControl,
  execute,
  notify,
  selection,
}: PageProps & {
  control: ControlState | null;
  loadControl: (force?: boolean) => Promise<ControlState>;
  execute: Execute;
  selection: { target: Module; index: number } | null;
}) {
  const [target, setTarget] = useState<Module>("manager_suite");
  const [index, setIndex] = useState(0);
  const [groupId, setGroupId] = useState("");
  const [command, setCommand] = useState("");
  const [result, setResult] = useState("");
  const [busy, setBusy] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const modules = Object.keys(control?.commands || {}) as Module[];
  const items = control?.commands[target] || [];
  const item = items[index];
  useEffect(() => {
    if (!control) return;
    if (selection) {
      setTarget(selection.target);
      setIndex(selection.index);
      setCommand(
        control.commands[selection.target]?.[selection.index]?.usage || "",
      );
      input.current?.focus();
    } else if (!control.commands[target]?.length) {
      const available = (Object.keys(control.commands) as Module[]).find(
        (t) => control.commands[t]?.length,
      );
      if (available) {
        setTarget(available);
        setIndex(0);
        setCommand(control.commands[available]?.[0]?.usage || "");
      }
    } else if (!command)
      setCommand(control.commands[target]?.[index]?.usage || "");
  }, [control, selection]);
  if (!control)
    return (
      <div className="panel">
        <Loading text="正在加载当前角色的命令目录…" />
        <div className="pb-5 text-center">
          <Button
            onClick={() =>
              loadControl(true).catch((e: Error) => notify(e.message))
            }
          >
            重试加载
          </Button>
        </div>
      </div>
    );
  if (!modules.length)
    return (
      <div className="panel">
        <Empty title="当前角色没有可用命令" />
      </div>
    );
  return (
    <div className="command-layout">
      <section className="panel overflow-hidden">
        <div className="border-b border-line px-6 py-5">
          <h2 className="font-semibold">执行命令</h2>
          <p className="mt-1 text-xs text-muted">
            选择模板并替换参数，群级命令会自动补全目标群。
          </p>
        </div>
        <form
          onSubmit={async (e) => {
            e.preventDefault();
            setBusy(true);
            try {
              const text = buildCommand(target, item, command, groupId);
              const confirmation = needsConfirmation(target, item, text)
                ? `确认执行“${text}”？`
                : "";
              const data = await execute(
                target,
                text,
                target === "operator_guess" ? Number(groupId) : null,
                confirmation,
              );
              setResult(
                data
                  ? resultText(data.result)
                  : "操作已取消或未完成，请查看提示。",
              );
            } catch (error) {
              setResult((error as Error).message);
              notify((error as Error).message);
            } finally {
              setBusy(false);
            }
          }}
        >
          <fieldset disabled={busy} className="grid gap-5 p-6">
            <div className="grid gap-4 sm:grid-cols-2">
              <Field label="功能模块">
                <select
                  className="input"
                  value={target}
                  onChange={(e) => {
                    const t = e.target.value as Module;
                    setTarget(t);
                    setIndex(0);
                    setCommand(control.commands[t]?.[0]?.usage || "");
                  }}
                >
                  {modules.map((t) => (
                    <option value={t} key={t}>
                      {moduleLabels[t]}
                    </option>
                  ))}
                </select>
              </Field>
              {needsGroup(target, item) && (
                <Field label="目标群">
                  <select
                    className="input"
                    value={groupId}
                    onChange={(e) => setGroupId(e.target.value)}
                    required
                  >
                    <option value="">选择目标群</option>
                    {managedGroups(state.groups).map((g) => (
                      <option value={g.id} key={g.id}>
                        {groupLabel(g)}
                      </option>
                    ))}
                  </select>
                </Field>
              )}
            </div>
            <Field label="命令模板">
              <select
                className="input"
                value={index}
                onChange={(e) => {
                  const next = Number(e.target.value);
                  setIndex(next);
                  setCommand(items[next]?.usage || "");
                }}
              >
                {items.map((c, i) => (
                  <option key={i} value={i}>
                    {c.usage}
                  </option>
                ))}
              </select>
            </Field>
            <Field label="命令与参数" help={item?.description}>
              <input
                ref={input}
                className="input font-mono"
                value={command}
                onChange={(e) => setCommand(e.target.value)}
                placeholder="状态"
                autoComplete="off"
                required
              />
            </Field>
            <div className="flex flex-wrap items-center justify-between gap-3">
              <span className="text-xs text-muted">
                需要确认的操作会先显示预览。
              </span>
              <Button
                variant="primary"
                type="submit"
                busy={busy}
                disabled={!!preview || !state.bot_online}
              >
                <Icon name="commands" />
                执行命令
              </Button>
            </div>
          </fieldset>
        </form>
        <div className="border-t border-line bg-soft px-6 py-5">
          <div className="mb-4 flex items-center gap-2 text-xs text-muted">
            <span className="size-2 rounded-full bg-accent" />
            执行结果
          </div>
          <pre
            className="max-h-96 overflow-auto whitespace-pre-wrap break-words font-mono text-sm"
            role="status"
          >
            {result || "执行命令后，结果会显示在这里。"}
          </pre>
        </div>
      </section>
      <aside className="panel p-5">
        <div className="mb-4 flex items-center justify-between">
          <h2 className="font-semibold">可用命令</h2>
          <Badge>{items.length}</Badge>
        </div>
        <div className="command-list grid gap-1">
          {items.map((c, i) => (
            <button
              key={i}
              type="button"
              className="command-option p-3 text-left"
              aria-pressed={i === index}
              onClick={() => {
                setIndex(i);
                setCommand(c.usage);
                input.current?.focus();
              }}
            >
              <span className="block break-words text-sm font-medium">
                {c.usage}
              </span>
              <span className="mt-1 block text-xs text-muted">
                {c.description}
              </span>
            </button>
          ))}
        </div>
      </aside>
    </div>
  );
}
export function CommandSearch({
  control,
  close,
  select,
}: {
  control: ControlState;
  close: () => void;
  select: (target: Module, index: number) => void;
}) {
  const [query, setQuery] = useState("");
  const [active, setActive] = useState(0);
  const list = useRef<HTMLDivElement>(null);
  const all = (Object.keys(control.commands) as Module[]).flatMap((target) =>
    (control.commands[target] || []).map((item, index) => ({
      ...item,
      target,
      index,
    })),
  );
  const matches = all.filter((c) =>
    `${c.usage} ${c.description} ${moduleLabels[c.target]}`
      .toLowerCase()
      .includes(query.toLowerCase()),
  );
  useEffect(() => {
    list.current
      ?.querySelector(`[data-index="${active}"]`)
      ?.scrollIntoView({ block: "nearest" });
  }, [active]);
  return (
    <Modal
      title="搜索管理命令"
      subtitle="按用途、模块或命令名称搜索"
      onClose={close}
      wide
    >
      <div className="border-b border-line p-5">
        <label className="relative block">
          <Icon name="search" className="absolute left-3 top-3 text-muted" />
          <input
            autoFocus
            className="input pl-10"
            type="search"
            aria-label="搜索管理命令"
            aria-controls="command-results"
            aria-activedescendant={
              matches.length ? `command-option-${active}` : undefined
            }
            role="combobox"
            aria-expanded="true"
            autoComplete="off"
            placeholder="例如：禁言、问答、状态…"
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              setActive(0);
            }}
            onKeyDown={(e) => {
              if (!matches.length) return;
              if (e.key === "ArrowDown" || e.key === "ArrowUp") {
                e.preventDefault();
                setActive(
                  (i) =>
                    (i + (e.key === "ArrowDown" ? 1 : -1) + matches.length) %
                    matches.length,
                );
              }
              if (e.key === "Enter") {
                e.preventDefault();
                const c = matches[active];
                if (c) select(c.target, c.index);
              }
            }}
          />
        </label>
      </div>
      <div
        ref={list}
        id="command-results"
        role="listbox"
        aria-label="命令搜索结果"
        className="grid max-h-[50dvh] gap-1 overflow-auto p-3"
      >
        {matches.length ? (
          matches.map((c, i) => (
            <button
              type="button"
              tabIndex={-1}
              role="option"
              aria-selected={i === active}
              id={`command-option-${i}`}
              data-index={i}
              className={`command-option rounded-lg p-3 text-left ${i === active ? "bg-[var(--accent-soft)]" : "hover:bg-soft"}`}
              key={`${c.target}-${c.index}`}
              onClick={() => select(c.target, c.index)}
            >
              <strong className="block break-words text-sm font-medium">
                {c.usage}
              </strong>
              <span className="text-xs text-muted">
                {moduleLabels[c.target]} · {c.description}
              </span>
            </button>
          ))
        ) : (
          <Empty
            title="没有匹配的命令"
            description="试试其他命令名称、用途或模块。"
          />
        )}
      </div>
      <div className="flex justify-between border-t border-line px-5 py-3 text-xs text-muted">
        <span aria-live="polite">{matches.length} 条命令</span>
        <span>↑ ↓ 选择 · Enter 填入 · Esc 关闭</span>
      </div>
    </Modal>
  );
}
