import {
  ModelLoginPicker,
  MachineProviderPicker as SharedMachineProviderPicker,
} from '@switch-console/chat-ui/components/new-agent-form';
import {
  type BoxLoginReport,
  boxLoginCardNote,
  boxLoginInUse,
  boxModelLogins,
  boxModelLoginsOffered,
  fittingBoxLogins,
  ownLogins,
} from '@switch-console/chat-ui/model/box-model-logins';
import type { ModelProvider } from '@switch-console/chat-ui/model/model-key-login';
import {
  keptOffCloud,
  type MachineProviderOption,
  machineProviderOptions as optionsOnMachine,
} from '@switch-console/chat-ui/model/provider-catalogue';
import { useQuery } from '@tanstack/react-query';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { MANAGED_AGENTS_KEY } from '@renderer/features/managed-agents/use-managed-agents';
import { AgentIcon } from '@renderer/lib/components/agent-icon';
import { useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import { rpc } from '@renderer/lib/ipc';
import type { FeatureFlags } from '@shared/core/feature-flags/feature-flags';
import type { OwnedMachine } from '@shared/core/managed-agents/managed-agents';
import {
  offeredAgentProviders,
  type AgentProviderId,
  providerDisplayName,
  providerSupportOn,
  providerSupportOnMachine,
} from '@shared/core/providers/agent-provider-registry';
import { autoSelectedAgentType } from './agent-type-auto-selection';
import { GiveMachineLogin, machineLoginKinds } from './give-machine-login';

/**
 * Each provider the server offers (its `flags`), and whether the machine last
 * reported it installed and logged in.
 */
export function machineProviderOptions(
  machine: OwnedMachine,
  flags: FeatureFlags
): MachineProviderOption<AgentProviderId>[] {
  // When it connected is not known here, so one it has not reported stays not checked yet.
  return optionsOnMachine(offeredAgentProviders(flags), machine.providers, false);
}

/**
 * The agent provider for a managed agent, from what its machine reports to the
 * server: only the providers installed and logged in there can be picked. On a
 * Switch Cloud box that takes model logins, each card says which of the box's
 * model logins its provider uses, and where several fit the picked one, which
 * the agent uses is asked (`onModelLoginChange`, null where nothing is asked).
 */
export function MachineProviderPicker({
  serverId,
  machine,
  value,
  onChange,
  defaultAgent,
  onModelLoginChange,
}: {
  serverId: string;
  machine: OwnedMachine;
  value: AgentProviderId | null;
  onChange: (providerId: AgentProviderId) => void;
  /** The user's default agent; undefined while it loads. */
  defaultAgent: string | undefined;
  onModelLoginChange?: (modelLogin: ModelProvider | null) => void;
}) {
  const flags = useFeatureFlags(serverId);
  const options = useMemo(() => machineProviderOptions(machine, flags), [machine, flags]);
  const autoSelect = useCallback(
    (ready: AgentProviderId[]) => autoSelectedAgentType(ready, defaultAgent),
    [defaultAgent]
  );
  const modelLogins = boxModelLoginsOffered({
    flag: flags.additional_agent_providers,
    cloud: machine.cloud,
    takesModelLogins: machine.modelLogins,
  });
  const listed = useQuery({
    queryKey: [MANAGED_AGENTS_KEY, serverId, 'given-logins', machine.id],
    queryFn: () => rpc.managedAgents.machineListedLogins({ serverId, machineId: machine.id }),
    enabled: modelLogins,
    refetchInterval: 5_000,
  });
  const fittingFor = useCallback(
    (provider: AgentProviderId): readonly ModelProvider[] => {
      if (!modelLogins || !listed.data) return [];
      return fittingBoxLogins(
        providerSupportOnMachine(machine, provider, flags),
        boxModelLogins(listed.data),
        ownLogins(listed.data).includes(provider)
      );
    },
    [modelLogins, listed.data, flags, machine]
  );
  // What the machine reported of a provider: the box model login it runs on, past one refused.
  const reportFor = (provider: AgentProviderId): BoxLoginReport | null => {
    const reported = machine.providers.find((entry) => entry.provider === provider);
    return reported
      ? {
          signedIn: reported.ready,
          installed: reported.problem !== 'not installed',
          boxModelLogin: reported.boxModelLogin,
        }
      : null;
  };
  // The box model login picked, for the machine and provider it was picked with: another
  // provider, or the same on another machine, uses its own default.
  const [picked, setPicked] = useState<{ for: string; login: ModelProvider } | null>(null);
  const pickedFor = `${machine.id}/${value ?? ''}`;
  const chosen = picked?.for === pickedFor ? picked.login : null;
  const fitting = useMemo(() => (value ? fittingFor(value) : []), [value, fittingFor]);
  const used = boxLoginInUse(fitting, chosen, value ? reportFor(value) : null);
  const asked = fitting.length > 1 ? used : null;
  useEffect(() => onModelLoginChange?.(asked), [asked, onModelLoginChange]);

  return (
    <>
      <SharedMachineProviderPicker
        machineName={machine.name}
        cloud={machine.cloud}
        reportedTo="the server"
        reported={machine.providers.length > 0}
        options={options}
        value={value}
        onChange={onChange}
        autoSelect={autoSelect}
        icon={(id) => <AgentIcon id={id} size={22} />}
        acceptsLogins={machine.acceptsLogins}
        loginOffered={(id) => machineLoginKinds(machine, id, flags).kinds.length > 0}
        loginInCard={false}
        keptOffCloud={(id) => keptOffCloud(providerSupportOn(id, flags))}
        giveLogin={(provider, onClose) => (
          <GiveMachineLogin
            serverId={serverId}
            machine={machine}
            provider={provider}
            onClose={onClose}
            ready={() => Promise.resolve()}
          />
        )}
        note={(provider) => {
          const report = reportFor(provider);
          const login =
            provider === value ? used : boxLoginInUse(fittingFor(provider), null, report);
          return boxLoginCardNote(login, report);
        }}
      />
      {value && asked && (
        <ModelLoginPicker
          providerName={providerDisplayName(value) ?? value}
          machineName={machine.name}
          fitting={fitting}
          value={asked}
          onChange={(login) => setPicked({ for: pickedFor, login })}
        />
      )}
    </>
  );
}
