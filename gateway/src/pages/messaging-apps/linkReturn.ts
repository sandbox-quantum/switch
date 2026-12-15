/**
 * Where a person was when they started linking an account in a messaging app,
 * so the "Back to Switch" link the app posts once the link is confirmed
 * (`/settings/messaging-apps?linked=<app>`) can bring them back there: to
 * buddy's welcome chat, say, rather than to the settings page.
 *
 * Kept in this browser alone, in local storage since the app's link usually
 * opens a new tab, and only for a while: a link confirmed much later, or
 * from another browser, lands on the settings page.
 */

import { dashboardLocation } from "../../data/sessionState";

const KEY_PREFIX = "switch.link-started-from.";
const KEPT_MS = 60 * 60 * 1000;

/** The page the link back from a messaging app opens on, for a link confirmed in `bridgeId`. */
export const LINKED_PARAM = "linked";

export function rememberLinkStart(bridgeId: string, path: string): void {
  try {
    localStorage.setItem(KEY_PREFIX + bridgeId, JSON.stringify({ path, at: Date.now() }));
  } catch {
    // Storage refused (private mode, full): the link back lands on settings.
  }
}

/** Where linking in `bridgeId` was started from, if recently, and forgets it. */
export function takeLinkStart(bridgeId: string): string | null {
  let raw: string | null;
  try {
    raw = localStorage.getItem(KEY_PREFIX + bridgeId);
    localStorage.removeItem(KEY_PREFIX + bridgeId);
  } catch {
    return null;
  }
  if (raw === null) return null;
  try {
    const kept = JSON.parse(raw) as { path?: unknown; at?: unknown };
    if (typeof kept.path !== "string" || typeof kept.at !== "number") return null;
    // Only a page of this dashboard: never somewhere a stored value could send the browser.
    const path = dashboardLocation(kept.path);
    if (path === null) return null;
    const base =
      window.location?.origin && window.location.origin !== "null"
        ? window.location.origin
        : "https://switch.local";
    const url = new URL(path, base);
    if (
      (url.protocol !== "http:" && url.protocol !== "https:") ||
      url.origin !== new URL(base).origin ||
      !url.pathname.startsWith("/") ||
      url.pathname.startsWith("//") ||
      url.pathname.startsWith("/\\")
    ) {
      return null;
    }
    return Date.now() - kept.at <= KEPT_MS ? `${url.pathname}${url.search}${url.hash}` : null;
  } catch {
    return null;
  }
}

/**
 * `path` with the link back's `linked=<bridgeId>` added to its query, so the
 * page linking started on can pick up where it left off.
 */
export function withLinkedMarker(path: string, bridgeId: string): string {
  const url = new URL(path, "http://dashboard.invalid");
  url.searchParams.set(LINKED_PARAM, bridgeId);
  return `${url.pathname}${url.search}${url.hash}`;
}
