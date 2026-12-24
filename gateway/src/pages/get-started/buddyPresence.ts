import { expectedBuddyName, findBuddy } from "@switch-console/chat-ui/model/buddy";
import { useQuery } from "@tanstack/react-query";
import { useAuth } from "../../data/AuthContext";
import { buddySetupOffered } from "../../data/capabilities";
import type { ManagedAgent } from "@switch-console/switch-client/contracts/management";
import { managementClient } from "../../data/clients";

const listManagedAgents = () => managementClient.managedAgents();

/**
 * The query of the person's own managed agents, which every switch-buddy
 * surface (Home, Agents, Chats) reads. Invalidating it, once the buddy is
 * created or an agent changes, updates them all.
 */
export const MANAGED_AGENTS_QUERY_KEY = ["managed-agents"] as const;

/**
 * The person's own managed agents, under `MANAGED_AGENTS_QUERY_KEY`. Not read
 * while `enabled` is false. Needs a react-query client above it, as
 * `WebChatHost` provides.
 */
export function useOwnManagedAgents(enabled: boolean) {
  return useQuery({ queryKey: MANAGED_AGENTS_QUERY_KEY, queryFn: listManagedAgents, enabled });
}

/**
 * Where the person's switch-buddy stands:
 * - `unavailable`: Switch does not offer buddy setup here (`buddySetupOffered`); nothing is read.
 * - `loading`: their agents are being read.
 * - `pending`: buddy setup is offered and they have no buddy yet.
 * - `ready`: they have one, in `buddy`.
 * - `error`: their agents could not be read, so whether they have one is unknown; `error` says why.
 */
export type BuddyPendingState = "unavailable" | "loading" | "pending" | "ready" | "error";

export interface BuddyPresence {
  state: BuddyPendingState;
  /** Their switch-buddy when `state` is `ready`; null otherwise. */
  buddy: ManagedAgent | null;
  /** The name the buddy will be created under, to show it before it exists, when `state` is `pending`; null otherwise. */
  expectedName: string | null;
  /** Why their agents could not be read, when `state` is `error`; null otherwise. */
  error: string | null;
}

/** `useBuddyPending`'s answer from what it has read. Agents read once are kept when a later read fails. */
export function buddyPresenceOf({
  offered,
  agents,
  error,
  person,
}: {
  offered: boolean;
  /** The person's own managed agents; undefined until read. */
  agents: ManagedAgent[] | undefined;
  /** Why the last read failed; null when it did not. */
  error: unknown;
  person: { name: string | null; email: string | null } | null;
}): BuddyPresence {
  const none = { buddy: null, expectedName: null, error: null };
  if (!offered) return { state: "unavailable", ...none };
  if (agents === undefined) {
    if (error === null) return { state: "loading", ...none };
    const reason = error instanceof Error && error.message ? error.message : "Switch did not answer.";
    return { state: "error", ...none, error: reason };
  }
  const buddy = findBuddy(agents);
  if (buddy !== null) return { state: "ready", ...none, buddy };
  return { state: "pending", ...none, expectedName: expectedBuddyName(person) };
}

/**
 * Whether the signed-in person's switch-buddy exists yet, from their own
 * managed agents (never anyone else's, so an admin is never shown another
 * person's buddy as theirs) and whether Switch offers buddy setup here.
 * Needs the react-query client `WebChatHost` provides.
 */
export function useBuddyPending(): BuddyPresence {
  const { session, capabilities } = useAuth();
  const offered = buddySetupOffered(capabilities);
  const agents = useOwnManagedAgents(offered);
  const user = session?.user ?? null;
  return buddyPresenceOf({
    offered,
    agents: agents.data,
    error: agents.error,
    person: user === null ? null : { name: user.name, email: user.email },
  });
}
