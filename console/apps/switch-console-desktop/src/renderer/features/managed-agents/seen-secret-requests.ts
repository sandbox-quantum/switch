import type { SecretRequestAsked } from '@switch-console/chat-ui/components/secret-request-card';
import type { AgentSecretRequest } from '@switch-console/chat-ui/contracts/agent-secrets';
import { log } from '@renderer/utils/logger';

/**
 * What each secret request this Console saw waiting asked for, by server and
 * request id, so its chat card still names it once answered: Switch forgets a
 * request when it is answered, and the room's notice never carried the name.
 * Kept on this computer only, never a value.
 *
 * shortcut: a request answered elsewhere before this Console listed it is not
 * named; an owner-only read of answered requests on Switch would name those.
 */

const KEY = 'agentSecrets.requestsSeen';
/** Requests lapse after a week, so the newest few hundred cover any chat that is read. */
const KEPT = 300;

type Seen = { serverId: string; requestId: string; name: string; purpose: string; at: string };

function read(): Seen[] {
  try {
    const value: unknown = JSON.parse(localStorage.getItem(KEY) ?? '[]');
    return Array.isArray(value) ? (value as Seen[]) : [];
  } catch (error) {
    log.warn('Secret requests seen before could not be read; starting afresh', { error });
    return [];
  }
}

/** `seen` with `requests` on `serverId` added, newest first, at most {@link KEPT}. */
export function withSeen(seen: Seen[], serverId: string, requests: AgentSecretRequest[]): Seen[] {
  const fresh = requests.map((request) => ({
    serverId,
    requestId: request.request_id,
    name: request.name,
    purpose: request.purpose,
    at: request.requested_at,
  }));
  const ids = new Set(fresh.map((each) => `${serverId}\n${each.requestId}`));
  return [...fresh, ...seen.filter((each) => !ids.has(`${each.serverId}\n${each.requestId}`))]
    .sort((a, b) => b.at.localeCompare(a.at))
    .slice(0, KEPT);
}

export function rememberSecretRequests(serverId: string, requests: AgentSecretRequest[]): void {
  if (requests.length === 0) return;
  localStorage.setItem(KEY, JSON.stringify(withSeen(read(), serverId, requests)));
}

export function seenSecretRequest(serverId: string, requestId: string): SecretRequestAsked | null {
  const found = read().find((each) => each.serverId === serverId && each.requestId === requestId);
  return found ? { name: found.name, purpose: found.purpose } : null;
}
