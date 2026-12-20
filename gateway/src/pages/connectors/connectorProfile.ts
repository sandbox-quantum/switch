/**
 * What a connector's page says, decided here and only displayed by the page:
 * who the person is connected as, the way to connect from here, why the
 * connector is off in the workspace and who can change that, and the lines
 * its facts and lists read.
 */
import {
  type ConnectorCardView,
  customCardView,
  customSignInLabel,
  throughApp,
} from "@switch-console/chat-ui/contracts/connectors";
import type {
  ConnectedPerson,
  ServiceConnection,
  ServiceGrant,
  ServicePasteMethod,
  SignInOutcome,
  UnavailableCode,
} from "@switch-console/switch-client/contracts/connectors";
import type { Capabilities } from "../../data/capabilities";
import { githubThroughApp } from "@switch-console/switch-client/contracts/connectors";

/** Connected in any state: a connection that needs a fresh sign-in is still theirs. */
export function isConnected(connection: Pick<ServiceConnection, "status">): boolean {
  return connection.status !== "not_connected";
}

/** "Connected as ada · Read and write", or what a pasted token reaches in
 * place of the level; null while not connected. */
export function connectedAsLine(
  connection: Pick<ServiceConnection, "status" | "auth_type" | "consent" | "external_identity" | "access_note">,
): string | null {
  if (!isConnected(connection)) return null;
  if (connection.auth_type === "api_key")
    return connection.external_identity
      ? `Connected with ${connection.external_identity}`
      : "Connected with your key";
  const who = connection.external_identity && connection.auth_type !== "none"
    ? `Connected as ${connection.external_identity}`
    : "Connected";
  if (connection.access_note) return `${who} · ${connection.access_note}`;
  const access =
    connection.consent === "write" ? "Read and write" : connection.consent === "read" ? "Read" : null;
  return access ? `${who} · ${access}` : who;
}

export type ConnectWay = "key" | "web" | "paste" | "console" | "none";

/** How someone connects from here: a key they paste, a sign-in at the
 * vendor that comes back to this page, a token pasted in place of a sign-in
 * that can only come back to Switch Console, that sign-in alone, or, for a
 * custom connector to a server that takes no credentials, nothing. Null
 * where nothing can be connected now: not built yet, off here, or with
 * nothing to sign in through; the page says why. */
export function connectWay(
  connection: Pick<
    ServiceConnection,
    "enabled" | "auth_type" | "workspace_enabled" | "connectable" | "web_sign_in" | "manual_sign_in" | "paste"
  >,
): ConnectWay | null {
  if (!connection.enabled || !connection.workspace_enabled || !connection.connectable) return null;
  if (connection.auth_type === "none") return "none";
  if (connection.auth_type === "api_key") return "key";
  if (connection.web_sign_in || connection.manual_sign_in) return "web";
  return connection.paste.length > 0 ? "paste" : "console";
}

/** What the person picks for the service's choices before connecting: what
 * they connected with before, else each list's first. */
export function initialChoices(
  connection: Pick<ServiceConnection, "sign_in_choices" | "choices">,
): Record<string, string> {
  return Object.fromEntries(
    (connection.sign_in_choices ?? []).map((field) => [
      field.name,
      connection.choices?.[field.name] ?? field.choices?.[0] ?? "",
    ]),
  );
}

/** Whether the connection was made by pasting a token or keys. */
export function isPasted(connection: Pick<ServiceConnection, "method">): boolean {
  return connection.method === "token" || connection.method === "keys";
}

/** How long a pasted credential lasts, as its dialog and page say it. */
export function pastedLasts(name: string, expires: ServicePasteMethod["expires"]): string {
  return expires === "vendor" ? `Expires on the date you set in ${name}.` : `Never expires; only ${name} can revoke it.`;
}

const PERMISSION_NAMES: Record<string, string> = {
  contents: "Code",
  pull_requests: "Pull requests",
  issues: "Issues",
  workflows: "Workflows",
};

/** What a vendor's prefilled form for a new token asks for, read off its
 * link: each permission and level, then how long it lasts. */
