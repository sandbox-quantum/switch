import { useQueries, useQuery } from '@tanstack/react-query';
import { managedAgentLabel } from '@renderer/features/managed-agents/managed-agent-state';
import { useManagedAgents } from '@renderer/features/managed-agents/use-managed-agents';
import { rpc } from '@renderer/lib/ipc';
import type { ManagedAgentView } from '@shared/core/managed-agents/managed-agents';
import type { LibrarySkillSummary } from '@shared/core/switch-servers/skills';
import { agentSkillsKey } from './skill-queries';
import { attachBlock, outdatedControllerAttachWarning } from './skill-sharing-model';

export type AttachTargetRow = {
  agent: ManagedAgentView;
  label: string;
  isPending: boolean;
  block: ReturnType<typeof attachBlock>;
  warning: string | null;
};

/**
 * Shared row-state source for both the "Attach to agent…" picker and the
 * "+ Attach" chip popover: same eligible-agent filter, sort order, query
 * cache keys, block rules, and old-controller warning.
 *
 * When `enabled` is false (e.g. a closed chip popover), per-agent skill
 * queries and the limits query do not fire.
 */
export function useAttachTargets(
  serverId: string,
  workspaceId: string,
  skill: Pick<LibrarySkillSummary, 'id' | 'slug'>,
  { enabled = true }: { enabled?: boolean } = {}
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
    enabled,
  });
  const attachedTo = useQueries({
    queries: agents.map((agent) => ({
      queryKey: agentSkillsKey(workspaceId, agent.agentId),
      queryFn: () => rpc.workspaces.listAgentSkills({ workspaceId, agentId: agent.agentId }),
      enabled,
    })),
  });

  const rows: AttachTargetRow[] = agents.map((agent, index) => {
    const has = attachedTo[index];
    const block = attachBlock({
      skill,
      attached: has?.data ?? [],
      maxSkillsPerAgent: limits.data?.maxSkillsPerAgent ?? null,
    });
    const warning =
      block === null && agent.controllerSupportsSkills === false
        ? outdatedControllerAttachWarning(agent.machine)
        : null;
    return {
      agent,
      label: managedAgentLabel(agent),
      isPending: has?.isPending === true,
      block,
      warning,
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
