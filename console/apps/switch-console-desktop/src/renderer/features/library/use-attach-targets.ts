import { useQueries, useQuery } from '@tanstack/react-query';
import { managedAgentLabel } from '@renderer/features/managed-agents/managed-agent-state';
import { useManagedAgents } from '@renderer/features/managed-agents/use-managed-agents';
import { rpc } from '@renderer/lib/ipc';
import type { ManagedAgentView } from '@shared/core/managed-agents/managed-agents';
import type { LibrarySkillSummary } from '@shared/core/switch-servers/skills';
import { agentSkillsKey } from './skill-queries';
import { attachBlock } from './skill-sharing-model';

export type AttachTargetRow = {
  agent: ManagedAgentView;
  label: string;
  isPending: boolean;
  block: ReturnType<typeof attachBlock>;
};

/**
 * Row-state source for the "Attach to agent…" picker: eligible-agent filter,
 * sort order, query cache keys, and block rules.
 */
export function useAttachTargets(
  serverId: string,
  workspaceId: string,
  skill: Pick<LibrarySkillSummary, 'id' | 'slug'>
) {
  const managed = useManagedAgents(serverId);
  const agents = (managed.data ?? [])
    .filter((agent) => agent.workspaceId === workspaceId && agent.canEdit !== false)
    .sort((a, b) => managedAgentLabel(a).localeCompare(managedAgentLabel(b)));
  const limits = useQuery({
    queryKey: ['skill-limits', workspaceId],
    queryFn: () => rpc.workspaces.getSkillLimits({ workspaceId }),
    staleTime: 60_000,
    retry: false,
  });
  const attachedTo = useQueries({
    queries: agents.map((agent) => ({
      queryKey: agentSkillsKey(workspaceId, agent.agentId),
      queryFn: () => rpc.workspaces.listAgentSkills({ workspaceId, agentId: agent.agentId }),
    })),
  });

  const rows: AttachTargetRow[] = agents.map((agent, index) => {
    const has = attachedTo[index];
    const block = attachBlock({
      skill,
      attached: has?.data ?? [],
      maxSkillsPerAgent: limits.data?.maxSkillsPerAgent ?? null,
    });
    return {
      agent,
      label: managedAgentLabel(agent),
      isPending: has?.isPending === true,
      block,
    };
  });

  return {
    isPending: managed.isPending,
    isError: managed.isError,
    error: managed.error,
    agents,
    rows,
  };
}
