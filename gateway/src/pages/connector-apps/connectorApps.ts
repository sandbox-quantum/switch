/**
 * What the Connectors page shows, decided here and only displayed by the
 * components: each card's state, the one sentence and button that go with
 * it, the order, which actions it offers, and the wording of every dialog.
 * Labels follow what Google and GitHub call things, so the operator can copy
 * values across.
 */
import type {
  ConnectorApp,
  ConnectorAppChoiceField,
  ConnectorAppField,
  ConnectorAppImpact,
  ConnectorAppScope,
} from "../../data/api";

export type CardState = "ready" | "not_set_up" | "configured" | "attention";

export type AttentionCause =
  | "setup_blocked"
  | "check_failed"
  | "unreadable"
  | "load_error"
  | "saved_ignored"
  | "stale";

export type CardAction = "set_up" | "manage_here" | "check" | "update_secret" | "enter_again";

export interface Attention {
  cause: AttentionCause;
  sentence: string;
  /** The one fix offered beside the sentence; null where there is nothing to press. */
  action: CardAction | null;
}

export type MenuAction = "update_secret" | "switch_app" | "remove";

export type Audience = "internal" | "external";

export interface InstructionDownload {
  filename: string;
  label: string;
  content: string;
  /** Short reassurance shown beneath the download button. */
  note?: string;
}

export interface ManualSetupFallback {
  title: string;
  redirectHeading: string;
  redirectText: string;
  redirectUris: string[];
  scopesHeading: string;
  scopesText: string;
  scopes: string[];
}

export interface Instruction {
  text: string;
  /** Values to paste at the vendor, each offered with a copy button. */
  copy: string[];
  /** The vendor's page for this step, where it has one of its own. */
  link: { label: string; href: string } | null;
  /** Values to pick at the vendor, one per line. */
  items: string[];
  /** Fields to fill in at the vendor, as one table: a value to copy, or the values to pick. */
  fields: SetupField[];
  /** The step as an action, shown above its text; absent where the text says it all. */
  title?: string;
  /** Optional locally generated file download (e.g. a vendor app manifest JSON). */
  download?: InstructionDownload;
  /** Said after the step's link and values: what to do once they are in, or a limit to know. */
  after?: string;
}

export interface SetupField {
  label: string;
  /** One value to paste, offered with a copy button; or the choices to make there, one per line. */
  values: string[];
  copy: boolean;
}

export interface SecretField {
  name: Exclude<ConnectorAppField, "client_id">;
  label: string;
  /** A file the browser reads (the .pem), never shown. */
  file: boolean;
}

const GOOGLE = "google-workspace";
const GMAIL = "gmail";
const AIRTABLE = "airtable";
const BIGQUERY = "bigquery";
const GITLAB = "gitlab";
const SALESFORCE = "salesforce";
const ASANA = "asana";
const SNOWFLAKE = "snowflake";
const HUBSPOT = "hubspot";
const PAGERDUTY = "pagerduty";
const BOX = "box";
const ZOOM = "zoom";

export function vendorName(app: Pick<ConnectorApp, "slug" | "kind" | "name">): string {
  if (app.kind === "github_app") return "GitHub";
  if (app.slug === GOOGLE || app.slug === GMAIL || app.slug === BIGQUERY) return "Google";
  return app.name;
}

/** "12 people in 3 workspaces", "1 person in 1 workspace". */
export function peopleIn(usage: ConnectorAppImpact): string {
  const people = usage.connected_members === 1 ? "1 person" : `${usage.connected_members} people`;
  const workspaces = usage.workspaces === 1 ? "1 workspace" : `${usage.workspaces} workspaces`;
  return `${people} in ${workspaces}`;
}

function variables(app: ConnectorApp): string {
  return app.configuration_variables.join(" and ");
}

/** Copied into Switch, and waiting for the configuration to be removed. */
export function waitingForRestart(app: ConnectorApp): boolean {
  return (
    app.source === "configuration" &&
    app.saved_ignored &&
    app.saved_client_id !== null &&
    app.saved_client_id === app.client_id
  );
}

/** What needs the operator, most pressing first; null when nothing does. */
export function attention(app: ConnectorApp, checkFailure: string | null): Attention | null {
  // A configured app keeps working: only setting one up here is blocked.
  if (app.setup_blocked !== null && app.source !== "configuration")
    return { cause: "setup_blocked", sentence: app.setup_blocked, action: "set_up" };
  if (checkFailure !== null)
    return { cause: "check_failed", sentence: checkFailure, action: "update_secret" };
  if (app.unreadable)
    return {
      cause: "unreadable",
      sentence: "Switch can't read the saved secret any more.",
      action: "enter_again",
    };
  if (app.load_error !== null)
    return { cause: "load_error", sentence: app.load_error, action: "enter_again" };
  if (app.saved_ignored && !waitingForRestart(app))
    return {
      cause: "saved_ignored",
      sentence: `Saved here, but ${variables(app)} is still set, so Switch uses that. Remove it and restart Switch.`,
      action: "manage_here",
    };
  if (app.stale_connections > 0)
    return {
      cause: "stale",
      sentence:
        app.stale_connections === 1
          ? "1 person still needs to reconnect."
          : `${app.stale_connections} people still need to reconnect.`,
      action: null,
    };
  return null;
}

export function cardState(app: ConnectorApp, checkFailure: string | null): CardState {
  if (attention(app, checkFailure) !== null) return "attention";
  if (app.source === "configuration") return "configured";
  if (app.source === "saved") return "ready";
  return "not_set_up";
}

