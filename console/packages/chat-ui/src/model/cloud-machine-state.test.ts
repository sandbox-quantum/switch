import { describe, expect, it } from 'vitest';
import type { CloudMachine } from '../contracts/switch-servers';
import {
  agentRestState,
  cloudMachineRest,
  deviceRest,
  MACHINE_REST_BADGE,
  machinePresentation,
} from './cloud-machine-state';

const NOW = Date.parse('2026-12-07T12:00:00Z');

function machine(overrides: Partial<CloudMachine>): CloudMachine {
  return {
    machine_id: 'm1',
    state: 'stopped',
    desired_state: 'stopped',
    stop_reason: 'idle',
    stopped_by_admin: false,
    sleeping: true,
    revision: 3,
    instance_type: null,
    error: null,
    error_code: null,
    retain_until: null,
    heartbeat_at: null,
    disk: null,
    memory: null,
    agents: [],
    controller_id: 'ctl-cloud',
    ...overrides,
  };
}

const running = { desired_state: 'running', stop_reason: null, sleeping: false } as const;
const ownerStopped = { desired_state: 'stopped', stop_reason: 'owner', sleeping: false } as const;
const putAway = {
  state: 'retained',
  desired_state: 'retained',
  stop_reason: null,
  sleeping: false,
} as const;

describe('cloudMachineRest', () => {
  it.each([
    ['a box asleep after going idle', machine({ backend: 'box' }), 'asleep'],
    ['a v1 machine asleep after going idle', machine({ backend: 'vm' }), 'asleep'],
    ['asleep while still stopping', machine({ state: 'stopping' }), 'asleep'],
    ['a box put away', machine({ ...putAway, backend: 'box' }), 'put-away'],
    ['a v1 machine put away', machine({ ...putAway, backend: 'vm' }), 'retained'],
    ['put away on a server without boxes', machine({ ...putAway }), 'retained'],
    ['stopped by its owner', machine({ ...ownerStopped }), 'stopped'],
    [
      'a box waking',
      machine({ ...running, backend: 'box', state: 'provisioning', start: wake() }),
      'waking',
    ],
    [
      'a box on its first start',
      machine({ ...running, backend: 'box', state: 'queued', start: first() }),
      'starting',
    ],
    ['a v1 machine starting', machine({ ...running, state: 'provisioning' }), 'starting'],
    [
      'a put-away box coming back',
      machine({ ...running, backend: 'box', state: 'retained' }),
      'waking',
    ],
    ['up', machine({ ...running, state: 'ready' }), null],
    ['in error', machine({ ...running, state: 'error', error_code: 'x' }), null],
    ['asleep but in error', machine({ state: 'error', error_code: 'x' }), null],
    ['stopped by an administrator', machine({ ...ownerStopped, stopped_by_admin: true }), null],
    [
      'put away, then stopped by an administrator',
      machine({ ...putAway, stopped_by_admin: true }),
      null,
    ],
    ['being deleted', machine({ state: 'deleting' }), null],
    ['asked to be deleted', machine({ desired_state: 'deleted', sleeping: false }), null],
    [
      'put away past the day it is kept until',
      machine({ ...putAway, retain_until: '2026-12-01T00:00:00Z' }),
      null,
    ],
  ])('%s', (_name, input, rest) => {
    expect(cloudMachineRest(input, NOW)).toBe(rest);
  });
});

function first() {
  return { kind: 'first' as const, since: null, waiting_for_room: false };
}

function wake() {
  return { kind: 'wake' as const, since: null, waiting_for_room: false };
}

describe('deviceRest', () => {
  const asleep = machine({});

  it('is why the cloud machine a device enrolled as rests', () => {
    expect(deviceRest({ id: 'ctl-cloud', state: 'offline' }, [asleep], NOW)).toBe('asleep');
    expect(deviceRest({ id: 'ctl-cloud', state: 'unknown' }, [asleep], NOW)).toBe('asleep');
  });

  it('is nothing for a connected or removed device', () => {
    expect(deviceRest({ id: 'ctl-cloud', state: 'online' }, [asleep], NOW)).toBeNull();
    expect(deviceRest({ id: 'ctl-cloud', state: 'revoked' }, [asleep], NOW)).toBeNull();
  });

  it('is nothing for a device no cloud machine enrolled as, or before they are read', () => {
    expect(deviceRest({ id: 'laptop', state: 'offline' }, [asleep], NOW)).toBeNull();
    expect(deviceRest({ id: 'ctl-cloud', state: 'offline' }, [], NOW)).toBeNull();
    expect(deviceRest({ id: 'ctl-cloud', state: 'offline' }, null, NOW)).toBeNull();
    expect(deviceRest({ id: 'ctl-cloud', state: 'offline' }, undefined, NOW)).toBeNull();
  });

  it('is nothing for a cloud device whose machine is in trouble, which then reads as offline', () => {
    expect(
      deviceRest({ id: 'ctl-cloud', state: 'offline' }, [machine({ state: 'error' })], NOW)
    ).toBeNull();
  });
});

describe('how a resting machine is shown', () => {
  it('is muted while asleep or put away, and amber while it starts', () => {
    expect(MACHINE_REST_BADGE.asleep).toEqual({
      label: 'Asleep',
      tone: 'idle',
      title: 'Wakes on the next message.',
    });
    expect(MACHINE_REST_BADGE['put-away']).toMatchObject({ label: 'Asleep', tone: 'idle' });
    expect(MACHINE_REST_BADGE['put-away'].title).toContain('Start it to wake it');
    expect(MACHINE_REST_BADGE.retained).toMatchObject({ label: 'Asleep', tone: 'idle' });
    expect(MACHINE_REST_BADGE.stopped.tone).toBe('idle');
    expect(MACHINE_REST_BADGE.waking).toMatchObject({ label: 'Waking up', tone: 'warning' });
    expect(MACHINE_REST_BADGE.starting.tone).toBe('warning');
    for (const badge of Object.values(MACHINE_REST_BADGE)) expect(badge.tone).not.toBe('problem');
  });

  it('says an agent on it is asleep in the app’s word for a machine', () => {
    expect(agentRestState('asleep', 'device')).toEqual({
      label: 'Asleep',
      tone: 'idle',
      detail: 'wakes on the next message',
    });
    expect(agentRestState('put-away', 'machine').detail).toBe('start its machine to wake it');
    expect(agentRestState('stopped', 'device').label).toBe('Device stopped');
    expect(agentRestState('waking', 'machine')).toMatchObject({
      label: 'Waking up',
      tone: 'warning',
    });
  });
});

describe('machinePresentation of a box put away', () => {
  it('reads as sleeping, starts with Start, and names no day it is kept until', () => {
    const shown = machinePresentation(
      machine({ ...putAway, backend: 'box', retain_until: '2026-12-31T00:00:00Z' }),
      NOW
    );
    expect(shown.label).toBe('Sleeping');
    expect(shown.actions).toEqual(['start']);
    expect(shown.retainUntil).toBeNull();
  });

  it('keeps a v1 machine put away as retained until its day', () => {
    const shown = machinePresentation(
      machine({ ...putAway, backend: 'vm', retain_until: '2026-12-31T00:00:00Z' }),
      NOW
    );
    expect(shown.label).toBe('Retained');
    expect(shown.actions).toEqual([]);
    expect(shown.retainUntil).toBe('2026-12-31T00:00:00Z');
  });
});
