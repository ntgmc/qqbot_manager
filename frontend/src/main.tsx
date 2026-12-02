import { Component } from "react";
import { QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import { exchange } from "./api";
import { queryClient } from "./queries";
import "./styles.css";

try {
  document.documentElement.dataset.theme =
    localStorage.getItem("qqbot-admin-theme") ||
    (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
} catch {
  /* Storage can be disabled by the browser. */
}

class ErrorBoundary extends Component<
  { children: ReactNode },
  { failed: boolean }
> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  render() {
    return this.state.failed ? (
      <div className="boot-message" role="alert">
        页面加载失败。请刷新重试。
      </div>
    ) : (
      this.props.children
    );
  }
}
const root = createRoot(document.getElementById("root")!);
function renderApp(initialError = "") {
  root.render(
    <ErrorBoundary>
      <QueryClientProvider client={queryClient}>
        <App initialError={initialError} />
      </QueryClientProvider>
    </ErrorBoundary>,
  );
}
exchange()
  .then(() => renderApp())
  .catch((error: Error) => renderApp(error.message));
