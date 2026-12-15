import { describe, expect, it } from 'vitest';
import type { CloudMachine } from '@shared/core/cloud-agents/cloud-agents';
import {
  boxWait,
  FirstSeenStarts,
  formatElapsed,
  GETTING_READY_LABEL,
  FRESH_BOX_SLOW_MS,
  GETTING_READY_SLOW_MS,
  gettingReadyNotice,
  START_TARGET_MS,
  isMachineAsleep,
  machinePresentation,
} from './cloud-machine-state';

const sleepingMachine: CloudMachine = {
  machine_id: '3f1c2b4a-0000-4000-8000-000000000001',
  state: 'stopped',
  desired_state: 'stopped',
  stop_reason: 'idle',
  stopped_by_admin: false,
  sleeping: true,
  revision: 5,
  instance_type: 'c7i.2xlarge',
  error: null,
  error_code: null,
  retain_until: null,
  heartbeat_at: '2026-01-01T00:00:00Z',
  disk: { total_bytes: 214748364800, available_bytes: 204010946560 },
  memory: { total_bytes: 17179869184, available_bytes: 12884901888 },
  agents: ['req-0000000000000001'],
  controller_id: null,
};

function machine(patch: Partial<CloudMachine>): CloudMachine {
  return { ...sleepingMachine, ...patch };
}

const NOW = Date.parse('2026-01-15T00:00:00Z');

function present(input: CloudMachine) {
  return machinePresentation(input, NOW);
}

const expiredRetained = {
  state: 'retained',
  desired_state: 'retained',
  sleeping: false,
  retain_until: '2026-01-01T00:00:00Z',
} as const;

const running = { desired_state: 'running', stop_reason: null, sleeping: false } as const;
const ownerStopped = { desired_state: 'stopped', stop_reason: 'owner', sleeping: false } as const;

describe('machinePresentation label', () => {
  it.each([
    ['sleeping stopped', machine({}), 'Sleeping'],
    ['sleeping stopping', machine({ state: 'stopping' }), 'Sleeping'],
    ['sleeping ready', machine({ state: 'ready' }), 'Sleeping'],
    ['owner stopped', machine({ ...ownerStopped }), 'Stopped'],
    ['owner stopping', machine({ ...ownerStopped, state: 'stopping' }), 'Stopping…'],
    ['queued', machine({ ...running, state: 'queued' }), 'Provisioning'],
    ['provisioning', machine({ ...running, state: 'provisioning' }), 'Provisioning'],
    ['waking from stopped', machine({ ...running, state: 'stopped' }), 'Provisioning'],
    ['waking while stopping', machine({ ...running, state: 'stopping' }), 'Provisioning'],
    ['ready', machine({ ...running, state: 'ready' }), 'Ready'],
    ['error', machine({ ...running, state: 'error', error_code: 'x' }), 'Error'],
    ['error while owner stopped', machine({ ...ownerStopped, state: 'error' }), 'Error'],
    ['error while sleeping', machine({ state: 'error', error_code: 'x' }), 'Error'],
    ['retained', machine({ state: 'retained', desired_state: 'retained' }), 'Retained'],
    ['retaining', machine({ ...running, state: 'ready', desired_state: 'retained' }), 'Retained'],
    ['reused while retained', machine({ ...running, state: 'retained' }), 'Provisioning'],
    ['deleting', machine({ state: 'deleting', desired_state: 'deleted' }), 'Deleting disk…'],
    [
      'error while deleting',
      machine({ state: 'error', desired_state: 'deleted', error_code: 'x' }),
      'Deleting disk…',
    ],
    ['retention expired', machine(expiredRetained), 'Deleting disk…'],
    [
      'error after retention expired',
      machine({ ...expiredRetained, state: 'error', error_code: 'other' }),
      'Deleting disk…',
    ],
  ])('%s', (_name, input, label) => {
    expect(present(input).label).toBe(label);
  });
});

