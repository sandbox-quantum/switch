/** Where the Chats rail item leads: back to the chat, room or agent last open
 * in Chats, so that leaving for another page and coming back reopens it. It is
 * kept per person and per workspace, so that switching workspace never reopens
 * a chat of the one left; with nothing kept, Chats opens on its own default. */

import { useSyncExternalStore } from "react";

export const CHATS_HOME = "/chats";

const LAST_KEY = "switch.chats.last";

/** Query parameters that are acted on once, not part of what is open:
 * `?new=room` opens the New room dialog, and `?tab=` picks the list, which
 * Chats keeps itself. */
const ONE_SHOT: readonly string[] = ["new", "tab"];

const listeners = new Set<() => void>();

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function changed(): void {
  for (const listener of listeners) listener();
}

/** Whose Chats location is kept: one person in one workspace, or null while
 * either is unknown, when nothing is kept. */
export function chatsScope(userId: string | undefined, workspaceId: string | undefined): string | null {
  return userId && workspaceId ? `${LAST_KEY}.${userId}.${workspaceId}` : null;
}

/** The address to reopen for a Chats page at `pathname` and `search`, without
 * the parameters acted on once. */
export function chatsLocation(pathname: string, search: string): string {
  const params = new URLSearchParams(search);
  if (!ONE_SHOT.some((name) => params.has(name))) return pathname + search;
  for (const name of ONE_SHOT) params.delete(name);
  const query = params.toString();
  return query ? `${pathname}?${query}` : pathname;
}

export function rememberChatsLocation(scope: string, pathname: string, search: string): void {
  const location = chatsLocation(pathname, search);
  if (window.localStorage.getItem(scope) === location) return;
  window.localStorage.setItem(scope, location);
  changed();
}

export function forgetChatsLocation(scope: string): void {
  if (window.localStorage.getItem(scope) === null) return;
  window.localStorage.removeItem(scope);
  changed();
}

export function rememberedChatsLocation(scope: string | null): string {
  return (scope && window.localStorage.getItem(scope)) || CHATS_HOME;
}

/** Where the Chats rail item leads for `scope`, following what Chats keeps. */
export function useChatsLanding(scope: string | null): string {
  return useSyncExternalStore(subscribe, () => rememberedChatsLocation(scope));
}
