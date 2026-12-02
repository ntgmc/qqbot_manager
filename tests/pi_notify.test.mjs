import assert from "node:assert/strict";
import { once } from "node:events";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import test from "node:test";
import notify from "../scripts/pi_notify.ts";

async function setup(t, retry = false) {
    const dir = await mkdtemp(join(tmpdir(), "qqbot-pi-test-"));
    const original = process.env.PI_CODING_AGENT_DIR;
    process.env.PI_CODING_AGENT_DIR = dir;
    t.after(async () => {
        if (original === undefined) delete process.env.PI_CODING_AGENT_DIR;
        else process.env.PI_CODING_AGENT_DIR = original;
        await rm(dir, { recursive: true, force: true });
    });
    const requests = [];
    const server = createServer(async (req, res) => {
        const chunks = [];
        for await (const chunk of req) chunks.push(chunk);
        requests.push({ body: JSON.parse(Buffer.concat(chunks)), auth: req.headers.authorization });
        res.writeHead(retry && requests.length === 1 ? 503 : 202, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ status: "accepted" }));
    });
    server.listen(0, "127.0.0.1");
    await once(server, "listening");
    t.after(() => new Promise((resolveClose) => server.close(resolveClose)));
    const config = join(dir, "sender.json");
    await writeFile(config, JSON.stringify({
        url: `http://127.0.0.1:${server.address().port}/integrations/codex/notify`, token: "t".repeat(32),
    }));
    await writeFile(join(dir, "qqbot-notify.json"), JSON.stringify({
        command: [process.env.PYTHON || "python3", resolve("scripts/codex_notify.py"), "--config", config],
    }));
    let now = 1000;
    t.mock.method(performance, "now", () => now);
    const handlers = new Map();
    const warnings = [];
    notify({ on: (event, handler) => handlers.set(event, handler), getSessionName: () => "Pi\n通知测试" });
    const reply = {
        type: "message", id: "reply-1", message: {
            role: "assistant", stopReason: "stop",
            content: [
                { type: "thinking", thinking: "private thinking" },
                { type: "text", text: "# 已完成\n" + "结果".repeat(25_000) },
            ],
        },
    };
    const entries = [
        { type: "message", id: "user-1", message: { role: "user", content: "private prompt" } },
        reply,
        { type: "custom", id: "metadata-1" },
    ];
    const ctx = {
        cwd: "/tmp/project", ui: { notify: (...args) => warnings.push(args) },
        sessionManager: { getBranch: () => entries.slice(), getSessionId: () => "session-1" },
    };
    const emit = (event, values = {}) => handlers.get(event)({ type: event, ...values }, ctx);
    const settle = async (outcome = "completed") => {
        await emit("agent_before_settle", { outcome });
        await emit("agent_settled");
    };
    return { dir, reply, emit, settle, requests, warnings, advance: (ms) => { now += ms; } };
}

test("settled Pi replies include full-run duration after retries and forward safely", async (t) => {
    const { reply, emit, settle, requests, warnings, advance } = await setup(t, true);
    await emit("agent_start");
    await emit("message_end", { message: { ...reply.message, stopReason: "error" } });
    advance(30_000);
    await emit("agent_start");
    await emit("message_end", { message: reply.message });
    advance(31_000);
    assert.equal(requests.length, 0);
    await settle();
    assert.equal(requests.length, 2);
    const payload = requests[1].body;
    assert.equal(payload.type, "agent-turn-complete");
    assert.equal(payload.source, "pi");
    assert.equal(payload["thread-id"], "session-1");
    assert.match(payload["turn-id"], /^[0-9a-f-]{36}$/);
    assert.equal(payload["thread-name"], "Pi 通知测试");
    assert.equal(payload["duration-ms"], 61_000);
    assert.equal(payload.cwd, "/tmp/project");
    assert.equal(payload["last-assistant-message"].slice(0, 40_000), reply.message.content[1].text.slice(0, 40_000));
    assert.ok(payload["last-assistant-message"].length < reply.message.content[1].text.length);
    assert.ok(!JSON.stringify(payload).includes("private"));
    assert.equal(requests[1].auth, `Bearer ${"t".repeat(32)}`);
    assert.deepEqual(requests[0].body, payload);
    await emit("agent_settled");
    assert.equal(requests.length, 2);
    reply.message.stopReason = "length";
    await emit("agent_start");
    await emit("message_end", { message: reply.message });
    advance(500);
    await settle();
    assert.equal(requests[2].body["duration-ms"], 500);
    assert.notEqual(requests[2].body["turn-id"], payload["turn-id"]);
    assert.deepEqual(warnings, []);
});

test("terminal errors and non-manual interruptions notify only after settlement", async (t) => {
    const { reply, emit, settle, requests, warnings, advance } = await setup(t);
    for (const [stopReason, expected] of [["error", "agent-turn-failed"], ["aborted", "agent-turn-interrupted"]]) {
        reply.message.stopReason = stopReason;
        reply.message.errorMessage = "连接失败 https://private.example/api Bearer private-token";
        await emit("agent_start");
        await emit("message_end", { message: reply.message });
        advance(1234);
        const count = requests.length;
        assert.equal(count, stopReason === "error" ? 0 : 1);
        await settle(stopReason);
        const payload = requests.at(-1).body;
        assert.equal(payload.type, expected);
        assert.equal(payload["duration-ms"], 1234);
        assert.equal(payload["last-assistant-message"], null);
        assert.ok(!JSON.stringify(payload).includes("private"));
    }
    assert.deepEqual(warnings, []);
});

