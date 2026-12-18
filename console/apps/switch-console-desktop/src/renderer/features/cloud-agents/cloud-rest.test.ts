import { describe, expect, it } from 'vitest';
import type { CloudMachine } from '@shared/core/cloud-agents/cloud-agents';
import {
  agentCloudRest,
  cloudRest,
  WAKE_EVERY_MS,
  WAKE_NONE_MS,
  WAKE_RETRY_MS,
  wakeDue,
  wakeEnded,
} from './cloud-rest';

const asleep: CloudMachine = {
  machine_id: '3f1c2b4a-0000-4000-8000-000000000001',
  state: 'stopped',
  desired_state: 'stopped',
  stop_reason: 'idle',
  stopped_by_admin: false,
  sleeping: true,
  revision: 5,
  instance_type: null,
  error: null,
  error_code: null,
  retain_until: null,
  heartbeat_at: '2026-01-01T00:00:00Z',
  disk: null,
  memory: null,
  agents: ['agent-1'],
  controller_id: 'controller-1',
  backend: 'box',
};

const NOW = Date.parse('2026-01-15T00:00:00Z');

describe('agentCloudRest', () => {
  it("never says waking up once the agent's device is connected again", () => {
    const waking = {
      ...asleep,
      state: 'provisioning',
      desired_state: 'running',
      stop_reason: null,
      sleeping: false,
      start: { kind: 'wake', since: null, waiting_for_room: false },
    } as CloudMachine;
    expect(agentCloudRest('offline', waking, NOW)).toBe('waking');
    expect(agentCloudRest(undefined, waking, NOW)).toBe('waking');
    expect(agentCloudRest('online', waking, NOW)).toBeNull();
    expect(agentCloudRest('offline', asleep, NOW)).toBe('asleep');
  });
});

describe('cloudRest', () => {
  it('tells a sleeping machine, one waking up, and one at work apart', () => {
    expect(cloudRest(asleep, NOW)).toBe('asleep');
    const waking = {
      ...asleep,
      desired_state: 'running',
      stop_reason: null,
      sleeping: false,
      start: { kind: 'wake', since: null, waiting_for_room: false },
    };
    expect(cloudRest({ ...waking, state: 'provisioning' } as CloudMachine, NOW)).toBe('waking');
    expect(cloudRest({ ...waking, state: 'ready', start: null } as CloudMachine, NOW)).toBeNull();
  });

  it('does not call a first start, or a box waiting for room, a wake', () => {
    const starting = {
      ...asleep,
      state: 'provisioning',
      desired_state: 'running',
      stop_reason: null,
      sleeping: false,
    };
    const first = { kind: 'first', since: null, waiting_for_room: false };
    const noRoom = { kind: 'wake', since: null, waiting_for_room: true };
    expect(cloudRest({ ...starting, start: first } as CloudMachine, NOW)).toBeNull();
    expect(cloudRest({ ...starting, start: noRoom } as CloudMachine, NOW)).toBeNull();
    // Asked to run again and not yet on its way up, so with no start said: a wake.
    expect(cloudRest({ ...starting, state: 'stopped', start: null } as CloudMachine, NOW)).toBe(
      'waking'
    );
    // A v1 machine takes minutes to boot: never called a wake.
    expect(cloudRest({ ...starting, backend: 'vm' } as CloudMachine, NOW)).toBeNull();
  });

  it('says nothing for a machine its owner stopped, or none', () => {
    const stopped = { ...asleep, stop_reason: 'owner', sleeping: false } as CloudMachine;
    expect(cloudRest(stopped, NOW)).toBeNull();
    expect(cloudRest(undefined, NOW)).toBeNull();
  });
});

describe('wakeDue', () => {
  it('wakes at most once a minute per server and workspace', () => {
    const last = new Map<string, number>();
    expect(wakeDue('a', NOW, last)).toBe(true);
    expect(wakeDue('a', NOW + 1_000, last)).toBe(false);
    expect(wakeDue('b', NOW + 1_000, last)).toBe(true);
    expect(wakeDue('a', NOW + WAKE_EVERY_MS, last)).toBe(true);
  });

  it('tries again sooner after a wake that failed', () => {
    const next = new Map<string, number>();
    expect(wakeDue('a', NOW, next)).toBe(true);
    wakeEnded('a', NOW, 'failed', next);
    expect(wakeDue('a', NOW + WAKE_RETRY_MS - 1, next)).toBe(false);
    expect(wakeDue('a', NOW + WAKE_RETRY_MS, next)).toBe(true);
  });

  it('asks less often where there is no machine to wake', () => {
    const next = new Map<string, number>();
    expect(wakeDue('a', NOW, next)).toBe(true);
    wakeEnded('a', NOW, 'none', next);
    expect(wakeDue('a', NOW + WAKE_EVERY_MS, next)).toBe(false);
    expect(wakeDue('a', NOW + WAKE_NONE_MS, next)).toBe(true);
  });
});
