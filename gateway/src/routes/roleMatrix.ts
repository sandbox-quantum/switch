/** Who may open each page of the dashboard, role by role: the release gate's
 * expectations, written from the gateway refactor's target role matrix and
 * not from the route table, so each can catch the other being wrong.
 *
 * Two tests hold the dashboard to it:
 *
 * - `roleMatrix.test.ts` asks the route table, with each role's
 *   capabilities, and runs on every gateway change;
 * - the browser lane of the end-to-end harness (`console/tooling-e2e`) signs
 *   in as a real account in each role and opens every page here.
 *
 * Adding a page means adding its row here, in the same change: the first
 * test fails until the two agree.
 *
 * Plain data with no imports, because the harness reads it too. Every page
 * assumes the server has `agent_management` and `hosted_agents` on, as the
 * harness's stack does, and more than one organization: the server's
 * default one and the harness's own. A page that needs a flag beyond those
 * names it (`MatrixPage.flag`, `MENU_FLAGS`), and is held to the dashboard
 * with the flag on and off. */

/** The roles, each a real account in the harness:
 *
 * - `orgAdmin`: `org_admin` of the workspace's organization;
 * - `workspaceAdmin`: an admin member of the workspace, and no more;
 * - `member`: a plain member of the workspace;
 * - `operator`: the platform operator, entered into a workspace of an
 *   organization it has no role in. */
export type Persona = "orgAdmin" | "workspaceAdmin" | "member" | "operator";

export const PERSONAS: readonly Persona[] = ["orgAdmin", "workspaceAdmin", "member", "operator"];

const EVERYONE = PERSONAS;
/** Whoever administers the workspace: its admins, its organization's admin
 * and the operator. */
const ADMINS: readonly Persona[] = ["orgAdmin", "workspaceAdmin", "operator"];
/** The organization's admin, and the operator, who may restore one. */
const ORGANIZATION_ADMIN_OR_OPERATOR: readonly Persona[] = ["orgAdmin", "operator"];
const ORGANIZATION_ADMIN: readonly Persona[] = ["orgAdmin"];
const OPERATOR: readonly Persona[] = ["operator"];

/** Pages that fill the window, with no rail or top bar, as Console's first
 * run does. The shell draws them bare, and the harness, which follows the
 * rail from page to page, comes back to one with a rail after each. */
export const FULL_WINDOW: readonly string[] = ["/get-started"];

export interface MatrixPage {
  /** The route's own path, `:name` parameters included. */
  path: string;
  /** Who may open it. Everyone else is shown the no-access page. */
  open: readonly Persona[];
  /** A flag the page needs beyond the ones every page assumes. Where it is
   * off, whoever `open` admits is told the page is not turned on. */
  flag?: string;
  /** A page it moves on to by itself once its data loads, when there is one
   * to show: Chats opens the first agent. */
  opens?: string;
  /** A flag without which the page does not exist: where it is off, whoever
   * `open` admits is shown that there is no page here, as at an address that
   * was never one. */
  existsWith?: string;
}

/** A settings area's own URL, which opens a page of the area. */
export interface MatrixArea {
  path: string;
  open: readonly Persona[];
  /** Where the area opens for someone who has not been in it yet. */
  first: string;
}

export interface MatrixRedirect {
  from: string;
  /** The redirect's own target, which may redirect again. */
  to: string;
}

function page(path: string, open: readonly Persona[], flag?: string): MatrixPage {
  return flag === undefined ? { path, open } : { path, open, flag };
}

function pageExistingWith(path: string, open: readonly Persona[], existsWith: string): MatrixPage {
  return { path, open, existsWith };
}

function pageOpening(path: string, open: readonly Persona[], opens: string): MatrixPage {
  return { path, open, opens };
}

