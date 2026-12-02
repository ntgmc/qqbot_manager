import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { ApiError } from "../src/api.ts";
import { apiQuery, queryClient } from "../src/queries.ts";

afterEach(() => queryClient.clear());

test("concurrent and fresh GET queries share one request until invalidated", async (t) => {
  let respond!: (response: Response) => void;
  const fetch = t.mock.method(globalThis, "fetch", () => new Promise<Response>((resolve) => {
    respond = resolve;
  }));
  const options = apiQuery<{ version: number }>("/api/state");
  const first = queryClient.fetchQuery(options);
  const second = queryClient.fetchQuery(options);
  assert.equal(fetch.mock.callCount(), 1);
  respond(Response.json({ version: 1 }));
  assert.deepEqual(await Promise.all([first, second]), [{ version: 1 }, { version: 1 }]);
  assert.deepEqual(await queryClient.fetchQuery(options), { version: 1 });
  assert.equal(fetch.mock.callCount(), 1);

  await queryClient.invalidateQueries({ queryKey: ["api", null], refetchType: "none" });
  fetch.mock.mockImplementation(async () => Response.json({ version: 2 }));
  assert.deepEqual(await queryClient.fetchQuery(options), { version: 2 });
  assert.equal(fetch.mock.callCount(), 2);
});

test("GET results become stale after thirty seconds", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: 1_000 });
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({ ok: true }));
  const options = apiQuery("/api/state");
  await queryClient.fetchQuery(options);
  t.mock.timers.tick(29_999);
  await queryClient.fetchQuery(options);
  assert.equal(fetch.mock.callCount(), 1);
  t.mock.timers.tick(1);
  await queryClient.fetchQuery(options);
  assert.equal(fetch.mock.callCount(), 2);
});

test("query cache separates real permissions, preview roles, groups and API sections", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", async (path: string) => Response.json({ path }));
  const path = "/api/control-state?section=commands";
  const variants = [
    apiQuery(path),
    apiQuery(path, { role: "admin", groupId: 2101 }),
    apiQuery(path, { role: "admin", groupId: 2102 }),
    apiQuery(path, { role: "group_owner", groupId: 2101 }),
    apiQuery("/api/control-state"),
    apiQuery("/api/control-state?section=group&group_id=2101"),
  ];
  await Promise.all(variants.map((options) => queryClient.fetchQuery(options)));
  assert.equal(fetch.mock.callCount(), variants.length);
  assert.equal(fetch.mock.calls[1].arguments[0], `${path}&preview_role=admin&preview_group_id=2101`);
  await queryClient.fetchQuery(apiQuery(path, { role: "admin", groupId: 2101 }));
  assert.equal(fetch.mock.callCount(), variants.length);
  await queryClient.invalidateQueries({ queryKey: ["api", null], refetchType: "none" });
  for (const options of variants) {
    assert.equal(queryClient.getQueryState(options.queryKey)?.isInvalidated, options.queryKey[1] === null);
  }
});

test("expired sessions fail once and are not treated as cached success", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", async () =>
    Response.json({ error: "会话失效" }, { status: 401 }));
  const options = apiQuery("/api/state");
  await assert.rejects(queryClient.fetchQuery(options), (error: unknown) =>
    error instanceof ApiError && error.status === 401);
  assert.equal(fetch.mock.callCount(), 1);
  assert.equal(queryClient.getQueryData(options.queryKey), undefined);
  fetch.mock.mockImplementation(async () => Response.json({ ok: true }));
  assert.deepEqual(await queryClient.fetchQuery(options), { ok: true });
});

test("canceling queries aborts the API request and leaves no response in cache", async (t) => {
  let signal: AbortSignal | null = null;
  t.mock.method(globalThis, "fetch", async (_path: string, options: RequestInit) => {
    signal = options.signal || null;
    return new Promise<Response>((_resolve, reject) => {
      signal?.addEventListener("abort", () => reject(new Error("aborted")), { once: true });
    });
  });
  const options = apiQuery("/api/state", { role: "admin", groupId: 2101 });
  const pending = assert.rejects(queryClient.fetchQuery(options));
  await queryClient.cancelQueries({ queryKey: ["api", { role: "admin", groupId: 2101 }] });
  await pending;
  assert.equal((signal as AbortSignal | null)?.aborted, true);
  assert.equal(queryClient.getQueryData(options.queryKey), undefined);
});
