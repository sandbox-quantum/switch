import { describe, expect, it } from 'vitest';
import { buddyPlacement } from './buddy-placement';

describe('buddyPlacement', () => {
  it('runs on this computer on a server without cloud agents, whatever else it says', () => {
    expect(buddyPlacement({ cloudOffered: false, cloudMachines: [], error: null })).toEqual({
      kind: 'local',
    });
    expect(
      buddyPlacement({ cloudOffered: false, cloudMachines: undefined, error: new Error('x') })
    ).toEqual({ kind: 'local' });
  });

  it('runs on the cloud box where the server lists this person cloud boxes, even none yet', () => {
    expect(buddyPlacement({ cloudOffered: true, cloudMachines: [], error: null })).toEqual({
      kind: 'cloud',
    });
  });

  it('runs on this computer where the server says this workspace has no cloud boxes', () => {
    expect(buddyPlacement({ cloudOffered: true, cloudMachines: null, error: null })).toEqual({
      kind: 'local',
    });
  });

  it('waits for the answer, and says when asking failed rather than guessing', () => {
    expect(buddyPlacement({ cloudOffered: true, cloudMachines: undefined, error: null })).toEqual({
      kind: 'checking',
    });
    const error = new Error('unreachable');
    expect(buddyPlacement({ cloudOffered: true, cloudMachines: undefined, error })).toEqual({
      kind: 'unknown',
      error,
    });
  });
});