export function stateLabel(state: CardState): string {
  switch (state) {
    case "ready":
      return "Ready";
    case "not_set_up":
      return "Not set up";
    case "configured":
      return "Set in configuration";
    case "attention":
      return "Needs attention";
  }
}

const ORDER: Record<CardState, number> = {
  attention: 0,
  not_set_up: 1,
  configured: 2,
  ready: 3,
};

/** Cards that need attention first, then not set up, then working. */
export function cardOrder(
  apps: ConnectorApp[],
  checkFailures: Record<string, string>,
): ConnectorApp[] {
  return [...apps].sort(
    (a, b) =>
      ORDER[cardState(a, checkFailures[a.slug] ?? null)] -
        ORDER[cardState(b, checkFailures[b.slug] ?? null)] || a.name.localeCompare(b.name),
  );
}

export function notSetUpSentence(app: ConnectorApp): string {
  const what = app.kind === "github_app" ? "GitHub App" : `${vendorName(app)} client`;
  // An organization's page: its workspaces may use the server's app meanwhile.
  if (app.server_app === true)
    return `Your workspaces use Switch's ${what}. Add your organization's own to use that instead.`;
  if (app.server_app === false)
    return `People in your organization can't connect ${app.name} until you add your organization's ${what}.`;
  return app.kind === "github_app"
    ? "People can't connect GitHub until you add Switch's GitHub App."
    : `People can't connect ${app.name} until you add Switch's ${vendorName(app)} client.`;
}

/** The card's one obvious button. */
export function primaryAction(app: ConnectorApp, checkFailure: string | null): CardAction | null {
  const state = cardState(app, checkFailure);
  if (state === "not_set_up") return "set_up";
  if (state === "attention") {
    const fix = attention(app, checkFailure)?.action ?? null;
    return fix ?? (app.source === "none" ? null : "check");
  }
  if (state === "configured") return app.deprecated || waitingForRestart(app) ? null : "manage_here";
  return "check";
}

export function actionLabel(app: ConnectorApp, action: CardAction): string {
  switch (action) {
    case "set_up":
      return `Set up ${app.kind === "github_app" ? "GitHub" : app.name}`;
    case "manage_here":
      return "Move into Switch";
    case "check":
      return "Check it works";
    case "update_secret":
      return "Update secret";
    case "enter_again":
      return "Enter it again";
  }
}

/** The ⋯ menu: changes split by what they do to the people connected. */
export function menuActions(app: ConnectorApp): MenuAction[] {
  if (app.source === "saved") return ["update_secret", "switch_app", "remove"];
  // Saved, but unusable: it can be entered again, or removed.
  if (app.source === "none" && app.saved_client_id !== null) return ["remove"];
  return [];
}

export function menuLabel(app: ConnectorApp, action: MenuAction): string {
  switch (action) {
    case "update_secret":
      return app.kind === "github_app" ? "Update secret or private key" : "Update secret";
    case "switch_app":
      return "Use a different app";
    case "remove":
      return "Remove";
  }
}

export function configuredSentence(app: ConnectorApp): string {
  if (app.deprecated)
    return "Using HOSTED_GITHUB_CONFIG_PATH, which names no private key, so GitHub can be connected but not granted. Set up the GitHub App here instead, after unsetting it.";
  const one = app.configuration_variables.length === 1;
  const from = `From ${variables(app)}. Change ${one ? "it" : "them"} there, or remove ${one ? "it" : "them"} to manage it here.`;
  if (waitingForRestart(app))
    return `${from} A copy is saved here, same client. Remove the ${one ? "variable" : "variables"} and restart Switch to use the copy.`;
  return from;
}

/** Whether `value` is one `field` takes, as Core checks it: its pattern, in full. */
export function fitsChoice(field: ConnectorAppChoiceField, value: string): boolean {
  try {
    return new RegExp(`^(?:${field.pattern})$`).test(value);
  } catch {
    // A pattern this browser can't read: Core still checks the value.
    return value !== "";
  }
}

export function secretFields(app: Pick<ConnectorApp, "kind">): SecretField[] {
  const secret: SecretField = { name: "client_secret", label: "Client secret", file: false };
  return app.kind === "github_app"
    ? [secret, { name: "private_key", label: "Private key", file: true }]
    : [secret];
}

/** "ends in ab12", or a key's fingerprint, shown on the card's Secret row. */
export function secretSummary(app: ConnectorApp): string | null {
  const secret = app.secrets.client_secret;
  const parts = [];
  if (secret?.set) parts.push(secret.last4 ? `Ends in ${secret.last4}` : "Set");
  const key = app.secrets.private_key;
  if (key?.set) parts.push(key.fingerprint ? `Key ${key.fingerprint}` : "Key set");
  return parts.length ? parts.join(" · ") : null;
}

export function usedBy(app: ConnectorApp): string {
  return `Used by ${peopleIn(app)}`;
}

/** Organizations that saved their own app in place of this one; null for none. */
export function ownAppsSentence(app: Pick<ConnectorApp, "organizations_with_own_app">): string | null {
  const count = app.organizations_with_own_app ?? 0;
  if (count === 0) return null;
  return count === 1
    ? "1 organization uses its own App, so this one doesn't apply there."
    : `${count} organizations use their own App, so this one doesn't apply there.`;
}

/** "Contents", "Contents and Pull requests", "A, B and C". */
function joined(names: string[]): string {
  if (names.length <= 1) return names.join("");
  return `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`;
}

