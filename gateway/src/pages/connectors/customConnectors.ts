// shortcut: prototype only, stored in the browser; replace with a core API before shipping.
// Custom connectors (a remote MCP server a person adds by URL) live here, in
// localStorage, and the server checks below are simulated.

export type CustomSignIn = "oauth" | "api_key" | "none";
export type CustomAudience = "me" | "workspace";

export interface CustomTool {
  name: string;
  changesData: boolean;
}

export interface CustomConnector {
  slug: string;
  name: string;
  description: string;
  url: string;
  /** The server's icon, as found when it was added; null draws a plain plug. */
  iconUrl: string | null;
  signIn: CustomSignIn;
  /** For an API key: the header it goes in and what comes before it. The key itself is not kept. */
  header: { name: string; prefix: string } | null;
  audience: CustomAudience;
  tools: CustomTool[];
}

const STORAGE_KEY = "switch.customConnectors";
const SLUG_PREFIX = "custom-";

export const SIGN_IN_LABEL: Record<CustomSignIn, string> = {
  oauth: "Sign in (OAuth)",
  api_key: "API key",
  none: "None",
};

export function isCustomSlug(slug: string): boolean {
  return slug.startsWith(SLUG_PREFIX);
}

export function listCustomConnectors(): CustomConnector[] {
  return JSON.parse(localStorage.getItem(STORAGE_KEY) ?? "[]") as CustomConnector[];
}

export function customConnector(slug: string): CustomConnector | undefined {
  return listCustomConnectors().find((connector) => connector.slug === slug);
}

export function addCustomConnector(connector: Omit<CustomConnector, "slug">): CustomConnector {
  const added = { ...connector, slug: `${SLUG_PREFIX}${crypto.randomUUID().slice(0, 8)}` };
  localStorage.setItem(STORAGE_KEY, JSON.stringify([...listCustomConnectors(), added]));
  return added;
}

export function removeCustomConnector(slug: string): void {
  localStorage.setItem(
    STORAGE_KEY,
    JSON.stringify(listCustomConnectors().filter((connector) => connector.slug !== slug)),
  );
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
