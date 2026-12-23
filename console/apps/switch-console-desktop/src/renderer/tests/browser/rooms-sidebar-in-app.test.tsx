/**
 * In real CSS: the sidebar's Rooms list holds the rooms on no messaging app,
 * and a banner above New Room leads to Settings → Messaging apps for the rest.
 * Saves screenshots under the app's gitignored `build/acceptance/rooms-sidebar/`.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { page } from 'vitest/browser';
import '@renderer/index.css';

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

const navigate = vi.hoisted(() => vi.fn());
const mayConnectMessagingApp = vi.hoisted(() => vi.fn((_workspaceId: string) => true));
const listBridges = vi.hoisted(() => vi.fn());
const ROOMS = vi.hoisted(() =>
  [
    { id: 'planning', name: 'Planning', bridgeType: null },
    { id: 'support', name: 'support-escalations', bridgeType: 'slack' },
    { id: 'launch', name: 'launch-party', bridgeType: 'discord' },
    { id: 'retro', name: 'Retro', bridgeType: null },
  ].map((room) => ({
    ...room,
    bridgeDisplayName: room.bridgeType === null ? null : 'Acme',
    description: '',
    createdAt: '2026-01-01T00:00:00Z',
  }))
);
vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: { workspaces: { listBridges } },
}));
vi.mock('@renderer/lib/stores/app-state', () => ({
  appState: { navigation: { navigate, currentViewId: 'home', viewParamsStore: {} } },
}));
vi.mock('@renderer/features/chats/stores/chats', () => ({
  chatsStore: { unread: () => 0, chat: () => undefined },
  chatTitler: {},
}));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: { activeServerId: 's' },
}));
vi.mock('@renderer/features/switch-servers/workspace-admin', () => ({
  mayConnectMessagingApp,
}));
vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: { idOnServerInScope: (serverId: string | null) => (serverId ? 'ws' : null) },
}));
vi.mock('@renderer/features/switch-servers/use-listed-rooms', () => ({
  useListedRoomsInActiveScope: () => ROOMS,
  useYourRoomsInActiveScope: () => ROOMS,
}));
vi.mock('@renderer/features/managed-agents/managed-agent-list', () => ({
  ManagedAgentList: () => null,
}));
vi.mock('@renderer/features/managed-agents/use-managed-agents', () => ({
  useManagedAgents: () => ({ data: [] }),
}));
vi.mock('@renderer/features/switch-buddy/buddy-pending', () => ({ useBuddyPending: () => false }));
vi.mock('@renderer/features/switch-buddy/use-buddy-start-here', () => ({
  useBuddyStartHere: () => ({ kind: 'none' }),
  pendingBuddyTooltip: () => '',
}));
vi.mock('@renderer/lib/hooks/useFeatureFlags', () => ({
  useFeatureFlags: () => ({ agent_chats: true }),
}));
vi.mock('@renderer/lib/modal/modal-provider', () => ({ useShowModal: () => vi.fn() }));

import { ChatHostProvider } from '@switch-console/chat-ui/host';
import { stubChatHost } from '@switch-console/chat-ui/testing';
import type { ChatsStore } from '@switch-console/switch-client/stores/chats-store';
import { SidebarMainSection } from '@renderer/features/sidebar/main-section';
import { BridgeIcon, hasBridgeIcon } from '@renderer/lib/components/bridge-icon';
import { bridgePlatformLabel } from '@renderer/lib/components/bridge-platform';

const SHOTS = '../../../../build/acceptance/rooms-sidebar';

let container: HTMLDivElement | null = null;
let root: Root | null = null;
let queryClient: QueryClient;

beforeEach(() => {
  mayConnectMessagingApp.mockReset().mockReturnValue(true);
  listBridges.mockReset().mockResolvedValue([]);
});

afterEach(async () => {
  await act(async () => root?.unmount());
  container?.remove();
  container = null;
  root = null;
  localStorage.clear();
  document.documentElement.classList.remove('emdark');
});

async function mountRoomsTab(): Promise<HTMLElement> {
  localStorage.setItem('sidebar.mainTab', 'rooms');
  document.documentElement.classList.add('emdark');
  container = document.createElement('div');
  container.className = 'inline-block w-[260px] bg-background p-2 text-foreground';
  document.body.appendChild(container);
  root = createRoot(container);
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await act(async () =>
    root!.render(
      <QueryClientProvider client={queryClient}>
        <ChatHostProvider
          host={stubChatHost({
            chats: { unread: () => 0 } as unknown as ChatsStore,
            BridgeIcon,
            hasBridgeIcon,
            bridgePlatformLabel,
          })}
        >
          <SidebarMainSection />
        </ChatHostProvider>
      </QueryClientProvider>
    )
  );
  return container;
}

/** Waits for the workspace's messaging apps to be read, and for what they decide to be drawn. */
async function bridgesSettled(status: 'success' | 'error'): Promise<void> {
  await vi.waitFor(() =>
    expect(queryClient.getQueryState(['remote-bridges', 'ws'])?.status).toBe(status)
  );
  await act(() => new Promise((resolve) => setTimeout(resolve, 0)));
}

