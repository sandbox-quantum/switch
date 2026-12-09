import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useMemo } from 'react';
import { useOwnedMachines } from '@renderer/features/managed-agents/use-managed-agents';
import { useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import { rpc } from '@renderer/lib/ipc';
import type { MachineProvider } from '@shared/core/managed-agents/managed-agents';
import {
  type AgentProviderDefinition,
  offeredAgentProviders,
} from '@shared/core/providers/agent-provider-registry';
import { buddyProviders, startButtons } from './buddy-providers';
import { useHeldFor } from './cloud-buddy-start';
import {
  PRECHECK_KEY,
  readPrecheck,
  thisComputerIn,
  thisComputerProviders,
  unchecked,
} from './use-this-computer';

/**
 * How long a page waits to learn whether a provider is ready here before
 * going by what it knows: as long as Home waits on its AI check.
 */
export const START_HERE_PATIENCE_MS = 8_000;

/**
 * What a page can offer to start switch-buddy with on this computer:
 * `ready` with the provider, `none`, or `checking` while that is not known.
 */
export type BuddyStartHere =
  | { kind: 'checking' }
  | { kind: 'none' }
  | { kind: 'ready'; provider: { id: string; name: string } };

const NO_PROVIDERS: MachineProvider[] = [];

/**
 * The provider switch-buddy would start with here, judged as the setup
 * dialog judges it: where each offered provider stands on this computer, as
 * its controller reports it or, until then, as Console's own check found it,
 * and the first ready one in Meet switch-buddy's order. Not known while
 * those checks are out, unless `outOfPatience`, when what is known decides.
 */
export function buddyStartHere(input: {
  offered: readonly Pick<AgentProviderDefinition, 'id' | 'name'>[];
  reported: readonly MachineProvider[];
  prechecked: readonly MachineProvider[];
  outOfPatience: boolean;
}): BuddyStartHere {
  const known = thisComputerProviders(input.reported, input.prechecked);
  const providers = buddyProviders(input.offered, known ? { providers: known } : null);
  const ready = startButtons(providers, input.outOfPatience);
  if (ready === null) return { kind: 'checking' };
  const first = ready[0];
  return first ? { kind: 'ready', provider: { id: first.id, name: first.name } } : { kind: 'none' };
}

/**
 * {@link buddyStartHere} for a page that offers to start switch-buddy (Home,
 * the pending buddy's page), on the same reads the setup dialog uses, so it
 * opens on what the page saw. Only reads: Console's own check is started if
 * it has not run, which looks at the providers' sign-ins and nothing more;
 * this computer is enrolled only when the person starts the buddy.
 *
 * `none` while not `enabled`, so a page waits on it only where it asks.
 */
export function useBuddyStartHere(serverId: string, enabled: boolean): BuddyStartHere {
  const queryClient = useQueryClient();
  const flags = useFeatureFlags(serverId);
  const offered = useMemo(() => offeredAgentProviders(flags), [flags]);
  const machines = useOwnedMachines(serverId);
  const reported = thisComputerIn(machines.data)?.providers ?? NO_PROVIDERS;
  const outOfPatience = useHeldFor(enabled, START_HERE_PATIENCE_MS, 0);

  useEffect(() => {
    if (enabled) void rpc.embeddedController.precheckProviders();
  }, [enabled]);
  const decide = (prechecked: readonly MachineProvider[] | undefined) =>
    buddyStartHere({ offered, reported, prechecked: prechecked ?? NO_PROVIDERS, outOfPatience });
  const precheck = useQuery({
    queryKey: PRECHECK_KEY,
    queryFn: () => readPrecheck(queryClient),
    enabled: enabled && (reported.length === 0 || reported.some(unchecked)),
    refetchInterval: (query) => (decide(query.state.data).kind === 'checking' ? 1_000 : false),
  });

  if (!enabled) return { kind: 'none' };
  return decide(precheck.data);
}

/**
 * The pending buddy's sidebar tooltip: to connect a provider only when none
 * is ready here to start it with, else just that it is not set up yet.
 */
export function pendingBuddyTooltip(name: string, start: BuddyStartHere): string {
  return start.kind === 'none'
    ? `${name} — connect an AI provider to start it`
    : `${name} — not set up yet`;
}
