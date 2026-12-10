import { AgentConnectionsTab as AgentConnectionsPage } from '@switch-console/chat-ui/components/agent-connections-tab';
import { ownerOnlyRequest } from '@switch-console/chat-ui/model/agent-connections';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useConnectService } from '@renderer/features/connectors/use-connect-service';
import { GitHubGrantForm } from '@renderer/features/locations/components/settings-view/sections/service-grants-settings-section';
import { ConnectionIcon } from '@renderer/features/switch-servers/connection-icon';
import { rpc } from '@renderer/lib/ipc';
import { useCurrentViewId, useNavigate } from '@renderer/lib/layout/navigation-provider';
import { useShowModal } from '@renderer/lib/modal/modal-provider';

/**
 * The agent's grants, under the key its Service access row reads, so the two
 * share one cache. Null when they are not the caller's.
 */
export function useAgentServiceGrants(shown: boolean, workspaceId: string | null, agentId: string) {
  return useQuery({
    queryKey: ['agent-service-grants', workspaceId, agentId],
    queryFn: () => rpc.workspaces.getServiceGrants({ workspaceId: workspaceId as string, agentId }),
    enabled: shown && workspaceId !== null,
    retry: false,
  });
}

/**
 * An agent's Connectors tab, on a managed or a local agent's page, read and
 * changed through this server's workspace. `cloud` is for a cloud agent,
 * whose sessions have no GitHub sign-in of their own and run on no machine
 * of the owner's.
 */
export function AgentConnectionsTab({
  serverId,
  workspaceId,
  agentId,
  agentName,
  cloud,
}: {
  serverId: string;
  workspaceId: string;
  /** The agent's id in Switch. */
  agentId: string;
  agentName: string;
  cloud: boolean;
}) {
  const queryClient = useQueryClient();
  const { navigate } = useNavigate();
  const currentView = useCurrentViewId();
  const grants = useAgentServiceGrants(true, workspaceId, agentId);
  // The agent's workspace, not whichever one is active on its server.
  const github = useQuery({
    queryKey: ['workspace-github', workspaceId],
    queryFn: () => rpc.workspaces.getGitHubConnection(workspaceId),
    retry: false,
  });
  const services = useQuery({
    queryKey: ['workspace-service-connections', workspaceId],
    queryFn: () => rpc.workspaces.getServiceConnections(workspaceId),
    retry: false,
  });
  const connect = useConnectService(serverId, workspaceId);
  const showFix = useShowModal('fixGitHubAccessModal');
  const githubEntry = services.data?.find((entry) => entry.slug === 'github') ?? null;
  // Fixing a GitHub grant short of its repositories opens the same dialog as
  // the connector's page, on the grant as Console read it.
  const fixAccess = (service: string) => {
    const reach = grants.data?.grants.find((grant) => grant.service === service)?.reach;
    if (!reach) return;
    showFix({
      workspaceId,
      agentId,
      agentName,
      reach,
      onReconnect: () => githubEntry && connect(githubEntry, 'reconnect', () => {}),
      onClose: () => void reread(),
    });
  };
  const reread = () =>
    queryClient.invalidateQueries({ queryKey: ['agent-service-grants', workspaceId, agentId] });
  const afterReread = async (warning: string | null) => {
    await reread();
    return warning;
  };

  return (
    <AgentConnectionsPage
      agentId={agentId}
      agentName={agentName}
      cloud={cloud}
      Icon={ConnectionIcon}
      grants={grants}
      services={services}
      github={github.data}
      setGrant={async (service, access, resources) =>
        afterReread(
          await rpc.workspaces.setServiceGrant({ workspaceId, agentId, service, access, resources })
        )
      }
      removeGrant={async (service) =>
        afterReread(await rpc.workspaces.removeServiceGrant({ workspaceId, agentId, service }))
      }
      makeOwnerOnly={async () => {
        await rpc.workspaces.updateAddressingPolicy(ownerOnlyRequest(workspaceId, agentId));
        await queryClient.invalidateQueries({
          queryKey: ['agent-addressing-policy', workspaceId, agentId],
        });
        await reread();
      }}
      openConnectors={() => navigate('connectors', { serverId })}
      openConnector={(slug) =>
        navigate('connectors', {
          serverId,
          connector: slug,
          back: { label: agentName, view: currentView },
        })
      }
      reconnectForWrite={(slug) => {
        const entry = services.data?.find((found) => found.slug === slug);
        if (!entry) return;
        connect(entry, 'raise', () => {
          void queryClient.invalidateQueries({
            queryKey: ['workspace-service-connections', workspaceId],
          });
        });
      }}
      readToolLevels={(service) => rpc.workspaces.getToolLevels({ workspaceId, service })}
      renderGitHubForm={(form) => (
        <GitHubGrantForm github={github} agentName={agentName} {...form} />
      )}
      fixAccess={(grant) => fixAccess(grant.service)}
    />
  );
}
