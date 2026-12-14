import type { DeviceLinkHost } from "@switch-console/chat-ui/components/link-device-panel";
import { ApiError, beginMessagingAppLink, cancelMessagingAppLink, fetchMessagingAppLink } from "../../data/api";

/** Linking a phone as a device, through the gateway's link routes. */
export const LINK_CALLS: Pick<DeviceLinkHost, "beginLink" | "readLink" | "cancelLink"> = {
  beginLink: (platform, target) => beginMessagingAppLink(platform, target),
  readLink: (platform, linkId) => fetchMessagingAppLink(platform, linkId),
  cancelLink: (platform, linkId) => cancelMessagingAppLink(platform, linkId),
};

/** The server's sentence where it wrote one for a person, else the fallback with what went wrong. */
export function describeError(error: unknown, fallback: string): string {
  const raw = (error instanceof Error ? error.message : String(error)).trim();
  if (error instanceof ApiError && /^[A-Z].{10,}[.!?]$/.test(raw)) return raw;
  return raw ? `${fallback} (${raw})` : fallback;
}