/** What a GitHub App short of the write permissions means; null for any other app. */
export function readOnlySentence(app: Pick<ConnectorApp, "read_only" | "lacks_write">): string | null {
  if (!app.read_only) return null;
  return `Agents can read only: the App lacks ${joined(app.lacks_write)} write. Write grants are refused.`;
}

/** Google's choice of who may connect; it changes only the instructions. */
export function asksWhoConnects(app: Pick<ConnectorApp, "slug">): boolean {
  return app.slug === GOOGLE || app.slug === GMAIL || app.slug === BIGQUERY;
}

/** Whether step 1 offers to turn its Setup steps into links to the person's own org. */
export function asksForOrgAddress(app: Pick<ConnectorApp, "slug">): boolean {
  return app.slug === SALESFORCE;
}

/** Whether a sign-in asks for all of Drive (`drive` or `drive.readonly`), which Google reviews more closely. */
export function readsAllOfDrive(app: Pick<ConnectorApp, "scopes">): boolean {
  return app.scopes.some(
    (scope) => scope.endsWith("/auth/drive") || scope.endsWith("/auth/drive.readonly"),
  );
}

/**
 * What a sign-in reaches that Google reviews with a security assessment: all
 * of Drive (`drive` or `drive.readonly`), or Gmail. Null when nothing does.
 */
export function assessedData(app: Pick<ConnectorApp, "scopes">): string | null {
  if (app.scopes.some((scope) => scope.includes("/auth/gmail."))) return "Gmail";
  return readsAllOfDrive(app) ? "all of Drive" : null;
}

/** Google's Audience step: Internal, or External with test users until Google verifies the app. */
export function audienceStep(audience: Audience, assessed: string | null): Instruction {
  const link = { label: "Open Audience", href: `${GOOGLE_CLOUD}/auth/audience` };
  if (audience === "internal")
    return {
      title: "Set the audience",
      text: "Select Internal. Google verification is not required for internal apps.",
      after: "Internal is only available for projects within a Google organization. Greyed out? Use a project in your organization, or choose Anyone with a Google account above.",
      copy: [],
      link,
      items: [],
      fields: [],
    };
  const review = assessed
    ? ` Because Switch reads ${assessed}, Google's review includes a security assessment renewed every year.`
    : " To let anyone connect, publish the app and submit it for Google's verification.";
  return {
    title: "Set the audience",
    text: "Select External, and add the people who will try it as test users.",
    after: `Until Google verifies the app, only test users can connect, they see a warning that it is unverified, and they reconnect every 7 days.${review}`,
    copy: [],
    link,
    items: [],
    fields: [],
  };
}

/** Step 1's heading: what is made at the vendor. */
export function createStepTitle(app: Pick<ConnectorApp, "slug" | "name" | "kind">): string {
  return app.slug === GOOGLE || app.slug === GMAIL || app.slug === BIGQUERY
    ? "Create an OAuth app"
    : `Create the app at ${vendorName(app)}`;
}

const GOOGLE_CLOUD = "https://console.cloud.google.com";

/** The addresses to register, in one step: a vendor that matches the port needs every one. */
function redirectStep(intro: string, redirects: string[]): Instruction {
  return { text: intro, copy: redirects, link: null, items: [], fields: [] };
}

/** Scopes one row per resource, its read and write side by side. */
function scopeRows(scopes: string[]): string[] {
  const rows = new Map<string, string[]>();
  for (const scope of scopes) {
    const resource = scope.slice(0, scope.lastIndexOf(":"));
    rows.set(resource, [...(rows.get(resource) ?? []), scope]);
  }
  return [...rows.values()].map((row) => row.join(", "));
}

function present(value: string | null): string[] {
  return value === null ? [] : [value];
}

// A Salesforce org's own name, as its URLs carry it: "acme", or
// "acme--uat.sandbox" and "acme-dev-ed.develop" for the other kinds of org.
const SALESFORCE_ORG = /^[a-z0-9-]+(?:\.(?:develop|sandbox|scratch|demo|patch|trailblaze))?$/;
const SALESFORCE_HOST =
  /^(.+?)\.(?:my\.salesforce\.com|lightning\.force\.com|my\.salesforce-setup\.com)$/;

/**
 * The base of an org's Setup pages, read from any address of that org a
 * person pastes (or its My Domain name alone), or null when it isn't one.
 * Only `https://<org>.lightning.force.com` is ever built, so a pasted address
 * never decides where a link goes beyond naming the org.
 */
export function salesforceSetupBase(address: string): string | null {
  let host = address.trim().toLowerCase();
  if (host === "") return null;
  if (host.includes("/")) {
    try {
      host = new URL(host.includes("://") ? host : `https://${host}`).hostname;
    } catch {
      return null;
    }
  }
  const org = SALESFORCE_HOST.exec(host)?.[1] ?? host;
  return SALESFORCE_ORG.test(org) ? `https://${org}.lightning.force.com` : null;
}

function salesforceLink(base: string | null, label: string, page: string): Instruction["link"] {
  return base === null ? null : { label, href: `${base}/lightning/setup/${page}` };
}

const SNOWFLAKE_MCP_DOCS =
  "https://docs.snowflake.com/en/user-guide/snowflake-cortex/cortex-agents-mcp";

