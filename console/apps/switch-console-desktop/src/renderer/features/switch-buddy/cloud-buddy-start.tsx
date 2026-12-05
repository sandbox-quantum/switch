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
import { Button } from '@switch-console/chat-ui/primitives/button';
import { useQuery } from '@tanstack/react-query';
import { CircleAlert } from 'lucide-react';
import { useEffect, useMemo, useState } from 'react';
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
 * Meet switch-buddy's last turn on a cloud box, as the web dashboard's Get
 * started asks it: which AI provider buddy runs on, and its login, given
 * here and held while the box starts (`onStart`; the box cannot use the
 * sign-ins on this computer). The box need not be up to pick: a provider
 * every cloud box installs can be picked straight away. Running buddy on this
 * computer instead is offered beside the question (`onHere`). A box that
 * could not be had says why, with Try again where that can help, and the
 * person's box limit is said as a limit.
 */
export function CloudBuddyStart({
  serverId,
  switchCloud,
  state,
  failure,
  onRetry,
  onStart,
  onHere,
}: {
  serverId: string;
  /** The server is Switch Cloud (its `switch_cloud` flag), not a self-hosted one with cloud boxes. */
  switchCloud: boolean;
  state: CloudBuddyMachine;
  /** The login setting up could not use, if it just could not. */
  failure: BuddyLoginFailure | null;
  onRetry: () => void;
  onStart: (provider: AgentProviderId, login: BuddyLogin | null) => void;
  /** The person would rather run switch-buddy on this computer. */
  onHere: () => void;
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

  const here = (lead: string) => (
    <p className="text-xs text-foreground-muted">
      {lead}{' '}
      <button
        type="button"
        className="cursor-pointer font-medium text-foreground underline underline-offset-2"
        onClick={onHere}
      >
        Run it on this computer
      </button>
    </p>
  );

  if (state.kind === 'full')
    return (
      <div className="flex flex-col gap-2">
        <p role="status" className="text-sm text-foreground">
          <strong className="block">{state.notice.title}</strong>
          {state.notice.line}
        </p>
        {here('You can still run switch-buddy on this computer.')}
      </div>
    );
  if (state.kind === 'failed')
    return (
      <div className="flex flex-col items-start gap-2">
        <p role="alert" className="flex items-start gap-2 text-sm text-destructive">
          <CircleAlert className="mt-0.5 size-4 shrink-0" />
          <span>{state.error}</span>
        </p>
        {state.retryable && (
          <Button variant="outline" size="sm" onClick={onRetry}>
            Try again
          </Button>
        )}
        {here('Rather run switch-buddy on this computer?')}
      </div>
    );
  // Waiting for the provider check to settle would hold Claude behind it.
  if (claudeOffered && claudeOnVertex.isPending) return null;
  return (
    <section
      aria-label="Set up an AI provider"
      className="rounded-2xl bg-foreground/[0.04] p-3 emdark:bg-background-2/60"
    >
      <BuddyProviderChoice
        lead={providerChoiceLead(true, names.box)}
        aside={here('Rather run switch-buddy on this computer?')}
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
    </section>
  );
}
