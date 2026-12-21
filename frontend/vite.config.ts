import { defineConfig } from "vite";
import preact from "@preact/preset-vite";
import path from "node:path";

export default defineConfig({
  plugins: [preact()],
  build: {
    outDir: path.resolve(__dirname, "../frontend_dist"),
    emptyOutDir: true,
    sourcemap: false,
    target: "esnext",
    // Keep settings cacheable independently without deferring the first dialog interaction.
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes("/node_modules/preact/") || id.includes("/node_modules/@preact/")) return "preact";
          if (id.includes("/components/settings/") || id.endsWith("/components/SettingsDrawer.tsx")) return "settings";
        },
      },
    },
  },
  server: {
    host: "127.0.0.1",
    port: 5173,
    proxy: {
      "/api": {
        target: "http://127.0.0.1:18790",
        ws: true,
      },
      "/assets": {
        target: "http://127.0.0.1:18790",
        changeOrigin: true,
      },
    },
  },
});