/** The security integration Snowflake's administrator creates for Switch. */
export function snowflakeIntegration(redirect: string | null): string {
  return [
    "CREATE SECURITY INTEGRATION SWITCH",
    "  TYPE = OAUTH ENABLED = TRUE",
    "  OAUTH_CLIENT = CUSTOM OAUTH_CLIENT_TYPE = 'CONFIDENTIAL'",
    `  OAUTH_REDIRECT_URI = '${redirect ?? "<Switch's callback URL>"}'`,
    // Snowflake refuses an http redirect unless the integration allows it,
    // as a local server's is.
    ...(redirect?.startsWith("http://") ? ["  OAUTH_ALLOW_NON_TLS_REDIRECT_URI = TRUE"] : []),
    "  OAUTH_ISSUE_REFRESH_TOKENS = TRUE",
    "  OAUTH_USE_SECONDARY_ROLES = NONE",
    "  ALLOWED_ROLES_LIST = ('<role>');",
  ].join('\n');
}

/** Step 1 of setting up: creating the app at the vendor, one page at a time. */
export function setupInstructions(
  app: ConnectorApp,
  audience: Audience,
  publicUrl: string | null,
  salesforceAddress = "",
): Instruction[] {
  const redirect = app.redirect_uri;
  if (app.kind === "github_app")
    return [
      {
        text: "Create a new GitHub App on GitHub. For an App your organization owns, start from the organization's settings instead.",
        copy: [],
        link: { label: "Open GitHub", href: "https://github.com/settings/apps/new" },
        items: [],
        fields: [],
      },
      {
        text: "Fill in these fields:",
        copy: [],
        link: null,
        items: [],
        fields: [
          { label: "Homepage URL", values: present(publicUrl), copy: true },
          { label: "Callback URL", values: present(redirect), copy: true },
          { label: "Expire user authorization tokens", values: ["Leave on"], copy: false },
          { label: "Webhook", values: ["Untick Active"], copy: false },
          {
            label: "Repository permissions",
            values: ["Contents: Read and write", "Pull requests: Read and write"],
            copy: false,
          },
          { label: "Where can it be installed", values: ["Any account"], copy: false },
        ],
      },
      {
        text: "Create the GitHub App. On its page, generate a client secret and a private key, and keep the downloaded .pem file.",
        copy: [],
        link: null,
        items: [],
        fields: [],
      },
    ];
  if (app.slug === SALESFORCE) {
    const setup = salesforceSetupBase(salesforceAddress);
    return [
      {
        text: "This needs a Developer Edition or paid org: a trial has no SObject Mutations. In Setup, type MCP in Quick Find, open the MCP page it finds, and activate SObject Mutations. Leave SObject All and SObject Deletes off: they delete records.",
        copy: [],
        link: salesforceLink(setup, "Open the MCP page", "McpServer/home"),
        items: [], fields: [],
      },
      {
        text: "In Setup, type external client in Quick Find, open External Client App Manager, and choose New External Client App. Connected Apps don't work with Salesforce's hosted MCP.",
        copy: [],
        link: salesforceLink(setup, "Open New External Client App", "ManageExternalClientApplication/create"),
        items: [], fields: [],
      },
      {
        text: "Under API (Enable OAuth Settings), tick Enable OAuth.",
        copy: [],
        link: null,
        items: [], fields: [],
      },
      redirectStep(
        "In Callback URL, enter this:",
        app.redirect_uris,
      ),
      {
        text: "Under OAuth Scopes, add exactly these:",
        copy: [],
        link: null,
        items: scopeRows(app.scopes), fields: [],
      },
      {
        text: "Under Security, tick Require Secret for Web Server Flow and Issue JSON Web Token (JWT)-based access tokens for named users. PKCE is already on. Fill in Contact Email and create the app.",
        copy: [],
        link: null,
        items: [], fields: [],
      },
      {
        text: "On the app's Policies tab, choose Edit. Under OAuth Policies, App Authorization, Named User JWT-Based Access Token Settings, choose Set app-specific token timeout and pick 2 Hours. Switch never hands an agent a Salesforce token that lasts longer, so a longer org default would stop agents from reaching Salesforce.",
        copy: [],
        link: null,
        items: [], fields: [],
      },
      {
        text: "Copy the Consumer Key and Consumer Secret from the app's Settings. A new app can take a few minutes to start working: if the check fails right after you create it, wait and check again.",
        copy: [],
        link: salesforceLink(setup, "Open External Client App Manager", "ManageExternalClientApplication/home"),
        items: [], fields: [],
      },
    ];
  }
  if (app.slug === BIGQUERY)
    return [
      {
        title: "Select a Google Cloud project",
        text:
          audience === "internal"
            ? "Create or select a project under your organization. The BigQuery API is on in a new project."
            : "Create or select a project. The BigQuery API is on in a new project.",
        copy: [],
        link: { label: "Open Google Cloud", href: `${GOOGLE_CLOUD}/home/dashboard` },
        items: [],
        fields: [],
      },
      {
        title: "Configure branding",
        text: "Enter an app name and support email.",
        copy: [],
        link: { label: "Open Branding", href: `${GOOGLE_CLOUD}/auth/branding` },
        items: [],
        fields: [],
      },
      audienceStep(audience, null),
      {
        title: "Create an OAuth client",
        text: "Select Web application as the application type.",
        copy: [],
        link: { label: "Open Clients", href: `${GOOGLE_CLOUD}/auth/clients` },
        items: [],
        fields: [],
      },
      {
        title: "Add the redirect URIs",
        text: "Paste each of these under Authorized redirect URIs.",
        after: "Create the client and save its Client ID and Client secret.",
        copy: app.redirect_uris,
        link: null,
        items: [],
        fields: [],
      },
      {
        title: "Give people BigQuery roles",
        text: "Give each person who connects the roles BigQuery MCP Tool User, BigQuery Job User and BigQuery Data Viewer on the project, or more where agents should change data.",
        copy: [],
        link: null,
        items: [],
        fields: [],
      },
    ];
  if (app.slug === AIRTABLE)
    return [
      {
        text: "In Airtable's Builder Hub, under OAuth integrations, register a new OAuth integration. Use an Airtable account your organization owns: whoever owns the integration can delete it, and that disconnects everyone.",
        copy: [],
        link: { label: "Open Builder Hub", href: "https://airtable.com/create/oauth" },
        items: [], fields: [],
      },
      {
        text: "Name it as people should see it on Airtable's consent page, for example Switch.",
        copy: [],
        link: null,
        items: [], fields: [],
      },
      redirectStep(
        "Under OAuth redirect URLs, add this one:",
        app.redirect_uris,
      ),
      {
        text: "Under Scopes, tick exactly these:",
        copy: [],
        link: null,
        items: scopeRows(app.scopes), fields: [],
      },
      {
        text: "Register the integration. On its page, generate a client secret, and copy the Client ID and the secret.",
        copy: [],
        link: null,
        items: [], fields: [],
      },
      {
        text: "Fill in its support email, privacy policy URL and terms of service URL. Until all three are set, Airtable lets only the owner connect.",
        copy: [],
        link: null,
        items: [], fields: [],
      },
    ];
  if (app.slug === SNOWFLAKE)
    return [
      {
        text: "In Snowflake, as an account administrator, create the MCP server (CREATE MCP SERVER) and a role with USAGE on it, on a warehouse and on only the objects its tools need. Make it the default role of the people who will connect.",
        copy: [],
        link: { label: "Open Snowflake's guide", href: SNOWFLAKE_MCP_DOCS },
        items: [],
        fields: [],
      },
      {
        text: "Create a security integration for Switch, putting that role in ALLOWED_ROLES_LIST:",
        copy: [snowflakeIntegration(app.redirect_uri)],
        link: null,
        items: [],
        fields: [],
      },
      {
        text: "Copy its client ID and client secret (OAUTH_CLIENT_ID and OAUTH_CLIENT_SECRET) from:",
        copy: ["SELECT SYSTEM$SHOW_OAUTH_CLIENT_SECRETS('SWITCH');"],
        link: null,
        items: [],
        fields: [],
      },
      {
        text: "Next, enter them with the account identifier from your account URL, and the database, schema and name of the MCP server.",
        copy: [],
        link: null,
        items: [],
        fields: [],
      },
    ];
  if (app.slug === ASANA)
    return [
      {
        text: "In Asana's developer console, create a new app and choose MCP app as its type. Asana refuses sign-ins through an API app. Use an Asana account your organization owns: deleting the app disconnects everyone.",
        copy: [],
        link: { label: "Open the developer console", href: "https://app.asana.com/0/my-apps" },
        items: [], fields: [],
      },
      redirectStep("Under Redirect URLs, add each of these, exactly:", app.redirect_uris),
      {
        text: "Under Manage distribution, choose the workspaces whose members will connect, or Any workspace. A person outside them is refused at sign-in.",
        copy: [],
        link: null,
        items: [], fields: [],
      },
      {
        text: "MCP apps have no scopes to choose. Copy the app's Client ID and Client secret.",
        copy: [],
        link: null,
        items: [], fields: [],
      },
    ];
  if (app.slug === GOOGLE || app.slug === GMAIL)
    return [
      {
        title: "Select a Google Cloud project",
        text:
          audience === "internal"
            ? "Create or select a project under your organization."
            : "Create or select a project.",
        copy: [],
        link: { label: "Open Google Cloud", href: `${GOOGLE_CLOUD}/home/dashboard` },
        items: [],
        fields: [],
      },
      {
        title: "Configure branding",
        text: "Enter an app name and support email.",
        copy: [],
        link: { label: "Open Branding", href: `${GOOGLE_CLOUD}/auth/branding` },
        items: [],
        fields: [],
      },
      audienceStep(audience, assessedData(app)),
      {
        title: "Create an OAuth client",
        text: "Select Web application as the application type.",
        copy: [],
        link: { label: "Open Clients", href: `${GOOGLE_CLOUD}/auth/clients` },
        items: [],
        fields: [],
      },
      {
        title: "Add the redirect URI",
        text: "Paste this under Authorized redirect URIs.",
        after: "Create the client and save its Client ID and Client secret.",
        copy: present(redirect),
        link: null,
        items: [],
        fields: [],
      },
      {
        title: "Enable the APIs",
        text:
          app.slug === GMAIL
            ? "Enable the Gmail API for the project."
            : "Enable the Google Drive, Docs, Sheets, Slides and Calendar APIs for the project.",
        copy: [],
        link: { label: "Open the API Library", href: `${GOOGLE_CLOUD}/apis/library` },
        items: [],
        fields: [],
      },
      {
        title: "Add the scopes",
        text: "Under Data Access, add each of these scopes.",
        copy: app.scopes,
        link: { label: "Open Data Access", href: `${GOOGLE_CLOUD}/auth/scopes` },
        items: [],
        fields: [],
      },
    ];
  if (app.slug === HUBSPOT)
    return [
      {
        title: "Create an MCP Connector in HubSpot",
        text: "In your HubSpot account, open Development → MCP Connectors and click Create MCP connector (do not use Legacy Apps — HubSpot's remote MCP server requires an MCP Connector).",
        copy: [],
        link: { label: "Open HubSpot MCP Guide", href: "https://developers.hubspot.com/mcp" },
        items: [],
        fields: [],
      },
      redirectStep("Name the connector Switch and add this under Redirect URL:", app.redirect_uris),
      {
        title: "Copy the Client ID and Client Secret",
        text: "MCP Connectors don't set scopes on the app — users choose their maximum access (View-only, All, or specific permissions) at HubSpot, and narrow access per agent in Switch. Save and copy the Client ID and Client Secret.",
        copy: [],
        link: null,
        items: [],
        fields: [],
      },
    ];
  if (app.slug === PAGERDUTY)
    return [
      {
        title: "Register a Scoped OAuth app in PagerDuty",
        text: "In PagerDuty, open Integrations → App Registration → New App, name it Switch, enable OAuth 2.0, choose Scoped OAuth (not Classic User OAuth), and leave Confidential client checked.",
        copy: [],
        link: { label: "Open PagerDuty App Registration Guide", href: "https://developer.pagerduty.com/docs/register-an-app" },
        items: [],
        fields: [],
      },
      redirectStep("Under Redirect URL, add this one:", app.redirect_uris),
      {
        title: "Select Permission Scopes and copy credentials",
        text: "Minimal scopes required — adding extra scopes is optional and up to you. Use Search Resource to tick these:",
        copy: [],
        link: null,
        items: scopeRows(app.scopes),
        fields: [],
        after: "Click Register App and copy the Client ID and Client Secret (the secret is shown only once).",
      },
    ];
  if (app.slug === BOX)
    return [
      {
        title: "Create a User app in Box",
        text: "In the Box Developer Console, click Create a New App, name it Switch, and choose App Type: User. If your Box enterprise blocks unpublished apps, ask a Box admin to allow it under Admin Console → Integrations → MCP.",
        copy: [],
        link: { label: "Open Box Developer Console", href: "https://app.box.com/developers/console" },
        items: [],
        fields: [],
      },
      redirectStep(
        "Under Configuration → OAuth 2.0 Redirect URI, add this exact address:",
        app.redirect_uris,
      ),
      {
        title: "Select Application Scopes and copy credentials",
        text: "Minimal scopes required — adding extra scopes is optional and up to you. Under Application Scopes, tick Read all files and folders stored in Box (root_readonly) and Write all files and folders stored in Box (root_readwrite):",
        copy: [],
        link: null,
        items: app.scopes,
        fields: [],
        after: "Click Save Changes, then copy the Client ID and Client Secret from Configuration.",
      },
    ];
  if (app.slug === ZOOM) {
    const redirect = app.redirect_uris[0] ?? app.redirect_uri;
    const manifestJson = JSON.stringify(
      {
        display_information: {
          display_name: "Switch",
          description: "Connect Zoom meetings, recordings, notes, and docs to Switch.",
        },
        oauth_information: {
          usage: "USER_OPERATION",
          development_redirect_uri: redirect,
          production_redirect_uri: redirect,
          oauth_allow_list: app.redirect_uris,
          strict_mode: true,
          scopes: app.scopes.map((scope) => ({ scope, optional: false })),
        },
      },
      null,
      2,
    );
    return [
      {
        title: "Download the manifest",
        text: "Pre-fills User-managed mode, redirect URL, and minimal scopes.",
        copy: [],
        link: null,
        items: [],
        fields: [],
        download: {
          filename: "switch-zoom-manifest.json",
          label: "Download manifest",
          content: manifestJson,
          note: "Generated locally — no secrets included.",
        },
      },
      {
        title: "Upload in Zoom & copy credentials",
        text: "Open Develop → Build from an app manifest, upload the file, and click Create.",
        copy: [],
        link: { label: "Open Zoom App Marketplace", href: "https://marketplace.zoom.us/develop/create" },
        items: [],
        fields: [],
        after: "Stay on Development (no review needed), then copy Client ID and Client Secret.",
      },
    ];
  }
  const steps = [
    redirectStep(
      `Register an OAuth client for Switch at ${app.name}, with ${app.redirect_uris.length > 1 ? "these redirect URIs" : "this redirect URI"}:`,
      app.redirect_uris,
    ),
  ];
  // A vendor refuses a sign-in that asks for a scope its app lacks.
  if (app.scopes.length > 0)
    steps.push({ text: "Give it exactly these scopes:", copy: [], link: null, items: app.scopes, fields: [] });
  return steps;
}

