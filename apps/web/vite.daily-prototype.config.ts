// Offline-only preview server. No backend proxy and no request/header rewriting.
import { defineConfig } from "vite";
import base from "./vite.config";

export default defineConfig({
  ...base,
  server: { host: "127.0.0.1", port: 5184, strictPort: true, proxy: {} },
});
