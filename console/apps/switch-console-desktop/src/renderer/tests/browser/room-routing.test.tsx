import type { RoomRouting } from '@switch-console/switch-client/contracts/room-settings';
/**
 * A room's routing on its settings page, beside `!routing` and writing the
 * same setting: the workspace default (and what it currently comes to) or one
 * of the four modes, One agent with its agent, and the triage agent kept for
 * Auto-route. It shows what the server says. Each state saves a screenshot
 * under the app's gitignored `build/acceptance/room-routing/`.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { page } from 'vitest/browser';

const getRoomDetail = vi.hoisted(() => vi.fn());
const setRoomRouting = vi.hoisted(() => vi.fn());
const setRoomTriageAgent = vi.hoisted(() => vi.fn());

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

vi.mock('@renderer/lib/ipc', () => ({
  events: { on: vi.fn() },
  rpc: {
    workspaces: {
      getRoomDetail,
      setRoomRouting,
      setRoomTriageAgent,
      updateRoom: vi.fn(),
      listAgents: vi.fn(() =>
        Promise.resolve([
          { id: 'agent-deploy', name: 'deploy-bot', iconUrl: null, knownAgentType: null },
          { id: 'agent-triage', name: 'triage-bot', iconUrl: null, knownAgentType: null },
        ])
      ),
    },
    agents: { getAgents: vi.fn(() => Promise.resolve([])) },
  },
}));

vi.mock('@renderer/features/switch-servers/switch-rooms-store', () => ({
  switchRoomsStore: {
    roomWorkspaceId: () => 'ws-1',
    roomServerId: () => 'server-1',
    canDeleteRoom: () => false,
    // As the real store: the server's answer for the room, and nothing
    // without one (these rooms always carry it).
    roomPermissions: (_workspaceId: string, room: { serverPermissions?: unknown }) =>
      room.serverPermissions ?? { canWrite: false, canManage: false, canUnlink: false },
  },
}));

import '@renderer/index.css';
import { RoomConfigurationPanel } from '@renderer/features/switch-rooms/room-configuration-panel';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { ThemeContext } from '@renderer/lib/providers/theme-provider';

const SHOTS = '../../../../build/acceptance/room-routing';

const NO_BACKEND =
  'Auto-route needs a decision service. A workspace admin can set one up in Switch Console → Settings → Message routing.';

const FOLLOWS_DEFAULT: RoomRouting = {
  mode: 'auto_route',
  agent: null,
  source: 'workspace_default',
  fallbackAgent: null,
  autoRouteAvailable: true,
  autoRouteReason: null,
};

/** What the server says the signed-in account may do in the room. */
type Access = { canWrite: boolean; canManage: boolean; viewerIsRoomAdmin?: boolean };

const MANAGER: Access = { canWrite: true, canManage: true };