/** Optional collapsible manual fallback shown beneath manifest-based setup steps. */
export function manualSetupFallback(app: ConnectorApp): ManualSetupFallback | null {
  if (app.slug !== ZOOM) return null;
  return {
    title: "Set up manually instead",
    redirectHeading: "Redirect URL (OAuth & Allow List)",
    redirectText: "Open Develop → Build App → General App → User-managed (Development tab).",
    redirectUris: app.redirect_uris,
    scopesHeading: `Scopes (${app.scopes.length})`,
    scopesText: "Minimal scopes required — adding extra scopes is optional and up to you.",
    scopes: app.scopes,
  };
}

export const UPDATE_SECRET_NOTE = "Nobody is disconnected.";

/** "acme (12 repositories in 3 grants)", each GitHub account agents'
 * grants name repositories on; null where they name none. */
export function grantCoverage(usage: Pick<ConnectorAppImpact, "grant_accounts">): string | null {
  const accounts = usage.grant_accounts ?? [];
  if (accounts.length === 0) return null;
  return accounts
    .map(
      (a) =>
        `${a.account} (${counted(a.repositories, "repository", "repositories")} in ${counted(a.grants, "grant", "grants")})`,
    )
    .join(", ");
}

/** Where a new GitHub App must be installed before people reconnect, so
 * their agents' grants move to it without losing a repository. */
