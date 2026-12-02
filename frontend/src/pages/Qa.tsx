import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiQuery } from "../queries";
import { api, apiPath, post } from "../api";
import { groupLabel, managedGroups } from "../commands";
import {
  Badge,
  Button,
  Empty,
  Field,
  Icon,
  Loading,
  Modal,
  SectionHead,
} from "../components";
import type { AnswerBlock, PageProps, QaData, QaEntry } from "../types";

type DraftBlock =
  | { key: number; type: "text"; text: string }
  | {
      key: number;
      type: "image";
      filename?: string;
      file?: File;
      previewUrl?: string;
    };
const matchLabels = { exact: "精确", fuzzy: "模糊", regex: "正则" };

export function Qa({
  state,
  preview,
  notify,
  confirm,
  active,
}: PageProps & { active: boolean }) {
  const queryClient = useQueryClient();
  const scopes = [
    ...managedGroups(state.groups).map((g) => ({
      value: `group:${g.id}`,
      label: `群问答 · ${groupLabel(g)}`,
    })),
    ...state.management_groups.map((g) => ({
      value: `management_group:${g.id}`,
      label: `分组问答 · ${g.name}${g.primary ? "（主分组）" : ""}`,
    })),
  ];
  const [selected, setSelected] = useState("");
  const scope = scopes.some((s) => s.value === selected)
    ? selected
    : scopes[0]?.value || "";
  const [scopeType, scopeId] = scope.split(":");
  const scopeBody = { scope_type: scopeType, scope_id: Number(scopeId) };
  const options = apiQuery<QaData>(
    `/api/qa?${new URLSearchParams({ scope_type: scopeType, scope_id: scopeId })}`,
    preview,
  );
  const { data, error } = useQuery({ ...options, enabled: active && !!scope });
  const reload = () => queryClient.invalidateQueries({ queryKey: ["api", preview] });
  const [query, setQuery] = useState("");
  const [editor, setEditor] = useState<{
    entry: QaEntry | null;
    scope: string;
  } | null>(null);
  const [accessMode, setAccessMode] = useState("all");
  const [restricted, setRestricted] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    setAccessMode(data?.setting?.access_mode || "all");
    setRestricted(data?.setting?.restricted_message || "");
  }, [data, scope]);
  const entries =
    data?.entries.filter((e) =>
      `${e.question} ${e.answer_text}`
        .toLowerCase()
        .includes(query.toLowerCase()),
    ) || [];
  return (
    <>
      <section className="panel overflow-hidden">
        <div className="table-toolbar">
          <SectionHead
            title="问答规则"
            description="按群聊或管理分组维护回复内容。"
          >
            <Button
              variant="primary"
              disabled={!scope || !!preview || !data}
              onClick={() => setEditor({ entry: null, scope })}
            >
              <Icon name="plus" />
              新增问答
            </Button>
          </SectionHead>
          <div className="grid gap-4 md:grid-cols-2">
            <Field label="群聊或分组">
              <select
                className="input"
                value={scope}
                disabled={!scopes.length}
                onChange={(e) => setSelected(e.target.value)}
              >
                {scopes.map((s) => (
                  <option value={s.value} key={s.value}>
                    {s.label}
                  </option>
                ))}
              </select>
            </Field>
            <Field label="搜索规则">
              <input
                type="search"
                className="input"
                placeholder="搜索问题或答案…"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
              />
            </Field>
          </div>
        </div>
        {data?.setting && state.capabilities.qa_permission && (
          <form
            className="border-y border-line bg-soft p-5 sm:p-6"
            onSubmit={async (e) => {
              e.preventDefault();
              setBusy(true);
              try {
                await post(
                  "/api/qa-permission",
                  {
                    ...scopeBody,
                    access_mode: accessMode,
                    restricted_message:
                      accessMode === "manager" ? restricted : "",
                  },
                  preview,
                );
                notify("问答触发权限已保存。", "success");
                await reload();
              } catch (e) {
                notify((e as Error).message);
              } finally {
                setBusy(false);
              }
            }}
          >
            <fieldset
              disabled={!!preview || busy}
              className="flex flex-wrap items-end gap-4"
            >
              <div className="w-full sm:w-36">
                <Field label="触发权限">
                  <select
                    className="input"
                    value={accessMode}
                    onChange={(e) => {
                      setAccessMode(e.target.value);
                      if (e.target.value !== "manager") setRestricted("");
                    }}
                  >
                    <option value="all">全员</option>
                    <option value="manager">仅管理</option>
                    <option value="disabled">关闭</option>
                  </select>
                </Field>
              </div>
              {accessMode === "manager" && (
                <div className="min-w-0 flex-1">
                  <Field label="拦截提示">
                    <input
                      className="input"
                      value={restricted}
                      maxLength={1000}
                      placeholder="仅管理可用。"
                      onChange={(e) => setRestricted(e.target.value)}
                    />
                  </Field>
                </div>
              )}
              <Button type="submit" busy={busy}>
                保存权限
              </Button>
            </fieldset>
          </form>
        )}
        {!scope ? (
          <Empty
            title="没有可管理问答的群聊或分组"
            description="请先让 Bot 加入群聊并启用群管理，或配置管理分组。"
          />
        ) : error ? (
          <Empty
            title="问答加载失败"
            description={error.message}
            action={<Button onClick={() => void reload()}>重试</Button>}
          />
        ) : !data ? (
          <Loading text="正在加载所选群聊或分组的问答…" />
        ) : entries.length ? (
          <div className="table-scroll" role="region" aria-label="问答规则列表" tabIndex={0}>
            <table className="data-table mobile-table qa-table">
              <thead>
                <tr>
                  <th>问题 / 匹配</th>
                  <th>答案</th>
                  <th>更新时间</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {entries.map((entry) => (
                  <tr key={entry.id}>
                    <td className="min-w-44">
                      <p className="font-medium">{entry.question}</p>
                      <div className="mt-2 flex items-center gap-2">
                        <Badge>{matchLabels[entry.match_mode]}</Badge>
                        <span className="font-mono text-xs text-muted">
                          #{entry.id}
                        </span>
                      </div>
                    </td>
                    <td data-label="答案" className="min-w-48 max-w-md">
                      <p className="line-clamp-3 whitespace-pre-wrap break-words text-muted">
                        {entry.answer_text || "仅图片"}
                      </p>
                      {entry.image_count > 0 && (
                        <Badge tone="accent">{entry.image_count} 张图片</Badge>
                      )}
                    </td>
                    <td data-label="更新时间" className="whitespace-nowrap text-xs text-muted">
                      {new Date(entry.updated_at * 1000).toLocaleString(
                        "zh-CN",
                      )}
                    </td>
                    <td>
                      <div className="row-actions flex gap-2">
                        <Button
                          disabled={!!preview}
                          onClick={() => setEditor({ entry, scope })}
                        >
                          编辑
                        </Button>
                        <Button
                          variant="ghost"
                          disabled={!!preview || busy}
                          onClick={async () => {
                            if (
                              !(await confirm(
                                `删除问答 #${entry.id}“${entry.question}”？`,
                              ))
                            )
                              return;
                            setBusy(true);
                            try {
                              await api(
                                `/api/qa/${entry.id}`,
                                {
                                  method: "DELETE",
                                  body: JSON.stringify(scopeBody),
                                },
                                preview,
                              );
                              await reload();
                            } catch (e) {
                              notify((e as Error).message);
                            } finally {
                              setBusy(false);
                            }
                          }}
                        >
                          删除
                        </Button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <Empty
            title={query ? "没有匹配的规则" : "还没有问答规则"}
            description={
              query
                ? "试试其他问题或答案关键词。"
                : "点击“新增问答”，填写常见问题和回复内容。"
            }
          />
        )}
      </section>
      {editor && data && (
        <QaEditor
          key={`${editor.scope}-${editor.entry?.id || "new"}`}
          entry={editor.entry}
          scope={editor.scope}
          label={
            scopes.find((s) => s.value === editor.scope)?.label || editor.scope
          }
          limits={data.limits}
          preview={preview}
          confirm={confirm}
          notify={notify}
          close={() => setEditor(null)}
          saved={() => {
            setEditor(null);
            void reload();
          }}
        />
      )}
    </>
  );
}

function QaEditor({
  entry,
  scope,
  label,
  limits,
  preview,
  confirm,
  notify,
  close,
  saved,
}: {
  entry: QaEntry | null;
  scope: string;
  label: string;
  limits: QaData["limits"];
  preview: PageProps["preview"];
  confirm: PageProps["confirm"];
  notify: PageProps["notify"];
  close: () => void;
  saved: () => void;
}) {
  const [question, setQuestion] = useState(entry?.question || "");
  const [mode, setMode] = useState<QaEntry["match_mode"]>(
    entry?.match_mode || "exact",
  );
  const [blocks, setBlocks] = useState<DraftBlock[]>(
    (entry?.answer_content || [{ type: "text", text: "" }]).map(
      (block, key) => ({ ...block, key }),
    ),
  );
  const nextKey = useRef(blocks.length);
  const urls = useRef(new Set<string>());
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const uploads = useRef<HTMLInputElement>(null);
  useEffect(
    () => () => {
      urls.current.forEach((url) => URL.revokeObjectURL(url));
    },
    [],
  );
  useEffect(() => {
    const handler = (e: BeforeUnloadEvent) => {
      if (dirty) {
        e.preventDefault();
        e.returnValue = "";
      }
    };
    window.addEventListener("beforeunload", handler);
    return () => window.removeEventListener("beforeunload", handler);
  }, [dirty]);
  const dismiss = async () => {
    if (busy) return;
    if (!dirty || (await confirm("问答内容尚未保存，确认关闭并放弃修改？"))) close();
  };
  const update = (items: DraftBlock[]) => {
    setBlocks(items);
    setDirty(true);
  };
  const move = (index: number, offset: number) => {
    const items = [...blocks];
    [items[index], items[index + offset]] = [
      items[index + offset],
      items[index],
    ];
    update(items);
  };
  const addImages = (files: File[]) => {
    if (!files.length) return;
    if (
      files.length + blocks.filter((b) => b.type === "image").length >
      limits.max_images
    ) {
      notify(`每条问答最多上传 ${limits.max_images} 张图片。`);
      return;
    }
    const invalid = files.find(
      (file) =>
        (file.type && !file.type.startsWith("image/")) ||
        file.size > limits.max_image_bytes,
    );
    if (invalid) {
      notify(`图片“${invalid.name}”格式无效或超过大小限制。`);
      return;
    }
    const items: DraftBlock[] = files.map((file) => {
      const previewUrl = URL.createObjectURL(file);
      urls.current.add(previewUrl);
      return { type: "image", file, previewUrl, key: nextKey.current++ };
    });
    update([...blocks, ...items]);
  };
  return (
    <Modal
      title={entry ? `编辑问答 #${entry.id}` : "新增问答"}
      subtitle={label}
      onClose={() => void dismiss()}
      closeOnBackdrop={false}
      wide
    >
      <form
        onSubmit={async (e) => {
          e.preventDefault();
          if (!question.trim()) {
            notify("问题不能为空。");
            return;
          }
          if (!blocks.some((b) => b.type === "image" || b.text.trim())) {
            notify("答案至少包含一段文字或一张图片。");
            return;
          }
          setBusy(true);
          try {
            const [scopeType, scopeId] = scope.split(":");
            const body = new FormData();
            body.append("scope_type", scopeType);
            body.append("scope_id", scopeId);
            body.append("question", question);
            body.append("match_mode", mode);
            let uploadIndex = 0;
            const content: (
              | AnswerBlock
              | { type: "image"; upload_index: number }
            )[] = blocks.map((block) => {
              if (block.type === "text")
                return { type: "text", text: block.text };
              if (block.filename)
                return { type: "image", filename: block.filename };
              if (!block.file) throw new Error("图片内容无效，请重新上传。");
              const index = uploadIndex++;
              body.append(`image_${index}`, block.file, block.file.name);
              return { type: "image", upload_index: index };
            });
            body.append("answer_content", JSON.stringify(content));
            await api(
              entry ? `/api/qa/${entry.id}` : "/api/qa",
              { method: entry ? "PUT" : "POST", body },
              preview,
            );
            setDirty(false);
            saved();
          } catch (e) {
            notify((e as Error).message);
          } finally {
            setBusy(false);
          }
        }}
      >
        <fieldset className="modal-body" disabled={busy || !!preview}>
          <div className="grid gap-4 sm:grid-cols-[150px_1fr]">
            <Field label="匹配方式">
              <select
                className="input"
                value={mode}
                onChange={(e) => {
                  setMode(e.target.value as QaEntry["match_mode"]);
                  setDirty(true);
                }}
              >
                {Object.entries(matchLabels).map(([value, text]) => (
                  <option key={value} value={value}>
                    {text}
                  </option>
                ))}
              </select>
            </Field>
            <Field label="问题">
              <input
                className="input"
                autoFocus
                required
                value={question}
                placeholder="群规是什么"
                onChange={(e) => {
                  setQuestion(e.target.value);
                  setDirty(true);
                }}
              />
            </Field>
          </div>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <h3 className="font-medium">答案内容</h3>
            <div className="flex gap-2">
              <Button
                onClick={() =>
                  update([
                    ...blocks,
                    { type: "text", text: "", key: nextKey.current++ },
                  ])
                }
              >
                <Icon name="plus" className="size-4" />
                添加文字
              </Button>
              <Button onClick={() => uploads.current?.click()}>上传图片</Button>
              <input
                className="sr-only"
                ref={uploads}
                type="file"
                aria-label="上传答案图片"
                accept="image/*"
                multiple
                onChange={(e) => {
                  addImages(Array.from(e.target.files || []));
                  e.target.value = "";
                }}
              />
            </div>
          </div>
          <div className="grid gap-4">
            {blocks.map((block, index) => (
              <div
                className="rounded-xl border border-line bg-soft p-4"
                key={block.key}
              >
                <div className="mb-3 flex items-center justify-between">
                  <Badge>
                    {index + 1} · {block.type === "text" ? "文字" : "图片"}
                  </Badge>
                  <div className="flex gap-1">
                    <Button
                      variant="ghost"
                      aria-label={`上移第 ${index + 1} 段`}
                      disabled={index === 0}
                      onClick={() => move(index, -1)}
                    >
                      ↑
                    </Button>
                    <Button
                      variant="ghost"
                      aria-label={`下移第 ${index + 1} 段`}
                      disabled={index === blocks.length - 1}
                      onClick={() => move(index, 1)}
                    >
                      ↓
                    </Button>
                    <Button
                      variant="ghost"
                      aria-label={`删除第 ${index + 1} 段`}
                      onClick={() => {
                        if (block.type === "image" && block.previewUrl) {
                          URL.revokeObjectURL(block.previewUrl);
                          urls.current.delete(block.previewUrl);
                        }
                        update(blocks.filter((b) => b.key !== block.key));
                      }}
                    >
                      删除
                    </Button>
                  </div>
                </div>
                {block.type === "text" ? (
                  <textarea
                    className="input min-h-28 resize-y"
                    aria-label={`第 ${index + 1} 段答案文字`}
                    placeholder="输入这一段答案文字…"
                    value={block.text}
                    onChange={(e) =>
                      update(
                        blocks.map((b) =>
                          b.key === block.key
                            ? { ...block, text: e.target.value }
                            : b,
                        ),
                      )
                    }
                  />
                ) : (
                  <img
                    className="max-h-64 max-w-full rounded-lg object-contain"
                    alt={`第 ${index + 1} 段答案图片预览`}
                    src={
                      block.previewUrl ||
                      apiPath(
                        `/api/qa/${entry?.id}/images/${encodeURIComponent(block.filename || "")}`,
                        preview,
                      )
                    }
                  />
                )}
              </div>
            ))}
          </div>
          {!blocks.length && (
            <Empty title="暂无答案内容" description="添加文字或上传图片。" />
          )}
          <p className="text-xs text-muted">
            答案按从上到下的顺序发送；最多 {limits.max_images} 张图片，单张不超过{" "}
            {Math.ceil(limits.max_image_bytes / 1024 / 1024)} MB。
          </p>
        </fieldset>
        <div className="modal-actions">
          <Button disabled={busy} onClick={() => void dismiss()}>
            取消
          </Button>
          <Button
            type="submit"
            variant="primary"
            busy={busy}
            disabled={!!preview}
          >
            {entry ? "保存修改" : "新增规则"}
          </Button>
        </div>
      </form>
    </Modal>
  );
}
