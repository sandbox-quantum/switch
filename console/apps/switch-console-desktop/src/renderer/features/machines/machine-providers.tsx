import { BoxModelLoginsSection } from '@switch-console/chat-ui/components/box-model-logins';
import { Card } from '@switch-console/chat-ui/components/detail-card';
import {
  type MachineProviderRow,
  type MachineProvidersAccess,
  MachineProvidersTable,
} from '@switch-console/chat-ui/components/machine-providers';
import { localSignInDetail } from '@switch-console/chat-ui/components/remove-provider-login';
import {
  type BoxLoginCandidate,
  type BoxLoginReport,
  type BoxModelLogin,
  boxLoginInUse,
  boxLoginSource,
  boxLoginTakeover,
  boxModelLogins,
  boxModelLoginsOffered,
  boxModelLoginNote,
  boxModelProviders,
  fittingBoxLogins,
  ownLogins,
} from '@switch-console/chat-ui/model/box-model-logins';
import { providerAccess } from '@switch-console/chat-ui/model/cloud-machine-state';
import { keptOnCloudDevice } from '@switch-console/chat-ui/model/provider-catalogue';
import { agoLabel } from '@switch-console/chat-ui/model/server-times';
import type { Tone } from '@switch-console/chat-ui/primitives/tone-pill';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  CLOUD_MACHINES_KEY,
  useCloudMachines,
} from '@renderer/features/cloud-agents/use-cloud-agents';
import {
  GiveBoxModelLoginForm,
  GiveMachineLogin,
  machineLoginKinds,
} from '@renderer/features/locations/components/add-agent-modal/give-machine-login';
import { MANAGED_AGENTS_KEY } from '@renderer/features/managed-agents/use-managed-agents';
import { AgentIcon } from '@renderer/lib/components/agent-icon';
import { machineHeadline } from '@renderer/lib/components/reported-provider';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import { rpc } from '@renderer/lib/ipc';
import { useNavigate } from '@renderer/lib/layout/navigation-provider';
import type { FeatureFlags } from '@shared/core/feature-flags/feature-flags';
import type {
  MachineDetail,
  MachineProvider,
  MachineProviderDetail,
} from '@shared/core/managed-agents/managed-agents';
import { isCloudMachine } from '@shared/core/managed-agents/managed-agents';
import {
  type AgentProviderId,
  isValidProviderId,
  offeredAgentProviders,
  providerDisplayName,
  providerSupport,
  providerSupportOnMachine,
} from '@shared/core/providers/agent-provider-registry';

/**
 * The providers a machine reported, installed ones first, each in the row
 * Settings → AI providers uses for this computer. What Switch can do from
 * here is ask the machine to check one again and give it a login; installing
 * a provider still happens on the machine, which the section says.
 */
export function MachineProviders({
  serverId,
  machine,
  title = 'AI providers',
  compact = false,
}: {
  serverId: string;
  machine: MachineDetail;
  /** The table without its source and last-checked columns (`MachineProvidersTable`). */
  compact?: boolean;
  /** The card's heading: the machine's name where several machines' cards are listed together. */
  title?: React.ReactNode;
}) {
  const { navigate } = useNavigate();
  const missing = machine.providers.some((p) => p.problem === 'not installed');
  const thisComputer = machine.local?.kind === 'this-computer';
  const now = new Date();
  // Which providers Switch holds a login for: they can be removed from here.
  // Read again with the machines, so a login given or removed shows up.
  const listed = useQuery({
    queryKey: [MANAGED_AGENTS_KEY, serverId, 'given-logins', machine.id],
    queryFn: () => rpc.managedAgents.machineListedLogins({ serverId, machineId: machine.id }),
    refetchInterval: 5_000,
  });
  const given = ownLogins(listed.data ?? []);
  const access = useMachineAccess(serverId, machine);
  const flags = useFeatureFlags(serverId);
  // A Switch Cloud box that takes them lists its model logins, used by each provider without its own.
  const modelLogins = boxModelLoginsOffered({
    flag: flags.additional_agent_providers,
    cloud: machine.cloud,
    takesModelLogins: machine.modelLogins,
  });
  const boxLogins = modelLogins ? boxModelLogins(listed.data ?? []) : [];

  return (
    <Card title={title}>
      <MachineProvidersTable
        compact={compact}
        machineName={machine.name}
        access={access}
        rows={machine.providers.map((provider) =>
          providerRow(provider, machine, now, given, flags, boxLogins)
        )}
        host={{
          queryKey: [MANAGED_AGENTS_KEY, serverId],
          recheck: async (provider) =>
            (
              await rpc.managedAgents.recheckMachineProvider({
                serverId,
                machineId: machine.id,
                provider: provider as AgentProviderId,
              })
            ).operationId,
          recheckOutcome: (operationId) =>
            rpc.managedAgents.machineRecheckOutcome({
              serverId,
              machineId: machine.id,
              operationId,
            }),
          giveLogin: (provider, onClose, ready) => (
            <GiveMachineLogin
              serverId={serverId}
              machine={machine}
              provider={provider as AgentProviderId}
              onClose={onClose}
              ready={ready}
            />
          ),
          removeLogin: (provider) =>
            rpc.managedAgents.removeMachineLogin({
              serverId,
              machineId: machine.id,
              provider: provider as AgentProviderId,
            }),
          failureText,
        }}
      />
      {modelLogins && (
        <MachineModelLogins
          serverId={serverId}
          machine={machine}
          logins={listed.data && boxLogins}
          error={listed.error}
          given={given}
          flags={flags}
          access={access}
        />
      )}
      {missing &&
        (thisComputer ? (
          <p className="mt-2 text-[12px] text-[var(--fg-dim)]">
            Install providers on this computer from{' '}
            <button
              type="button"
              className="cursor-pointer text-foreground underline-offset-2 hover:underline"
              onClick={() => navigate('settings', { tab: 'clis-models' })}
            >
              Settings → AI providers
            </button>
            .
          </p>
        ) : (
          <p className="mt-2 text-[12px] text-[var(--fg-dim)]">
            Switch cannot install a provider on {machine.name}: install its CLI there, then recheck
            it here.
          </p>
        ))}
    </Card>
  );
}

