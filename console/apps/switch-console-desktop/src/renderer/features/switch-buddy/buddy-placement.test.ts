import { describe, expect, it } from 'vitest';
import { buddyPlacement, buddyWhere, defaultBuddyPlace } from './buddy-placement';

describe('buddyPlacement', () => {
  it('runs on this computer on a server without cloud agents, whatever else it says', () => {
    expect(
      buddyPlacement({ cloudOffered: false, cloudMachines: [], error: null, placedInCloud: false })
    ).toEqual({
      kind: 'local',
    });
    expect(
      buddyPlacement({
        cloudOffered: false,
        cloudMachines: undefined,
        error: new Error('x'),
        placedInCloud: false,
      })
    ).toEqual({ kind: 'local' });
  });

  it('runs on the cloud box where the server lists this person cloud boxes, even none yet', () => {
    expect(
      buddyPlacement({ cloudOffered: true, cloudMachines: [], error: null, placedInCloud: false })
    ).toEqual({
      kind: 'cloud',
    });
  });

  it('runs on this computer where the server says this workspace has no cloud boxes', () => {
    expect(
      buddyPlacement({ cloudOffered: true, cloudMachines: null, error: null, placedInCloud: false })
    ).toEqual({
      kind: 'local',
    });
  });

  it('waits for the answer, and says when asking failed rather than guessing', () => {
    expect(
      buddyPlacement({
        cloudOffered: true,
        cloudMachines: undefined,
        error: null,
        placedInCloud: false,
      })
    ).toEqual({
      kind: 'checking',
    });
    const error = new Error('unreachable');
    expect(
      buddyPlacement({ cloudOffered: true, cloudMachines: undefined, error, placedInCloud: false })
    ).toEqual({
      kind: 'unknown',
      error,
    });
  });

  it('stays on the cloud box once placed there, whatever later answers say', () => {
    for (const later of [null, undefined]) {
      expect(
        buddyPlacement({
          cloudOffered: true,
          cloudMachines: later,
          error: later === undefined ? new Error('unreachable') : null,
          placedInCloud: true,
        })
      ).toEqual({ kind: 'cloud' });
    }
  });
});

describe('defaultBuddyPlace', () => {
  it('starts where a provider is ready: this computer when one is signed in here, else the cloud box', () => {
    expect(defaultBuddyPlace(true)).toBe('local');
    expect(defaultBuddyPlace(false)).toBe('cloud');
    expect(defaultBuddyPlace(null)).toBeNull();
  });
});

describe('buddyWhere', () => {
  const cloud = { kind: 'cloud' } as const;

  it('runs on this computer with no switch where the server offers no cloud box', () => {
    for (const readyHere of [true, false, null])
      expect(buddyWhere({ placement: { kind: 'local' }, chosen: null, readyHere })).toEqual({
        kind: 'local',
        switchable: false,
      });
  });

  it('defaults to the place with a ready provider, with the switch', () => {
    expect(buddyWhere({ placement: cloud, chosen: null, readyHere: true })).toEqual({
      kind: 'local',
      switchable: true,
    });
    expect(buddyWhere({ placement: cloud, chosen: null, readyHere: false })).toEqual({
      kind: 'cloud',
      switchable: true,
    });
  });

  it('waits for this computer before defaulting, and not once the person picked', () => {
    expect(buddyWhere({ placement: cloud, chosen: null, readyHere: null })).toEqual({
      kind: 'checking',
    });
    expect(buddyWhere({ placement: cloud, chosen: 'cloud', readyHere: null })).toEqual({
      kind: 'cloud',
      switchable: true,
    });
  });

  it('goes by what the person picked over the default', () => {
    expect(buddyWhere({ placement: cloud, chosen: 'cloud', readyHere: true })).toEqual({
      kind: 'cloud',
      switchable: true,
    });
    expect(buddyWhere({ placement: cloud, chosen: 'local', readyHere: false })).toEqual({
      kind: 'local',
      switchable: true,
    });
  });

  it('says the cloud box could not be checked only where the buddy would go on it', () => {
    const error = new Error('down');
    const placement = { kind: 'unknown', error } as const;
    expect(buddyWhere({ placement, chosen: null, readyHere: false })).toEqual({
      kind: 'unknown',
      error,
    });
    expect(buddyWhere({ placement, chosen: null, readyHere: true })).toEqual({
      kind: 'local',
      switchable: true,
    });
  });

  it('waits for the server before anything', () => {
    expect(
      buddyWhere({ placement: { kind: 'checking' }, chosen: 'local', readyHere: true })
    ).toEqual({ kind: 'checking' });
  });
});
