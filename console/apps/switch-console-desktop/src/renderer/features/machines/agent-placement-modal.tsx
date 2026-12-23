import {
  AgentPlacementModal as SharedAgentPlacementModal,
  type PlacementChange,
  type PlacementMachine,
} from '@switch-console/chat-ui/components/agent-placement-modal';
import { providerReadiness } from '@switch-console/chat-ui/model/provider-placement';
import { useHotkey } from '@tanstack/react-hotkeys';
import { useQueryClient } from '@tanstack/react-query';
import { Cloud, Laptop, Monitor, Server } from 'lucide-react';
import { createElement, useRef, useState } from 'react';
import { managedAgentLabel } from '@renderer/features/managed-agents/managed-agent-state';
import { useDeviceRests } from '@renderer/features/managed-agents/use-machine-rest';
import {
  MANAGED_AGENTS_KEY,
  useOwnedMachines,
} from '@renderer/features/managed-agents/use-managed-agents';
import { AgentIcon } from '@renderer/lib/components/agent-icon';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import {
  getEffectiveHotkey,
  getHotkeyRegistration,
} from '@renderer/lib/hooks/useKeyboardShortcuts';
import { rpc } from '@renderer/lib/ipc';
import { useNavigate } from '@renderer/lib/layout/navigation-provider';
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
 * Changes the device a managed agent runs on and the AI provider it runs
 * with, among its owner's machines and the providers the server offers. Each
 * says whether it can take the agent, by what the machine last reported.
 */
export function AgentPlacementModal({ agent, onSuccess, onClose }: Props) {
  const machinesQuery = useOwnedMachines(agent.serverId);
  const restOf = useDeviceRests(agent.serverId, machinesQuery.data);
  const offered = offeredAgentProviders(useFeatureFlags(agent.serverId));
  const queryClient = useQueryClient();
  const { navigate } = useNavigate();
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const label = managedAgentLabel(agent);
  const provider = agent.definition.provider;
  const confirmButtonRef = useRef<HTMLButtonElement>(null);
  const confirmHotkey = getEffectiveHotkey('confirm');

  useHotkey(getHotkeyRegistration('confirm'), () => confirmButtonRef.current?.click(), {
    enabled: !saving && confirmHotkey !== null,
  });

  const machines: PlacementMachine[] | null = machinesQuery.data
    ? machinesQuery.data
        .filter((machine) => machine.state !== 'revoked')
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
            current: machine.id === agent.machine?.id,
            selectable: target.selectable,
            selectabilityTone: target.tone,
            selectabilityLine: target.line,
            namesake: namesakeLabel(machine, machinesQuery.data ?? [], new Date()),
            providers: offered.map((each) => ({
              id: each.id,
              name: each.name,
              icon: createElement(AgentIcon, { id: each.id, size: 20 }),
              ...providerReadiness(
                each.name,
                machine.providers.find((p) => p.provider === each.id)
              ),
            })),
          };
        })
    : null;

  const handleSave = async ({ machineId, providerId }: PlacementChange) => {
    setSaving(true);
    setError(null);
    try {
      await rpc.managedAgents.update({
        serverId: agent.serverId,
        agentId: agent.agentId,
        changes: {
          definition: providerId ? providerChange(providerId as AgentProviderId) : {},
          ...(machineId ? { machineId } : {}),
        },
      });
      await queryClient.invalidateQueries({ queryKey: [MANAGED_AGENTS_KEY, agent.serverId] });
      onSuccess();
    } catch (err) {
      setError(failureText(err, `Could not change where ${label} runs.`));
      setSaving(false);
    }
  };

  return (
    <SharedAgentPlacementModal
      agentName={label}
      currentProviderId={provider}
      workingDirectory={agent.status?.directory ?? agent.definition.directory}
      machines={machines}
      machinesError={
        machinesQuery.error
          ? failureText(machinesQuery.error, 'Could not read your machines.')
          : null
      }
      saving={saving}
      saveError={error}
      onSave={handleSave}
      onClose={onClose}
      onSetUpProviders={() => {
        onClose();
        navigate('settings', { tab: 'clis-models' });
      }}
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
