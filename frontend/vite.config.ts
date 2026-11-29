import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    // Vite's default localhost/IP allowlist, not arbitrary Host headers.
    allowedHosts: ["localhost"],
    cors: false,
    strictPort: true,
    proxy: { "/api": "http://127.0.0.1:8000" },
  },
});
