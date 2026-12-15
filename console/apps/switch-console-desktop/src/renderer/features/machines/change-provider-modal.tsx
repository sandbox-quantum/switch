import {
  type ChangeProviderOption,
  ChangeProviderModal as SharedChangeProviderModal,
} from '@switch-console/chat-ui/components/change-provider-modal';
import { providerReadiness } from '@switch-console/chat-ui/model/provider-placement';
import { useHotkey } from '@tanstack/react-hotkeys';
import { useQueryClient } from '@tanstack/react-query';
import { useRef, useState } from 'react';
import { machineLabel } from '@renderer/features/locations/components/add-agent-modal/server-run-locations';
import { managedAgentLabel } from '@renderer/features/managed-agents/managed-agent-state';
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
import type { BaseModalProps } from '@renderer/lib/modal/modal-provider';
import type { ManagedAgentView } from '@shared/core/managed-agents/managed-agents';
import {
  offeredAgentProviders,
  providerDisplayName,
} from '@shared/core/providers/agent-provider-registry';
import { providerChange } from './move-agent-modal';

type Props = BaseModalProps<void> & { agent: ManagedAgentView };

/**
 * Changes the provider a managed agent runs on its machine, among the ones
 * the server offers; each says whether the machine can run it, by what the
 * machine last reported. Moving it is the move dialog's.
 */
export function ChangeProviderModal({ agent, onSuccess, onClose }: Props) {
  const machinesQuery = useOwnedMachines(agent.serverId);
  const flags = useFeatureFlags(agent.serverId);
  const queryClient = useQueryClient();
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const label = managedAgentLabel(agent);
  const current = agent.definition.provider;
  const confirmButtonRef = useRef<HTMLButtonElement>(null);
  const confirmHotkey = getEffectiveHotkey('confirm');

  useHotkey(getHotkeyRegistration('confirm'), () => confirmButtonRef.current?.click(), {
    enabled: !saving && confirmHotkey !== null,
  });

  const machine = machinesQuery.data?.find((m) => m.id === agent.machine?.id) ?? null;
  const options: ChangeProviderOption[] | null = machinesQuery.data
    ? offeredAgentProviders(flags).map((provider) => {
        const readiness = machine
          ? providerReadiness(
              provider.name,
              machine.providers.find((p) => p.provider === provider.id)
            )
          : { usable: false, tone: 'idle' as const, line: 'It runs on no machine.' };
        return {
          id: provider.id,
          name: provider.name,
          icon: <AgentIcon id={provider.id} size={20} />,
          ...readiness,
        };
      })
    : null;

  const handleChange = async (providerId: string) => {
    const provider = offeredAgentProviders(flags).find((p) => p.id === providerId);
    if (!provider) return;
    setSaving(true);
    setError(null);
    try {
      await rpc.managedAgents.update({
        serverId: agent.serverId,
        agentId: agent.agentId,
        changes: { definition: providerChange(provider.id) },
      });
      await queryClient.invalidateQueries({ queryKey: [MANAGED_AGENTS_KEY, agent.serverId] });
      onSuccess();
    } catch (err) {
      setError(failureText(err, `Could not change ${label}'s provider.`));
      setSaving(false);
    }
  };

  return (
    <SharedChangeProviderModal
      agentName={label}
      currentProviderId={current}
      currentProviderName={providerDisplayName(current) ?? current}
      machineName={machine ? machineLabel(machine) : (agent.machine?.name ?? null)}
      options={options}
      optionsError={
        machinesQuery.error
          ? failureText(machinesQuery.error, 'Could not read your machines.')
          : null
      }
      saving={saving}
      saveError={error}
      onChange={handleChange}
      onClose={onClose}
      confirmButtonRef={confirmButtonRef}
    />
  );
}
