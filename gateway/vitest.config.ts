import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";
import { chatUiResolve } from "./scripts/chat-ui.mjs";

export default defineConfig({
  plugins: [react()],
  resolve: chatUiResolve,
  // Tests check the gateway against the rest of the repo (the connection
  // catalog, Console's copy of the brand logos), so they may read past it.
  server: { fs: { allow: [".."] } },
  test: {
    environment: "jsdom",
    include: ["src/**/*.test.{ts,tsx}"],
    // Pages show dates in the viewer's time zone, and the tests expect the
    // dates CI sees, so every machine runs them in UTC.
    env: { TZ: "UTC" },
  },
});
