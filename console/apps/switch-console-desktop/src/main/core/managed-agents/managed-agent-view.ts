import type { ManagedAgent } from '@main/core/switch-servers/gateway-client';
import type { ManagedAgentView, ManagedMachine } from '@shared/core/managed-agents/managed-agents';

/** A managed agent as the server lists it, as Console's screens are given it. */
export function managedAgentView(
  serverId: string,
  workspaceId: string,
  agent: ManagedAgent,
  machine: ManagedMachine | null | undefined
): ManagedAgentView {
  return {
    serverId,
    workspaceId,
    agentId: agent.agentId,
    name: agent.name,
    displayName: agent.displayName,
    iconUrl: agent.iconUrl,
    description: agent.description,
    machine: machine
      ? { id: machine.id, name: machine.name, kind: machine.kind, state: machine.state }
      : null,
    desiredState: agent.desiredState,
    revision: agent.revision,
    ...(agent.canEdit !== undefined ? { canEdit: agent.canEdit } : {}),
    ...(agent.controllerSupportsSkills !== undefined
      ? { controllerSupportsSkills: agent.controllerSupportsSkills }
      : {}),
    ...(agent.skillsNote !== undefined ? { skillsNote: agent.skillsNote } : {}),
    ...(agent.template !== undefined ? { template: agent.template } : {}),
    definition: {
      provider: agent.provider,
      model: agent.model,
      advancedConfig: agent.advancedConfig,
      instructions: agent.instructions,
      autoMode: agent.autoMode,
      autoApprove: agent.autoApprove,
      directory: agent.directory,
      isolation: agent.isolation,
    },
    status: agent.status,
  };
}
