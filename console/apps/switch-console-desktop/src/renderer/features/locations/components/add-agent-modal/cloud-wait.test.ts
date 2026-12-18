import { describe, expect, it } from 'vitest';
import {
  FirstSeenStarts,
  GETTING_READY_LABEL,
} from '@renderer/features/cloud-agents/cloud-machine-state';
import type { CloudMachine } from '@shared/core/cloud-agents/cloud-agents';
import { RpcError, serializeRpcError } from '@shared/lib/ipc/rpc-error';
import {
  cloudBoxWait,
  cloudFailureLine,
  cloudWaitLine,
  ENSURE_MAX_BACKOFF_MS,
  ENSURE_POLL_MS,
  ensurePollDelay,
  ensureRefusedForGood,
  offlineCloudLine,
} from './cloud-wait';

/** As the main process raises it, carried across IPC as the renderer receives it. */
function raised(name: string, message: string, fields: Record<string, unknown> = {}): RpcError {
  return new RpcError(serializeRpcError(Object.assign(new Error(message), { name, ...fields })));
}

const boxesFull = raised('CloudBoxesFullError', 'Full.', { max: 2 });
const notOffered = raised('CloudMachineRefusedError', 'Cloud machines are not offered here.', {
  status: 503,
});
const allInUse = raised(
  'CloudMachineRefusedError',
  'Every Switch Cloud machine on this server is in use. Try again later.',
  { status: 409 }
);
const timedOut = raised('GatewayError', 'HTTP 504: Gateway Timeout', {
  kind: 'http',
  status: 504,
});
const unreachable = raised('GatewayError', 'Can’t reach host: the address doesn’t resolve.', {
  kind: 'network',
});
const signedOut = raised('GatewayError', 'HTTP 401', { kind: 'unauthorized', status: 401 });

describe('ensureRefusedForGood', () => {
  it.each([
    ['the cloud box limit', boxesFull],
    ['cloud machines not offered by the server', notOffered],
    ['cloud machines turned off in its settings', raised('CloudMachinesOffError', 'Off.')],
    [
      'an account the server, asked again, says is in no workspace',
      raised('CloudMachineNeedsWorkspaceError', 'In none.'),
    ],
    ['a session to sign in again', signedOut],
  ])('stops for %s', (_, error) => {
    expect(ensureRefusedForGood(error)).toBe(true);
  });

  it.each([
    ['a gateway timeout', timedOut],
    ['a server error', raised('GatewayError', 'HTTP 500', { kind: 'http', status: 500 })],
    ['a conflict that clears', allInUse],
    ['an unreachable server', unreachable],
    ['an unreachable SSH host', raised('HostUnreachableError', 'Down.')],
    ['anything else', new Error('boom')],
  ])('asks again after %s', (_, error) => {
    expect(ensureRefusedForGood(error)).toBe(false);
  });
});

describe('ensurePollDelay', () => {
  it('asks every few seconds while the claim answers', () => {
    expect(ensurePollDelay({ hasData: true, error: null, failuresInARow: 0 })).toBe(ENSURE_POLL_MS);
  });

  it('does not ask before the first answer', () => {
    expect(ensurePollDelay({ hasData: false, error: null, failuresInARow: 0 })).toBe(false);
  });

  it('keeps asking through a first failure, before any answer, less often each time', () => {
    const after = (failuresInARow: number) =>
      ensurePollDelay({ hasData: false, error: timedOut, failuresInARow });
    expect(after(1)).toBe(ENSURE_POLL_MS);
    expect(after(2)).toBe(ENSURE_POLL_MS * 2);
    expect(after(3)).toBe(ENSURE_POLL_MS * 4);
    expect(after(20)).toBe(ENSURE_MAX_BACKOFF_MS);
  });

  it('keeps asking through a failure after answers, too', () => {
    expect(ensurePollDelay({ hasData: true, error: allInUse, failuresInARow: 1 })).toBe(
      ENSURE_POLL_MS
    );
  });

  it('stops on a refusal for good', () => {
    expect(ensurePollDelay({ hasData: false, error: boxesFull, failuresInARow: 1 })).toBe(false);
    expect(ensurePollDelay({ hasData: true, error: notOffered, failuresInARow: 3 })).toBe(false);
  });
});

describe('cloudFailureLine', () => {
  it('says the failure and that it is asking again', () => {
    expect(cloudFailureLine(allInUse)).toMatch(/in use\. Try again later\.\)? Trying again…$/);
    expect(cloudFailureLine(timedOut)).toMatch(/Trying again…$/);
  });

  it('says a refusal for good without promising to ask again', () => {
    expect(cloudFailureLine(notOffered)).not.toMatch(/Trying again/);
  });
});