export function prefilledAccess(createUrl: string): string[] {
  const params = new URL(createUrl).searchParams;
  const said: string[] = [];
  params.forEach((level, key) => {
    if (["name", "description", "target_name", "expires_in"].includes(key)) return;
    const name = PERMISSION_NAMES[key] ?? key.replaceAll("_", " ");
    said.push(`${name}: ${level === "write" ? "read and write" : level}`);
  });
  const days = params.get("expires_in");
  if (days && days !== "none") said.push(`Expires in ${days} days`);
  return said;
}

/** How each way of connecting a service differs, where the page sets them
 * side by side: by the service's slug. */
export interface ConnectChoice {
  title: string;
  points: string[];
}

export const CONNECT_CHOICES: Record<string, { signIn: ConnectChoice; token: ConnectChoice }> = {
  github: {
    signIn: {
      title: "Switch GitHub App",
      points: ["Agents act as the Switch app, on repos you pick", "Switch can revoke access"],
    },
    token: {
      title: "Personal access token",
      points: ["Agents act as you, on every repo the token reaches", "Only GitHub can revoke it", "Nothing to install"],
    },
  },
};

export const CONSOLE_SIGN_IN_NOTE =
  "To sign in with your account instead, connect it from Switch Console on your computer.";

/** A Switch Console link to its Connectors, in the workspace the dashboard
 * is showing, on the Switch the dashboard belongs to. */
export function consoleConnectorsLink(workspaceId: string, origin: string): string {
  const query = new URLSearchParams({ server: origin, workspace: workspaceId });
  return `switchdash://open/connections?${query.toString()}`;
}

/** On the card of a connector whose sign-in can only finish in Switch Console. */
export const CONSOLE_CONNECT_CARD = "Connect in Switch Console.";

export const CONSOLE_CONNECT_NOTE =
  "Its sign-in can only finish in Switch Console on your computer: open its Connectors, and connect it there.";

/** Said under "Connected as" when the connection no longer works; null while it does. */
export function brokenLine(
  connection: Pick<
    ServiceConnection,
    | "slug"
    | "status"
    | "auth_type"
    | "web_sign_in"
    | "manual_sign_in"
    | "method"
    | "reconnect_code"
    | "reconnect_reason"
    | "app_source"
  >,
): string | null {
  if (connection.status === "active" || connection.status === "not_connected") return null;
  if (connection.auth_type === "api_key") return "Its key needs replacing before agents can use it again.";
  // A GitHub sign-in through an App replaced here: its agents' grants are
  // kept, and move to the new App once its owner signs in through it.
  if (connection.slug === "github" && connection.reconnect_code === "client_replaced")
    return `${connection.app_source === "organization" ? "Your organization" : "Switch"} changed its GitHub App. Reconnect to keep using it.`;
  // Signed in through an app this server no longer has: no sign-in can mend
  // it, only a pasted token.
  if (connection.reconnect_code === "sign_in_unavailable" && connection.reconnect_reason)
    return connection.reconnect_reason;
  if (isPasted(connection))
    return (
      connection.reconnect_reason ??
      (connection.method === "token"
        ? "Its token needs replacing before agents can use it again."
        : "Its keys need replacing before agents can use them again.")
    );
  return connection.web_sign_in || connection.manual_sign_in
    ? "It needs a fresh sign-in before agents can use it again."
    : "It needs a fresh sign-in, from Switch Console, before agents can use it again.";
}

/** The warning under a GitHub page whose App was replaced here, with how
 * many of the viewer's agents it holds up; null for any other connection. */
export function replacedAppWarning(
  connection: Pick<ServiceConnection, "slug" | "status" | "reconnect_code" | "app_source">,
  agents: number,
): { title: string; description: string } | null {
  if (connection.status === "active" || connection.status === "not_connected") return null;
  if (connection.slug !== "github" || connection.reconnect_code !== "client_replaced") return null;
  return {
    title: `${connection.app_source === "organization" ? "Your organization" : "Switch"} changed its GitHub App`,
    description:
      agents === 0
        ? "Reconnect to keep using GitHub."
        : `Reconnect to restore access for ${agents === 1 ? "1 agent" : `${agents} agents`}. ${agents === 1 ? "Its" : "Their"} repositories stay as they were.`,
  };
}

/** What the connector's page says when the browser comes back from a
 * sign-in it started: a success toast, a notice to keep, or why it failed. */
