import { signRelayRequest } from '@sandboxaq/switch-agent-runtime';
import { HUB_PATH } from '@switch-console/agent-providers';
import type { LocalRelay } from '../relay';

/** A fresh token for the agent, and the signed `Authorization` of one upgrade to the relay's hub. */
export function hubAuthorization(relay: LocalRelay, agentId: string): string {
  return signRelayRequest(relay.mint(agentId), agentId, 'GET', HUB_PATH).authorization;
}
