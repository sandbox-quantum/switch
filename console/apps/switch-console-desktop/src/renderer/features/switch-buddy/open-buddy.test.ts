import type * as BuddyWelcomeMessage from '@switch-console/chat-ui/model/buddy-welcome-message';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const listChats = vi.hoisted(() => vi.fn());
const createChat = vi.hoisted(() => vi.fn());
const navigate = vi.hoisted(() => vi.fn());
const toast = vi.hoisted(() => vi.fn());
const focusComposerWhenOpened = vi.hoisted(() => vi.fn());
const addChat = vi.hoisted(() => vi.fn());
const titled = vi.hoisted(() => vi.fn());
const skipped = vi.hoisted(() => vi.fn());
const introduceChat = vi.hoisted(() => vi.fn());

vi.mock('@renderer/lib/ipc', () => ({
  rpc: { chats: { list: listChats, create: createChat } },
}));
vi.mock('@renderer/lib/stores/app-state', () => ({ appState: { navigation: { navigate } } }));
vi.mock('@renderer/lib/hooks/use-toast', () => ({ toast }));
vi.mock('@switch-console/chat-ui/components/chat-composer', () => ({
  focusComposerWhenOpened,
}));
vi.mock('@switch-console/chat-ui/components/chat-entrance', () => ({ introduceChat }));
vi.mock('@renderer/features/chats/stores/chats', () => ({
  chatsStore: { add: addChat },
  chatTitler: { created: titled },
}));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: { statusFor: () => ({ user: { name: 'Max Tam' } }) },
}));
vi.mock('./buddy-intro-store', () => ({ buddyIntroStore: { skipped } }));
vi.mock('@switch-console/chat-ui/model/buddy-welcome-message', async (importOriginal) => {
  const actual = await importOriginal<typeof BuddyWelcomeMessage>();
  return {
    ...actual,
    buddyChannelOpener: () => 'opener',
    buddyWelcomeMessage: ({ firstName, agentName }: { firstName: string; agentName: string }) =>
      `welcome ${firstName} from ${agentName}`,
  };
});

const {
  BUDDY_CHAT_NAME,
  buddyRestartedHandoffRequestId,
  continueBuddyInChannel,
  openBuddyAfterOnboarding,
  openBuddyChat,
  resumeBuddyInChannel,
} = await import('./open-buddy');
const { RpcError } = await import('@shared/lib/ipc/rpc-error');

function chatApiError(apiCode: string, status: number) {
  return new RpcError({
    __switchConsoleRpcError: true,
    code: 'ChatApiError',
    message: 'refused',
    data: { apiCode, status },
  });
}

const buddy = { agentId: 'a-1', name: 'switch-buddy-max' };
const slackBridge = { id: 'b-1', type: 'slack' };

