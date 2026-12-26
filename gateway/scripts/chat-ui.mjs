/* How the dashboard builds Switch's shared chat UI (`console/packages/chat-ui`)
 * and the client library it stands on (`console/packages/switch-client`),
 * which it compiles from source rather than installing.
 *
 * The package sits outside this directory, so its imports of React, mobx and
 * the rest would otherwise be looked for beside it, in Console's own
 * `node_modules`, which a dashboard build does not have. `dedupe` resolves
 * them here instead, so there is one React and one mobx on the page. */
import { fileURLToPath } from "node:url";

export const CHAT_UI_SRC = fileURLToPath(
  new URL("../../console/packages/chat-ui/src", import.meta.url),
);

export const SWITCH_CLIENT_SRC = fileURLToPath(
  new URL("../../console/packages/switch-client/src", import.meta.url),
);

/* The AI providers' icons, as Console's plugins carry them. */
export const PROVIDER_ICONS_SRC = fileURLToPath(
  new URL("../../console/packages/plugins/src/agents/impl", import.meta.url),
);

export const chatUiResolve = {
  alias: [
    { find: /^@switch-console\/chat-ui\/(.*)$/, replacement: `${CHAT_UI_SRC}/$1` },
    {
      find: /^@switch-console\/switch-client\/(.*)$/,
      replacement: `${SWITCH_CLIENT_SRC}/$1`,
    },
    {
      find: /^@switch-console\/provider-icons\/([a-z-]+)$/,
      replacement: `${PROVIDER_ICONS_SRC}/$1/icon.ts`,
    },
  ],
  dedupe: [
    "react",
    "react-dom",
    "mobx",
    "mobx-react-lite",
    "motion",
    "zod",
    "lucide-react",
    "@base-ui/react",
    "class-variance-authority",
    "clsx",
    "tailwind-merge",
    "streamdown",
    "@streamdown/mermaid",
    "react-syntax-highlighter",
    "date-fns",
    "@tanstack/react-query",
    "js-yaml",
  ],
};
