import type { SecretRequestAsked } from '@switch-console/chat-ui/components/secret-request-card';
import type { AgentSecretRequest } from '@switch-console/chat-ui/contracts/agent-secrets';
import { log } from '@renderer/utils/logger';

/**
 * What each secret request this Console saw waiting asked for, by whose it
 * was (`owner`: the server, the signed-in person and the workspace) and
 * request id, so its chat card still names it once answered, to that person
 * alone, even after the agent changes hands: Switch forgets a
 * request when it is answered, and the room's notice never carried the name.
 * Kept on this computer only, never a value.
 *
 * shortcut: a request answered elsewhere before this Console listed it is not
 * named; an owner-only read of answered requests on Switch would name those.
 */

const KEY = 'agentSecrets.requestsSeen';
/** Requests lapse after a week, so the newest few hundred cover any chat that is read. */
const KEPT = 300;

type Seen = { owner: string; requestId: string; name: string; purpose: string; at: string };

/** Whose the requests listed on `serverId` are; null while no one is signed in there. */
export function requestsOwner(
  serverId: string,
  userId: string | null,
  workspaceId: string | null
): string | null {
  return userId === null ? null : JSON.stringify([serverId, userId, workspaceId]);
}

function read(): Seen[] {
  try {
    const value: unknown = JSON.parse(localStorage.getItem(KEY) ?? '[]');
    return Array.isArray(value) ? (value as Seen[]) : [];
  } catch (error) {
    log.warn('Secret requests seen before could not be read; starting afresh', { error });
    return [];
  }
}

/** `seen` with `owner`'s `requests` added, newest first, at most {@link KEPT}. */
export function withSeen(seen: Seen[], owner: string, requests: AgentSecretRequest[]): Seen[] {
  const fresh = requests.map((request) => ({
    owner,
    requestId: request.request_id,
    name: request.name,
    purpose: request.purpose,
    at: request.requested_at,
  }));
  const ids = new Set(fresh.map((each) => each.requestId));
  return [...fresh, ...seen.filter((each) => each.owner !== owner || !ids.has(each.requestId))]
    .sort((a, b) => b.at.localeCompare(a.at))
    .slice(0, KEPT);
}

/** What `owner`'s request `requestId` asked for, in `seen`; null when they never listed it. */
export function seenBy(seen: Seen[], owner: string, requestId: string): SecretRequestAsked | null {
  const found = seen.find((each) => each.owner === owner && each.requestId === requestId);
  return found ? { name: found.name, purpose: found.purpose } : null;
}

export function rememberSecretRequests(owner: string | null, requests: AgentSecretRequest[]): void {
  if (owner === null || requests.length === 0) return;
  localStorage.setItem(KEY, JSON.stringify(withSeen(read(), owner, requests)));
}

export function seenSecretRequest(
  owner: string | null,
  requestId: string
): SecretRequestAsked | null {
  return owner === null ? null : seenBy(read(), owner, requestId);
}