export const PAGES: readonly MatrixPage[] = [
  page("/overview", EVERYONE),
  page("/ecosystem", EVERYONE),
  page("/get-started", EVERYONE),
  pageOpening("/chats", EVERYONE, "/chats/agents/:agentId"),
  page("/chats/agents/:agentId", EVERYONE),
  page("/chats/rooms/:roomId", EVERYONE),
  page("/chats/:roomId", EVERYONE),
  page("/rooms", EVERYONE),
  page("/rooms/:roomId/documents/:documentId", EVERYONE),
  page("/resources", EVERYONE),
  page("/resources/references/:id", EVERYONE),
  page("/resources/documents/:id", EVERYONE),
  page("/resources/packages/:id", EVERYONE),
  page("/resources/skills/:id", EVERYONE, "skills"),
  page("/templates", EVERYONE),
  page("/templates/:id", EVERYONE),
  page("/agents", EVERYONE),
  page("/agents/:agentId/manage", EVERYONE),
  page("/connectors", EVERYONE),
  page("/connectors/:connectorId", EVERYONE),
  page("/apps", EVERYONE, "plugins"),
  page("/apps/new", EVERYONE, "plugins"),
  page("/apps/:slug", EVERYONE, "plugins"),

  page("/settings/general", EVERYONE),
  page("/settings/general/private-channel-rooms", ADMINS),
  page("/settings/users", EVERYONE),
  page("/settings/room-groups", EVERYONE),
  page("/settings/messaging-apps", EVERYONE),
  page("/settings/connectors", EVERYONE),
  page("/settings/guardrails", EVERYONE),
  page("/settings/message-routing", ADMINS),
  page("/settings/ai-providers", EVERYONE),
  page("/settings/devices", EVERYONE),
  page("/settings/devices/:deviceId", EVERYONE),
  page("/settings/account", EVERYONE),

  page("/settings/org/general", ORGANIZATION_ADMIN_OR_OPERATOR),
  page("/settings/org/workspaces", ORGANIZATION_ADMIN_OR_OPERATOR),
  page("/settings/org/users", ORGANIZATION_ADMIN_OR_OPERATOR),
  page("/settings/org/connectors", ORGANIZATION_ADMIN),
  // The deployment's connector apps. An organization's admin may set them up
  // only on a deployment with no other organization, which this is not.
  page("/settings/org/connector-apps", OPERATOR),
  page("/settings/org/guardrails", ORGANIZATION_ADMIN),
  page("/settings/org/devices", ORGANIZATION_ADMIN),
  // Only on a server installed with the self-deploy package; elsewhere no page.
  pageExistingWith("/settings/org/cluster", ORGANIZATION_ADMIN_OR_OPERATOR, "private_cluster"),
  // How to install Switch in your own cloud: no data behind it, so on every server.
  page("/settings/org/self-deploy", ORGANIZATION_ADMIN),
  page("/settings/org/audit-log", ORGANIZATION_ADMIN),
  page("/settings/org/billing", ORGANIZATION_ADMIN),
];

export const AREAS: readonly MatrixArea[] = [
  { path: "/settings", open: EVERYONE, first: "/settings/general" },
  { path: "/settings/org", open: ORGANIZATION_ADMIN_OR_OPERATOR, first: "/settings/org/general" },
];

/** Every moved page's old URL, so a link from an older Switch Console, the
 * docs or a bookmark still lands on it. */
export const REDIRECTS: readonly MatrixRedirect[] = [
  { from: "/", to: "/overview" },
  { from: "/resources/templates/:id", to: "/templates/:id" },
  { from: "/machines", to: "/settings/devices" },
  { from: "/collaborations", to: "/settings/messaging-apps" },
  { from: "/registration-keys", to: "/settings" },
  { from: "/settings/api-keys", to: "/settings" },
  { from: "/settings/room-graph", to: "/settings" },
  { from: "/workspace", to: "/settings/users" },
  { from: "/workspace/private-channel-rooms", to: "/settings/general/private-channel-rooms" },
  { from: "/organization", to: "/settings/org" },
  { from: "/rooms/new", to: "/rooms?new=room" },
  { from: "/rooms/:roomId", to: "/chats/rooms/:roomId" },
  { from: "/rooms/:roomId/manage", to: "/chats/rooms/:roomId?tab=configuration" },
  { from: "/agents/:agentId", to: "/chats/agents/:agentId" },
  { from: "/rooms/groups", to: "/settings/room-groups" },
  { from: "/rooms/graph", to: "/settings" },
  { from: "/usage", to: "/settings" },
  { from: "/users", to: "/settings/org/users" },
  { from: "/operator/workspaces", to: "/settings/org/workspaces" },
  { from: "/platform", to: "/settings/org/workspaces" },
  { from: "/platform/workspaces", to: "/settings/org/workspaces" },
  { from: "/platform/users", to: "/settings/org/users" },
  { from: "/platform/connectors", to: "/settings/org/connector-apps" },
  { from: "/settings/plugins", to: "/apps" },
];

