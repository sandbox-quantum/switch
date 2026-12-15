import { MACHINE_REST_BADGE, type MachineRest } from './cloud-machine-state';

export type PlacementTone = 'ok' | 'warning' | 'problem' | 'idle';

/** What a machine last reported of one provider: ready (installed and signed in), or why not. */
export type ProviderReport = { ready: boolean; problem: string | null };

/** Where a provider stands on a machine as one to run an agent with, and the line saying so. */
export type ProviderReadiness = { usable: boolean; tone: PlacementTone; line: string };

/**
 * The provider problems Switch refuses to place an agent for, as machines
 * report them: Console's words, then the web dashboard's (`providerReport`).
 */
const SIGNED_OUT = new Set(['not logged in', 'not signed in']);
const EXPIRED = new Set(['login expired', 'sign-in expired']);
const MISSING = new Set(['not installed', 'not available']);

/**
 * Whether an agent can run `name` on a machine that reported `report` of it,
 * by the rules Switch places an agent by: installed and not signed out. A
 * sign-in the machine has not checked yet is let through, as Switch lets it
 * through.
 */
export function providerReadiness(
  name: string,
  report: ProviderReport | undefined
): ProviderReadiness {
  if (!report || (report.problem !== null && MISSING.has(report.problem)))
    return { usable: false, tone: 'warning', line: `${name} isn't installed here.` };
  if (report.ready) return { usable: true, tone: 'ok', line: `Ready: ${name} signed in` };
  if (report.problem !== null && EXPIRED.has(report.problem))
    return {
      usable: false,
      tone: 'warning',
      line: `${name}'s sign-in has expired here. Sign in first.`,
    };
  if (report.problem !== null && SIGNED_OUT.has(report.problem))
    return { usable: false, tone: 'warning', line: `${name} isn't signed in here. Sign in first.` };
  return { usable: true, tone: 'warning', line: `${name}: ${report.problem ?? 'not checked yet'}` };
}

/**
 * Whether a Switch Cloud machine resting as `rest` takes an agent placed on
 * it: one asleep while idle is woken by the placement, and one already
 * waking or starting comes up on its own. One put away or stopped is
 * started by its owner, not by a placement.
 */
export function wakesForPlacement(rest: MachineRest | null): boolean {
  return rest === 'asleep' || rest === 'waking' || rest === 'starting';
}

/**
 * What a person is told before an agent changes provider, the same here and
 * in the move dialog when a move changes it too.
 */
export function providerChangeNote(agentName: string): string {
  return (
    `${agentName} restarts with the new provider and starts its conversations afresh: ` +
    "what it remembers from earlier chats doesn't carry over, though the messages in its rooms " +
    "and chats stay. Its model and the old provider's settings go back to the new provider's defaults."
  );
}

/**
 * Where a machine stands as a place to move an agent to, and the line saying
 * so. `otherProviders`: where the agent's own provider cannot run there, the
 * offered ones that can, for the move to switch to.
 */
export type MoveTarget = {
  selectable: boolean;
  tone: PlacementTone;
  line: string;
  otherProviders?: { id: string; name: string }[];
};

/**
 * Whether an agent running `provider` can be moved to a machine, by the rules
 * Switch places it by: the machine is connected, or a Switch Cloud machine
 * the placement wakes, and has the provider installed and not signed out.
 * Where the agent's provider cannot run there but another of `offered` can,
 * the machine can still be picked, the move changing the provider too.
 * `rest` is why a Switch Cloud machine that is not connected rests, and
 * `report` what the machine last reported of a provider.
 */
export function moveTargetOn(machine: {
  state: string;
  rest: MachineRest | null;
  report: (providerId: string) => ProviderReport | undefined;
  provider: { id: string; name: string };
  offered: readonly { id: string; name: string }[];
}): MoveTarget {
  const { state, rest, report, provider, offered } = machine;
  if (state === 'revoked') return { selectable: false, tone: 'idle', line: 'Removed from Switch.' };
  const online = state === 'online';
  if (!online && rest && !wakesForPlacement(rest))
    return {
      selectable: false,
      tone: 'idle',
      line: `${MACHINE_REST_BADGE[rest].label}. It can take agents once it is up.`,
    };
  if (!online && !rest)
    return {
      selectable: false,
      tone: 'idle',
      line: 'Offline. Bring it online to move agents here.',
    };
  const waking = !online && rest ? 'Wakes for the move. ' : '';
  const own = providerReadiness(provider.name, report(provider.id));
  if (own.usable) return { selectable: true, tone: own.tone, line: waking + own.line };
  const others = offered.filter(
    (p) => p.id !== provider.id && providerReadiness(p.name, report(p.id)).usable
  );
  if (others.length === 0) return { selectable: false, tone: own.tone, line: waking + own.line };
  return {
    selectable: true,
    tone: 'warning',
    line: `${waking}No ${provider.name} here: runs with ${others.map((p) => p.name).join(' or ')} instead.`,
    otherProviders: others,
  };
}
