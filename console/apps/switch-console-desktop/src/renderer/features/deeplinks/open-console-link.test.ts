import { beforeEach, describe, expect, it, vi } from 'vitest';

const navigate = vi.hoisted(() => vi.fn());
const showModal = vi.hoisted(() => vi.fn());
const toastError = vi.hoisted(() => vi.fn());
const list = vi.hoisted(() => vi.fn());
const administers = vi.hoisted(() => vi.fn(() => true));
const suggestRule = vi.hoisted(() => vi.fn());
const openServerPage = vi.hoisted(() => vi.fn(async () => {}));
const servesWebGateway = vi.hoisted(() => vi.fn(() => true));
const servers = vi.hoisted(() => ({
  activeServerId: 'srv-1' as string | null,
  servers: [
    { id: 'srv-1', url: 'http://localhost:8000', dashboardUrl: null, managed: true },
    { id: 'srv-2', url: 'https://switch.example.com', dashboardUrl: null, managed: false },
    {
      id: 'srv-3',
      url: 'https://old-api.example.com',
      dashboardUrl: 'https://old.example.com',
      managed: false,
    },
  ],
  setActive: vi.fn(async (id: string) => {
    servers.activeServerId = id;
  }),
}));

vi.mock('sonner', () => ({ toast: { error: toastError } }));
// Methods that need their store, as the real ones do: called detached, they throw.
// `tryNavigate` moves the window as `navigate` does, and answers what the leave
// guard did: `went` false is the person staying where they were.
const navigation = vi.hoisted(() => ({
  went: true,
  navigate(this: unknown, ...args: unknown[]) {
    if (this !== navigation) throw new Error('navigate was called without its store');
    navigate(...args);
  },
  tryNavigate(this: unknown, ...args: unknown[]) {
    if (this !== navigation) throw new Error('tryNavigate was called without its store');
    navigate(...args);
    return Promise.resolve(navigation.went);
  },
}));
vi.mock('@renderer/lib/stores/app-state', () => ({ appState: { navigation } }));
vi.mock('@renderer/lib/modal/modal-provider', () => ({ showModal }));
vi.mock('@renderer/lib/ipc', () => ({ rpc: { managedAgents: { list } } }));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: servers,
}));
vi.mock('@renderer/features/switch-servers/workspace-admin', () => ({
  administersWorkspaceInScope: administers,
}));
vi.mock('@renderer/features/managed-agents/rule-suggestions', () => ({ suggestRule }));
vi.mock('@renderer/features/switch-servers/open-server-page', () => ({ openServerPage }));
vi.mock('@renderer/features/switch-servers/server-gateway', () => ({ servesWebGateway }));
const WORKSPACES = [
  { id: 'ws-1', serverId: 'srv-1', name: 'Home', tenantId: 't-1' as string | null },
  { id: 'ws-2', serverId: 'srv-1', name: 'Sales', tenantId: 't-2' as string | null },
];
const workspaces = vi.hoisted(() => ({
  activeId: 'ws-1' as string | null,
  list: [] as { id: string; serverId: string; name: string; tenantId: string | null }[],
  idOnServerInScope: () => 'ws-1',
  onServerInScope: (serverId: string) =>
    workspaces.list.find((w) => w.serverId === serverId && w.id === workspaces.activeId) ?? null,
  onServer: (serverId: string) => workspaces.list.filter((w) => w.serverId === serverId),
  refresh: vi.fn(async () => {}),
  setActive: vi.fn(async (id: string) => {
    workspaces.activeId = id;
  }),
}));
vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: workspaces,
}));

const { openConsoleLink } = await import('./open-console-link');

beforeEach(() => {
  vi.clearAllMocks();
  navigation.went = true;
  servers.activeServerId = 'srv-1';
  workspaces.activeId = 'ws-1';
  workspaces.list = WORKSPACES.map((w) => ({ ...w }));
});

