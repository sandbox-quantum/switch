import { describe, expect, it, vi } from 'vitest';
import { AgentDirectory } from './agent-directory';
import { activityEventsPath, ChatsClient, chatEventsPath, type ChatsRequest } from './chats-client';
import { SessionClient } from './session-client';

function summary(roomId: string, roomKind: string | null) {
  return {
    roomId,
    name: roomId,
    channelType: 'group',
    bridgeType: null,
    channelName: null,
    agents: [],
    canManage: true,
    lastMessage: null,
    roomKind,
  };
}

function client(roomKind: string | null, answer: (path: string, request: ChatsRequest) => unknown) {
  const calls: { path: string; request: ChatsRequest }[] = [];
  const warn = vi.fn();
  const chats = new ChatsClient({
    call: async (path, request) => {
      calls.push({ path, request });
      return new Response(JSON.stringify(answer(path, request)));
    },
    warn,
    roomKind,
  });
  return { chats, calls, warn };
}

describe('ChatsClient room kinds', () => {
  it('asks for its kind of room only', async () => {
    const { chats, calls } = client('design', () => ({ chats: [summary('r1', 'design')] }));
    expect((await chats.listChats()).map((chat) => chat.roomId)).toEqual(['r1']);
    await chats.listArchivedChats();
    expect(calls.map((call) => call.path)).toEqual([
      '/chats?roomKind=design',
      '/chats/archived?roomKind=design',
    ]);
  });

  it('asks for ordinary chats with no kind at all', async () => {
    const { chats, calls } = client(null, () => ({ chats: [summary('r1', null)] }));
    await chats.listChats();
    expect(calls[0].path).toBe('/chats');
  });

  it('refuses a server that answers a kind with ordinary chats', async () => {
    const { chats } = client('design', () => ({ chats: [summary('r1', null)] }));
    await expect(chats.listChats()).rejects.toThrow(/does not keep rooms of a kind apart/);
  });

  it('reads a server older than room kinds as answering ordinary chats', async () => {
    const { chats } = client(null, () => ({
      chats: [{ ...summary('r1', null), roomKind: undefined }],
    }));
    expect((await chats.listChats()).map((chat) => chat.roomId)).toEqual(['r1']);
  });

  it('skips a room of a kind among ordinary chats, with a warning', async () => {
    const { chats, warn } = client(null, () => ({
      chats: [summary('r1', null), summary('r2', 'design')],
    }));
    expect((await chats.listChats()).map((chat) => chat.roomId)).toEqual(['r1']);
    expect(warn).toHaveBeenCalledWith(
      expect.any(String),
      expect.objectContaining({ roomId: 'r2', roomKind: 'design' })
    );
  });

  it('creates rooms of its kind', async () => {
    const { chats, calls } = client('design', () => ({ chat: summary('r1', 'design') }));
    await chats.createChat({
      agentIds: ['a1'],
      name: 'Landing page',
      requestId: 'req-1',
      greeting: null,
      kind: 'group',
      followUps: false,
    });
    expect(calls[0].request.body).toEqual({
      requestId: 'req-1',
      agentId: 'a1',
      name: 'Landing page',
      kind: 'group',
      followUps: false,
      roomKind: 'design',
    });
  });

  it('builds the stream routes for its kind', () => {
    expect(chatEventsPath('', 'design')).toBe('/chats/events?roomKind=design');
    expect(chatEventsPath('r1:4', null)).toBe('/chats/events?after=r1%3A4');
    expect(activityEventsPath('design')).toBe('/chats/activity/events?roomKind=design');
    expect(activityEventsPath(null)).toBe('/chats/activity/events');
  });
});

describe('AgentDirectory', () => {
  const agent = (id: string, name: string) => ({
    id,
    name,
    description: '',
    owner_name: 'Ada',
  });

  it('reads every page of the agent list', async () => {
    const paths: string[] = [];
    const directory = new AgentDirectory({
      call: async (path) => {
        paths.push(path);
        return path === '/agents'
          ? new Response(JSON.stringify([agent('a1', 'alpha')]), {
              headers: { 'X-Next-Cursor': 'c2' },
            })
          : new Response(JSON.stringify([agent('a2', 'designer')]));
      },
      warn: vi.fn(),
    });
    expect((await directory.agentNamed('designer')).id).toBe('a2');
    expect(paths).toEqual(['/agents', '/agents?cursor=c2']);
  });

  it('says so when no agent has the name', async () => {
    const directory = new AgentDirectory({
      call: async () => new Response(JSON.stringify([agent('a1', 'alpha')])),
      warn: vi.fn(),
    });
    await expect(directory.agentNamed('designer')).rejects.toThrow(/No agent called "designer"/);
  });
});

describe('SessionClient', () => {
  it('answers null when nobody is signed in', async () => {
    const unauthorized = new Error('401');
    const sessions = new SessionClient({
      call: async () => {
        throw unauthorized;
      },
      isUnauthorized: (error) => error === unauthorized,
    });
    expect(await sessions.session()).toBeNull();
  });

  it('reads who is signed in and their workspace', async () => {
    const workspace = { id: 't1', slug: 'acme', name: 'Acme', role: 'member' };
    const sessions = new SessionClient({
      call: async () =>
        new Response(
          JSON.stringify({
            user: { id: 'u1', name: 'Ada', email: 'ada@example.com', is_operator: false },
            tenant: workspace,
            tenants: [workspace],
            state: 'ready',
            can_create_workspace: false,
          })
        ),
      isUnauthorized: () => false,
    });
    expect(await sessions.session()).toEqual({
      user: { id: 'u1', name: 'Ada', email: 'ada@example.com' },
      workspace,
      workspaces: [workspace],
      state: 'ready',
    });
  });
});
