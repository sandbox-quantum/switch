import {
  appendRuleSuggestion,
  CONSOLE_LINK_PREFIX,
  type ConsoleLink,
  type ConsolePage,
  parseConsoleLink,
  type RuleSuggestion,
} from "@switch-console/chat-ui/model/console-links";

/**
 * Where a Switch Console link (`switchdash://open/…`, as switch-buddy writes
 * them) goes in the web dashboard: the page here that does the same job, or
 * null for one with no counterpart on the web yet.
 */
export function webPathOf(link: ConsoleLink): string | null {
  return WEB_PAGES[link.page](link.id === null ? "" : encodeURIComponent(link.id), link.tab, link);
}

const WEB_PAGES: Record<
  ConsolePage,
  (id: string, tab: string | null, link: ConsoleLink) => string | null
> = {
  home: () => "/",
  agents: () => "/agents",
  "agents/new": () => "/agents",
  agent: (id, tab) => agentPath(id, tab, null),
  "agent-rule": (id, _tab, link) => agentPath(id, "settings", link.rule),
  buddy: () => "/chats",
  rooms: () => "/rooms",
  room: (id) => `/chats/rooms/${id}`,
  chat: (id) => `/chats/${id}`,
  templates: () => "/templates",
  template: (id) => `/templates/${id}`,
  "messaging-apps/connect": () => "/settings/messaging-apps",
  connections: () => "/connectors",
  connector: (id) => `/connectors/${id}`,
  invite: () => "/settings/users",
  admin: (_id, tab) => adminPath(tab),
  settings: (_id, tab) => settingsPath(tab),
  server: () => null,
};

/** An agent's page section, by the Console tab it does the job of. */
const AGENT_SECTIONS: Record<string, string> = {
  settings: "settings",
  connections: "connectors",
  skills: "skills",
};

/** An agent's page in Chats, on the section a tab names, with the rule a link suggests. */
function agentPath(id: string, tab: string | null, rule: RuleSuggestion | null): string {
  const query = new URLSearchParams();
  const section = tab === null ? undefined : AGENT_SECTIONS[tab];
  if (section !== undefined) query.set("section", section);
  if (rule !== null) appendRuleSuggestion(rule, query);
  const search = query.toString();
  return `/chats/agents/${id}${search === "" ? "" : `?${search}`}`;
}

function adminPath(tab: string | null): string | null {
  switch (tab) {
    case "messaging-apps":
      return "/settings/messaging-apps";
    case "connectors":
      return "/settings/org/connectors";
    case "switch-trust":
      return "/settings/guardrails";
    case "apps":
      return "/platform/connectors";
    default:
      return "/settings";
  }
}

function settingsPath(tab: string | null): string | null {
  switch (tab) {
    case "messaging-apps":
      return "/settings/messaging-apps";
    case "devices":
    case "remote-hosts":
    case "managed-agents":
      return "/settings/devices";
    default:
      return null;
  }
}

/** What opening `href` does from a chat on the web. */
export type WebLinkTarget =
  | { kind: "external"; href: string }
  | { kind: "page"; path: string }
  | { kind: "console-only" }
  | { kind: "unreadable"; reason: string }
  | { kind: "ignored" };

export function webLinkTarget(href: string): WebLinkTarget {
  if (/^https?:\/\//i.test(href)) return { kind: "external", href };
  if (!href.startsWith(CONSOLE_LINK_PREFIX)) return { kind: "ignored" };
  const parsed = parseConsoleLink(href);
  // A Console link that cannot be read says why, rather than doing nothing when clicked.
  if (!parsed.ok) return { kind: "unreadable", reason: parsed.reason };
  // A link meant for another server or workspace stays with Console, which can switch to it.
  if (parsed.link.server !== null || parsed.link.workspace !== null)
    return { kind: "console-only" };
  const path = webPathOf(parsed.link);
  return path === null ? { kind: "console-only" } : { kind: "page", path };
}
