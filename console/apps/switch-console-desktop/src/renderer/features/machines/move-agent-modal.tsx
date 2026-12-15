import {
  MoveAgentModal as SharedMoveAgentModal,
  type MoveAgentMachine,
} from '@switch-console/chat-ui/components/move-agent-modal';
import { useHotkey } from '@tanstack/react-hotkeys';
import { useQueryClient } from '@tanstack/react-query';
import { Cloud, Laptop, Monitor, Server } from 'lucide-react';
import { createElement, useRef, useState } from 'react';
import { machineLabel } from '@renderer/features/locations/components/add-agent-modal/server-run-locations';
import { managedAgentLabel } from '@renderer/features/managed-agents/managed-agent-state';
import { useDeviceRests } from '@renderer/features/managed-agents/use-machine-rest';
import {
  MANAGED_AGENTS_KEY,
  useOwnedMachines,
} from '@renderer/features/managed-agents/use-managed-agents';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import {
  getEffectiveHotkey,
  getHotkeyRegistration,
} from '@renderer/lib/hooks/useKeyboardShortcuts';
import { rpc } from '@renderer/lib/ipc';
import type { BaseModalProps } from '@renderer/lib/modal/modal-provider';
import { newAgentPermissions } from '@shared/core/agents/agents';
import type { ManagedAgentView } from '@shared/core/managed-agents/managed-agents';
import {
  type AgentProviderId,
  offeredAgentProviders,
} from '@shared/core/providers/agent-provider-registry';
import { machineKindLabel, moveTarget, namesakeLabel } from './machine-state';

type Props = BaseModalProps<void> & { agent: ManagedAgentView };

/**
 * Moves a managed agent to another of its owner's machines. Each machine says
 * whether it can take the agent, by the rules Switch places it by; the ones
 * that cannot are listed but not picked. Its files stay where they are.
 */
export function MoveAgentModal({ agent, onSuccess, onClose }: Props) {
  const machinesQuery = useOwnedMachines(agent.serverId);
  const restOf = useDeviceRests(agent.serverId, machinesQuery.data);
  const queryClient = useQueryClient();
  const [moving, setMoving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const label = managedAgentLabel(agent);
  const provider = agent.definition.provider;
  const offered = offeredAgentProviders(useFeatureFlags(agent.serverId)).map((p) => ({
    id: p.id,
    name: p.name,
  }));
  const confirmButtonRef = useRef<HTMLButtonElement>(null);
  const confirmHotkey = getEffectiveHotkey('confirm');

  useHotkey(getHotkeyRegistration('confirm'), () => confirmButtonRef.current?.click(), {
    enabled: !moving && confirmHotkey !== null,
  });

  const currentMachine = machinesQuery.data?.find((m) => m.id === agent.machine?.id) ?? null;
  const adaptedMachines: MoveAgentMachine[] | null = machinesQuery.data
    ? machinesQuery.data
        .filter((machine) => machine.id !== agent.machine?.id && machine.state !== 'revoked')
        .map((machine) => {
          const rest = restOf(machine);
          const target = moveTarget(machine, provider, rest, offered);
          const Icon =
            machine.local?.kind === 'this-computer'
              ? Laptop
              : machine.cloud
                ? Cloud
                : machine.kind === 'console'
                  ? Monitor
                  : Server;
          return {
            id: machine.id,
            name: machine.name,
            kind: machine.kind,
            kindLabel: machineKindLabel(machine),
            icon: createElement(Icon, { className: 'size-4 text-foreground-muted' }),
            state: machine.state,
            rest,
            thisComputer: machine.local?.kind === 'this-computer',
            selectable: target.selectable,
            selectabilityTone: target.tone,
            selectabilityLine: target.line,
            otherProviders: target.otherProviders,
            namesake: namesakeLabel(machine, machinesQuery.data ?? [], new Date()),
          };
        })
        .sort(
          (a, b) =>
            Number(b.selectable) - Number(a.selectable) ||
            Number(b.thisComputer) - Number(a.thisComputer) ||
            a.name.localeCompare(b.name)
        )
    : null;

  const folder = agent.status?.directory ?? agent.definition.directory;

  const handleMove = async (machineId: string, providerId: string | null) => {
    setMoving(true);
    setError(null);
    try {
      await rpc.managedAgents.update({
        serverId: agent.serverId,
        agentId: agent.agentId,
        changes: {
          definition: providerId ? providerChange(providerId as AgentProviderId) : {},
          machineId,
        },
      });
      await queryClient.invalidateQueries({ queryKey: [MANAGED_AGENTS_KEY, agent.serverId] });
      onSuccess();
    } catch (err) {
      setError(failureText(err, `Could not move ${label}.`));
      setMoving(false);
    }
  };

  return (
    <SharedMoveAgentModal
      agentName={label}
      currentMachineName={
        currentMachine ? machineLabel(currentMachine) : (agent.machine?.name ?? null)
      }
      workingDirectory={folder}
      machines={adaptedMachines}
      machinesError={
        machinesQuery.error
          ? failureText(machinesQuery.error, 'Could not read your machines.')
          : null
      }
      moving={moving}
      moveError={error}
      onMove={handleMove}
      onClose={onClose}
      confirmLabel={`Move ${label}`}
      confirmButtonRef={confirmButtonRef}
    />
  );
}

/**
 * The definition fields a change to `providerId` sets: the model and the
 * advanced settings belonged to the old provider, so they go back to the
 * new one's defaults, and auto mode starts as a new agent on it would.
 */
export function providerChange(providerId: AgentProviderId) {
  return {
    provider: providerId,
    model: null,
    advancedConfig: {},
    autoMode: newAgentPermissions(providerId).autoMode,
  };
}