describe('machinePresentation problem', () => {
  it('is null for a healthy machine', () => {
    expect(present(machine({})).problem).toBeNull();
  });

  it('names the machine that needs attention', () => {
    const shown = present(
      machine({ state: 'error', error_code: 'machine_needs_attention', error: 'raw' })
    );
    expect(shown.problem).toBe('The machine needs attention. Contact your server administrator.');
  });

  it('names a connect timeout', () => {
    const shown = present(machine({ state: 'error', error_code: 'machine_connect_timeout' }));
    expect(shown.problem).toMatch(/did not connect in time/);
  });

  it('falls back to the server error, then a generic one', () => {
    expect(present(machine({ state: 'error', error_code: 'other', error: 'boom' })).problem).toBe(
      'boom'
    );
    expect(present(machine({ state: 'error', error_code: 'other' })).problem).toBe(
      'The machine could not start.'
    );
  });

  it('shows a full disk on a ready machine', () => {
    const shown = present(machine({ ...running, state: 'ready', error_code: 'disk_full' }));
    expect(shown.problem).toBe('The machine’s disk is full.');
    expect(shown.label).toBe('Ready');
  });

  it('is null for a machine that errored while being deleted', () => {
    expect(
      present(
        machine({
          state: 'error',
          desired_state: 'deleted',
          error_code: 'other',
          error: 'Retry it in Switch Console.',
        })
      ).problem
    ).toBeNull();
  });

  it('is null for a machine in error whose retention expired', () => {
    expect(
      present(machine({ ...expiredRetained, state: 'error', error_code: 'other', error: 'boom' }))
        .problem
    ).toBeNull();
  });

  it.each([
    [
      'being deleted',
      machine({ state: 'error', desired_state: 'deleted', error_code: 'machine_needs_attention' }),
    ],
    [
      'past its retention',
      machine({ ...expiredRetained, state: 'error', error_code: 'machine_needs_attention' }),
    ],
  ])('names the machine that needs attention while %s', (_name, input) => {
    const shown = present(input);
    expect(shown.label).toBe('Error');
    expect(shown.problem).toBe('The machine needs attention. Contact your server administrator.');
    expect(shown.actions).toEqual([]);
  });

  it('ignores an error code on a machine that is not in error', () => {
    expect(
      present(machine({ ...running, state: 'ready', error_code: 'machine_needs_attention' }))
        .problem
    ).toBeNull();
  });
});

describe('machinePresentation retainUntil', () => {
  it('is the date a retained machine’s disk is deleted', () => {
    const shown = present(
      machine({
        state: 'retained',
        desired_state: 'retained',
        retain_until: '2026-02-01T00:00:00Z',
      })
    );
    expect(shown.retainUntil).toBe('2026-02-01T00:00:00Z');
  });

  it('is null once the retention has expired', () => {
    expect(present(machine(expiredRetained)).retainUntil).toBeNull();
  });

  it('is null otherwise', () => {
    expect(present(machine({ retain_until: '2026-02-01T00:00:00Z' })).retainUntil).toBeNull();
  });

  it('is null for a retained machine being reused', () => {
    expect(
      present(machine({ ...running, state: 'retained', retain_until: null })).retainUntil
    ).toBeNull();
  });

  it('is null for a machine that needs attention with expired retention', () => {
    expect(
      present(
        machine({
          state: 'error',
          desired_state: 'retained',
          error_code: 'machine_needs_attention',
          retain_until: '2026-01-01T00:00:00Z',
        })
      ).retainUntil
    ).toBeNull();
  });

  it('is null for an errored retained machine with future retain_until', () => {
    expect(
      present(
        machine({
          state: 'error',
          desired_state: 'retained',
          error_code: 'other',
          retain_until: '2026-02-01T00:00:00Z',
        })
      ).retainUntil
    ).toBeNull();
  });
});

describe('machinePresentation disk', () => {
  it('reads the heartbeat', () => {
    expect(present(machine({})).disk).toEqual({
      usedPercent: 5,
      availableBytes: 204010946560,
      totalBytes: 214748364800,
      low: false,
    });
  });

  it('is null without a heartbeat or with an empty total', () => {
    expect(present(machine({ disk: null })).disk).toBeNull();
    expect(present(machine({ disk: { total_bytes: 0, available_bytes: 0 } })).disk).toBeNull();
  });

  it('is low below a tenth free', () => {
    const at = (available: number) =>
      present(machine({ disk: { total_bytes: 1000, available_bytes: available } })).disk?.low;
    expect(at(100)).toBe(false);
    expect(at(99)).toBe(true);
  });
});

