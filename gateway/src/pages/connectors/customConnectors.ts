/**
 * Custom connectors: a remote MCP server a person adds by its address. Switch
 * keeps them (`/custom-connectors`), and lists them with the catalogue's
 * connectors, `custom` set; what is here is only what the forms need.
 */
import type { CustomLinks, ServiceConnection } from "../../data/api";

export type CustomSignIn = ServiceConnection["auth_type"];

export const SIGN_IN_LABEL: Record<CustomSignIn, string> = {
  oauth: "Sign in (OAuth)",
  api_key: "API key",
  none: "None",
};

/** The categories Switch takes, as `Category` in core/switch_core/connections/loader.py lists them. */
export const CATEGORIES = [
  "Source control",
  "Project management",
  "Knowledge base",
  "Productivity",
  "File storage",
  "Observability",
  "Deployment",
  "Data",
  "CRM",
  "Customer support",
  "Design",
  "Payments",
  "Meetings",
  "Marketing",
  "Analytics",
  "E-commerce",
] as const;

/** The links as a form holds them: each "" while not set. */
export type LinkFields = Required<CustomLinks>;

export const NO_LINKS: LinkFields = { documentation: "", support: "", privacy: "" };

/** The links as a form starts from a connector's own. */
export function linkFields(links: CustomLinks | null): LinkFields {
  return { ...NO_LINKS, ...links };
}

/** The links a form sends: only those set, trimmed; null for none. */
export function linksPayload(links: LinkFields): CustomLinks | null {
  const set = Object.entries(links)
    .map(([field, link]) => [field, link.trim()])
    .filter(([, link]) => link !== "");
  return set.length > 0 ? Object.fromEntries(set) : null;
}

/** Custom connectors' slugs are `custom-<8 hex>`, so a tile with only the slug still knows one. */
export function isCustomSlug(slug: string): boolean {
  return slug.startsWith("custom-");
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

/** The images Switch takes as an icon: raster only, as SVG can carry script. */
export const ICON_TYPES = ["image/png", "image/jpeg", "image/webp", "image/x-icon", "image/vnd.microsoft.icon", "image/gif"];

export const ICON_MAX_BYTES = 64 * 1024;

/** Why a file can't be an icon; null when it can. */
export function iconFileProblem(file: Pick<File, "type" | "size">): string | null {
  if (!ICON_TYPES.includes(file.type)) return "Use a PNG, JPEG, WebP, ICO or GIF image.";
  if (file.size > ICON_MAX_BYTES) return `That image is ${Math.ceil(file.size / 1024)} KB. Use one of 64 KB or less.`;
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
