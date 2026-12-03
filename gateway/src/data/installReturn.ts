/**
 * An install of Switch's own messaging app leaves the dashboard for the
 * platform's consent page in the same tab, and Switch sends the browser back
 * to the page it left with the outcome in these query parameters.
 */

const OUTCOME = "messaging_install";
const PLATFORM = "messaging_platform";
const BRIDGE_ID = "messaging_bridge_id";
const ERROR = "messaging_error";

export const INSTALL_RETURN_PARAMS = [OUTCOME, PLATFORM, BRIDGE_ID, ERROR] as const;

export type InstallReturn =
  /** `bridgeId` is null when approving an install again left it with no connection to name. */
  | { kind: "connected"; platform: string; bridgeId: string | null }
  | { kind: "cancelled"; platform: string }
  | { kind: "failed"; platform: string; message: string };

/** Where Switch sends the browser back to: this page, without an earlier outcome on it. */
export function installReturnPath(location: { pathname: string; search: string; hash: string }): string {
  const params = new URLSearchParams(location.search);
  for (const name of INSTALL_RETURN_PARAMS) params.delete(name);
  const search = params.toString();
  return `${location.pathname}${search ? `?${search}` : ""}${location.hash}`;
}

/** The outcome an install came back with, or null when this page load is not one. */
export function readInstallReturn(params: URLSearchParams): InstallReturn | null {
  const outcome = params.get(OUTCOME);
  const platform = params.get(PLATFORM);
  if (outcome === null || !platform) return null;
  switch (outcome) {
    case "connected":
      return { kind: "connected", platform, bridgeId: params.get(BRIDGE_ID) || null };
    case "cancelled":
      return { kind: "cancelled", platform };
    case "failed":
      return {
        kind: "failed",
        platform,
        message: params.get(ERROR) || "Switch could not finish connecting it. Start the install again.",
      };
    default:
      return null;
  }
}

/** The same parameters without the outcome, once it has been shown. */
export function withoutInstallReturn(params: URLSearchParams): URLSearchParams {
  const next = new URLSearchParams(params);
  for (const name of INSTALL_RETURN_PARAMS) next.delete(name);
  return next;
}