describe('machinePresentation actions', () => {
  it.each([
    ['sleeping stopped', machine({}), ['stop', 'start']],
    ['sleeping stopping', machine({ state: 'stopping' }), ['stop', 'start']],
    ['sleeping ready', machine({ state: 'ready' }), ['stop', 'start']],
    ['owner stopped', machine({ ...ownerStopped }), ['start']],
    ['owner stopping', machine({ ...ownerStopped, state: 'ready' }), ['start']],
    ['ready', machine({ ...running, state: 'ready' }), ['stop']],
    ['provisioning', machine({ ...running, state: 'provisioning' }), ['stop']],
    ['error', machine({ ...running, state: 'error', error_code: 'other' }), ['retry']],
    [
      'error while owner stopped',
      machine({ ...ownerStopped, state: 'error', error_code: 'other' }),
      ['retry'],
    ],
    ['error while sleeping', machine({ state: 'error', error_code: 'other' }), ['retry']],
    [
      'error needing attention while owner stopped',
      machine({ ...ownerStopped, state: 'error', error_code: 'machine_needs_attention' }),
      [],
    ],
    [
      'error needing attention',
      machine({ ...running, state: 'error', error_code: 'machine_needs_attention' }),
      [],
    ],
    ['retained', machine({ state: 'retained', desired_state: 'retained', sleeping: false }), []],
    ['retaining', machine({ ...running, state: 'ready', desired_state: 'retained' }), []],
    ['reused while retained', machine({ ...running, state: 'retained' }), []],
    ['deleting', machine({ state: 'deleting', desired_state: 'deleted', sleeping: false }), []],
    [
      'error while retaining',
      machine({ state: 'error', desired_state: 'retained', error_code: 'other' }),
      ['retry'],
    ],
    [
      'error while deleting',
      machine({ state: 'error', desired_state: 'deleted', error_code: 'other' }),
      [],
    ],
    [
      'error after retention expired',
      machine({ ...expiredRetained, state: 'error', error_code: 'other' }),
      [],
    ],
  ])('%s', (_name, input, actions) => {
    expect(present(input).actions).toEqual(actions);
  });
});

describe('isMachineAsleep', () => {
  it.each([
    ['sleeping stopped', machine({}), true],
    ['error while sleeping', machine({ state: 'error', error_code: 'x' }), false],
    ['retained while sleeping', machine({ desired_state: 'retained' }), false],
    ['being deleted while sleeping', machine({ state: 'deleting' }), false],
    ['running', machine(running), false],
  ])('%s', (_name, input, asleep) => {
    expect(isMachineAsleep(input, NOW)).toBe(asleep);
  });
});

describe('a machine an administrator stopped', () => {
  it.each([
    ['stopped', machine({ ...ownerStopped, stopped_by_admin: true })],
    [
      'isolated, in error',
      machine({
        ...ownerStopped,
        stopped_by_admin: true,
        state: 'error',
        error_code: 'machine_needs_attention',
      }),
    ],
    [
      'retained',
      machine({
        state: 'retained',
        desired_state: 'retained',
        stop_reason: null,
        stopped_by_admin: true,
      }),
    ],
  ])('is shown as held and offers nothing while %s', (_name, input) => {
    const shown = present(input);
    expect(shown.label).toBe('Stopped by an administrator');
    expect(shown.problem).toBe(
      'A server administrator stopped the machine. Contact them to have it released.'
    );
    expect(shown.actions).toEqual([]);
    expect(shown.retainUntil).toBeNull();
    expect(isMachineAsleep(input, NOW)).toBe(false);
  });
});

describe('a Switch Cloud box put away or getting ready (10a)', () => {
  const retainedBox = machine({
    backend: 'box',
    state: 'retained',
    desired_state: 'retained',
    sleeping: false,
    stop_reason: null,
    agents: [],
    retain_until: '2026-01-20T00:00:00Z',
  });

  it('offers Start on a box that was put away, and never says "retained"', () => {
    const shown = present(retainedBox);
    expect(shown.actions).toEqual(['start']);
    expect(shown.label).toBe('Sleeping');
    expect(shown.retainUntil).toBeNull();
    expect(shown.gettingReady).toBe(false);
  });

  it('says it is getting ready while a box comes back, with no error', () => {
    const shown = present(
      machine({
        backend: 'box',
        state: 'provisioning',
        desired_state: 'running',
        sleeping: false,
        stop_reason: null,
      })
    );
    expect(shown.label).toBe(GETTING_READY_LABEL);
    expect(shown.gettingReady).toBe(true);
    expect(shown.problem).toBeNull();
  });

  it('keeps a v1 machine as it was: retained, no Start', () => {
    const shown = present({ ...retainedBox, backend: 'vm' });
    expect(shown.actions).toEqual([]);
    expect(shown.label).toBe('Retained');
  });

  it('does not offer Start on a box whose disk is being deleted', () => {
    const shown = present({ ...retainedBox, retain_until: '2026-01-01T00:00:00Z' });
    expect(shown.actions).toEqual([]);
  });
});

