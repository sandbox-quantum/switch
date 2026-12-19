import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import react from "@vitejs/plugin-react";
import { defineConfig, loadEnv, type Plugin } from "vite";

/* The client library is compiled from source beside this app, as the
 * dashboard does with Console's packages; `dedupe` keeps one zod. */
const SWITCH_CLIENT_SRC = fileURLToPath(
  new URL("../console/packages/switch-client/src", import.meta.url),
);

/* `?sample` shows a design from here, as the design store would serve it. */
const SAMPLE_DESIGN = fileURLToPath(new URL("./sample/design.html", import.meta.url));

function sampleDesign(): Plugin {
  return {
    name: "playground-sample-design",
    configureServer(server) {
      server.middlewares.use("/sample-design/", (_request, response) => {
        response.setHeader("Content-Type", "text/html; charset=utf-8");
        response.setHeader("Access-Control-Allow-Origin", "*");
        response.end(readFileSync(SAMPLE_DESIGN));
      });
    },
  };
}

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), "");
  const switchUrl = env.PLAYGROUND_SWITCH_URL || "http://127.0.0.1:8000";
  return {
    // Where the app is served from: `/` for the dev server, `/playground/` in the gateway image.
    base: env.PLAYGROUND_BASE || "/",
    plugins: [react(), sampleDesign()],
    resolve: {
      alias: [
        {
          find: /^@switch-console\/switch-client\/(.*)$/,
          replacement: `${SWITCH_CLIENT_SRC}/$1`,
        },
      ],
      dedupe: ["zod", "mobx"],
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
