/**
 * Custom connectors: a remote MCP server a person adds by its address. Switch
 * keeps them (`/custom-connectors`), and lists them with the catalogue's
 * connectors, `custom` set; what is here is what the forms need, shared by
 * the web dashboard and Switch Console, each calling Switch its own way.
 */
import type { CustomConnectorFacts } from '../contracts/connectors';

export type CustomSignIn = 'oauth' | 'api_key' | 'none';

export type CustomAudience = CustomConnectorFacts['audience'];

/** A custom connector's own pages, each optional. */
export type CustomLinks = {
  documentation?: string;
  support?: string;
  privacy?: string;
};

/** A tool the server lists; `changes_data` unless its MCP annotations mark it read-only. */
export type CustomTool = {
  name: string;
  description: string;
  changes_data: boolean;
};

/**
 * What an address answers before anything is saved. `auth_type` null: it
 * could not tell, likely a key, which the person picks.
 * `suggested_description` null: the server does not describe itself.
 */
export type CustomInspection = {
  url: string;
  suggested_name: string;
  auth_type: 'oauth' | 'none' | null;
  suggested_description: string | null;
  icon_data_url: string | null;
};

/** How Switch reaches a custom connector's server; the key is used for one call and never stored. */
export type CustomConnectorAuth = {
  url: string;
  auth_type: CustomSignIn;
  header_name: string | null;
  header_prefix: string | null;
  api_key: string | null;
};

/** A key or no credentials: its tools. A sign-in: whether it can start (`sign_in_ready`). */
export type CustomTestResult = {
  tools: CustomTool[] | null;
  sign_in_ready: boolean | null;
};

/** What a person may change about a custom connector; `audience` only as a workspace admin. */
export type CustomConnectorEdit = {
  name: string;
  /** "" for none. */
  description: string;
  category: string | null;
  links: CustomLinks | null;
  icon_data_url: string | null;
  audience?: CustomAudience;
};

/** Everything `POST /custom-connectors` takes. */
export type NewCustomConnector = CustomConnectorAuth &
  CustomConnectorEdit & { audience: CustomAudience };

/** How each app asks Switch what the add form needs to know before anything is saved. */
export type CustomConnectorChecks = {
  inspect: (url: string) => Promise<CustomInspection>;
  test: (auth: CustomConnectorAuth) => Promise<CustomTestResult>;
  /** The server's own icon as Switch fetches it (never a third party); null where it has none. */
  icon: (url: string) => Promise<string | null>;
};

export const SIGN_IN_LABEL: Record<CustomSignIn, string> = {
  oauth: 'Sign in (OAuth)',
  api_key: 'API key',
  none: 'None',
};

/**
 * Fallback category labels used only when talking to an older server that
 * predates `categories` on `GET /service-connections` (or in standalone tests).
 * Kept on the legacy 16-value list so older servers never reject a submission
 * with HTTP 422; newer servers supply their live `categories` taxonomy.
 */
export const CATEGORIES = [
  'Source control',
  'Project management',
  'Knowledge base',
  'Productivity',
  'File storage',
  'Observability',
  'Deployment',
  'Data',
  'CRM',
  'Customer support',
  'Design',
  'Payments',
  'Meetings',
  'Marketing',
  'Analytics',
  'E-commerce',
] as const;

/** The links as a form holds them: each "" while not set. */
export type LinkFields = Required<CustomLinks>;

export const NO_LINKS: LinkFields = { documentation: '', support: '', privacy: '' };

export const LINK_LABEL: Record<keyof LinkFields, string> = {
  documentation: 'Documentation',
  support: 'Support',
  privacy: 'Privacy policy',
};

/** The links as a form starts from a connector's own. */
export function linkFields(links: CustomLinks | null): LinkFields {
  return { ...NO_LINKS, ...links };
}

/** The links a form sends: only those set, trimmed; null for none. */
export function linksPayload(links: LinkFields): CustomLinks | null {
  const set = Object.entries(links)
    .map(([field, link]) => [field, link.trim()])
    .filter(([, link]) => link !== '');
  return set.length > 0 ? Object.fromEntries(set) : null;
}

/** Custom connectors' slugs are `custom-<8 hex>`, so a tile with only the slug still knows one. */
export function isCustomSlug(slug: string): boolean {
  return slug.startsWith('custom-');
}

/** Whether `url` is an https address, for a link a person typed; "" counts, as no link. */
export function linkValid(url: string): boolean {
  if (url.trim() === '') return true;
  try {
    return new URL(url.trim()).protocol === 'https:';
  } catch {
    return false;
  }
}

export function linksValid(links: LinkFields): boolean {
  return Object.values(links).every(linkValid);
}

/** The host of an https server address; null for anything else. */
export function serverHost(url: string): string | null {
  try {
    const parsed = new URL(url.trim());
    return parsed.protocol === 'https:' && parsed.hostname.includes('.') ? parsed.hostname : null;
  } catch {
    return null;
  }
}

/** A name to start from: the domain's own label, "mcp.acme.com" giving "Acme". */
export function nameFromHost(host: string): string {
  const labels = host.split('.');
  const label = labels[Math.max(0, labels.length - 2)] ?? host;
  return label.charAt(0).toUpperCase() + label.slice(1);
}

/** What a tool list says about the tools that change data. */
export function changesDataNote(tools: CustomTool[]): string | null {
  const writes = tools.filter((tool) => tool.changes_data).length;
  if (writes === 0) return null;
  return writes === 1 ? '1 tool changes data.' : `${writes} tools change data.`;
}

/** The images Switch takes as an icon: raster only, as SVG can carry script. */
export const ICON_TYPES = [
  'image/png',
  'image/jpeg',
  'image/webp',
  'image/x-icon',
  'image/vnd.microsoft.icon',
  'image/gif',
];

export const ICON_MAX_BYTES = 64 * 1024;

/** Why a file can't be an icon; null when it can. */
export function iconFileProblem(file: Pick<File, 'type' | 'size'>): string | null {
  if (!ICON_TYPES.includes(file.type)) return 'Use a PNG, JPEG, WebP, ICO or GIF image.';
  if (file.size > ICON_MAX_BYTES)
    return `That image is ${Math.ceil(file.size / 1024)} KB. Use one of 64 KB or less.`;
  return null;
}

/** A file read as the `data:` URL Switch keeps; refused with the reason when it can't be an icon. */
export function readIconFile(file: File): Promise<string> {
  const problem = iconFileProblem(file);
  if (problem) return Promise.reject(new Error(problem));
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result as string);
    reader.onerror = () => reject(new Error("Couldn't read that image."));
    reader.readAsDataURL(file);
  });
}