export function installFirst(usage: Pick<ConnectorAppImpact, "grant_accounts">): string | null {
  const coverage = grantCoverage(usage);
  if (coverage === null) return null;
  const one = (usage.grant_accounts ?? []).length === 1;
  return `Agents' grants name repositories on ${coverage}. Install the new App on ${one ? "that account" : "each of these"}, with those repositories, before people reconnect, and no agent loses one.`;
}

/** The warning before switching to another app. */
export function switchWarning(app: ConnectorApp, impact: ConnectorAppImpact): string[] {
  const lines = [
    `Everyone connected through the current app (${peopleIn(impact)}) will need to reconnect, and their agents lose ${app.name} until they do.`,
  ];
  if (app.kind === "github_app") {
    lines.push(
      "Their agents keep their grants, which move to the new App as each person reconnects, for the repositories it is installed on.",
    );
    const install = installFirst(impact);
    if (install) lines.push(install);
  }
  lines.push(
    `If the old app's secret leaked, also delete it at ${vendorName(app)}: tokens already handed to agents stay valid until they expire.`,
  );
  return lines;
}

function counted(count: number, one: string, many: string): string {
  return `${count} ${count === 1 ? one : many}`;
}

/** What removing an app does, before it is removed: the one sentence that
 * says where people stand afterwards, and what it touches, counted. Removing
 * revokes nothing: the connections and the grants on them are kept, and
 * work again once their people reconnect. */
