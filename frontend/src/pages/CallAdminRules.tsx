import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { post } from "../api";
import { apiQuery } from "../queries";
import { Button, Field, Loading, SectionHead } from "../components";
import type { PageProps } from "../types";

interface Rules {
  fixed_keyword: string;
  keywords: string[];
  reminder_patterns: string[];
  keyword_pattern: string;
}

export function CallAdminRules({ preview, notify, refresh }: Pick<PageProps, "preview" | "notify" | "refresh">) {
  const { data: rules, error: loadError } = useQuery(apiQuery<Rules>("/api/call-admin-rules", preview));
  const [keywordDraft, setKeywords] = useState<string | null>(null);
  const [patternDraft, setPatterns] = useState<string | null>(null);
  const keywords = keywordDraft ?? rules?.keywords.join("\n") ?? "";
  const patterns = patternDraft ?? rules?.reminder_patterns.join("\n") ?? "";
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState("");

  const save = async (kind: "keywords" | "reminder_patterns") => {
    setBusy(true);
    setError("");
    setResult("");
    try {
      await post("/api/runtime-config", {
        action: "set",
        name: `call_admin.call_admin_${kind}`,
        value: kind === "keywords"
          ? keywords.split(/[\n,，]+/).map((word) => word.trim()).filter(Boolean).join(",")
          : JSON.stringify(patterns.trim() ? patterns.trim().split(/\r?\n/) : []),
      }, preview);
      setResult(kind === "keywords" ? "召唤关键词已保存并生效。" : "冲突提示正则已保存并生效。");
      try {
        await refresh();
        if (kind === "keywords") setKeywords(null);
        else setPatterns(null);
      } catch (e) {
        notify(`规则已保存，但刷新状态失败：${(e as Error).message}`);
      }
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="panel settings-section" aria-label="管理召唤匹配规则">
      <SectionHead
        title="管理召唤匹配规则"
        description="设置召唤词和冲突提示规则，保存后生效。仅 Bot 所有者可编辑。"
      />
      {(error || loadError) && <p className="mb-4 text-sm" role="alert">{error || loadError?.message}</p>}
      {!rules ? (!loadError && <Loading text="正在加载匹配规则…" />) : (
        <div className="grid gap-5">
          <p className="text-sm text-muted">固定命令：<code>@Bot {rules.fixed_keyword} [说明]</code>，始终可用。</p>
          <form onSubmit={(e) => { e.preventDefault(); void save("keywords"); }}>
            <fieldset disabled={busy || !!preview} className="grid gap-3">
              <Field label="召唤关键词" help="每行一个，也可用逗号分隔；1 至 20 个，每个不超过 20 字。">
                <textarea className="input min-h-32 font-mono" required value={keywords}
                  onChange={(e) => setKeywords(e.target.value)} />
              </Field>
              <div><Button type="submit" variant="primary" busy={busy}>保存召唤关键词</Button></div>
            </fieldset>
          </form>
          <form onSubmit={(e) => { e.preventDefault(); void save("reminder_patterns"); }}>
            <fieldset disabled={busy || !!preview} className="grid gap-3">
              <Field label="冲突提示正则" help="每行一条，最多 20 条，每条不超过 500 字；留空关闭冲突语句提示。仅用于未提及 Bot 的消息，从消息开头匹配。">
                <textarea className="input min-h-52 font-mono text-sm" spellCheck={false} value={patterns}
                  onChange={(e) => setPatterns(e.target.value)} />
              </Field>
              <div><Button type="submit" variant="primary" busy={busy}>保存冲突提示正则</Button></div>
            </fieldset>
          </form>
          <details>
            <summary className="cursor-pointer text-sm font-medium">查看关键词的完整匹配表达式</summary>
            <p className="mt-3 text-sm text-muted">由关键词自动生成，修改上方关键词后更新。</p>
            <pre className="mt-3 whitespace-pre-wrap break-all rounded-xl bg-soft p-4 font-mono text-xs leading-6">{rules.keyword_pattern}</pre>
          </details>
        </div>
      )}
      {result && <p className="mt-4 text-sm text-muted" role="status">{result}</p>}
    </section>
  );
}