/**
 * A Switch Cloud box's model logins: listed, added (sealed in Console to the
 * box's key, once it can be reached: `access`), and removed after a confirmation naming the providers the
 * server offers that used it.
 */
function MachineModelLogins({
  serverId,
  machine,
  logins,
  error,
  given,
  flags,
  access,
}: {
  serverId: string;
  machine: MachineDetail;
  logins: BoxModelLogin[] | undefined;
  error: unknown;
  given: readonly string[];
  flags: FeatureFlags;
  access: MachineProvidersAccess;
}) {
  const candidates = boxLoginCandidates(machine, flags, given);
  const modelProviders = boxModelProviders(candidates.map((candidate) => candidate.support));
  return (
    <BoxModelLoginsSection
      machineName={machine.name}
      logins={logins}
      error={error}
      candidates={candidates}
      modelProviders={modelProviders}
      access={access}
      acceptsLogins={machine.acceptsLogins}
      queryKey={[MANAGED_AGENTS_KEY, serverId]}
      addForm={(onClose, ready) => (
        <GiveBoxModelLoginForm
          serverId={serverId}
          machine={machine}
          modelProviders={modelProviders}
          note={boxModelLoginNote(candidates.map((candidate) => candidate.support))}
          onClose={onClose}
          ready={ready}
        />
      )}
      remove={(modelProvider) =>
        rpc.managedAgents.removeBoxModelLogin({
          serverId,
          machineId: machine.id,
          modelProvider,
        })
      }
      failureText={failureText}
    />
  );
}

/**
 * The providers the server offers that could use one of `machine`'s box
 * model logins, each with what the machine last reported of it, so removing
 * one names those it reported using it.
 */
export function boxLoginCandidates(
  machine: MachineDetail,
  flags: FeatureFlags,
  given: readonly string[]
): BoxLoginCandidate[] {
  return offeredAgentProviders(flags).map((provider) => {
    const reported = machine.providers.find((entry) => entry.provider === provider.id);
    return {
      id: provider.id,
      name: providerDisplayName(provider.id) ?? provider.id,
      support: providerSupportOnMachine(machine, provider.id, flags),
      ownLogin: given.includes(provider.id),
      report: reported ? boxLoginReport(reported) : null,
    };
  });
}

/**
 * What Sign in and Recheck take on `machine` now: at once when it is online;
 * Switch Cloud asleep wakes for them, and one its owner stopped is started
 * first, after asking.
 */
