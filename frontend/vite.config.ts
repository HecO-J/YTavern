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
        manualChunks: {
          preact: ["preact", "preact/hooks", "preact/jsx-runtime"],
          memory: ["./src/components/settings/LivingMemoryTab.tsx"],
          settings: ["./src/components/SettingsDrawer.tsx"],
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