export function signInOutcomeMessage(
  outcome: SignInOutcome,
  connector: string,
): { toast: string | null; error: string | null } {
  if (outcome.status === "connected")
    return {
      toast: outcome.account ? `Connected to ${connector} as ${outcome.account}.` : `${connector} is connected.`,
      error: null,
    };
  if (outcome.status === "failed")
    return { toast: null, error: outcome.error ?? `${connector} sign-in failed. Connect again.` };
  return { toast: null, error: `The ${connector} sign-in didn't finish. Connect again.` };
}

/** "Project management · 3 people connected": the category, and for a
 * workspace admin how many people here have connected it. */
export function catalogueMeta(
  connection: Pick<ServiceConnection, "category">,
  peopleConnected: number | null,
): string {
  if (peopleConnected === null || peopleConnected === 0) return connection.category ?? "";
  const people = peopleConnected === 1 ? "1 person" : `${peopleConnected} people`;
  return [connection.category, `${people} connected`].filter(Boolean).join(" · ");
}

/**
 * Why the connector is off in this workspace, and who can turn it back on;
 * null while it is on. The organization's lock is out of every workspace
 * admin's reach, and says so; anything else a workspace admin changes.
 */
export function offNotice(
  connection: Pick<ServiceConnection, "workspace_enabled" | "organization_locked" | "decided_by">,
  workspace: string,
): { text: string; fixedIn: "organization" | "workspace" } | null {
  if (connection.workspace_enabled) return null;
  const after = "Agents can't use it here until it is turned back on.";
  if (connection.organization_locked)
    return {
      text: `Switched off in ${workspace} by your organization, for every workspace. ${after} Only an organization admin can turn it back on.`,
      fixedIn: "organization",
    };
  const why =
    connection.decided_by === "organization_default"
      ? `Off in ${workspace} by your organization's default.`
      : connection.decided_by === "workspace"
        ? `Switched off in ${workspace} by a workspace admin.`
        : `Off in ${workspace} by default.`;
  return { text: `${why} ${after} A workspace admin can turn it on.`, fixedIn: "workspace" };
}

export function signInLabel(
  connection: Pick<
    ServiceConnection,
    | "auth_type"
    | "slug"
    | "publisher"
    | "name"
    | "pass_through"
    | "method"
    | "status"
    | "paste"
    | "sign_in_unavailable_reason"
    | "sign_in_app"
    | "app_source"
    | "custom"
  >,
): string {
  if (connection.custom) return customSignInLabel(connection.auth_type, connection.custom);
  if (connection.auth_type === "api_key") return "A key you paste";
  if (connection.method === "token") return "A token you pasted";
  if (connection.method === "keys") return "Keys you pasted";
  if (githubThroughApp(connection))
    return connection.sign_in_unavailable_reason !== null
      ? "A personal access token (the Switch GitHub App isn't set up here)"
      : connection.status !== "active" && connection.paste.some((way) => way.method === "token")
      ? "The Switch GitHub App, or a personal access token"
      : `Sign in with GitHub, ${throughApp(connection.app_source)}`;
  const at = `Sign in at ${connection.publisher ?? connection.name}`;
  return connection.sign_in_app ? `${at}, ${throughApp(connection.sign_in_app)}` : at;
}

function plural(count: number, unit: string): string {
  return `${count} ${unit}${count === 1 ? "" : "s"}`;
}

/** How long what an agent is handed lasts. */
export function accessLastsLabel(
  connection: Pick<ServiceConnection, "auth_type" | "token_lifetime">,
): string {
  if (connection.auth_type === "api_key") return "The key itself, which doesn't expire";
  const seconds = connection.token_lifetime;
  if (seconds === null) return "Not stated";
  if (seconds < 3600) return plural(Math.round(seconds / 60), "minute");
  if (seconds < 86_400) return plural(Math.round(seconds / 3600), "hour");
  return plural(Math.round(seconds / 86_400), "day");
}

/** The level a grant gives, as its badge says it. A connector whose agents
 * use the owner's own token is on or off, at the connection's level. */
export function grantLabel(grant: Pick<ServiceGrant, "access">, passThrough: boolean): string {
  if (passThrough) return "On";
  return grant.access === "write" ? "Read and write" : "Read";
}

/** "Connected 2026-11-03 · 2 agents using it". */
export function personLine(person: ConnectedPerson, format: (iso: string) => string): string {
  const agents = person.agents === 1 ? "1 agent" : `${person.agents} agents`;
  return `Connected ${format(person.connected_at)} · ${agents} using it`;
}