describe('openConsoleLink', () => {
  it("opens a template's Use form in the workspace the link names", async () => {
    await openConsoleLink(
      'switchdash://open/template/tpl-1?server=http%3A%2F%2Flocalhost%3A8000&workspace=t-2&use=1'
    );
    expect(workspaces.setActive).toHaveBeenCalledWith('ws-2');
    expect(navigate).toHaveBeenCalledWith('templateUse', {
      serverId: 'srv-1',
      templateId: 'tpl-1',
    });
    expect(toastError).not.toHaveBeenCalled();
  });

  it('opens a template page without switching when the link names the workspace on screen', async () => {
    await openConsoleLink('switchdash://open/template/official:switch-expert?workspace=t-1');
    expect(workspaces.setActive).not.toHaveBeenCalled();
    expect(navigate).toHaveBeenCalledWith('templateDetail', {
      serverId: 'srv-1',
      templateId: 'official:switch-expert',
    });
  });

  it('reads the workspaces again when the one named is not matched to the server yet', async () => {
    workspaces.list[1]!.tenantId = null;
    workspaces.refresh.mockImplementationOnce(async () => {
      workspaces.list[1]!.tenantId = 't-2';
    });

    await openConsoleLink('switchdash://open/template/tpl-1?workspace=t-2&use=1');

    expect(workspaces.setActive).toHaveBeenCalledWith('ws-2');
    expect(navigate).toHaveBeenCalledWith('templateUse', {
      serverId: 'srv-1',
      templateId: 'tpl-1',
    });
  });

  it('opens nothing, and says why, when the server it names cannot be switched to', async () => {
    servers.setActive.mockImplementationOnce(async () => {});

    await openConsoleLink(
      'switchdash://open/template/tpl-1?server=https%3A%2F%2Fswitch.example.com&workspace=t-2'
    );

    expect(navigate).not.toHaveBeenCalled();
    expect(toastError).toHaveBeenCalledWith('Could not open that link', {
      description: 'Could not switch to that server.',
    });
  });

  it('says so, and opens nothing, for a workspace the account is not in', async () => {
    await openConsoleLink('switchdash://open/template/tpl-1?workspace=t-9&use=1');
    expect(navigate).not.toHaveBeenCalled();
    expect(toastError).toHaveBeenCalledWith('Could not open that link', {
      description: 'It is for a workspace this Switch Console is not signed in to.',
    });
  });

  it('opens a page on the server on screen', async () => {
    await openConsoleLink('switchdash://open/rooms');
    expect(navigate).toHaveBeenCalledWith('serverRooms', { serverId: 'srv-1' });
  });

  it('opens a room by its link, a room on a messaging app included', async () => {
    await openConsoleLink('switchdash://open/room/slack-room');
    expect(navigate).toHaveBeenCalledWith('room', { roomId: 'slack-room' });
  });

  it('opens the Server page of a server this Console runs', async () => {
    await openConsoleLink('switchdash://open/server');
    expect(navigate).toHaveBeenCalledWith('managedServer', { serverId: 'srv-1' });
    expect(toastError).not.toHaveBeenCalled();
  });

  it('opens the home of a server someone else runs, and says it has no Server page', async () => {
    await openConsoleLink('switchdash://open/server?server=https%3A%2F%2Fswitch.example.com');
    expect(navigate).toHaveBeenCalledWith('server', { serverId: 'srv-2' });
    expect(navigate).not.toHaveBeenCalledWith('managedServer', expect.anything());
    expect(toastError).toHaveBeenCalledWith(
      'This server has no Server page here',
      expect.anything()
    );
  });

  it('opens the Settings tab an Admin link’s section became', async () => {
    await openConsoleLink('switchdash://open/admin?tab=apps');
    expect(navigate).toHaveBeenCalledWith('settings', { tab: 'connector-apps' });
    await openConsoleLink('switchdash://open/admin?tab=switch-trust');
    expect(navigate).toHaveBeenCalledWith('settings', { tab: 'guardrails' });
    expect(toastError).not.toHaveBeenCalled();
  });

  it('opens the admin pages in Settings by their own tabs', async () => {
    await openConsoleLink('switchdash://open/settings?tab=decision-routing');
    expect(navigate).toHaveBeenCalledWith('settings', { tab: 'decision-routing' });
  });

  it('opens the home for someone who does not administer the workspace, and says why', async () => {
    administers.mockReturnValueOnce(false);
    await openConsoleLink('switchdash://open/admin?server=https%3A%2F%2Fswitch.example.com');
    expect(navigate).toHaveBeenCalledWith('server', { serverId: 'srv-2' });
    expect(navigate).not.toHaveBeenCalledWith('settings', expect.anything());
    expect(toastError).toHaveBeenCalledWith(
      'These settings are for workspace admins',
      expect.anything()
    );
  });

  it('opens the Status page for someone who runs the server without administering it', async () => {
    administers.mockReturnValueOnce(false);
    await openConsoleLink('switchdash://open/admin');
    expect(navigate).toHaveBeenCalledWith('managedServer', { serverId: 'srv-1' });
    expect(toastError).not.toHaveBeenCalled();
  });

  it('opens a dialog over the page it belongs to', async () => {
    await openConsoleLink('switchdash://open/messaging-apps/connect');
    expect(navigate).toHaveBeenCalledWith('settings', { tab: 'messaging-apps' });
    expect(showModal).toHaveBeenCalledWith(
      'connectMessagingAppModal',
      expect.objectContaining({ serverId: 'srv-1' })
    );
    await openConsoleLink('switchdash://open/invite');
    expect(showModal).toHaveBeenCalledWith('invitePeopleModal', { workspaceId: 'ws-1' });
  });

  it('sends someone who cannot connect an app to their own accounts in Settings', async () => {
    administers.mockReturnValueOnce(false);
    await openConsoleLink('switchdash://open/messaging-apps/connect');
    expect(navigate).toHaveBeenCalledWith('settings', { tab: 'messaging-apps' });
    expect(showModal).not.toHaveBeenCalledWith('connectMessagingAppModal', expect.anything());
  });

  it('opens an agent on the section its tab names', async () => {
    list.mockResolvedValueOnce([{ agentId: 'a-1', name: 'switch-buddy-ada' }]);
    await openConsoleLink('switchdash://open/agent/a-1?tab=settings');
    expect(navigate).toHaveBeenCalledWith('managedAgent', {
      serverId: 'srv-1',
      agentId: 'a-1',
      name: 'switch-buddy-ada',
      section: 'settings',
    });
  });

  it('opens an agent on its chat for the Chats tab', async () => {
    list.mockResolvedValueOnce([{ agentId: 'a-1', name: 'reviewer' }]);
    await openConsoleLink('switchdash://open/agent/a-1?tab=chats');
    expect(navigate).toHaveBeenCalledWith('managedAgent', {
      serverId: 'srv-1',
      agentId: 'a-1',
      name: 'reviewer',
    });
  });

  it("offers an agent Console doesn't manage on the web dashboard, on the section named", async () => {
    list.mockResolvedValueOnce([]);
    await openConsoleLink('switchdash://open/agent/someone-elses?tab=connections');
    expect(navigate).not.toHaveBeenCalled();
    const [title, options] = toastError.mock.calls[0] as [
      string,
      { action: { label: string; onClick(): void } },
    ];
    expect(title).toBe('That agent has no page in Switch Console');
    expect(options.action.label).toBe('Open on the web dashboard');
    options.action.onClick();
    expect(openServerPage).toHaveBeenCalledWith(
      'srv-1',
      'http://localhost:8000/agents/someone-elses?workspace=t-1&section=connectors'
    );
  });

  it('says there is no page for an agent where the server has no web dashboard', async () => {
    list.mockResolvedValueOnce(null);
    servesWebGateway.mockReturnValueOnce(false);
    await openConsoleLink('switchdash://open/agent/someone-elses');
    expect(navigate).not.toHaveBeenCalled();
    expect(toastError).toHaveBeenCalledWith('Could not open that agent', {
      description: expect.stringMatching(/no web dashboard/),
    });
  });

  it('says the agents could not be read, rather than that the agent is not yours', async () => {
    list.mockRejectedValueOnce(new Error('The server did not answer.'));
    await openConsoleLink('switchdash://open/agent/a-1?tab=settings');
    expect(navigate).not.toHaveBeenCalled();
    expect(toastError).toHaveBeenCalledWith('Could not open that agent', {
      description: expect.stringContaining('The server did not answer.'),
    });
  });

  it("opens an agent's settings with the rule a link suggests waiting there", async () => {
    list.mockResolvedValueOnce([{ agentId: 'a-1', name: 'reviewer' }]);
    await openConsoleLink(
      'switchdash://open/agent-rule/a-1?allow_username=sam&allow_agent=b-2&in_room=r-1'
    );
    expect(suggestRule).toHaveBeenCalledWith(
      'srv-1',
      'a-1',
      {
        users: [],
        usernames: ['sam'],
        agents: ['b-2'],
        rooms: ['r-1'],
        anyone: false,
        roomGroups: [],
      },
      navigation
    );
    expect(navigate).toHaveBeenCalledWith('managedAgent', {
      serverId: 'srv-1',
      agentId: 'a-1',
      name: 'reviewer',
      section: 'settings',
    });
  });

  it('leaves no suggested rule behind when the person stays at the prompt about unsaved changes', async () => {
    list.mockResolvedValueOnce([{ agentId: 'a-1', name: 'reviewer' }]);
    navigation.went = false;
    await openConsoleLink('switchdash://open/agent-rule/a-1?allow_username=sam');
    expect(navigate).toHaveBeenCalledWith('managedAgent', {
      serverId: 'srv-1',
      agentId: 'a-1',
      name: 'reviewer',
      section: 'settings',
    });
    expect(suggestRule).not.toHaveBeenCalled();
  });

  it('offers a suggested rule for an agent Console does not manage on the web dashboard', async () => {
    list.mockResolvedValueOnce([]);
    await openConsoleLink('switchdash://open/agent-rule/a-9?allow_user=u-1&allow_user=u-2');
    expect(suggestRule).not.toHaveBeenCalled();
    const [, options] = toastError.mock.calls[0] as [string, { action: { onClick(): void } }];
    options.action.onClick();
    expect(openServerPage).toHaveBeenCalledWith(
      'srv-1',
      'http://localhost:8000/agents/a-9?workspace=t-1&section=settings&allow_user=u-1&allow_user=u-2'
    );
  });

  it('opens nothing for a suggested rule that names nobody', async () => {
    await openConsoleLink('switchdash://open/agent-rule/a-1?in_room=r-1');
    expect(list).not.toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
    expect(toastError).toHaveBeenCalledWith('Could not open that link', {
      description: 'This link suggests letting nobody talk to the agent.',
    });
  });

  it("opens switch-buddy's own page on the tab the link names", async () => {
    list.mockResolvedValueOnce([
      { agentId: 'a-1', name: 'reviewer' },
      { agentId: 'b-1', name: 'switch-buddy-ada' },
    ]);
    await openConsoleLink('switchdash://open/buddy?tab=connections');
    expect(navigate).toHaveBeenCalledWith('managedAgent', {
      serverId: 'srv-1',
      agentId: 'b-1',
      name: 'switch-buddy-ada',
      section: 'connections',
    });
  });

  it("opens one connector's page on Connectors", async () => {
    await openConsoleLink('switchdash://open/connector/github');
    expect(navigate).toHaveBeenCalledWith('connectors', { serverId: 'srv-1', connector: 'github' });
  });

  it('switches to the server a link names', async () => {
    list.mockResolvedValueOnce([]);
    await openConsoleLink('switchdash://open/buddy?server=https%3A%2F%2Fswitch.example.com%2F');
    expect(servers.setActive).toHaveBeenCalledWith('srv-2');
    expect(navigate).toHaveBeenCalledWith('switchBuddy', { serverId: 'srv-2' });
  });

  it('knows an older server by the separate host its dashboard is on', async () => {
    await openConsoleLink('switchdash://open/rooms?server=https%3A%2F%2Fold.example.com');
    expect(servers.setActive).toHaveBeenCalledWith('srv-3');
    expect(navigate).toHaveBeenCalledWith('serverRooms', { serverId: 'srv-3' });
  });

  it('refuses a server it is not connected to, and a malformed link', async () => {
    await openConsoleLink('switchdash://open/home?server=https%3A%2F%2Felsewhere.test');
    await openConsoleLink('switchdash://open/nowhere');
    expect(navigate).not.toHaveBeenCalled();
    expect(toastError).toHaveBeenCalledTimes(2);
  });

  it('opens settings without a server', async () => {
    servers.activeServerId = null;
    await openConsoleLink('switchdash://open/settings?tab=clis-models');
    expect(navigate).toHaveBeenCalledWith('settings', { tab: 'clis-models' });
  });
});
