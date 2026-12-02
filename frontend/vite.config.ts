import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  build: {
    // ponytail: keep old bundles for open tabs; prune dist during clean deployments.
    emptyOutDir: false,
  },
  server: {
    host: "127.0.0.1",
    proxy: Object.fromEntries(
      ["/api", "/docs", "/gongan.png"].map((path) => [
        path,
        {
          target: "http://127.0.0.1:8080",
          changeOrigin: true,
          // The API checks Origin against its configured public URL.
          headers: {
            Origin:
              process.env.WEB_ADMIN_PUBLIC_URL || "https://admin.example.com",
          },
          cookieDomainRewrite: "",
          cookiePathRewrite: "/",
        },
      ]),
    ),
  },
});