export function removeImpact(
  app: ConnectorApp,
  scope: ConnectorAppScope,
): { lead: string; lines: string[]; onGitHub: string | null } {
  const name = app.name;
  const fallsBack = scope === "organization" && app.server_app === true;
  const lead = fallsBack
    ? `Your workspaces go back to Switch's ${name} app.`
    : scope === "organization"
      ? `Nobody in your organization can connect ${name} until your organization sets up an app again.`
      : `Nobody can connect ${name} until an app is set up again.`;
  const lines: string[] = [];
  // Switch forgets the App; GitHub keeps it, installed where it was, and its
  // name stays taken there, so the same name can't be used again until it goes.
  const onGitHub =
    app.kind === "github_app" && app.fields.slug ? `https://github.com/apps/${app.fields.slug}` : null;
  if (app.connected_members === 0) {
    lines.push(`Nobody is connected through it, so nobody has to reconnect.`);
    return { lead, lines, onGitHub };
  }
  lines.push(
    fallsBack
      ? `${counted(app.workspaces, "workspace moves", "workspaces move")} to Switch's app.`
      : `${counted(app.workspaces, "workspace loses", "workspaces lose")} ${name}.`,
  );
  const one = app.connected_members === 1;
  lines.push(
    fallsBack
      ? `${counted(app.connected_members, "connected account", "connected accounts")} must reconnect before ${one ? "it works" : "they work"} again.`
      : `${counted(app.connected_members, "connected account stops", "connected accounts stop")} working. ${one ? "It" : "They"} can still be disconnected.`,
  );
  if (app.agent_grants > 0)
    lines.push(
      app.kind === "github_app"
        ? `${counted(app.agent_grants, "agent grant stops", "agent grants stop")} working until ${app.agent_grants === 1 ? "its owner reconnects" : "their owners reconnect"}. On reconnecting, a grant moves to the new App where that App reaches the same repositories. Any other is kept, with no access until the App reaches them or its owner grants it again.`
        : `${counted(app.agent_grants, "agent grant stops", "agent grants stop")} working until ${app.agent_grants === 1 ? "its owner reconnects" : "their owners reconnect"}. The grants themselves are kept.`,
    );
  return { lead, lines, onGitHub };
}

/** "Set up by Ada, 1 Oct 2026", or "Set up 1 Oct 2026 · changed by Ada, 15 Oct 2026"
 * once someone saved it again; null for an app not saved here. */
export function setUpLine(
  app: Pick<ConnectorApp, "created_at" | "updated_at" | "updated_by_name">,
  format: (iso: string) => string,
): string | null {
  if (app.created_at === null) return null;
  const setUp = format(app.created_at);
  const changed = app.updated_at === null ? setUp : format(app.updated_at);
  const by = app.updated_by_name;
  if (changed === setUp) return by ? `Set up by ${by}, ${setUp}` : `Set up ${setUp}`;
  return by ? `Set up ${setUp} · changed by ${by}, ${changed}` : `Set up ${setUp} · changed ${changed}`;
}

export interface Confirmation {
  label: string;
  /** What goes wrong when it isn't so. */
  why: string;
}

/** What the operator confirms before the check, because asking the vendor cannot show it. */
export function confirmBeforeCheck(app: Pick<ConnectorApp, "slug">): Confirmation | null {
  if (app.slug === ASANA)
    return {
      label: "I chose MCP app as its type, and its distribution includes our workspaces.",
      why: "Asana refuses a sign-in through an API app, or from a workspace the app isn't distributed to, and no check can see either.",
    };
  if (app.slug !== AIRTABLE) return null;
  return {
    label: "I've filled in its support details in Builder Hub.",
    why: "Support email, privacy policy URL and terms of service URL. Until all three are set, only the integration's owner can connect.",
  };
}

export interface ChecklistItem {
  title: string;
  text: string;
  /** Done where Switch is deployed, not on this page. */
  onServer: boolean;
  done: boolean;
}

