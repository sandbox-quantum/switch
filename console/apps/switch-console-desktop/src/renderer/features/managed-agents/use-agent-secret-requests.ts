import { useQuery } from '@tanstack/react-query';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { rpc } from '@renderer/lib/ipc';
import { rememberSecretRequests, requestsOwner } from './seen-secret-requests';
import { agentSecretsKey } from './use-managed-agents-key';

/** How often what the owner's agents ask for and hold is read again while the Secrets section shows. */
export const WATCHED_MS = 30_000;

/** How often it is read while anything waits, so one answered elsewhere (Slack, Discord) stops showing as pending. */
export const PENDING_MS = 5_000;

/** Whose requests on `serverId` this Console lists now: the signed-in person, in the workspace in scope. */
export function secretRequestsOwner(serverId: string): string | null {
  return requestsOwner(
    serverId,
    switchServersStore.statusFor(serverId)?.user?.id ?? null,
    workspacesStore.idOnServerInScope(serverId)
  );
}

/**
 * What the owner's agents asked for on a server; null when it takes no
 * requests. One query per person and workspace for the Secrets section and
 * every request card in a chat: `watch` reads it again on a timer, which
 * only the section does; while any request waits, every reader reads it
 * more often, only with the window in front (React Query pauses in the
 * background). A read that answers after the person or workspace changed is
 * thrown away rather than kept as the new one's.
 */
export function useAgentSecretRequests(serverId: string, watch: boolean) {
  const owner = secretRequestsOwner(serverId);
  return useQuery({
    queryKey: [...agentSecretsKey(serverId), 'requests', owner],
    queryFn: async () => {
      const requests = await rpc.managedAgents.agentSecretRequests(serverId);
      if (secretRequestsOwner(serverId) !== owner)
        throw new Error('The account or workspace changed while its secret requests were read.');
      if (requests) rememberSecretRequests(owner, requests);
      return requests;
    },
    retry: false,
    staleTime: WATCHED_MS,
    refetchInterval: (query) =>
      query.state.data?.length ? PENDING_MS : watch ? WATCHED_MS : false,
  });
}