function useMachineAccess(serverId: string, machine: MachineDetail): MachineProvidersAccess {
  const queryClient = useQueryClient();
  const cloudMachines = useCloudMachines(isCloudMachine(machine) ? serverId : null);
  const cloud = isCloudMachine(machine)
    ? cloudMachines.data?.find((found) => found.controller_id === machine.id)
    : undefined;
  const access = providerAccess(machine.state === 'online', cloud, Date.now());
  if (access.kind !== 'start') return access;
  if (cloud === undefined) return { kind: 'offline' };
  return {
    kind: 'start',
    start: async () => {
      await rpc.switchServers.cloudMachineLifecycle(
        serverId,
        cloud.machine_id,
        'start',
        cloud.revision
      );
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: [CLOUD_MACHINES_KEY] }),
        queryClient.invalidateQueries({ queryKey: [MANAGED_AGENTS_KEY, serverId] }),
      ]);
    },
  };
}

/**
 * A provider’s row: Sign in and Recheck only for a provider Console knows;
 * whether the machine can be reached now is the table's `access`. Sign in only
 * while it isn't signed in and holds no login Switch gave it: that one is
 * removed first, never replaced. Remove for a login Switch gave it (`given`).
 * A provider with no login of its own that one of a box's model logins fits
 * (`boxLogins`) says it uses it, and can still be given its own.
 */
export function providerRow(
  provider: MachineProviderDetail,
  machine: MachineDetail,
  now: Date,
  given: readonly string[],
  flags: FeatureFlags,
  boxLogins: readonly BoxModelLogin[]
): MachineProviderRow {
  const known = isValidProviderId(provider.provider) ? provider.provider : null;
  const installed = provider.problem !== 'not installed';
  // Cursor's or Antigravity's sign-in Switch Cloud keeps itself: removed by signing it out there.
  // Not a box model login it runs on, which signing out there leaves in place.
  const keptOnDevice =
    machine.cloud &&
    installed &&
    provider.ready &&
    provider.authSource === 'local' &&
    keptOnCloudDevice(providerSupport(provider.provider));
  // The box login the machine reported it runs on, past one it refused; the first that fits until it has.
  const support = providerSupportOnMachine(machine, provider.provider, flags);
  const boxLogin = boxLoginInUse(
    fittingBoxLogins(support, boxLogins, given.includes(provider.provider)),
    null,
    boxLoginReport(provider)
  );
  const onBoxLogin =
    boxLogin !== null && installed && provider.ready && provider.authSource !== 'local';
  return {
    provider: provider.provider,
    name: providerDisplayName(provider.provider) ?? provider.provider,
    icon: <AgentIcon id={provider.provider} size={14} />,
    installed,
    version: provider.version,
    signIn: {
      tone: signInTone(provider),
      label: machineHeadline(provider),
      detail: provider.detail,
    },
    source:
      installed && provider.ready && provider.authSource
        ? signInSource(provider.authSource, machine)
        : null,
    ...(installed && provider.ready && provider.authSource === 'local' && !keptOnDevice
      ? { sourceDetail: localSignInDetail(machine.name) }
      : {}),
    ...(onBoxLogin ? boxLoginSource(boxLogin) : {}),
    checked: provider.checkedAt
      ? {
          label: agoLabel(provider.checkedAt, now),
          title: new Date(provider.checkedAt).toLocaleString(),
          at: provider.checkedAt,
        }
      : null,
    canGive:
      known !== null &&
      installed &&
      (!provider.ready || onBoxLogin) &&
      !given.includes(provider.provider) &&
      machine.acceptsLogins &&
      machineLoginKinds(machine, known, flags).kinds.length > 0,
    givesOwnLogin: onBoxLogin,
    // Not installed too: a CLI installed since is found at once rather than at the next check.
    canRecheck: known !== null,
    canRemove: known !== null && (given.includes(provider.provider) || keptOnDevice),
    // Its own login removed, a box login that fits takes over.
    takeover: boxLoginTakeover(support, boxLogins),
    removesGivenOnly: given.includes(provider.provider) && keptOnDevice,
  };
}

/** What a machine reported of a provider, as far as box model logins go. */
export function boxLoginReport(provider: MachineProvider): BoxLoginReport {
  return {
    signedIn: provider.ready,
    installed: provider.problem !== 'not installed',
    boxModelLogin: provider.boxModelLogin,
  };
}

/** The sign-in pill's tone: signed in, a check still to come, or signed out. */
function signInTone(provider: MachineProviderDetail): Tone {
  if (provider.ready) return 'ok';
  if (provider.problem === 'login not checked yet') return 'idle';
  return 'warning';
}

/** Where a provider's sign-in on the machine comes from, in a few words. */
function signInSource(source: 'local' | 'sealed', machine: MachineDetail): string {
  if (source === 'sealed') return 'Sent from Switch Console';
  return machine.local?.kind === 'this-computer' ? "This computer's sign-in" : 'On the device';
}