// The ecosystem graph has no rail item of its own: Home links to it. Nor does Get
// started: a first visit opens it, and Home leads back while setup is unfinished.
const RAIL_EVERYONE = [
  "Home",
  "Chats",
  "Agents",
  "Rooms",
  "Templates",
  "Connectors",
  "Resources",
  "Apps",
  "Settings",
];

/** The navigation rail's labels, in order, with every flag on. */
export const RAIL: Record<Persona, readonly string[]> = {
  orgAdmin: RAIL_EVERYONE,
  workspaceAdmin: RAIL_EVERYONE,
  member: RAIL_EVERYONE,
  operator: RAIL_EVERYONE,
};

/** The rail items that need a flag beyond the ones every page assumes, by
 * label, and the flag: where it is off, the rail leaves the item out. */
export const RAIL_FLAGS: Readonly<Record<string, string>> = { Apps: "plugins" };

/** A role's rail on a server with `flags` on. */
export function rail(persona: Persona, flags: ReadonlySet<string>): readonly string[] {
  return RAIL[persona].filter((label) => {
    const flag = RAIL_FLAGS[label];
    return flag === undefined || flags.has(flag);
  });
}

export type MatrixSettingsArea = "workspace" | "organization";

const WORKSPACE_MENU_MEMBER = [
  "General",
  "Messaging apps",
  "AI providers",
  "Connectors",
  "Devices",
  "Users",
  "Room groups",
  "Guardrails",
  "Your account",
];
const WORKSPACE_MENU_ADMIN = [
  "General",
  "Messaging apps",
  "AI providers",
  "Connectors",
  "Devices",
  "Users",
  "Room groups",
  "Guardrails",
  "Message routing",
  "Your account",
];

/** The menu rows that need a flag beyond the ones every page assumes, by
 * label, and the flag: where it is off, the menu leaves the row out. */
export const MENU_FLAGS: Record<MatrixSettingsArea, Readonly<Record<string, string>>> = {
  workspace: {},
  organization: { Cluster: "private_cluster" },
};

/** Each settings area's menu, in order, with every flag on: the pages it
 * lists, not the link across to the other area. Null where the role may not
 * enter the area. */
export const SETTINGS_MENUS: Record<MatrixSettingsArea, Record<Persona, readonly string[] | null>> =
  {
    workspace: {
      orgAdmin: WORKSPACE_MENU_ADMIN,
      workspaceAdmin: WORKSPACE_MENU_ADMIN,
      member: WORKSPACE_MENU_MEMBER,
      operator: WORKSPACE_MENU_ADMIN,
    },
    organization: {
      orgAdmin: [
        "General",
        "Workspaces",
        "Users",
        "Connectors",
        "Guardrails",
        "Devices",
        "Cluster",
        "Your own AWS",
        "Audit log",
        "Plans & billing",
      ],
      workspaceAdmin: null,
      member: null,
      operator: ["General", "Workspaces", "Users", "Connector apps", "Cluster"],
    },
  };

/** What a role is shown at a page or area: the page, the no-access page,
 * the page saying a flag it needs is off, or that there is no page here at
 * all (a page that exists only with a flag), which only someone it would
 * admit is told. */
export type MatrixState = "page" | "refused" | "not-enabled" | "not-found";

export function stateAt(
  row: MatrixPage | MatrixArea,
  persona: Persona,
  flags: ReadonlySet<string>,
): MatrixState {
  if (!row.open.includes(persona)) return "refused";
  if ("existsWith" in row && row.existsWith !== undefined && !flags.has(row.existsWith)) return "not-found";
  return "flag" in row && row.flag !== undefined && !flags.has(row.flag) ? "not-enabled" : "page";
}

/** A role's menu in a settings area on a server with `flags` on, or null
 * where it may not enter the area. */
export function settingsMenu(
  area: MatrixSettingsArea,
  persona: Persona,
  flags: ReadonlySet<string>,
): readonly string[] | null {
  const menu = SETTINGS_MENUS[area][persona];
  if (menu === null) return null;
  return menu.filter((label) => {
    const flag = MENU_FLAGS[area][label];
    return flag === undefined || flags.has(flag);
  });
}
