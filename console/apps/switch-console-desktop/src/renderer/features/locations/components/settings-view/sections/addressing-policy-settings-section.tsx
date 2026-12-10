import type { OptionItem } from '@switch-console/chat-ui/components/addressing-policy-editor';
import {
  type AddressingPolicyHost,
  AddressingPolicySetting,
} from '@switch-console/chat-ui/components/addressing-policy-setting';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useSuggestedRule } from '@renderer/features/managed-agents/rule-suggestions';
import { useMyIdentities } from '@renderer/features/switch-servers/use-my-identities';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { useNavigate } from '@renderer/lib/layout/navigation-provider';
import { log } from '@renderer/utils/logger';
import type { AgentAddressing } from '@shared/core/switch-servers/switch-servers';

/**
 * Per-Switch-agent scoped addressing policy (CHOO-1585) — who may address the
 * agent (@mention, targeted message, task delegation). One editor per
 * Switch-linked agent in the location; hidden when the location has none.
 */
export function AddressingPolicySettingsSection({
  locationId,
  agentId,
}: {
  locationId: string;
  /** Scope to a single agent; omit to show every Switch-linked agent. */
  agentId?: string;
}) {
  const { data: agents } = useQuery({
    queryKey: ['location-agents', locationId],
    queryFn: () => rpc.agents.getAgents(locationId),
  });

  const switchAgents = (agents ?? []).filter(
    (a) => a.workspaceId && a.switchAgentId && (!agentId || a.id === agentId)
  );
  if (switchAgents.length === 0) return null;

  return (
    <div className="flex flex-col gap-4">
      {switchAgents.map((agent) => (
        <AddressingPolicyRow
          key={agent.id}
          workspaceId={agent.workspaceId as string}
          serverId={agent.serverId as string}
          agentId={agent.switchAgentId as string}
          agentName={agent.name}
          showName={switchAgents.length > 1}
        />
      ))}
    </div>
  );
}

export function AddressingPolicyRow({
  workspaceId,
  serverId,
  agentId,
  agentName,
  showName,
}: {
  workspaceId: string;
  /** Only for the link out to the server's messaging apps, which is a page
   *  about the gateway rather than about this workspace's data. */
  serverId: string;
  agentId: string;
  agentName: string;
  showName: boolean;
}) {
  const queryClient = useQueryClient();
  const { navigate } = useNavigate();
  const { identities } = useMyIdentities(workspaceId);

  const { suggestion, done: suggestionDone } = useSuggestedRule(serverId, agentId);

  const policyKey = ['agent-addressing-policy', workspaceId, agentId];
  const savedPolicy = useQuery({
    queryKey: policyKey,
    queryFn: () => rpc.workspaces.getAddressingPolicy({ workspaceId, agentId }),
  });
  const rooms = useQuery({
    queryKey: ['remote-rooms', workspaceId],
    queryFn: () => rpc.workspaces.listRooms(workspaceId),
  });
  const groups = useQuery({
    queryKey: ['remote-room-groups', workspaceId],
    queryFn: () => rpc.workspaces.listRoomGroups(workspaceId),
  });
  const users = useQuery({
    queryKey: ['remote-external-users', workspaceId],
    queryFn: () => rpc.workspaces.listExternalUsers(workspaceId),
  });
  const remoteAgents = useQuery({
    queryKey: ['remote-agents', workspaceId],
    queryFn: () => rpc.workspaces.listAgents(workspaceId),
  });
  const bridges = useQuery({
    queryKey: ['remote-bridges', workspaceId],
    queryFn: () => rpc.workspaces.listBridges(workspaceId),
  });
  // The apps in this workspace the user has claimed no account on. Null until both
  // halves have arrived: a bridge list without the identities would read as
  // every app unlinked.
  const unlinkedApps =
    identities === null || bridges.data === undefined
      ? null
      : bridges.data
          .filter((bridge) => !identities.some((identity) => identity.bridgeId === bridge.id))
          .map((bridge) => bridge.displayName);

  const agentOptions: OptionItem[] = (remoteAgents.data ?? []).map((a) => ({
    id: a.id,
    label: a.name,
  }));
  // Prefer the registered Switch agent name over the local directory basename.
  const displayName = agentOptions.find((o) => o.id === agentId)?.label ?? agentName;

  const loadErrors = (
    [
      ['the rooms', rooms.error],
      ['the room groups', groups.error],
      ['the agents', remoteAgents.error],
      ['the people on messaging apps', users.error],
    ] as const
  ).flatMap(([what, error]) =>
    error === null ? [] : [failureText(error, `Couldn't load ${what} to choose from.`)]
  );

  const host: AddressingPolicyHost = {
    rooms: (rooms.data ?? []).map((r) => ({ id: r.id, label: r.name })),
    roomGroups: (groups.data ?? []).map((g) => ({ id: g.id, label: g.name })),
    users: (users.data ?? []).map((u) => ({ id: u.id, label: u.username })),
    agents: agentOptions,
    choicesLoaded:
      savedPolicy.isSuccess && rooms.isSuccess && users.isSuccess && remoteAgents.isSuccess,
    // Not every agent here is the viewer's own: one loaded from another
    // person's credentials on disk, or handed to someone else since, has this
    // row too.
    canWiden: savedPolicy.data?.canWiden ?? false,
    unlinkedApps,
    onOpenMessagingApps: () => navigate('server', { serverId }),
    save: async (policy) => {
      try {
        await rpc.workspaces.updateAddressingPolicy({ workspaceId, agentId, policy });
      } catch (err) {
        log.error('Failed to update addressing policy', { agentId, error: err });
        throw new Error(failureText(err, 'Could not save the addressing policy.'));
      }
      const written = queryClient.setQueryData<AgentAddressing>(
        policyKey,
        (current) => current && { ...current, policy }
      );
      if (written === undefined) await queryClient.invalidateQueries({ queryKey: policyKey });
    },
  };

  return (
    <div className="flex flex-col gap-2">
      {showName && <span className="text-sm font-medium">{displayName}</span>}
      {/* Console's agents are the signed-in person's own. */}
      <AddressingPolicySetting
        saved={savedPolicy.data?.policy ?? null}
        host={host}
        readOnly={false}
        ownedByViewer
        suggestion={suggestion === null ? null : { ok: true, rule: suggestion }}
        onSuggestionDone={suggestionDone}
      />
      {savedPolicy.error && (
        <span role="alert" className="text-xs text-destructive">
          {failureText(savedPolicy.error, "Couldn't load who can talk to this agent.")}
        </span>
      )}
      {loadErrors.map((message) => (
        <span key={message} role="alert" className="text-xs text-destructive">
          {message}
        </span>
      ))}
    </div>
  );
}
