import type { DeviceLinkHost } from "@switch-console/chat-ui/components/link-device-panel";
import { rereadWhileStarting } from "@switch-console/chat-ui/model/device-link";
import { useCallback, useEffect, useRef } from "react";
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

/**
 * What to call when a link dialog closed while a linked phone's connection was
 * still starting: `read` then runs every few seconds for about a minute, so
 * the connection shows up without a reload. Calling it again starts the minute
 * over; it stops when the page goes away, and a call after that (a dialog
 * going away with the page, whose cleanup runs after the page's) does nothing.
 */
export function useRereadWhileStarting(read: () => void): () => void {
  const latest = useRef(read);
  useEffect(() => {
    latest.current = read;
  });
  const stop = useRef<(() => void) | null>(null);
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      stop.current?.();
    };
  }, []);
  return useCallback(() => {
    if (!alive.current) return;
    stop.current?.();
    stop.current = rereadWhileStarting(() => latest.current());
  }, []);
}
