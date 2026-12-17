import { expect } from 'vitest';
import { SwitchHttpError, errorDetail } from '../clients/switch-client.ts';
import type { FastScenario } from './scenario.ts';

async function statusOf(call: () => Promise<unknown>): Promise<[number, string]> {
  try {
    await call();
  } catch (error) {
    if (error instanceof SwitchHttpError) return [error.status, errorDetail(error.body)];
    throw error;
  }
  return [200, ''];
}

/**
 * Chat read authority follows membership and workspace role through the live
 * gateway routes: a workspace member cannot list or read a chat before joining,
 * can list and read its messages while a member, loses read access as soon as
 * they are removed from the chat, regains it when re-added, and loses it again
 * once removed from the workspace.
 *
 * @property chats.membership-is-read-authority
 */
export const chatMembershipReadAuthority: FastScenario = {
  header: {
    id: 'chat-membership-read-authority',
    covers: [
      'POST /gateway/chats',
      'GET /gateway/chats',
      'GET /gateway/chats/{room_id}/messages',
      'POST /gateway/chats/{room_id}/members',
      'DELETE /gateway/chats/{room_id}/members/{member_user_id}',
    ],
    lane: 'fast',
    environments: ['ephemeral'],
    owner: 'platform',
    requires: [],
  },
  async run({ fixtures, names, switchClient }) {
    const workspace = await switchClient.tenantId();
    const agent = await fixtures.agent('chat-auth');
    const roomId = await switchClient.createDirectChat(agent.id);
    fixtures.defer(`the chat room ${roomId}`, async () => {
      const [code, detail] = await statusOf(() => switchClient.deleteRoom(roomId));
      if (code !== 200 && code !== 404) throw new Error(`${code}: ${detail}`);
    });

    const marker = names.marker('chat-secret');
    await switchClient.sendChatMessage(roomId, marker);

    const peer = await fixtures.account('peer');
    const peerUserId = await peer.client.userId();

    // 1. Before joining the chat, peer cannot see or read it.
    expect(
      (await peer.client.listChats()).some((chat) => chat.roomId === roomId),
      'non-member should not list the chat'
    ).toBe(false);
    const [beforeStatus] = await statusOf(() => peer.client.chatMessages(roomId));
    expect([403, 404], 'non-member reading chat messages').toContain(beforeStatus);

    // 2. After being added to the chat, peer lists and reads the chat.
    await switchClient.addChatMember(roomId, peerUserId);
    expect(
      (await peer.client.listChats()).some((chat) => chat.roomId === roomId),
      'member should list the chat'
    ).toBe(true);
    const whileMember = await peer.client.chatMessages(roomId);
    expect(
      whileMember.some((msg) => (msg.body ?? '').includes(marker)),
      'member should read the chat message'
    ).toBe(true);

    // 3. After being removed from the chat, peer can no longer list or read it.
    await switchClient.removeChatMember(roomId, peerUserId);
    expect(
      (await peer.client.listChats()).some((chat) => chat.roomId === roomId),
      'removed member should not list the chat'
    ).toBe(false);
    const [afterRemoveStatus] = await statusOf(() => peer.client.chatMessages(roomId));
    expect([403, 404], 'removed member reading chat messages').toContain(afterRemoveStatus);

    // 4. Re-add peer to the chat, then remove them from the workspace: losing
    //    the workspace role also revokes read authority.
    await switchClient.addChatMember(roomId, peerUserId);
    expect(
      (await peer.client.chatMessages(roomId)).some((msg) => (msg.body ?? '').includes(marker)),
      're-added member should read the chat again'
    ).toBe(true);

    await switchClient.removeWorkspaceMember(workspace, peerUserId);
    const [afterWorkspaceRemoval] = await statusOf(() => peer.client.chatMessages(roomId));
    expect(
      [401, 403, 404],
      'former workspace member reading chat messages'
    ).toContain(afterWorkspaceRemoval);
  },
};
