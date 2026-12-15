import {
  type BoxWait,
  boxWait,
  type FirstSeenStarts,
  firstSeenStarts,
  GETTING_READY_LABEL,
  gettingReadyNotice,
  isBoxGettingReady,
  isMachineAsleep,
  machinePresentation,
} from '@renderer/features/cloud-agents/cloud-machine-state';
import { failureText } from '@renderer/lib/errors/describe-failure';
import type { CloudMachine } from '@shared/core/cloud-agents/cloud-agents';
import { RpcError } from '@shared/lib/ipc/rpc-error';
import { cloudBoxesFull } from './cloud-boxes-full';

/** How often the form asks for the cloud machine again while it gets ready. */
export const ENSURE_POLL_MS = 5000;
/** The longest wait between two asks after failures in a row. */
export const ENSURE_MAX_BACKOFF_MS = 60_000;

/**
 * Whether a failed claim is the server's last word, so asking again cannot
 * change it while the form is open: the person's cloud box limit, cloud
 * machines not offered here (by the server's own refusal, or its settings),
 * an account the server, asked again as the claim was refused, says is in no
 * workspace, or a session that has to be signed in again. Anything else (the
 * network, a gateway timeout, a 5xx, a conflict that clears) is asked again.
 */
export function ensureRefusedForGood(error: unknown): boolean {
  if (cloudBoxesFull(error)) return true;
  if (!(error instanceof RpcError)) return false;
  if (error.code === 'CloudMachinesOffError') return true;
  if (error.code === 'CloudMachineNeedsWorkspaceError') return true;
  if (error.code === 'CloudMachineRefusedError') return error.numberField('status') === 503;
  return error.code === 'GatewayError' && error.stringField('kind') === 'unauthorized';
}

/**
 * When the form asks for the cloud machine again, or false to stop: every
 * `ENSURE_POLL_MS` while it answers; after failures in a row, twice as long
 * each time up to `ENSURE_MAX_BACKOFF_MS`; never after a refusal for good.
 */
export function ensurePollDelay(state: {
  hasData: boolean;
  error: unknown;
  failuresInARow: number;
}): number | false {
  if (state.error) {
    if (ensureRefusedForGood(state.error)) return false;
    const doublings = Math.max(0, state.failuresInARow - 1);
    return Math.min(ENSURE_POLL_MS * 2 ** doublings, ENSURE_MAX_BACKOFF_MS);
  }
  return state.hasData ? ENSURE_POLL_MS : false;
}

/** What the form says under Switch Cloud when the claim failed: the reason, and whether it asks again. */
export function cloudFailureLine(error: unknown): string {
  const reason = failureText(error, 'Your cloud machine could not be started.');
  return ensureRefusedForGood(error) ? reason : `${reason} Trying again…`;
}

/**
 * What the form says while the owner's cloud machine is not ready to take an
 * agent yet. A box is described in the words its machine card uses.
 */
export function cloudWaitLine(machine: CloudMachine, now: number): string {
  if (machine.state === 'error')
    return machine.error ?? 'Your cloud machine needs attention. Retry it from Your Agents.';
  if (machine.backend === 'box') {
    if (isBoxGettingReady(machine, now))
      return machine.start?.waiting_for_room
        ? 'Waiting for room in Switch Cloud. Your box starts as soon as there is room…'
        : `${GETTING_READY_LABEL}…`;
    if (machine.desired_state === 'stopped' && !isMachineAsleep(machine, now))
      return 'Your cloud box is stopped. Start it from Your Agents, then add the agent.';
    return 'Waiting for your cloud box to come online…';
  }
  if (machine.desired_state === 'stopped')
    return 'Your cloud machine is stopped. Start it from Your Agents, then add the agent.';
  return machine.controller_id === null
    ? 'Starting your cloud machine for this workspace. If it already runs agents in another workspace, it restarts once to join this one. This takes a few minutes…'
    : 'Waiting for your cloud machine to come online…';
}

/** A box's wait under Switch Cloud, timed as its machine card times it; null if it is not counting. */
export function cloudBoxWait(
  machine: CloudMachine,
  now: number,
  firstSeen: FirstSeenStarts = firstSeenStarts
): BoxWait | null {
  const notice = gettingReadyNotice(machine, now, firstSeen);
  return notice && boxWait(notice);
}

/**
 * What the form says when the agent was to go on the owner's cloud machine and
 * that machine is offline, in the machine card's words, and whether choosing
 * Switch Cloud again would bring it back (`wake`): one asleep or put away
 * comes back with a claim, which choosing Switch Cloud makes. Null for the
 * machine means the server did not list it.
 */
export function offlineCloudLine(
  machine: CloudMachine | null,
  now: number
): { line: string; wake: boolean } {
  const noun = machine?.backend === 'vm' ? 'cloud machine' : 'cloud box';
  if (machine === null)
    return { line: `Your ${noun} is offline. Wake it to add the agent.`, wake: true };
  const shown = machinePresentation(machine, now);
  if (shown.label === 'Sleeping')
    return { line: `Your ${noun} is sleeping. Wake it to add the agent.`, wake: true };
  if (shown.gettingReady) return { line: `${GETTING_READY_LABEL}…`, wake: false };
  if (shown.problem) return { line: shown.problem, wake: false };
  if (machine.desired_state === 'stopped')
    return {
      line: `Your ${noun} is stopped. Start it from Your Agents, then add the agent.`,
      wake: false,
    };
  if (machine.desired_state === 'running')
    return { line: `Waiting for your ${noun} to come online…`, wake: false };
  return { line: `Your ${noun} is offline. Wake it to add the agent.`, wake: true };
}