function chat(
  roomId: string,
  name: string,
  agentId = 'a-1',
  channelType = 'direct',
  bridgeType: string | null = null
) {
  return { roomId, name, channelType, bridgeType, agents: [{ id: agentId }] };
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe('openBuddyChat', () => {
  it("opens the buddy's Welcome chat when it has one", async () => {
    listChats.mockResolvedValue([chat('r-other', 'Later'), chat('r-welcome', BUDDY_CHAT_NAME)]);

    await openBuddyChat('srv-1', buddy, 'in-place');

    expect(createChat).not.toHaveBeenCalled();
    expect(focusComposerWhenOpened).toHaveBeenCalledWith('r-welcome');
    expect(navigate).toHaveBeenCalledWith('managedAgent', {
      serverId: 'srv-1',
      agentId: 'a-1',
      name: 'switch-buddy-max',
      roomId: 'r-welcome',
    });
  });

  it('else its newest direct chat, never a room or another agent’s chat', async () => {
    listChats.mockResolvedValue([
      chat('r-room', BUDDY_CHAT_NAME, 'a-1', 'channel_public'),
      chat('r-someone', BUDDY_CHAT_NAME, 'a-2'),
      chat('r-slack', BUDDY_CHAT_NAME, 'a-1', 'direct', 'slack'),
      chat('r-newest', 'Ideas'),
      chat('r-older', 'Notes'),
    ]);

    await openBuddyChat('srv-1', buddy, 'in-place');

    expect(createChat).not.toHaveBeenCalled();
    expect(navigate).toHaveBeenCalledWith(
      'managedAgent',
      expect.objectContaining({ roomId: 'r-newest' })
    );
  });

  it('also recognizes a legacy Welcome chat without re-seeding presets', async () => {
    listChats.mockResolvedValue([chat('r-legacy', 'Welcome')]);

    await openBuddyChat('srv-1', buddy, 'in-place');

    expect(createChat).not.toHaveBeenCalled();
    expect(navigate).toHaveBeenCalledWith(
      'managedAgent',
      expect.objectContaining({ roomId: 'r-legacy' })
    );
  });

  it('seeds the four preset chats in reverse order and then creates Welcome! when the buddy has none', async () => {
    listChats.mockResolvedValue([]);
    createChat.mockImplementation((params: { name: string }) =>
      Promise.resolve(chat(`r-${params.name}`, params.name))
    );

    await openBuddyChat('srv-1', buddy, 'in-place');

    expect(createChat.mock.calls.map(([params]) => params.name)).toEqual([
      'Pro-tips!',
      'Set up rooms',
      'Onboarding agents',
      'How to use Switch Buddy',
      BUDDY_CHAT_NAME,
    ]);
    for (const [params] of createChat.mock.calls.slice(0, 4)) {
      expect(params).toMatchObject({
        serverId: 'srv-1',
        agentIds: ['a-1'],
        preset: true,
        requestId: expect.stringMatching(/^buddy-preset:a-1:/),
      });
    }
    expect(createChat).toHaveBeenLastCalledWith({
      serverId: 'srv-1',
      agentIds: ['a-1'],
      name: BUDDY_CHAT_NAME,
      requestId: expect.any(String),
      greeting: 'welcome Max from switch-buddy-max',
    });
    expect(addChat).toHaveBeenCalledTimes(5);
    // Named here, so first messages do not rename Welcome! or any preset chat.
    expect(titled).toHaveBeenCalledTimes(5);
    expect(navigate).toHaveBeenCalledWith(
      'managedAgent',
      expect.objectContaining({ roomId: `r-${BUDDY_CHAT_NAME}` })
    );
  });

  it('still creates and opens Welcome! if seeding a preset chat fails', async () => {
    listChats.mockResolvedValue([]);
    createChat.mockImplementation((params: { name: string; preset?: boolean }) => {
      if (params.preset) return Promise.reject(new Error('transient'));
      return Promise.resolve(chat('r-welcome', params.name));
    });

    await openBuddyChat('srv-1', buddy, 'in-place');

    expect(navigate).toHaveBeenCalledWith(
      'managedAgent',
      expect.objectContaining({ roomId: 'r-welcome' })
    );
  });

  it('makes one set of chats when the chat is opened twice at once', async () => {
    // The setup dialog's success and the buddy page noticing the new buddy
    // both open its chat in the same moment.
    listChats.mockResolvedValue([]);
    createChat.mockImplementation((params: { name: string }) =>
      Promise.resolve(chat(`r-${params.name}`, params.name))
    );

    await Promise.all([
      openBuddyChat('srv-1', buddy, 'in-place'),
      openBuddyChat('srv-1', buddy, 'in-place'),
    ]);

    expect(createChat).toHaveBeenCalledTimes(5);
    expect(navigate).toHaveBeenCalledTimes(2);
    for (const call of navigate.mock.calls)
      expect(call[1]).toMatchObject({ roomId: `r-${BUDDY_CHAT_NAME}` });
  });

  it('looks again for a later open, once the first has finished', async () => {
    listChats.mockResolvedValue([]);
    createChat.mockImplementation((params: { name: string }) =>
      Promise.resolve(chat(`r-${params.name}`, params.name))
    );
    await openBuddyChat('srv-1', buddy, 'in-place');

    listChats.mockResolvedValue([chat('r-new', BUDDY_CHAT_NAME)]);
    await openBuddyChat('srv-1', buddy, 'in-place');

    expect(listChats).toHaveBeenCalledTimes(2);
    expect(createChat).toHaveBeenCalledTimes(5);
  });

  it('slides in the first message only of a chat it makes', async () => {
    listChats.mockResolvedValue([chat('r-welcome', BUDDY_CHAT_NAME)]);
    await openBuddyChat('srv-1', buddy, 'slide-in');
    expect(introduceChat).not.toHaveBeenCalled();

    listChats.mockResolvedValue([]);
    createChat.mockImplementation((params: { name: string }) =>
      Promise.resolve(chat(`r-${params.name}`, params.name))
    );
    await openBuddyChat('srv-1', buddy, 'slide-in');
    expect(introduceChat).toHaveBeenCalledWith(`r-${BUDDY_CHAT_NAME}`, 'agent');
  });

  it("still opens the buddy's page, and says why, when its chat cannot be had", async () => {
    listChats.mockRejectedValue(new Error('Switch is down.'));

    await openBuddyChat('srv-1', buddy, 'in-place');

    expect(toast).toHaveBeenCalledWith(
      expect.objectContaining({ title: 'Could not open the chat with switch-buddy' })
    );
    expect(navigate).toHaveBeenCalledWith('managedAgent', {
      serverId: 'srv-1',
      agentId: 'a-1',
      name: 'switch-buddy-max',
    });
  });
});

describe('openBuddyAfterOnboarding', () => {
  it("ends the first run in the buddy's chat once it exists", async () => {
    listChats.mockResolvedValue([chat('r-welcome', BUDDY_CHAT_NAME)]);

    await openBuddyAfterOnboarding('srv-1', buddy);

    expect(navigate).toHaveBeenCalledWith(
      'managedAgent',
      expect.objectContaining({ roomId: 'r-welcome' })
    );
    expect(skipped).not.toHaveBeenCalled();
  });

  it('brings the welcome of a chat it makes in a paragraph at a time, as the dashboard does', async () => {
    listChats.mockResolvedValue([]);
    createChat.mockImplementation((params: { name: string }) =>
      Promise.resolve(chat(`r-${params.name}`, params.name))
    );

    await openBuddyAfterOnboarding('srv-1', buddy);

    expect(introduceChat).toHaveBeenCalledTimes(1);
    expect(introduceChat).toHaveBeenCalledWith(`r-${BUDDY_CHAT_NAME}`, 'agent-typed');
  });

  it('draws the welcome of a chat it finds at once, rather than saying it again', async () => {
    // Made by the dashboard's getting started, its welcome already there.
    listChats.mockResolvedValue([chat('r-welcome', BUDDY_CHAT_NAME)]);

    await openBuddyAfterOnboarding('srv-1', buddy);

    expect(createChat).not.toHaveBeenCalled();
    expect(introduceChat).not.toHaveBeenCalled();
    expect(navigate).toHaveBeenCalledWith(
      'managedAgent',
      expect.objectContaining({ roomId: 'r-welcome' })
    );
  });

  it('else on its page, keeping its pop-up away for this launch', async () => {
    await openBuddyAfterOnboarding('srv-1', null);

    expect(navigate).toHaveBeenCalledWith('switchBuddy', { serverId: 'srv-1' });
    expect(skipped).toHaveBeenCalledTimes(1);
    expect(listChats).not.toHaveBeenCalled();
  });
});

describe('continueBuddyInChannel', () => {
  it('asks once, under a request id fixed by the agent and the connection', async () => {
    createChat.mockResolvedValue(chat('r-slack', '', 'a-1', 'direct', 'slack'));

    await Promise.all([
      continueBuddyInChannel('srv-1', buddy, slackBridge, 'buddy-handoff:a-1:b-1'),
      continueBuddyInChannel('srv-1', buddy, slackBridge, 'buddy-handoff:a-1:b-1'),
    ]);
    await continueBuddyInChannel('srv-1', buddy, slackBridge, 'buddy-handoff:a-1:b-1');

    expect(createChat).toHaveBeenCalledTimes(2);
    expect(createChat).toHaveBeenCalledWith({
      serverId: 'srv-1',
      agentIds: ['a-1'],
      name: null,
      bridgeId: 'b-1',
      requestId: 'buddy-handoff:a-1:b-1',
      greeting: 'opener',
    });
  });
});

describe('resumeBuddyInChannel', () => {
  const handoff = {
    serverId: 'srv-1',
    agentIds: ['a-1'],
    name: null,
    bridgeId: 'b-1',
    requestId: 'buddy-handoff:a-1:b-1',
    greeting: 'opener',
  };

  it('asks only to resume the hand-off, with the same request', async () => {
    const slackChat = chat('r-slack', '', 'a-1', 'direct', 'slack');
    createChat.mockResolvedValue(slackChat);

    await expect(resumeBuddyInChannel('srv-1', 'a-1', slackBridge, ['U1'])).resolves.toBe(
      slackChat
    );

    expect(createChat).toHaveBeenCalledWith({ ...handoff, resumeOnly: true });
  });

  it('is null when none was started, and throws any other refusal', async () => {
    createChat.mockRejectedValueOnce(chatApiError('NO_SUCH_OPERATION', 404));
    await expect(resumeBuddyInChannel('srv-1', 'a-1', slackBridge, ['U1'])).resolves.toBeNull();

    createChat.mockRejectedValueOnce(chatApiError('REQUEST_REUSED', 409));
    await expect(resumeBuddyInChannel('srv-1', 'a-1', slackBridge, ['U1'])).rejects.toThrow(
      'refused'
    );
  });

  it('after the linked account changed, finds the hand-off started again for the one linked now', async () => {
    const restarted = chat('r-new', '', 'a-1', 'direct', 'slack');
    createChat.mockImplementation(async (params: { requestId: string }) => {
      if (params.requestId === 'buddy-handoff:a-1:b-1')
        throw chatApiError('LINKED_ACCOUNT_CHANGED', 409);
      return restarted;
    });

    await expect(resumeBuddyInChannel('srv-1', 'a-1', slackBridge, ['U2'])).resolves.toBe(
      restarted
    );
    expect(createChat).toHaveBeenLastCalledWith({
      ...handoff,
      requestId: 'buddy-handoff:a-1:b-1:U2',
      resumeOnly: true,
    });
  });

  it('keeps the account-changed refusal when nothing was started again', async () => {
    createChat
      .mockReset()
      .mockRejectedValueOnce(chatApiError('LINKED_ACCOUNT_CHANGED', 409))
      .mockRejectedValueOnce(chatApiError('NO_SUCH_OPERATION', 404));

    await expect(resumeBuddyInChannel('srv-1', 'a-1', slackBridge, ['U2'])).rejects.toMatchObject({
      data: { apiCode: 'LINKED_ACCOUNT_CHANGED' },
    });
  });
});

describe('buddyRestartedHandoffRequestId', () => {
  it('extends the first request id with the account, so it is fixed and never the same', () => {
    expect(buddyRestartedHandoffRequestId('a-1', 'b-1', 'U2')).toBe('buddy-handoff:a-1:b-1:U2');
  });
});