/** What disconnecting your own connection costs: how many of your agents
 * lose it, where that was read (null where it wasn't), and that their grants
 * go with it. */
export function disconnectDescription(connector: string, grantedAgents: number | null): string {
  if (grantedAgents === null)
    return `Your agents lose ${connector}: their grants on it are removed.`;
  if (grantedAgents === 0) return `No agent of yours is using ${connector}.`;
  if (grantedAgents === 1)
    return "The agent you granted access loses it immediately: its grant is removed.";
  return `All ${grantedAgents} agents you granted access lose it immediately: their grants are removed.`;
}

export function revokeConfirmation(
  person: Pick<ConnectedPerson, "name" | "agents">,
  connector: string,
): { title: string; description: string } {
  const agents =
    person.agents === 0
      ? ""
      : ` ${person.agents === 1 ? "Their 1 agent loses" : `Their ${person.agents} agents lose`} ${connector}, and what was handed out to ${person.agents === 1 ? "it" : "them"} is revoked.`;
  return {
    title: `Revoke ${person.name}'s ${connector} access?`,
    description: `${person.name} is disconnected from ${connector} in this workspace.${agents} They can connect it again.`,
  };
}

/** Said of an agent others can address: whoever addresses it would have it
 * act as its owner, the viewer (null) or someone else, by name. */
export function openAgentNote(ownerName: string | null): string {
  return `Others can address it; it would act as ${ownerName ?? "you"}.`;
}

/** What stops anyone here using a connector, in a few words for the card's
 * one line, for every reason the server gives. The server's own sentence is
 * longer; a reason it adds later shows that sentence, or failing that a word
 * that still says it can't be used. */
export const UNAVAILABLE: Record<UnavailableCode, string> = {
  coming_soon: "Coming soon",
  switched_off: "Turned off in Switch's configuration",
  needs_https: "Can't be set up here",
  needs_public_url: "Can't be set up here",
  app_not_set_up: "Switch's app isn't set up",
  not_set_up: "Not offered here",
  organization_app_unusable: "Your organization's app isn't working",
  not_fully_set_up: "Its app isn't fully set up",
  key_never_expires: "Disabled by policy",
};

/** Who is looking, as far as a connector's card cares: whether they turn
 * services on for the workspace, whether they set up the deployment's
 * connector apps, and, where the workspace belongs to an organization, which
 * brings its own apps, whether they set up their organization's. */
export interface CardViewer {
  administers: boolean;
  setsUpApps: boolean;
  organizationApps: boolean;
  setsUpOrganizationApps: boolean;
}

/** The person looking, from what their session may do. */
export function cardViewer(capabilities: Capabilities): CardViewer {
  return {
    administers: capabilities.administersWorkspace,
    setsUpApps: capabilities.canManageConnectorApps,
    organizationApps: capabilities.inOrganization,
    setsUpOrganizationApps: capabilities.administersOrganization,
  };
}

/** Where a connector's app is set up by the person looking: the deployment's
 * apps for whoever may set them up, else their organization's, with that
 * connector's setup open. */
export function setUpPath(slug: string, viewer: Pick<CardViewer, "setsUpApps">): string {
  return viewer.setsUpApps
    ? `/settings/org/connector-apps?set_up=${slug}`
    : `/settings/org/connectors?${new URLSearchParams({ tab: "apps", app: slug, setup: slug })}`;
}

/** A connector waiting on its app, as the person looking can act on it. */
function waitingOnApp(
  name: string,
  app: string,
  viewer: CardViewer,
): { detail: string; quick: ConnectorCardView["quick"] } {
  // Named where it is another connector's app (Google Docs signs in through
  // Google Workspace's), so the person knows which one to set up.
  const its = app === name ? "its app" : `the ${app} app`;
  const whose = app === name ? `${name}'s app` : `the ${app} app`;
  if (viewer.setsUpApps)
    return { detail: `Set up ${its} once, and everyone here can connect ${name}.`, quick: "set_up" };
  if (viewer.organizationApps && viewer.setsUpOrganizationApps)
    return {
      detail: `Set up ${whose} for your organization once, and everyone in it can connect ${name}.`,
      quick: "set_up",
    };
  if (viewer.organizationApps)
    return {
      detail: `Waiting on an organization admin to set up ${whose}. Ask one to set it up under Organization settings › Connectors.`,
      quick: null,
    };
  return { detail: `Waiting on whoever runs Switch to set up ${whose}.`, quick: null };
}