const box: CloudMachine = {
  machine_id: '3f1c2b4a-0000-4000-8000-000000000001',
  state: 'provisioning',
  desired_state: 'running',
  stop_reason: null,
  stopped_by_admin: false,
  sleeping: false,
  revision: 4,
  instance_type: null,
  error: null,
  error_code: null,
  retain_until: null,
  heartbeat_at: null,
  disk: null,
  memory: null,
  agents: [],
  controller_id: 'controller-1',
  backend: 'box',
  start: { kind: 'wake', since: null, waiting_for_room: false },
};
const NOW = Date.parse('2026-01-15T00:00:00Z');

describe('cloudWaitLine', () => {
  it('says a box is getting ready in the card’s words', () => {
    expect(cloudWaitLine(box, NOW)).toBe(`${GETTING_READY_LABEL}…`);
  });

  it('says a box is waiting for room', () => {
    const waiting = { ...box, start: { ...box.start!, waiting_for_room: true } };
    expect(cloudWaitLine(waiting, NOW)).toMatch(/^Waiting for room in Switch Cloud/);
  });

  it('says a box its owner stopped is stopped', () => {
    const stopped = { ...box, state: 'stopped', desired_state: 'stopped', stop_reason: 'owner' };
    expect(cloudWaitLine(stopped as CloudMachine, NOW)).toMatch(/^Your cloud box is stopped\./);
  });

  it('keeps a v1 machine’s words', () => {
    const v1 = { ...box, backend: 'vm', controller_id: null, start: undefined } as CloudMachine;
    expect(cloudWaitLine(v1, NOW)).toMatch(/^Starting your cloud machine for this workspace\./);
  });
});

describe('cloudBoxWait: the wait under Switch Cloud in the new agent form', () => {
  it('counts from the start the server reports, as the machine card does', () => {
    const since = new Date(NOW - 12_000).toISOString();
    const started = { ...box, start: { ...box.start!, since } };
    expect(cloudBoxWait(started, NOW, new FirstSeenStarts())).toEqual({
      line: `${GETTING_READY_LABEL} · 12s`,
      helper: 'Usually about 15 seconds.',
      attention: false,
    });
  });

  it('keeps counting from when it was first seen when the server keeps no clock', () => {
    const seen = new FirstSeenStarts();
    cloudBoxWait(box, NOW, seen);
    expect(cloudBoxWait(box, NOW + 25_000, seen)).toEqual({
      line: `${GETTING_READY_LABEL} · 25s`,
      helper: 'Just a bit longer…',
      attention: true,
    });
  });

  it('has no clock while waiting for room, or for a box that is not getting ready', () => {
    const waiting = { ...box, start: { ...box.start!, waiting_for_room: true } };
    expect(cloudBoxWait(waiting, NOW, new FirstSeenStarts())).toBeNull();
    const stopped = { ...box, state: 'stopped', desired_state: 'stopped' } as CloudMachine;
    expect(cloudBoxWait(stopped, NOW, new FirstSeenStarts())).toBeNull();
  });
});

describe('offlineCloudLine: the cloud machine chosen as a machine, gone offline', () => {
  const asleep = {
    ...box,
    state: 'stopped',
    desired_state: 'stopped',
    stop_reason: 'idle',
    sleeping: true,
    start: null,
  } as CloudMachine;

  it('says a box that slept is sleeping, and offers to wake it, never to start a controller', () => {
    const shown = offlineCloudLine(asleep, NOW);
    expect(shown).toEqual({
      line: 'Your cloud box is sleeping. Wake it to add the agent.',
      wake: true,
    });
    expect(shown.line).not.toMatch(/controller/);
  });

  it('offers to wake a box that was put away, which the card also calls sleeping', () => {
    const putAway = {
      ...asleep,
      state: 'retained',
      desired_state: 'retained',
      stop_reason: null,
      sleeping: false,
      retain_until: '2026-02-01T00:00:00Z',
    } as CloudMachine;
    expect(offlineCloudLine(putAway, NOW).wake).toBe(true);
  });

  it('says a box already waking is getting ready, with nothing to press', () => {
    expect(offlineCloudLine(box, NOW)).toEqual({ line: `${GETTING_READY_LABEL}…`, wake: false });
  });

  it('says a box its owner stopped is stopped, which a claim does not undo', () => {
    const stopped = { ...asleep, stop_reason: 'owner', sleeping: false } as CloudMachine;
    expect(offlineCloudLine(stopped, NOW)).toEqual({
      line: 'Your cloud box is stopped. Start it from Your Agents, then add the agent.',
      wake: false,
    });
  });

  it('says what is wrong with a box in error', () => {
    const failed = { ...box, state: 'error', error: 'It broke.', start: null } as CloudMachine;
    expect(offlineCloudLine(failed, NOW)).toEqual({ line: 'It broke.', wake: false });
  });

  it('calls a v1 machine a cloud machine', () => {
    expect(offlineCloudLine({ ...asleep, backend: 'vm' }, NOW).line).toBe(
      'Your cloud machine is sleeping. Wake it to add the agent.'
    );
  });

  it('offers to wake a cloud machine the server did not list', () => {
    expect(offlineCloudLine(null, NOW).wake).toBe(true);
  });
});