describe('gettingReadyNotice: the wait under a box getting ready', () => {
  const starting = (since: string | null, extra: Partial<CloudMachine> = {}) =>
    machine({
      backend: 'box',
      state: 'provisioning',
      desired_state: 'running',
      sleeping: false,
      stop_reason: null,
      start: { kind: 'wake', since, waiting_for_room: false },
      ...extra,
    });
  const ago = (ms: number) => new Date(NOW - ms).toISOString();

  it('is null for a box that is not getting ready', () => {
    expect(gettingReadyNotice(machine({}), NOW, new FirstSeenStarts())).toBeNull();
  });

  it('times the wait from the start the server reports, not from when it was first shown', () => {
    const seen = new FirstSeenStarts();
    const begunLongAgo = starting(ago(GETTING_READY_SLOW_MS + 1000));
    // A card drawn for the first time, long into the start, says it is slow at once.
    expect(gettingReadyNotice(begunLongAgo, NOW, seen)).toEqual({
      kind: 'slow',
      retry: true,
      elapsedMs: GETTING_READY_SLOW_MS + 1000,
    });
    expect(gettingReadyNotice(starting(ago(12_000)), NOW, seen)).toEqual({
      kind: 'starting',
      elapsedMs: 12_000,
    });
  });

  it('starts the wait again once the start is started over', () => {
    const seen = new FirstSeenStarts();
    const slow = starting(ago(GETTING_READY_SLOW_MS));
    expect(gettingReadyNotice(slow, NOW, seen)?.kind).toBe('slow');
    const startedOver = {
      ...slow,
      revision: slow.revision + 1,
      start: { ...slow.start!, since: ago(0) },
    };
    expect(gettingReadyNotice(startedOver, NOW, seen)).toEqual({ kind: 'starting', elapsedMs: 0 });
  });

  it('gives a box made from scratch longer before calling its first start slow', () => {
    const since = ago(GETTING_READY_SLOW_MS + 1000);
    const fresh = starting(since, {
      start: { kind: 'first', since, waiting_for_room: false, from_pool: false },
    });
    expect(gettingReadyNotice(fresh, NOW, new FirstSeenStarts())?.kind).toBe('longer');

    const longer = ago(FRESH_BOX_SLOW_MS);
    const freshAndSlow = starting(longer, {
      start: { kind: 'first', since: longer, waiting_for_room: false, from_pool: false },
    });
    expect(gettingReadyNotice(freshAndSlow, NOW, new FirstSeenStarts())).toEqual({
      kind: 'slow',
      retry: true,
      elapsedMs: FRESH_BOX_SLOW_MS,
    });

    const pooled = starting(since, {
      start: { kind: 'first', since, waiting_for_room: false, from_pool: true },
    });
    expect(gettingReadyNotice(pooled, NOW, new FirstSeenStarts())?.kind).toBe('slow');
  });

  it('says it is waiting for room, with nothing to retry', () => {
    const waiting = starting(ago(GETTING_READY_SLOW_MS * 3), {
      start: { kind: 'first', since: ago(GETTING_READY_SLOW_MS * 3), waiting_for_room: true },
    });
    expect(gettingReadyNotice(waiting, NOW, new FirstSeenStarts())).toEqual({
      kind: 'waiting_for_room',
    });
  });

  it('without a clock from the server, times it from when this Console first saw it, for the run', () => {
    const seen = new FirstSeenStarts();
    const noClock = starting(null);
    expect(gettingReadyNotice(noClock, NOW, seen)).toEqual({ kind: 'starting', elapsedMs: 0 });
    // Drawn again later (another card, or the same one after navigating away): the same wait.
    expect(gettingReadyNotice(noClock, NOW + GETTING_READY_SLOW_MS, seen)).toEqual({
      kind: 'slow',
      retry: true,
      elapsedMs: GETTING_READY_SLOW_MS,
    });
  });

  it('offers no Try again where the server does not report the start', () => {
    const seen = new FirstSeenStarts();
    const older = starting(null, { start: undefined });
    gettingReadyNotice(older, NOW, seen);
    expect(gettingReadyNotice(older, NOW + GETTING_READY_SLOW_MS, seen)).toEqual({
      kind: 'slow',
      retry: false,
      elapsedMs: GETTING_READY_SLOW_MS,
    });
    // Waking from stopped: the server does not count it as starting yet.
    const waking = starting(null, { state: 'stopped', start: null });
    gettingReadyNotice(waking, NOW, seen);
    expect(gettingReadyNotice(waking, NOW + GETTING_READY_SLOW_MS, seen)).toEqual({
      kind: 'slow',
      retry: false,
      elapsedMs: GETTING_READY_SLOW_MS,
    });
  });
});

