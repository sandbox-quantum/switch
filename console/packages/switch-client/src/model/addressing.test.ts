import { describe, expect, it } from 'vitest';
import type { AddressingPolicy } from '../contracts/addressing';
import { admitsPerson, withoutPersonInRoom, withPersonInRoom } from './addressing';

const ownerOnly: AddressingPolicy = {
  rules: [
    {
      rooms: '*',
      room_groups: '*',
      users: [],
      agents: [],
      owner: true,
      owner_agents: true,
      platform: false,
    },
  ],
};
const where = { roomId: 'r1', groupId: null };

describe('addressing', () => {
  it('lets everyone in when open, and only who a rule names otherwise', () => {
    expect(admitsPerson(null, where, { userId: 'maya', agentOwnerId: 'louis' })).toBe(true);
    expect(admitsPerson({ rules: [] }, where, { userId: 'maya', agentOwnerId: 'louis' })).toBe(
      true
    );
    expect(admitsPerson(ownerOnly, where, { userId: 'louis', agentOwnerId: 'louis' })).toBe(true);
    expect(admitsPerson(ownerOnly, where, { userId: 'maya', agentOwnerId: 'louis' })).toBe(false);
  });

  it('adds a person for one room only, once, and takes them out again', () => {
    const widened = withPersonInRoom(ownerOnly, 'r1', 'maya');
    expect(admitsPerson(widened, where, { userId: 'maya', agentOwnerId: 'louis' })).toBe(true);
    expect(
      admitsPerson(
        widened,
        { roomId: 'r2', groupId: null },
        { userId: 'maya', agentOwnerId: 'louis' }
      )
    ).toBe(false);
    expect(withPersonInRoom(widened, 'r1', 'maya')).toBe(widened);
    expect(withoutPersonInRoom(widened, 'r1', 'maya')).toEqual(ownerOnly);
    expect(withoutPersonInRoom(ownerOnly, 'r1', 'maya')).toBe('unchanged');
  });

  it('leaves an open agent open', () => {
    expect(withPersonInRoom(null, 'r1', 'maya')).toBeNull();
  });
});
