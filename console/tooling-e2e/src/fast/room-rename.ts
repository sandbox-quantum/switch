import { expect } from 'vitest';
import { OWNER_ONLY, sleep } from '../clients/switch-client.ts';
import { WRITABLE, type FastScenario } from './scenario.ts';

/**
 * A room and its Mattermost channel keep one name:
 *
 * 1. an agent renames its room, and the channel's title changes with it, cut
 *    to the 64 characters Mattermost takes, while the room keeps the whole
 *    name;
 * 2. a person then renames the channel, and the room follows.
 */
export const roomRename: FastScenario = {
  header: {
    id: 'room-rename',
    covers: ['update_room'],
    lane: 'fast',
    environments: WRITABLE,
    owner: 'platform',
    requires: ['mattermost'],
  },
  async run({ fixtures, names, switchClient, mattermost, log }) {
    const mm = mattermost!;
    // Only an agent that takes requests from its owner alone may manage its
    // owner's room (`room_policy`).
    const agent = await fixtures.agent('namer', { ownedByAdmin: true });
    await switchClient.setAddressingPolicy(agent.id, OWNER_ONLY);
    const { room, channel } = await fixtures.mattermostRoom('room', [agent]);
    const title = async (): Promise<string> => (await mm.getChannel(channel.id)).display_name;
    const roomName = async (): Promise<string> => (await switchClient.getRoom(room.id)).name;

    const long = `${names.name('renamed')} ${'by its agent '.repeat(6)}`.trim();
    await switchClient.callOperation(agent, 'update_room', { room_id: room.id, name: long });
    expect(await title()).toBe(long.slice(0, 64).trim());
    // Mattermost reports the new title to Switch, which is not a rename.
    await sleep(3_000);
    expect(await roomName()).toBe(long);
    log('the channel took the name the agent gave the room');

    const byPerson = names.name('by-a-person');
    await mm.renameChannel(channel.id, byPerson);
    for (let attempt = 0; attempt < 30; attempt++) {
      if ((await roomName()) === byPerson) break;
      await sleep(1_000);
    }
    expect(await roomName()).toBe(byPerson);
  },
};
