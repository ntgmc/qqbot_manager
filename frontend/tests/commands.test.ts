import assert from "node:assert/strict";
import test from "node:test";
import {
  buildCommand,
  managedGroups,
  memberCommand,
  needsConfirmation,
  viewAllowed,
} from "../src/commands.ts";
import { api, apiPath, ApiError, post } from "../src/api.ts";
import type { Capabilities, Group } from "../src/types.ts";

test("group commands preserve direct management entries and spaced/compact input", () => {
  const item = { usage: "禁言", description: "", scope: "group" };
  for (const text of ["禁言 123 10", "禁言123 10"]) {
    assert.equal(
      buildCommand("manager_suite", item, text, "2101"),
      `2101 ${text}`,
    );
  }
  assert.equal(
    buildCommand("manager_suite", item, "2101 禁言 123 10", "2101"),
    "2101 禁言 123 10",
  );
  assert.equal(
    buildCommand(
      "manager_suite",
      { ...item, direct_management_entry: true },
      "拉黑 123",
      "",
    ),
    "拉黑 123",
  );
  assert.throws(
    () => buildCommand("manager_suite", item, "禁言 123 10", ""),
  );
  assert.equal(
    buildCommand(
      "manager_suite",
      { usage: "状态", description: "" },
      "状态123",
      "",
    ),
    "状态123",
  );
  assert.throws(
    () => buildCommand("operator_guess", undefined, "状态", ""),
  );
});

test("member actions validate targets and retain durations and reasons", () => {
  assert.equal(memberCommand("mute", "123,456", "10", ""), "禁言 123,456 10");
  assert.equal(memberCommand("unmute", "123", "", ""), "禁言 123 0");
  assert.equal(
    memberCommand("warn", "123,456", "", "刷屏"),
    "警告 123,456 刷屏",
  );
  assert.equal(memberCommand("kick", "123", "", ""), "踢 123");
  for (const invalid of [
    "",
    "0",
    "123,123",
    "123,@成员",
    "123,",
    "123 456",
    "01",
  ]) {
    assert.throws(() => memberCommand("mute", invalid, "10", ""));
  }
  for (const duration of ["", "0", "-1", "1.5", "43201"])
    assert.throws(() => memberCommand("mute", "123", duration, ""));
});

test("notification-only users see only their notification page", () => {
  const capabilities = {
    group_management: false, codex_notify: true, plugin_overview: false,
    runtime_config: false, permission_preview: false,
  } as Capabilities;
  assert.equal(viewAllowed("codex", capabilities), true);
  for (const view of ["overview", "groups", "grouping", "qa", "commands", "plugins", "settings", "permissions", "requests"] as const)
    assert.equal(viewAllowed(view, capabilities), false);
  assert.equal(viewAllowed("codex", { ...capabilities, codex_notify: false }), false);
});

test("role visibility, joined group selection and dangerous command confirmation", () => {
  const capabilities = {
    group_management: true,
    codex_notify: false,
    plugin_overview: false,
    runtime_config: false,
    permission_preview: false,
  } as Capabilities;
  for (const view of ["plugins", "settings", "permissions"] as const)
    assert.equal(viewAllowed(view, capabilities), false);
  assert.equal(viewAllowed("groups", capabilities), true);
  assert.equal(viewAllowed("grouping", capabilities), false);
  assert.equal(viewAllowed("grouping", { ...capabilities, configure_groups: true }), true);
  assert.equal(viewAllowed("requests", capabilities), false);
  assert.equal(viewAllowed("requests", { ...capabilities, request_manager: true }), true);
  const groups = [
    { id: 1, joined: true, managed: true, management_group: false },
    { id: 2, joined: false, managed: true, management_group: false },
    { id: 3, joined: true, managed: true, management_group: true },
  ] as Group[];
  assert.deepEqual(
    managedGroups(groups).map((g) => g.id),
    [1],
  );
  assert.equal(
    needsConfirmation(
      "manager_suite",
      { word: "禁言", usage: "", description: "" },
      "禁言123 10",
    ),
    true,
  );
  assert.equal(
    needsConfirmation(
      "manager_suite",
      { word: "禁言", usage: "", description: "", confirmation: true },
      "",
    ),
    false,
  );
  assert.equal(
    needsConfirmation("operator_guess", undefined, "别名 查看 阿米娅"),
    false,
  );
});

test("preview parameters preserve scope queries and reject writes before fetch", async () => {
  const preview = { role: "admin", groupId: 2101 } as const;
  assert.equal(
    apiPath("/api/qa?scope_type=group&scope_id=2101", preview),
    "/api/qa?scope_type=group&scope_id=2101&preview_role=admin&preview_group_id=2101",
  );
  assert.equal(apiPath("/api/logout", preview), "/api/logout");
  await assert.rejects(
    api("/api/groups", { method: "POST", body: "{}" }, preview),
    (error: unknown) => error instanceof ApiError && error.status === 403,
  );
});

test("API surfaces expired sessions and invalid responses", async (t) => {
  const fetch = t.mock.method(
    globalThis,
    "fetch",
    async () =>
      new Response(JSON.stringify({ error: "会话失效" }), { status: 401 }),
  );
  await assert.rejects(
    api("/api/state"),
    (e: unknown) =>
      e instanceof ApiError && e.status === 401,
  );
  fetch.mock.mockImplementation(
    async () => new Response("<html>proxy error</html>", { status: 502 }),
  );
  await assert.rejects(api("/api/state"), (error: unknown) =>
    error instanceof ApiError && error.status === 502);
  fetch.mock.mockImplementation(
    async () => new Response("invalid", { status: 200 }),
  );
  await assert.rejects(api("/api/state"), (error: unknown) =>
    error instanceof ApiError && error.status === 200);
});

test("update requests can outlast the default API timeout without forwarding timeout options", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const fetch = t.mock.method(
    globalThis,
    "fetch",
    async (_url: unknown, options: RequestInit) => {
      assert.equal("timeoutMs" in options, false);
      return new Promise<Response>((resolve, reject) => {
        options.signal?.addEventListener("abort", () =>
          reject(new Error("aborted")),
        );
        setTimeout(
          () => resolve(new Response(JSON.stringify({ result: "更新完成" }))),
          20_000,
        );
      });
    },
  );
  const normal = assert.rejects(api("/api/state"));
  t.mock.timers.tick(15_000);
  await normal;
  assert.equal(fetch.mock.calls[0]?.arguments[1]?.signal?.aborted, true);

  const update = post(
    "/api/control-command",
    { target: "manager_suite", command: "更新插件", confirmed: true },
    null,
    18 * 60_000,
  );
  t.mock.timers.tick(15_000);
  const updateOptions = fetch.mock.calls[1]?.arguments[1];
  assert.ok(updateOptions);
  assert.equal(updateOptions.signal?.aborted, false);
  t.mock.timers.tick(5_000);
  assert.deepEqual(await update, { result: "更新完成" });
});