const HELM_VALUES: Record<string, string> = {
  github: "switchCore.githubConnectionsSecret and switchCore.githubAppPrivateKeyPath",
  [GOOGLE]: "switchCore.googleWorkspaceClientSecret",
  [AIRTABLE]: "switchCore.airtableClientSecret",
  [BIGQUERY]: "switchCore.bigqueryClientSecret",
  [GITLAB]: "switchCore.gitlabClientSecret",
  [SALESFORCE]: "switchCore.salesforceClientSecret",
  [ASANA]: "switchCore.asanaClientSecret",
  [HUBSPOT]: "switchCore.hubspotClientSecret",
  [PAGERDUTY]: "switchCore.pagerdutyClientSecret",
  [BOX]: "switchCore.boxClientSecret",
  [ZOOM]: "switchCore.zoomClientSecret",
};

/** Moving off configuration: copy in, remove the configuration, restart. */
export function moveChecklist(app: ConnectorApp): ChecklistItem[] {
  const helm = HELM_VALUES[app.slug];
  return [
    {
      title: "Copy the app into Switch",
      text: "Switch saves the client and secret it uses now. Nothing is retyped.",
      onServer: false,
      done: waitingForRestart(app),
    },
    {
      title: "Remove it from the configuration",
      text: `Remove ${variables(app)} from Switch's configuration.${helm ? ` For Helm, that is ${helm}.` : ""}`,
      onServer: true,
      done: false,
    },
    {
      title: "Restart Switch",
      text: "After the restart, Switch uses the copy and this page manages the app.",
      onServer: true,
      done: false,
    },
  ];
}

export const sentBackTo = (publicUrl: string): string => `People are sent back to ${publicUrl}.`;

/** Whether the page warns that GATEWAY_PUBLIC_URL is unset: only an app that needs it is held up. */
export function missingPublicUrl(apps: ConnectorApp[], publicUrl: string | null): boolean {
  return publicUrl === null && apps.some((app) => app.needs_public_url);
}

/** Whether an app can be set up or changed here now. */
export function changeBlocked(app: ConnectorApp, publicUrl: string | null): boolean {
  return (publicUrl === null && app.needs_public_url) || app.setup_blocked !== null;
}

export const PUBLIC_URL_BANNER =
  "Set GATEWAY_PUBLIC_URL first: Google and GitHub need to know where to send people back to Switch.";

// GitHub's limit on an App's name; the person can change it on GitHub's form.
const GITHUB_APP_NAME_LIMIT = 34;

function fitName(name: string, limit: number): string {
  return name.length <= limit ? name : `${name.slice(0, limit - 1)}…`;
}

/** The name Switch asks GitHub for, as the server builds it
 * (`github_manifest.app_name`): an organization's App is named for the
 * organization, with `tag` (`githubAppNameTag`), as GitHub keeps App names
 * unique across all of GitHub; the server's own is named for the server, so two
 * Switch servers' Apps on one account can be told apart. */
export function githubAppName(publicUrl: string, organization: { name: string } | null, tag: string): string {
  if (organization === null) {
    const host = publicUrl.replace(/^[a-z]+:\/\//i, "").replace(/\/.*$/, "");
    return fitName(`Switch (${host})`, GITHUB_APP_NAME_LIMIT);
  }
  const prefix = "Switch for ";
  const suffix = ` (${tag})`;
  return `${prefix}${fitName(organization.name.trim(), GITHUB_APP_NAME_LIMIT - prefix.length - suffix.length)}${suffix}`;
}

/** Six random hex digits, new each time an App is made, that tell an
 * organization's App name apart from any made before: GitHub keeps a deleted
 * App's name for a while. */
export function githubAppNameTag(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(3));
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

/** What one-click setup asks GitHub for, listed before the person leaves for GitHub. */
/** Who may install the App: "Only acme", "Only my account", or anyone. */
export function onlyOwnerName(owner: "account" | "organization", organization: string): string {
  if (owner === "account") return "Only my account";
  return isGitHubLogin(organization) ? `Only ${organization}` : "Only this organization";
}

export function manifestSummary(name: string, installableBy: string): { label: string; value: string }[] {
  return [
    { label: "Name", value: name },
    { label: "Permissions", value: "Contents, Pull requests: read and write" },
    { label: "Who can install it", value: installableBy },
    { label: "Webhook", value: "Off" },
  ];
}

/** Whether `name` could be a GitHub organization's login. */
export function isGitHubLogin(name: string): boolean {
  return /^[A-Za-z0-9][A-Za-z0-9-]{0,38}$/.test(name);
}

/** Under the organization field: what to type, or why what's typed won't do. */
export function organizationHint(name: string): string {
  return name !== "" && !isGitHubLogin(name)
    ? "Use the name from its GitHub address: letters, numbers and hyphens only."
    : "You must be an owner. If GitHub can't find it, the App goes on your own account.";
}

/** Shown when GitHub put the App somewhere other than the organization asked for. */
export function ownerMismatch(asked: string | null, owner: string): string | null {
  if (asked === null || asked.toLowerCase() === owner.toLowerCase()) return null;
  return `You asked for ${asked}, but GitHub created the App on ${owner}. To move it, transfer it in the App's settings on GitHub.`;
}

/** Whether a set-up can go through GitHub's manifest: a GitHub App set up
 * where none is saved. Switching apps first shows who reconnects, which
 * needs the client ID. */
export function offersOneClick(app: ConnectorApp, mode: "set_up" | "switch" | "enter_again"): boolean {
  return app.kind === "github_app" && mode === "set_up";
}

/** Said before an organization's own GitHub App takes over from Switch's. */
export const TAKES_OVER_NOTE =
  "Anyone in your organization connected through Switch's GitHub App will need to reconnect through yours, and their agents lose GitHub until they do.";
