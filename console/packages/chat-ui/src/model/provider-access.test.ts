import { describe, expect, it } from 'vitest';
import { type MachineAtRest, providerAccess } from './cloud-machine-state';

const NOW = Date.parse('2026-12-08T12:00:00Z');

function box(extra: Partial<MachineAtRest> = {}): MachineAtRest {
  return {
    state: 'stopped',
    desired_state: 'stopped',
    sleeping: false,
    stopped_by_admin: false,
    error_code: null,
    retain_until: null,
    backend: 'box',
    start: null,
    ...extra,
  };
}

describe('providerAccess', () => {
  it('goes ahead at once on a machine online', () => {
    expect(providerAccess(true, box({ desired_state: 'running', state: 'ready' }), NOW)).toEqual({
      kind: 'online',
    });
    expect(providerAccess(true, undefined, NOW)).toEqual({ kind: 'online' });
  });

  it('asks to start Switch Cloud its owner is stopping, though it is still connected', () => {
    expect(providerAccess(true, box({ state: 'stopping' }), NOW)).toEqual({ kind: 'start' });
  });

  it('offers nothing on a computer that is not connected', () => {
    expect(providerAccess(false, undefined, NOW)).toEqual({ kind: 'offline' });
  });

  it('wakes Switch Cloud asleep, and waits for one already waking', () => {
    expect(providerAccess(false, box({ sleeping: true }), NOW)).toEqual({ kind: 'waking' });
    expect(
      providerAccess(false, box({ desired_state: 'running', state: 'provisioning' }), NOW)
    ).toEqual({ kind: 'waking' });
  });

  it('asks to start Switch Cloud its owner stopped, or one put away', () => {
    expect(providerAccess(false, box(), NOW)).toEqual({ kind: 'start' });
    expect(
      providerAccess(false, box({ desired_state: 'retained', state: 'retained' }), NOW)
    ).toEqual({ kind: 'start' });
  });

  it('says why Switch Cloud held stopped by an administrator, or in error, is out of reach', () => {
    expect(providerAccess(false, box({ stopped_by_admin: true }), NOW)).toMatchObject({
      kind: 'blocked',
      reason: expect.stringContaining('administrator'),
    });
    expect(
      providerAccess(false, box({ state: 'error', desired_state: 'running' }), NOW)
    ).toMatchObject({ kind: 'blocked' });
  });
});