/** The text of each button in the Rooms list, in order. */
function roomsButtons(el: HTMLElement): string[] {
  return [...el.querySelectorAll('div[aria-label="Rooms"] button')].map(
    (button) => button.textContent?.trim() ?? ''
  );
}

it('lists only the rooms on no messaging app, and counts only those', async () => {
  const el = await mountRoomsTab();
  await page.viewport(400, 400);
  const names = [...el.querySelectorAll('[aria-label="Rooms"] [title] span.truncate')].map(
    (span) => span.textContent
  );
  expect(names.sort()).toEqual(['Planning', 'Retro']);
  expect(el.textContent).not.toContain('support-escalations');
  expect(el.textContent).not.toContain('launch-party');
  expect(el.querySelector('[aria-label="Show rooms on these apps"]')).toBeNull();
  expect(el.querySelector('section span.tabular-nums')?.textContent).toBe('2');
  expect(el.querySelector('section span.tabular-nums')?.getAttribute('title')).toBe(
    'Rooms on no messaging app. Rooms on Slack and other messaging apps are not counted here.'
  );
  await page.screenshot({ path: `${SHOTS}/rooms-in-app-only.png`, element: el });
});

it('leads to Settings → Messaging apps from a banner above New Room', async () => {
  const el = await mountRoomsTab();
  await page.viewport(400, 400);
  const list = page.elementLocator(el.querySelector<HTMLElement>('div[aria-label="Rooms"]')!);
  const banner = list.getByRole('button', { name: 'Connect a messaging app' });
  const buttons = list.getByRole('button').elements();
  expect(buttons.indexOf(banner.element() as HTMLElement)).toBe(0);
  expect(buttons[1].textContent?.trim()).toBe('New Room');
  expect(
    banner.element().querySelectorAll('[aria-hidden] svg, [aria-hidden] img').length
  ).toBeGreaterThanOrEqual(2);
  await page.screenshot({ path: `${SHOTS}/messaging-banner.png`, element: el });
  await banner.click();
  expect(navigate).toHaveBeenCalledWith('settings', { tab: 'messaging-apps' });
});

it('asks an admin to connect an app before the workspace’s apps are read', async () => {
  listBridges.mockReturnValue(new Promise(() => {}));
  const el = await mountRoomsTab();
  expect(roomsButtons(el)[0]).toContain('Connect a messaging app');
});

it('asks a member, who cannot connect an app, to link their account there once one is connected', async () => {
  mayConnectMessagingApp.mockReturnValue(false);
  listBridges.mockResolvedValue([
    { id: 'b-1', type: 'slack', displayName: 'Acme', status: 'active' },
  ]);
  const el = await mountRoomsTab();
  await page.viewport(400, 400);
  const list = page.elementLocator(el.querySelector<HTMLElement>('div[aria-label="Rooms"]')!);
  const banner = list.getByRole('button', { name: 'Use your agents in Slack' });
  await expect.element(banner).toHaveAccessibleDescription('Link your account');
  expect(mayConnectMessagingApp).toHaveBeenCalledWith('ws');
  expect(listBridges).toHaveBeenCalledWith('ws');
  await page.screenshot({ path: `${SHOTS}/messaging-banner-member.png`, element: el });
  await banner.click();
  expect(navigate).toHaveBeenCalledWith('settings', { tab: 'messaging-apps' });
});

it('names for a member the apps connected, whichever they are', async () => {
  mayConnectMessagingApp.mockReturnValue(false);
  listBridges.mockResolvedValue([
    { id: 'b-1', type: 'teams', displayName: 'Acme Teams', status: 'active' },
    { id: 'b-2', type: 'slack', displayName: 'Acme Slack', status: 'error' },
    { id: 'b-3', type: 'telegram', displayName: 'example_bot', status: 'active' },
  ]);
  const el = await mountRoomsTab();
  await page.viewport(400, 400);
  const list = page.elementLocator(el.querySelector<HTMLElement>('div[aria-label="Rooms"]')!);
  await expect
    .element(list.getByRole('button', { name: 'Use your agents in Microsoft Teams or Telegram' }))
    .toHaveAccessibleDescription('Link your account');
  await page.screenshot({
    path: `${SHOTS}/messaging-banner-member-teams-telegram.png`,
    element: el,
  });
});

it('shows a member no banner while no messaging app is connected', async () => {
  mayConnectMessagingApp.mockReturnValue(false);
  const el = await mountRoomsTab();
  await bridgesSettled('success');
  expect(roomsButtons(el)[0]).toBe('New Room');
});

it('shows a member no banner until the workspace’s apps are read', async () => {
  mayConnectMessagingApp.mockReturnValue(false);
  listBridges.mockReturnValue(new Promise(() => {}));
  const el = await mountRoomsTab();
  expect(listBridges).toHaveBeenCalled();
  expect(roomsButtons(el)[0]).toBe('New Room');
});

it('shows a member no banner when the workspace’s apps could not be read', async () => {
  mayConnectMessagingApp.mockReturnValue(false);
  listBridges.mockRejectedValue(new Error('down'));
  const el = await mountRoomsTab();
  await bridgesSettled('error');
  expect(roomsButtons(el)[0]).toBe('New Room');
});
