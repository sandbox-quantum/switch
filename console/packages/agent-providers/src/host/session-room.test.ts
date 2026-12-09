import { describe, expect, it, vi } from 'vitest';
import { machineCap, SESSION_ALLOWANCE_BYTES, SessionRoom } from './session-room';

const GIB = 1024 * 1024 * 1024;
const quiet = { warn: vi.fn() };

describe('machineCap', () => {
  it('takes the box valve’s formula from the machine’s memory', () => {
    // (16 GiB − 250 MiB − 4 GiB) ÷ 350 MiB
    expect(machineCap(16 * GIB, 'CAP', {}, quiet)).toEqual({
      cap: 34,
      formula: 34,
      setting: null,
      applied: null,
    });
    expect(machineCap(8 * GIB, 'CAP', {}, quiet).cap).toBe(16);
    // Never below one, however little memory there is.
    expect(machineCap(SESSION_ALLOWANCE_BYTES, 'CAP', {}, quiet).cap).toBe(1);
  });

  it('takes the setting instead, higher or lower', () => {
    expect(machineCap(16 * GIB, 'CAP', { CAP: '5' }, quiet)).toEqual({
      cap: 5,
      formula: 34,
      setting: 5,
      applied: 5,
    });
    expect(machineCap(16 * GIB, 'CAP', { CAP: '80' }, quiet).cap).toBe(80);
  });

  it('ignores a setting that is not a positive whole number, and says so', () => {
    const log = { warn: vi.fn() };
    for (const raw of ['0', '-3', '2.5', 'lots'])
      expect(machineCap(16 * GIB, 'CAP', { CAP: raw }, log).cap).toBe(34);
    expect(log.warn).toHaveBeenCalledTimes(4);
    expect(String(log.warn.mock.calls[0]![0])).toContain('CAP');
  });

  it('holds a machine to its memory when the setting is there but mistyped, and to nothing when it is not set', () => {
    // Outside a box the memory's answer is not applied by itself, so `applied`
    // is what a machine is held to: a typo must not read as "no limit".
    expect(machineCap(16 * GIB, 'CAP', { CAP: 'lots' }, quiet).applied).toBe(34);
    expect(machineCap(16 * GIB, 'CAP', { CAP: '0' }, quiet).applied).toBe(34);
    expect(machineCap(16 * GIB, 'CAP', { CAP: '12' }, quiet).applied).toBe(12);
    expect(machineCap(16 * GIB, 'CAP', { CAP: '  ' }, quiet).applied).toBeNull();
    expect(machineCap(16 * GIB, 'CAP', {}, quiet).applied).toBeNull();
  });
});

describe('SessionRoom', () => {
  it('counts the awake sessions of every host and the starts under way against the cap', () => {
    const room = new SessionRoom(3);
    let awakeA = 1;
    const unregister = room.register('a', () => awakeA);
    room.register('b', () => 1);
    expect(room.reserve()).toBe(true);
    // Two awake and one starting: full.
    expect(room.reserve()).toBe(false);
    room.release();
    expect(room.used).toBe(2);
    awakeA = 0;
    expect(room.reserve()).toBe(true);
    expect(room.reserve()).toBe(true);
    expect(room.reserve()).toBe(false);
    room.release();
    room.release();
    // A host that stops no longer counts.
    awakeA = 2;
    unregister();
    expect(room.used).toBe(1);
  });

  it('never gives back more places than it took', () => {
    const room = new SessionRoom(1);
    room.release();
    expect(room.reserve()).toBe(true);
    expect(room.reserve()).toBe(false);
  });

  it('refuses a cap below one', () => {
    expect(() => new SessionRoom(0)).toThrow();
  });
});
