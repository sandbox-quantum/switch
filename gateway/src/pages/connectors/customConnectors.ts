// shortcut: prototype only, stored in the browser; replace with a core API before shipping.
// Custom connectors (a remote MCP server a person adds by URL) live here, in
// localStorage, and the server checks below are simulated.

export type CustomSignIn = "oauth" | "api_key" | "none";
export type CustomAudience = "me" | "workspace";

export interface CustomTool {
  name: string;
  changesData: boolean;
}

export interface CustomLinks {
  documentation: string;
  support: string;
  privacy: string;
}

export const NO_LINKS: CustomLinks = { documentation: "", support: "", privacy: "" };

export interface CustomConnector {
  slug: string;
  name: string;
  description: string;
  /** "Custom" until its owner picks another. */
  category: string;
  url: string;
  /** The server's icon, as found when it was added; null when it has none. */
  foundIconUrl: string | null;
  /** The icon drawn: the found one, or null for a plain plug. */
  iconUrl: string | null;
  /** Each "" while not set. */
  links: CustomLinks;
  addedBy: { id: string; name: string; email: string };
  addedAt: string;
  signIn: CustomSignIn;
  /** For an API key: the header it goes in and what comes before it. The key itself is not kept. */
  header: { name: string; prefix: string } | null;
  audience: CustomAudience;
  tools: CustomTool[];
}

const STORAGE_KEY = "switch.customConnectors.v2";
const SLUG_PREFIX = "custom-";

export const SIGN_IN_LABEL: Record<CustomSignIn, string> = {
  oauth: "Sign in (OAuth)",
  api_key: "API key",
  none: "None",
};

/** "Custom" for one person's own, "Your workspace" for one shared with everyone. */
export function customBadge(connector: Pick<CustomConnector, "audience">): { label: string; tone: "muted" | "good" } {
  return connector.audience === "workspace" ? { label: "Your workspace", tone: "good" } : { label: "Custom", tone: "muted" };
}

export function isCustomSlug(slug: string): boolean {
  return slug.startsWith(SLUG_PREFIX);
}

export function listCustomConnectors(): CustomConnector[] {
  return JSON.parse(localStorage.getItem(STORAGE_KEY) ?? "[]") as CustomConnector[];
}

function save(connectors: CustomConnector[]): void {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(connectors));
}

export function customConnector(slug: string): CustomConnector | undefined {
  return listCustomConnectors().find((connector) => connector.slug === slug);
}

export function addCustomConnector(connector: Omit<CustomConnector, "slug" | "addedAt">): CustomConnector {
  const added = {
    ...connector,
    slug: `${SLUG_PREFIX}${crypto.randomUUID().slice(0, 8)}`,
    addedAt: new Date().toISOString(),
  };
  save([...listCustomConnectors(), added]);
  return added;
}

export type CustomEdit = Pick<CustomConnector, "name" | "description" | "category" | "iconUrl" | "links" | "audience">;

export function updateCustomConnector(slug: string, edit: CustomEdit): void {
  save(listCustomConnectors().map((connector) => (connector.slug === slug ? { ...connector, ...edit } : connector)));
}

export function removeCustomConnector(slug: string): void {
  save(listCustomConnectors().filter((connector) => connector.slug !== slug));
}

/** Whether `url` is an https address, for a link a person typed; "" counts, as no link. */
export function linkValid(url: string): boolean {
  if (url.trim() === "") return true;
  try {
    return new URL(url.trim()).protocol === "https:";
  } catch {
    return false;
  }
}

/** How the connector signs in, said on its page. */
export function signInLine(connector: Pick<CustomConnector, "signIn" | "header" | "url">): string {
  if (connector.signIn === "oauth") return `Sign in at ${new URL(connector.url).hostname}`;
  if (connector.signIn === "api_key") return `API key in the ${connector.header?.name ?? "Authorization"} header`;
  return "None";
}

/** The host of an https server address; null for anything else. */
export function serverHost(url: string): string | null {
  try {
    const parsed = new URL(url.trim());
    return parsed.protocol === "https:" && parsed.hostname.includes(".") ? parsed.hostname : null;
  } catch {
    return null;
  }
}

/** A name to start from: the domain's own label, "mcp.acme.com" giving "Acme". */
export function nameFromHost(host: string): string {
  const labels = host.split(".");
  const label = labels[Math.max(0, labels.length - 2)] ?? host;
  return label.charAt(0).toUpperCase() + label.slice(1);
}

const wait = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

/** How the server asks to be signed in to. */
export async function discoverSignIn(url: string): Promise<CustomSignIn> {
  // shortcut: simulated; the real check reads the server's OAuth metadata (or its 401) from core
  await wait(800);
  return url.toLowerCase().includes("key") ? "api_key" : "oauth";
}

/** Connects to the server and lists its tools. */
export async function testConnection(): Promise<CustomTool[]> {
  // shortcut: simulated; the real test lists tools through core and reads each tool's annotations
  await wait(1200);
  return SAMPLE_TOOLS;
}

const SAMPLE_TOOLS: CustomTool[] = [
  "search_accounts",
  "get_contact",
  "create_note",
  "list_deals",
  "update_deal",
  "log_call",
  "get_account",
  "list_contacts",
  "create_task",
  "search_notes",
  "get_pipeline",
  "delete_note",
].map((name) => ({ name, changesData: name === "update_deal" || name === "delete_note" }));
