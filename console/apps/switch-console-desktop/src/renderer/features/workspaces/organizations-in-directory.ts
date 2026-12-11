import { skipToken, useQuery } from '@tanstack/react-query';
import { workspaceCreationKey } from '@renderer/features/workspaces/workspaces-store';
import { rpc } from '@renderer/lib/ipc';

/**
 * Whether `serverId` keeps organizations in the account every Switch product
 * shares, where people join one through its own invitation e-mail rather than
 * an invite link. False until the server has said, and where it could not be
 * asked: the invitation dialog asks the workspace's organization itself
 * before offering anything. Null asks nothing and answers false.
 */
export function useOrganizationsInDirectory(serverId: string | null): boolean {
  const answer = useQuery({
    // The first-run pages ask under the same key; the answer is the server's, not a workspace's.
    queryKey: workspaceCreationKey(serverId ?? '', null),
    queryFn: serverId === null ? skipToken : () => rpc.switchServers.workspaceCreation(serverId),
    staleTime: 60_000,
  });
  return answer.data?.organizationsInDirectory === true;
}