function room(routing: RoomRouting | undefined, access: Access) {
  return {
    id: 'room-1',
    ownerId: 'user-owner',
    serverPermissions: {
      canWrite: access.canWrite,
      canManage: access.canManage,
      canUnlink: access.canWrite,
    },
    name: 'ops',
    description: '',
    instructions: null,
    bridgeType: null,
    bridgeDisplayName: null,
    externalChannelUrl: null,
    agentIds: ['agent-deploy', 'agent-triage'],
    connectedUserNames: [],
    roomAdmins: [],
    roomAdminCandidates: [],
    viewerIsRoomAdmin: access.viewerIsRoomAdmin ?? false,
    readVisibility: 'public',
    writeVisibility: 'private',
    groupId: null,
    groupName: null,
    ownerName: 'Ada',
    bridgeId: null,
    agentStatuses: {},
    agentRoomSettings: {},
    agentSettingsEditable: [],
    agentSettingsFields: {},
    roles: [],
    joinEventListeners: [],
    externalChannelId: null,
    transportRoomId: null,
    archived: false,
    archivedAt: null,
    createdAt: '2026-10-01T09:00:00+00:00',
    ...(routing ? { routing } : {}),
  };
}

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(async () => {
  await page.viewport(1000, 1400);
  vi.spyOn(workspacesStore, 'serverIdFor').mockReturnValue('server-1');
  getRoomDetail.mockReset();
  setRoomRouting.mockReset();
  setRoomTriageAgent.mockReset();
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

async function render(
  routing: RoomRouting | undefined,
  access: Access = MANAGER
): Promise<HTMLElement> {
  getRoomDetail.mockResolvedValue(room(routing, access));
  container = document.createElement('div');
  container.style.width = '900px';
  document.body.appendChild(container);
  root = createRoot(container);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  await act(async () =>
    root!.render(
      <ThemeContext.Provider
        value={{
          theme: 'emlight',
          effectiveTheme: 'emlight',
          setTheme: () => {},
          toggleTheme: () => {},
        }}
      >
        <QueryClientProvider client={client}>
          <RoomConfigurationPanel roomId="room-1" />
        </QueryClientProvider>
      </ThemeContext.Provider>
    )
  );
  for (let i = 0; i < 5; i++) await act(async () => await Promise.resolve());
  return container;
}

function section(el: HTMLElement): HTMLElement {
  const found = el.querySelector<HTMLElement>('section[aria-label="Routing"]');
  if (!found) throw new Error('no routing section');
  return found;
}

async function shot(el: HTMLElement, name: string): Promise<void> {
  for (const node of el.querySelectorAll<HTMLElement>('*')) node.style.transition = 'none';
  await page.screenshot({ path: `${SHOTS}/${name}.png`, element: section(el) });
}

/** A choice's radio, by the name beside it. */
function radio(el: HTMLElement, name: string): HTMLElement {
  const found = [...section(el).querySelectorAll<HTMLElement>('[role="radio"]')].find(
    (candidate) =>
      document.getElementById(candidate.getAttribute('aria-labelledby') ?? '')?.textContent === name
  );
  if (!found) throw new Error(`no choice ${name}`);
  return found;
}

function checked(el: HTMLElement, name: string): boolean {
  return radio(el, name).getAttribute('aria-checked') === 'true';
}

function held(el: HTMLElement, name: string): boolean {
  return radio(el, name).hasAttribute('data-disabled');
}

function applies(el: HTMLElement): string {
  return section(el).querySelector('[aria-label="Routing that applies"]')?.textContent ?? '';
}

async function pick(el: HTMLElement, picker: string, choice: string) {
  await act(async () => el.querySelector<HTMLElement>(`[aria-label="${picker}"]`)!.click());
  await vi.waitFor(() =>
    expect(document.querySelectorAll('[role="option"]').length).toBeGreaterThan(0)
  );
  const option = [...document.querySelectorAll<HTMLElement>('[role="option"]')].find(
    (candidate) => candidate.textContent?.trim() === choice
  );
  if (!option) throw new Error(`no option ${choice}`);
  await act(async () => option.click());
}

it('shows nothing for a server that predates one routing mode per room', async () => {
  const el = await render(undefined);

  expect(el.textContent).toContain('General');
  expect(el.querySelector('section[aria-label="Routing"]')).toBeNull();
});

it('shows a room following the workspace default, and what it comes to', async () => {
  const el = await render(FOLLOWS_DEFAULT);
  await vi.waitFor(() => expect(section(el)).toBeTruthy());

  expect(applies(el)).toBe('Auto-route. This room follows the workspace default.');
  expect(checked(el, 'Workspace default (currently Auto-route)')).toBe(true);
  // The triage agent stays with Auto-route.
  expect(el.querySelector('[aria-label="Triage agent"]')).not.toBeNull();
  await shot(el, '01-follows-workspace-default-auto-route');
});

it('says when the server’s default applies because the workspace has none', async () => {
  const el = await render({ ...FOLLOWS_DEFAULT, mode: 'follow_ups', source: 'server_default' });
  await vi.waitFor(() => expect(section(el)).toBeTruthy());

  expect(applies(el)).toBe(
    'Follow-ups. This room follows the default this server sets, since the workspace hasn’t chosen one.'
  );
  expect(checked(el, 'Workspace default (currently Follow-ups)')).toBe(true);
  expect(el.querySelector('[aria-label="Triage agent"]')).toBeNull();
  await shot(el, '02-follows-server-default-follow-ups');
});

it('sets each mode of its own, and shows it once the server says so', async () => {
  const el = await render(FOLLOWS_DEFAULT);
  await vi.waitFor(() => expect(section(el)).toBeTruthy());

  for (const [name, mode, file] of [
    ['Auto-route', 'auto_route', '03-own-auto-route'],
    ['Follow-ups', 'follow_ups', '04-own-follow-ups'],
    ['Mentions only', 'mentions_only', '05-own-mentions-only'],
  ] as const) {
    setRoomRouting.mockResolvedValueOnce({ mode, agent: null, source: 'own', fallbackAgent: null });
    await act(async () => radio(el, name).click());
    expect(setRoomRouting).toHaveBeenLastCalledWith({
      workspaceId: 'ws-1',
      roomId: 'room-1',
      change: { mode, agent: null },
    });
    await vi.waitFor(() => expect(checked(el, name)).toBe(true));
    expect(applies(el)).toBe(`${name}. This room’s own choice.`);
    // A room with its own choice can't see the default, so it is named without.
    expect(checked(el, 'Workspace default')).toBe(false);
    await shot(el, file);
  }
});

it('asks for the agent before One agent is saved, and saves it by name', async () => {
  setRoomRouting.mockResolvedValue({
    mode: 'one_agent',
    agent: { id: 'agent-deploy', name: 'deploy-bot' },
    source: 'own',
    fallbackAgent: null,
  });
  const el = await render(FOLLOWS_DEFAULT);
  await vi.waitFor(() => expect(section(el)).toBeTruthy());

  await act(async () => radio(el, 'One agent').click());
  expect(setRoomRouting).not.toHaveBeenCalled();
  expect(section(el).textContent).toContain('Pick the agent. Nothing changes until you do.');
  await shot(el, '06-one-agent-choosing');

  await pick(el, 'Agent for One agent', 'deploy-bot');
  expect(setRoomRouting).toHaveBeenCalledWith({
    workspaceId: 'ws-1',
    roomId: 'room-1',
    change: { mode: 'one_agent', agent: 'deploy-bot' },
  });
  await vi.waitFor(() =>
    expect(applies(el)).toBe('One agent: deploy-bot. This room’s own choice.')
  );
  await shot(el, '07-own-one-agent');
});

it('returns a room to the workspace default', async () => {
  setRoomRouting.mockResolvedValue({
    mode: 'auto_route',
    agent: null,
    source: 'workspace_default',
    fallbackAgent: null,
  });
  const el = await render({ ...FOLLOWS_DEFAULT, mode: 'mentions_only', source: 'own' });
  await vi.waitFor(() => expect(section(el)).toBeTruthy());

  await act(async () => radio(el, 'Workspace default').click());

  expect(setRoomRouting).toHaveBeenCalledWith({
    workspaceId: 'ws-1',
    roomId: 'room-1',
    change: { mode: 'default', agent: null },
  });
  await vi.waitFor(() =>
    expect(checked(el, 'Workspace default (currently Auto-route)')).toBe(true)
  );
});

it('names the triage agent for Auto-route from the room’s agents', async () => {
  setRoomTriageAgent.mockResolvedValue({
    fallbackAgent: { id: 'agent-triage', name: 'triage-bot' },
    autoRouteAvailable: true,
    autoRouteReason: null,
  });
  const el = await render({ ...FOLLOWS_DEFAULT, source: 'own' });
  await vi.waitFor(() => expect(section(el)).toBeTruthy());

  await pick(el, 'Triage agent', 'triage-bot');

  expect(setRoomTriageAgent).toHaveBeenCalledWith({
    workspaceId: 'ws-1',
    roomId: 'room-1',
    agentId: 'agent-triage',
  });
  await vi.waitFor(() =>
    expect(el.querySelector('[aria-label="Triage agent"]')!.textContent).toContain('triage-bot')
  );
  await shot(el, '08-auto-route-with-triage-agent');
});

it('holds Auto-route where it cannot act, with the server’s reason', async () => {
  const el = await render({
    ...FOLLOWS_DEFAULT,
    mode: 'follow_ups',
    autoRouteAvailable: false,
    autoRouteReason: NO_BACKEND,
  });
  await vi.waitFor(() => expect(section(el)).toBeTruthy());

  expect(held(el, 'Auto-route')).toBe(true);
  expect(section(el).textContent).toContain(`Not available here: ${NO_BACKEND}`);
  await shot(el, '09-auto-route-unavailable');
});

it('leaves the choice as it was when the server refuses, with the reason', async () => {
  setRoomRouting.mockRejectedValue(new Error('Not authorized to write this resource'));
  const el = await render(FOLLOWS_DEFAULT);
  await vi.waitFor(() => expect(section(el)).toBeTruthy());

  await act(async () => radio(el, 'Mentions only').click());

  await vi.waitFor(() => expect(section(el).textContent).toContain('Not changed —'));
  expect(section(el).textContent).toContain('Not authorized to write this resource');
  expect(checked(el, 'Workspace default (currently Auto-route)')).toBe(true);
});

it('shows the routing held to someone who may not change it, with who may', async () => {
  const el = await render(FOLLOWS_DEFAULT, { canWrite: false, canManage: false });
  await vi.waitFor(() => expect(section(el)).toBeTruthy());

  expect(held(el, 'Mentions only')).toBe(true);
  expect(section(el).textContent).toContain(
    'Only the room’s owner or a room admin can change this.'
  );
  await shot(el, '10-read-only');
});