describe('boxWait: the wait the card and the new agent form show', () => {
  const starting = (sinceMs: number, start: Partial<NonNullable<CloudMachine['start']>> = {}) =>
    machine({
      backend: 'box',
      state: 'provisioning',
      desired_state: 'running',
      sleeping: false,
      stop_reason: null,
      start: {
        kind: 'wake',
        since: new Date(NOW - sinceMs).toISOString(),
        waiting_for_room: false,
        ...start,
      },
    });
  const waitAt = (sinceMs: number, start: Partial<NonNullable<CloudMachine['start']>> = {}) => {
    const notice = gettingReadyNotice(starting(sinceMs, start), NOW, new FirstSeenStarts());
    return notice && boxWait(notice);
  };

  it('is neutral at the start, with the usual time', () => {
    expect(waitAt(0)).toEqual({
      line: `${GETTING_READY_LABEL} · 0s`,
      helper: 'Usually about 15 seconds.',
      attention: false,
    });
  });

  it('is still neutral at 19 seconds', () => {
    expect(waitAt(19_000)).toEqual({
      line: `${GETTING_READY_LABEL} · 19s`,
      helper: 'Usually about 15 seconds.',
      attention: false,
    });
  });

  it('asks for a bit longer once past the start target, the clock still going', () => {
    expect(START_TARGET_MS).toBe(20_000);
    expect(waitAt(20_000)).toEqual({
      line: `${GETTING_READY_LABEL} · 20s`,
      helper: 'Just a bit longer…',
      attention: true,
    });
    expect(waitAt(65_000)?.line).toBe(`${GETTING_READY_LABEL} · 1m 05s`);
  });

  it('says it is taking longer than usual at two minutes', () => {
    expect(waitAt(GETTING_READY_SLOW_MS)).toEqual({
      line: `${GETTING_READY_LABEL} · 2m 00s`,
      helper: 'Still getting ready. This is taking longer than usual.',
      attention: true,
    });
  });

  it('waits until eight minutes for a box made from scratch', () => {
    const fresh = { kind: 'first', from_pool: false } as const;
    expect(waitAt(GETTING_READY_SLOW_MS, fresh)?.helper).toBe('Just a bit longer…');
    expect(waitAt(FRESH_BOX_SLOW_MS - 1000, fresh)?.helper).toBe('Just a bit longer…');
    expect(waitAt(FRESH_BOX_SLOW_MS, fresh)).toEqual({
      line: `${GETTING_READY_LABEL} · 8m 00s`,
      helper: 'Still getting ready. This is taking longer than usual.',
      attention: true,
    });
  });

  it('has no clock while it waits for room', () => {
    expect(waitAt(30_000, { waiting_for_room: true })).toBeNull();
  });
});

describe('formatElapsed', () => {
  it.each([
    [0, '0s'],
    [999, '0s'],
    [12_400, '12s'],
    [59_999, '59s'],
    [60_000, '1m 00s'],
    [65_000, '1m 05s'],
    [125_000, '2m 05s'],
    [-5_000, '0s'],
  ])('%i ms reads %s', (ms, text) => {
    expect(formatElapsed(ms)).toBe(text);
  });
});
