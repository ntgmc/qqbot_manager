import { QueryClient, queryOptions } from "@tanstack/react-query";
import { api } from "./api.ts";
import type { Preview } from "./types.ts";

export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 30_000,
      retry: false,
      refetchOnWindowFocus: false,
    },
  },
});

export function apiQuery<T>(path: string, preview: Preview = null) {
  return queryOptions({
    queryKey: ["api", preview, path] as const,
    queryFn: ({ signal }) => api<T>(path, { signal }, preview),
  });
}
