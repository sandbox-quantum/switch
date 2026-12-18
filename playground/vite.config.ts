import { fileURLToPath } from "node:url";
import react from "@vitejs/plugin-react";
import { defineConfig, loadEnv } from "vite";

/* The client library is compiled from source beside this app, as the
 * dashboard does with Console's packages; `dedupe` keeps one zod. */
const SWITCH_CLIENT_SRC = fileURLToPath(
  new URL("../console/packages/switch-client/src", import.meta.url),
);

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), "");
  const switchUrl = env.PLAYGROUND_SWITCH_URL || "http://127.0.0.1:8000";
  return {
    plugins: [react()],
    resolve: {
      alias: [
        {
          find: /^@switch-console\/switch-client\/(.*)$/,
          replacement: `${SWITCH_CLIENT_SRC}/$1`,
        },
      ],
      dedupe: ["zod"],
    },
    server: {
      port: 5174,
      strictPort: true,
      fs: { allow: [".", SWITCH_CLIENT_SRC] },
      proxy: {
        // Same origin as Switch, so the browser's Switch sign-in works as it
        // does for the dashboard. Keep the browser's Host, as the dashboard's
        // dev server does.
        "/gateway": { target: switchUrl, changeOrigin: false },
      },
    },
  };
});
