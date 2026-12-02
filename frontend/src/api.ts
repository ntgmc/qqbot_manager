import type { Preview } from "./types.ts";

export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

export function apiPath(path: string, preview: Preview = null): string {
  if (!preview || ["/api/session", "/api/logout"].includes(path)) return path;
  const url = new URL(path, "http://localhost");
  url.searchParams.set("preview_role", preview.role);
  if (preview.role !== "super_admin" && preview.groupId) {
    url.searchParams.set("preview_group_id", String(preview.groupId));
  }
  return `${url.pathname}${url.search}`;
}

export async function api<T>(
  path: string,
  options: RequestInit & { timeoutMs?: number } = {},
  preview: Preview = null,
): Promise<T> {
  if (
    preview &&
    options.method &&
    options.method !== "GET" &&
    path !== "/api/logout"
  ) {
    throw new ApiError("当前正在预览权限，只能查看，无法执行操作。", 403);
  }
  const controller = new AbortController();
  const upload = options.body instanceof FormData;
  const { timeoutMs = upload ? 60_000 : 15_000, ...requestOptions } = options;
  const timeout = setTimeout(() => controller.abort(), timeoutMs);
  const headers = new Headers(options.headers);
  if (!upload && options.body) headers.set("Content-Type", "application/json");
  const abort = () => controller.abort();
  options.signal?.addEventListener("abort", abort, { once: true });
  if (options.signal?.aborted) controller.abort();
  try {
    const response = await fetch(apiPath(path, preview), {
      ...requestOptions,
      headers,
      signal: controller.signal,
      credentials: "same-origin",
    });
    const data = await response.json().catch(() => null);
    if (!response.ok)
      throw new ApiError(
        data?.error || `请求失败 (${response.status})`,
        response.status,
      );
    if (data === null)
      throw new ApiError("服务器返回了无效响应。", response.status);
    return data as T;
  } catch (error) {
    if (controller.signal.aborted && !options.signal?.aborted) {
      throw new Error(
        upload
          ? "图片上传超时，请检查网络后重试。"
          : "请求超时，请稍后重试。",
      );
    }
    throw error;
  } finally {
    clearTimeout(timeout);
    options.signal?.removeEventListener("abort", abort);
  }
}

export const post = <T>(
  path: string,
  body: unknown,
  preview: Preview = null,
  timeoutMs?: number,
) =>
  api<T>(
    path,
    { method: "POST", body: JSON.stringify(body), timeoutMs },
    preview,
  );

export async function exchange(): Promise<void> {
  const token = new URLSearchParams(location.hash.slice(1)).get("token");
  if (!token) return;
  // Remove the one-time credential before rendering or making other requests.
  history.replaceState(null, "", location.pathname);
  await post("/api/session", { token });
}
