import type { BuddyLogin } from '@switch-console/chat-ui/components/buddy-login-form';
import {
  type BuddyLoginFailure,
  BuddyProviderChoice,
} from '@switch-console/chat-ui/components/buddy-provider-choice';
import {
  heldLoginNote,
  providerChoiceLead,
  providerChoices,
} from '@switch-console/chat-ui/model/buddy-setup';
import { machineProviderOptions } from '@switch-console/chat-ui/model/provider-catalogue';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { useQuery } from '@tanstack/react-query';
import { type ReactNode, useEffect, useMemo, useState } from 'react';
import {
  machineLoginKinds,
  vertexFirst,
} from '@renderer/features/locations/components/add-agent-modal/give-machine-login';
import { MANAGED_AGENTS_KEY } from '@renderer/features/managed-agents/use-managed-agents-key';
import { AgentIcon } from '@renderer/lib/components/agent-icon';
import { useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import { rpc } from '@renderer/lib/ipc';
import type { OwnedMachine } from '@shared/core/managed-agents/managed-agents';
import {
  type AgentProviderId,
  offeredAgentProviders,
} from '@shared/core/providers/agent-provider-registry';
import { reportBuddyStep } from './buddy-telemetry';
import type { CloudBuddyMachine } from './use-cloud-buddy-machine';

/**
 * How long an online box is waited on to report its providers before the
 * ones it never reported are taken as not there, and before setting up says
 * it has not reported, with Try again: a box whose report never comes must
 * not leave a spinner with nothing to press. As long as on this computer.
 */
export const BOX_PROVIDERS_PATIENCE_MS = 45_000;

/**
 * What the box is called: Switch Cloud by name only on Switch Cloud, as a
 * self-hosted server can run them too. `place` stands alone ("with Claude
 * Code on Switch Cloud"), `box` follows "Your", `device` follows "for".
 */
export function cloudBoxNames(switchCloud: boolean): {
  place: string;
  box: string;
  device: string;
} {
  return switchCloud
    ? { place: 'Switch Cloud', box: 'Switch Cloud', device: 'your Switch Cloud box' }
    : { place: 'your cloud box', box: 'cloud box', device: 'your cloud box' };
}

/**
 * Whether `enabled` has held for `ms` since it last turned on (or since
 * `again` last changed); false whenever it does not hold.
 */
export function useHeldFor(enabled: boolean, ms: number, again: number): boolean {
  const [held, setHeld] = useState(false);
  useEffect(() => {
    setHeld(false);
    if (!enabled) return;
    const timer = setTimeout(() => setHeld(true), ms);
    return () => clearTimeout(timer);
  }, [enabled, ms, again]);
  return enabled && held;
}

/** A browser for a box that has not said whether its controller can sign in through one: Switch's own runs one. */
const UNREPORTED_BOX = { cloud: true, browserSignIn: true } as const;

/**
 * The logins Console can give the box for `provider`: a browser sign-in on
 * the box first where it can run one, Vertex AI first for someone whose
 * Claude Code on this computer runs on it, and only a browser sign-in for a
 * box that cannot be given a sealed login.
 */
function boxLogins(machine: OwnedMachine | null, provider: AgentProviderId, onVertex: boolean) {
  const offered = machineLoginKinds(machine ?? UNREPORTED_BOX, provider);
  const sealable = machine === null || machine.acceptsLogins;
  const kinds = sealable ? offered.kinds : offered.kinds.filter((kind) => kind.value === 'browser');
  return { kinds: onVertex ? vertexFirst(kinds) : kinds, browserNote: offered.browserNote };
}

/**
 * The card of Set up an AI provider on a cloud box, as the web dashboard's
 * Get started fills it: which AI provider buddy runs on, and its login,
 * given here and held while the box starts (`onStart`; the box cannot use
 * the sign-ins on this computer). The box need not be up to pick: a provider
 * every cloud box installs can be picked straight away. Why the box could
 * not be had is said under the providers (the page offers Try again); the
 * other place switch-buddy can run is at the foot of the card (`hint`).
 */
export function CloudProviderChoice({
  serverId,
  switchCloud,
  state,
  failure,
  hint,
  onStart,
}: {
  serverId: string;
  /** The server is Switch Cloud (its `switch_cloud` flag), not a self-hosted one with cloud boxes. */
  switchCloud: boolean;
  state: CloudBuddyMachine;
  /** The login setting up could not use, if it just could not. */
  failure: BuddyLoginFailure | null;
  hint: ReactNode;
  onStart: (provider: AgentProviderId, login: BuddyLogin | null) => void;
}) {
  const names = cloudBoxNames(switchCloud);
  const flags = useFeatureFlags(serverId);
  const machine = state.kind === 'ready' ? state.machine : null;
  const offered = useMemo(() => offeredAgentProviders(flags), [flags]);
  const claudeOffered = offered.some((provider) => provider.id === 'claude');
  // Only Claude's order depends on it.
  const claudeOnVertex = useQuery({
    queryKey: [MANAGED_AGENTS_KEY, 'local-claude-vertex'],
    queryFn: () => rpc.managedAgents.localClaudeUsesVertex(),
    enabled: claudeOffered,
  });
  // A box reports each provider as its check ends: one it has not reported
  // this long after it came up is one it does not run.
  const settled = useHeldFor(machine !== null, BOX_PROVIDERS_PATIENCE_MS, 0);
  const choices = useMemo(
    () =>
      providerChoices({
        options: machineProviderOptions(
          offered.map(({ id, name }) => ({ id, name })),
          machine?.providers ?? [],
          settled
        ),
        deviceName: names.place,
        cloud: true,
        started: machine !== null,
        logins: (id) =>
          boxLogins(
            machine,
            id as AgentProviderId,
            id === 'claude' && claudeOnVertex.data === true
          ),
      }),
    [offered, machine, settled, names.place, claudeOnVertex.data]
  );

  // Waiting for the provider check to settle would hold Claude behind it.
  if (claudeOffered && claudeOnVertex.isPending)
    return (
      <p className="flex items-center gap-2 text-xs text-foreground-muted">
        <Spinner className="size-3" />
        Listing the AI providers Switch runs…
      </p>
    );
  return (
    <BuddyProviderChoice
      lead={providerChoiceLead(true, names.box)}
      note={null}
      alert={state.kind === 'failed' ? state.error : null}
      hint={hint}
      choices={choices}
      icon={(id) => <AgentIcon id={id} size={28} />}
      deviceName={names.place}
      thisComputer
      notes={{
        browser: heldLoginNote('browser', 'console', names.device),
        sealed: heldLoginNote('sealed', 'console', names.device),
      }}
      failure={failure}
      onPicked={() => {}}
      onStart={(provider, login) => {
        reportBuddyStep('start', provider, serverId);
        onStart(provider as AgentProviderId, login);
      }}
      onUnusable={(provider) => reportBuddyStep('sign_in_failed', provider, serverId)}
    />
  );
}
