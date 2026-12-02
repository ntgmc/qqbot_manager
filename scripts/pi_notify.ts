import { spawn } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { readFile } from "node:fs/promises";
import { homedir } from "node:os";
import { join } from "node:path";
import type { AgentActivityOutcome, ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

export default function (pi: ExtensionAPI) {
    let run: {
        id: string;
        startedAt: number;
        hasAssistant: boolean;
        approvalRequested: boolean;
        outcome?: AgentActivityOutcome;
    } | undefined;
    const tools = new Map<string, string>();

    async function forward(ctx: ExtensionContext, turnId: string, fields: Record<string, unknown>) {
        const payload = {
            ...fields,
            source: "pi",
            "thread-id": ctx.sessionManager.getSessionId(),
            "turn-id": turnId,
            "thread-name": (pi.getSessionName() ?? "").replace(/\s+/g, " ").trim().slice(0, 256),
            cwd: ctx.cwd,
        };
        try {
            const agentDir = process.env.PI_CODING_AGENT_DIR || join(homedir(), ".pi", "agent");
            const settings = JSON.parse(await readFile(join(agentDir, "qqbot-notify.json"), "utf8"));
            const command: unknown = settings.command;
            if (!Array.isArray(command) || !command.length ||
                !command.every((arg): arg is string => typeof arg === "string" && arg.length > 0)) {
                throw new Error("Invalid forwarder command");
            }
            await new Promise<void>((resolve, reject) => {
                const child = spawn(command[0], [...command.slice(1), "--stdin"], {
                    stdio: ["pipe", "ignore", "ignore"],
                    signal: AbortSignal.timeout(45_000),
                    windowsHide: true,
                });
                child.on("error", reject);
                child.on("close", (code) => code === 0 ? resolve() : reject(new Error("Forwarder failed")));
                child.stdin.on("error", reject);
                child.stdin.end(JSON.stringify(payload));
            });
        } catch {
            ctx.ui.notify("Pi 群通知提交失败，请检查 qqbot-notify.json 和通知服务。", "warning");
        }
    }

    pi.on("agent_start", () => {
        run ??= { id: randomUUID(), startedAt: performance.now(), hasAssistant: false, approvalRequested: false };
        run.hasAssistant = false;
        run.outcome = undefined;
        tools.clear();
    });
    pi.on("message_end", (event) => {
        if (run && event.message.role === "assistant") run.hasAssistant = true;
    });
    pi.on("agent_before_settle", (event) => {
        if (run) run.outcome = event.outcome;
    });
    pi.on("tool_execution_start", (event) => {
        tools.set(event.toolCallId, event.toolName);
    });
    pi.on("tool_execution_end", (event) => {
        tools.delete(event.toolCallId);
    });
    pi.on("ui_prompt_start", async (event, ctx) => {
        if (!run || event.kind !== "confirm") return;
        const tool = tools.size === 1 ? [...tools.entries()][0] : undefined;
        const requestId = createHash("sha256").update(JSON.stringify([[...tools.keys()], event.kind, event.title])).digest("hex");
        run.approvalRequested = true;
        await forward(ctx, run.id, {
            type: "agent-approval-required",
            "request-id": requestId,
            "tool-name": tool?.[1] || "交互确认",
        });
    });
    pi.on("agent_settled", async (_event, ctx) => {
        const settled = run;
        run = undefined;
        tools.clear();
        if (!settled) return;
        const durationMs = Math.max(0, Math.round(performance.now() - settled.startedAt));
        // Pi skips the pre-settlement boundary when the run is explicitly cancelled.
        if (!settled.outcome) {
            if (settled.approvalRequested) await forward(ctx, settled.id, { type: "agent-turn-cancelled" });
            return;
        }
        const entry = settled.hasAssistant ? ctx.sessionManager.getBranch().reverse().find(
            (item) => item.type === "message" && item.message.role === "assistant",
        ) : undefined;
        const reply = entry?.type === "message" && entry.message.role === "assistant" ? entry.message : undefined;
        const type = settled.outcome === "error" ? "agent-turn-failed" :
            settled.outcome === "aborted" ? "agent-turn-interrupted" : "agent-turn-complete";
        if (type === "agent-turn-complete" && reply?.stopReason !== "stop" && reply?.stopReason !== "length") {
            if (settled.approvalRequested) await forward(ctx, settled.id, { type: "agent-turn-cancelled" });
            return;
        }
        await forward(ctx, settled.id, {
            type,
            "duration-ms": durationMs,
            "last-assistant-message": type === "agent-turn-complete" ? reply?.content
                .filter((block) => block.type === "text")
                .map((block) => block.text).join("\n") : null,
            ...(reply?.errorMessage ? { "error-message": reply.errorMessage } : {}),
        });
    });
    pi.on("session_shutdown", () => {
        run = undefined;
        tools.clear();
    });
}
