import type { ChatSummary } from '@switch-console/switch-client/contracts/chats';
import { describe, expect, it, vi } from 'vitest';
import { ChatTitler } from '../stores/chat-titler';

function summary(roomId: string, channelType: ChatSummary['channelType'] = 'direct'): ChatSummary {
  return {
    roomId,
    name: 'Chat with ada',
    channelType,
    bridgeType: null,
    channelName: null,
    agents: [
      {
        id: 'a1',
        name: 'ada',
        displayName: null,
        iconUrl: null,
        provider: null,
        alias: null,
        ownerName: null,
        ownedByViewer: false,
      },
    ],
    canManage: true,
    ownsAgent: false,
    memberUserIds: [],
    memberCount: 0,
    unreadCount: 0,
    lastMessage: null,
  };
}

function setup(title: () => Promise<string>) {
  const chats = new Map<string, ChatSummary>();
  const deps = {
    title: vi.fn(title),
    rename: vi.fn(async () => {}),
    chat: (roomId: string) => chats.get(roomId),
    add: vi.fn((_serverId: string, chat: ChatSummary) => void chats.set(chat.roomId, chat)),
    warn: vi.fn(),
  };
  return { chats, deps, titler: new ChatTitler(deps) };
}

describe('ChatTitler', () => {
  it('names an unnamed direct chat from its first message, once', async () => {
    const { chats, deps, titler } = setup(async () => 'Arm build failure');
    chats.set('r1', summary('r1'));
    titler.created(summary('r1'), false);
    await titler.sent('s1', 'r1', 'why does the arm build fail?');
    await titler.sent('s1', 'r1', 'second message');
    expect(deps.title).toHaveBeenCalledOnce();
    expect(deps.rename).toHaveBeenCalledWith('s1', 'r1', 'Arm build failure');
    expect(chats.get('r1')?.name).toBe('Arm build failure');
  });

  it('names a chat the list does not hold yet, as one asked for from another page', async () => {
    const { chats, deps, titler } = setup(async () => 'Help me create a new agent');
    titler.created(summary('r1'), false);
    await titler.sent('s1', 'r1', 'Help me create a new agent. Name: docs-helper');
    expect(deps.rename).toHaveBeenCalledWith('s1', 'r1', 'Help me create a new agent');
    expect(deps.warn).not.toHaveBeenCalled();
    expect(chats.has('r1')).toBe(false);
  });

  it('puts the new name on the chat when the list loaded it while the title was written', async () => {
    const { chats, deps, titler } = setup(async () => {
      chats.set('r1', summary('r1'));
      return 'Arm build failure';
    });
    titler.created(summary('r1'), false);
    await titler.sent('s1', 'r1', 'why does the arm build fail?');
    expect(deps.rename).toHaveBeenCalledWith('s1', 'r1', 'Arm build failure');
    expect(chats.get('r1')?.name).toBe('Arm build failure');
  });

  it('leaves a named chat, a channel and a chat not created here alone', async () => {
    const { chats, deps, titler } = setup(async () => 'Title');
    for (const id of ['named', 'channel', 'elsewhere']) chats.set(id, summary(id));
    titler.created(summary('named'), true);
    titler.created(summary('channel', 'channel_private'), false);
    for (const id of ['named', 'channel', 'elsewhere']) await titler.sent('s1', id, 'hello');
    expect(deps.title).not.toHaveBeenCalled();
  });

  it('waits for a message with text', async () => {
    const { chats, deps, titler } = setup(async () => 'Title');
    chats.set('r1', summary('r1'));
    titler.created(summary('r1'), false);
    await titler.sent('s1', 'r1', '  ');
    await titler.sent('s1', 'r1', 'hello');
    expect(deps.title).toHaveBeenCalledWith('hello');
  });

  it('keeps a name the user gave while the title was written', async () => {
    const { chats, deps, titler } = setup(async () => {
      chats.set('r1', { ...summary('r1'), name: 'Mine' });
      return 'Generated';
    });
    chats.set('r1', summary('r1'));
    titler.created(summary('r1'), false);
    await titler.sent('s1', 'r1', 'hello');
    expect(deps.rename).not.toHaveBeenCalled();
    expect(chats.get('r1')?.name).toBe('Mine');
  });

  it('warns and keeps the default name when the title fails', async () => {
    const { chats, deps, titler } = setup(async () => {
      throw new Error('claude not found');
    });
    chats.set('r1', summary('r1'));
    titler.created(summary('r1'), false);
    await titler.sent('s1', 'r1', 'hello');
    expect(deps.warn).toHaveBeenCalledOnce();
    expect(deps.rename).not.toHaveBeenCalled();
    expect(chats.get('r1')?.name).toBe('Chat with ada');
  });
});