/** What stops it being used here, in the card's few words; "Unavailable"
 * for a reason this dashboard does not know. */
function unavailableLabel(code: string | null): string {
  return code !== null && code in UNAVAILABLE ? UNAVAILABLE[code as UnavailableCode] : "Unavailable";
}

/**
 * A connector's card as Switch Console's catalog draws it: one state, with
 * its reason, and the one control the person looking can use. When several
 * apply, the first of these wins: not built yet, not usable here (except an
 * app not set up yet waits on the workspace's switch first), off in this
 * workspace, needing a fresh sign-in, connected, and otherwise ready to
 * connect where that can start from here. One reaching less than the whole
 * service says so beside the last two. A custom connector's says whose it is.
 */
export function connectorCardView(
  connection: ServiceConnection,
  viewer: CardViewer,
  meta: string,
  busy: boolean,
): ConnectorCardView {
  const view = stateCardView(connection, viewer, meta, busy);
  return connection.custom ? customCardView(view, connection.custom) : view;
}

function stateCardView(
  connection: ServiceConnection,
  viewer: CardViewer,
  meta: string,
  busy: boolean,
): ConnectorCardView {
  const base = {
    slug: connection.slug,
    name: connection.name,
    description: connection.description,
    meta,
    category: connection.category,
    comingSoon: !connection.enabled,
    beta: Boolean(connection.beta),
    blocked: !connection.workspace_enabled || !connection.connectable,
    busy,
    iconUrl: null,
    tags: [],
  };
  const muted = (label: string, detail: string | null, quick: ConnectorCardView["quick"]) => ({
    ...base,
    badge: { label, tone: "muted" as const },
    detail,
    quick,
  });
  if (!connection.enabled) return muted("Coming soon", null, null);
  const setUpLater = connection.unavailable_code === "app_not_set_up" && !connection.workspace_enabled;
  if (connection.unavailable_reason !== null && !setUpLater) {
    if (connection.unavailable_code === "app_not_set_up") {
      const waiting = waitingOnApp(connection.name, connection.app?.name ?? connection.name, viewer);
      return muted("Needs setup", waiting.detail, waiting.quick);
    }
    return muted(unavailableLabel(connection.unavailable_code), connection.unavailable_reason, null);
  }
  if (!connection.workspace_enabled)
    return connection.organization_locked
      ? muted("Off in this workspace", "Set by your organization.", null)
      : viewer.administers
        ? muted("Off in this workspace", "Turn it on so people in this workspace can connect it.", "turn_on")
        : muted("Off in this workspace", "Ask a workspace admin to turn it on.", null);
  // Listed only while connected, and not connected anew: it says so in
  // place of its state.
  if ((connection.replaced_by ?? []).length > 0)
    return {
      ...base,
      badge: { label: "Legacy", tone: "muted" },
      detail:
        connection.status === "active"
          ? "Now separate connectors. Yours keeps working."
          : connection.status === "needs_reauthorization"
            ? "Now separate connectors. Yours stopped working; connect them instead."
            : "Now separate connectors.",
      quick: connection.status === "active" ? "connected" : null,
    };
  if (connection.status === "needs_reauthorization")
    return { ...base, badge: { label: "Reconnect needed", tone: "problem" }, detail: brokenLine(connection), quick: null };
  // Reaches less than the service as a whole (an access profile's limit):
  // said before connecting and after.
  const limit = connection.access_limit ?? null;
  const badge = limit === null ? null : { label: "Limited", tone: "muted" as const };
  if (connection.status === "active") return { ...base, badge, detail: limit, quick: "connected" };
  const way = connectWay(connection);
  if (way === "console") return { ...base, badge, detail: CONSOLE_CONNECT_CARD, quick: null };
  return { ...base, badge, detail: limit, quick: way === null ? null : "connect" };
}

/** The query that opens a connector page's Add agent as it arrives, just connected elsewhere. */
export const ADD_AGENTS = "addAgents";

/** A connector's page, opening its Add agent: where connecting it from elsewhere leads. */
export function connectedPath(slug: string): string {
  return `/connectors/${slug}?${ADD_AGENTS}=1`;
}