test("manual cancellation, stale replies, tool runs and shutdown stay silent", async (t) => {
    const { reply, emit, settle, requests, warnings } = await setup(t);
    for (const stopReason of ["error", "aborted", "stop"]) {
        await emit("agent_start");
        await emit("message_end", { message: { ...reply.message, stopReason } });
        await emit("agent_settled"); // Explicit cancellation skips agent_before_settle.
    }
    await emit("agent_start");
    await settle(); // The only persisted reply belongs to an earlier run.
    for (const stopReason of ["toolUse", "error", "aborted"]) {
        reply.message.stopReason = stopReason;
        await emit("agent_start");
        await emit("message_end", { message: { ...reply.message, stopReason: "stop" } });
        await settle();
    }
    reply.message.stopReason = "stop";
    await emit("agent_start");
    await emit("message_end", { message: reply.message });
    await emit("session_shutdown", { reason: "new" });
    await settle();
    assert.deepEqual(requests, []);
    assert.deepEqual(warnings, []);
});

test("confirmation alerts share a turn ID with the final result and hide prompt contents", async (t) => {
    const { reply, emit, settle, requests } = await setup(t);
    const prompt = { kind: "confirm", title: "private command confirmation" };
    await emit("ui_prompt_start", prompt); // Idle confirmation is outside an agent run.
    await emit("agent_start");
    await emit("tool_execution_start", { toolCallId: "call-1", toolName: "bash", args: { command: "private command" } });
    for (const kind of ["select", "input", "editor", "custom"]) await emit("ui_prompt_start", { ...prompt, kind });
    assert.equal(requests.length, 0);
    await emit("ui_prompt_start", prompt);
    await emit("ui_prompt_start", prompt);
    assert.deepEqual(requests[0].body, requests[1].body);
    const approval = requests[0].body;
    assert.equal(approval.type, "agent-approval-required");
    assert.equal(approval["tool-name"], "bash");
    assert.match(approval["request-id"], /^[0-9a-f]{64}$/);
    assert.equal(approval["duration-ms"], undefined);
    assert.equal(approval["last-assistant-message"], null);
    assert.ok(!JSON.stringify(approval).includes("private"));
    await emit("tool_execution_start", { toolCallId: "call-2", toolName: "read", args: {} });
    await emit("ui_prompt_start", prompt);
    assert.equal(requests[2].body["tool-name"], "交互确认");
    assert.notEqual(requests[2].body["request-id"], approval["request-id"]);
    await emit("tool_execution_end", { toolCallId: "call-2" });
    await emit("tool_execution_end", { toolCallId: "call-1" });
    await emit("ui_prompt_start", { ...prompt, title: "another private confirmation" });
    assert.equal(requests[3].body["tool-name"], "交互确认");
    assert.notEqual(requests[3].body["request-id"], approval["request-id"]);
    await emit("agent_start"); // A queued continuation keeps the same logical turn.
    await emit("message_end", { message: reply.message });
    await settle();
    assert.equal(requests[4].body.type, "agent-turn-complete");
    assert.ok(requests.every((request) => request.body["turn-id"] === approval["turn-id"]));
});

test("manual cancellation and tool-only endings settle queued confirmation alerts silently", async (t) => {
    const { reply, emit, settle, requests } = await setup(t);
    for (const ending of ["manual", "toolUse"]) {
        await emit("agent_start");
        await emit("ui_prompt_start", { kind: "confirm", title: "Confirm" });
        if (ending === "manual") await emit("agent_settled");
        else {
            reply.message.stopReason = "toolUse";
            await emit("message_end", { message: reply.message });
            await settle();
        }
        assert.equal(requests.at(-1).body.type, "agent-turn-cancelled");
        assert.equal(requests.at(-1).body["turn-id"], requests.at(-2).body["turn-id"]);
        const count = requests.length;
        await emit("agent_settled");
        assert.equal(requests.length, count);
    }
});

test("configuration and child-process failures produce only a safe warning", async (t) => {
    const { dir, reply, emit, settle, warnings } = await setup(t);
    const settings = join(dir, "qqbot-notify.json");
    await rm(settings);
    for (const value of [undefined, "private malformed config", '{"command":[]}', '{"command":[123]}',
        JSON.stringify({ command: [join(dir, "private-missing-command")] }),
        JSON.stringify({ command: [process.execPath, "--eval", "process.exit(1)"] })]) {
        if (value !== undefined) await writeFile(settings, value);
        await emit("agent_start");
        await emit("message_end", { message: reply.message });
        await settle();
    }
    assert.equal(warnings.length, 6);
    for (const [message, level] of warnings) {
        assert.equal(level, "warning");
        assert.ok(message.includes("qqbot-notify.json"));
        assert.ok(!message.includes("private"));
    }
});
