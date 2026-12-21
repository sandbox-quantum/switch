/**
 * Link again on the messaging apps card: offered exactly where the server
 * says linking the phone again resolves the connection's attention, and to an
 * admin only. On the server's own app it opens the connect dialog; on the
 * workspace's own daemon, a link into the connection itself. Never for the phone's confirmation or a captcha, whose
 * attention a new link would not resolve.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

const listBridges = vi.hoisted(() => vi.fn());
const listMessagingApps = vi.hoisted(() => vi.fn());
const showModal = vi.hoisted(() => vi.fn());
const isAdmin = vi.hoisted(() => ({ value: true }));

vi.mock('@renderer/lib/ipc', () => ({
  rpc: {
    workspaces: {
      listBridges,
      listMyIdentities: () => Promise.resolve([]),
      listMyPendingIdentities: () => Promise.resolve([]),
      listUnconfirmedLinks: () => Promise.resolve([]),
      ownsOwnerAddressedAgent: () => Promise.resolve(false),
      bridgeInstallState: () => Promise.resolve('unknown'),
      listMessagingApps,
      listConnectedChats: () => Promise.resolve([]),
    },
    featureFlags: { get: () => Promise.resolve({ flags: {} }) },
  },
  events: { on: () => () => {}, emit: () => {} },
}));
vi.mock('@renderer/lib/modal/modal-provider', () => ({
  useShowModal: (id: string) => (args: unknown) => showModal(id, args),
}));
vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: { idOnServerInScope: () => 'ws-1', serverIdFor: () => 'srv-1' },
}));
vi.mock('@renderer/features/switch-servers/workspace-admin', () => ({
  mayConnectMessagingApp: () => isAdmin.value,
}));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: { servers: [], statusFor: () => null },
}));
vi.mock('@renderer/features/switch-servers/switch-rooms-store', () => ({
  switchRoomsStore: { refreshRoomState: () => Promise.resolve() },
}));
vi.mock('@renderer/features/switch-servers/bridge-platforms-loader', () => ({
  bridgeTypesQueryKey: (workspaceId: string | null) => ['bridge-types', workspaceId],
  fetchBridgeTypes: () => Promise.resolve([]),
}));

import { MessagingAppsCard } from '@renderer/features/switch-servers/MessagingAppsCard';
import type { RemoteBridge } from '@shared/core/switch-servers/switch-servers';

function signal(
  id: string,
  displayName: string,
  attention: string,
  attentionAction: RemoteBridge['attentionAction']
): RemoteBridge {
  return {
    id,
    type: 'signal',
    displayName,
    status: 'active',
    isDefault: false,
    preconfigured: null,
    homeUrl: null,
    channelCreationSupported: false,
    canCreateChannels: false,
    channelCreationBlocker: null,
    directorySearchSupported: false,
    directorySearchHint: 'Your name or handle',
    attention,
    attentionAction,
    agentBotsOwner: null,
    teamPlacementSupported: false,
    channelIdsRefused: null,
    privateChannels: null,
    privateChannelNeedsLinkedAccount: false,
    publicChannelAddsCreator: false,
    receivesWebhooks: false,
    webhookUrl: null,
    commands: {},
    keepsRoomsOnDelete: false,
  };
}

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(() => {
  listBridges.mockReset();
  listMessagingApps.mockReset().mockResolvedValue({ installable: [], claimable: [], linkable: [] });
  showModal.mockReset();
  isAdmin.value = true;
  listBridges.mockResolvedValue([
    signal('b-lost', 'Team phone', 'Link this Signal account again.', 'link_again'),
    signal('b-confirm', 'Other phone', 'Send 123456 to Note to Self.', null),
  ]);
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

async function render(): Promise<HTMLDivElement> {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () =>
    root!.render(
      <QueryClientProvider client={client}>
        <MessagingAppsCard serverId="srv-1" />
      </QueryClientProvider>
    )
  );
  for (let i = 0; i < 10; i++) await act(async () => await Promise.resolve());
  return container;
}

function linkAgainButtons(el: HTMLElement): HTMLButtonElement[] {
  return [...el.querySelectorAll<HTMLButtonElement>('button')].filter(
    (b) => b.textContent?.trim() === 'Link again'
  );
}

describe('Link again on the messaging apps card', () => {
  it('is offered only where the server says a new link resolves it', async () => {
    const el = await render();
    await vi.waitFor(() => expect(el.textContent).toContain('Send 123456 to Note to Self.'));

    const buttons = linkAgainButtons(el);
    expect(buttons).toHaveLength(1);
    await act(async () => buttons[0]!.click());
    expect(showModal).toHaveBeenCalledWith(
      'connectMessagingAppModal',
      expect.objectContaining({ serverId: 'srv-1', platform: 'signal' })
    );
  });

  it('links a connection on the workspace’s own daemon again into that connection', async () => {
    listBridges.mockResolvedValue([
      signal('b-own', 'Own phone', 'Link the phone to the daemon again.', 'link_again_own_daemon'),
    ]);
    const el = await render();
    await vi.waitFor(() => expect(el.textContent).toContain('Own phone'));

    const buttons = linkAgainButtons(el);
    expect(buttons).toHaveLength(1);
    await act(async () => buttons[0]!.click());
    expect(showModal).toHaveBeenCalledWith(
      'linkAgainModal',
      expect.objectContaining({
        workspaceId: 'ws-1',
        bridgeId: 'b-own',
        bridgeDisplayName: 'Own phone',
        bridgeType: 'signal',
      })
    );
    expect(showModal).not.toHaveBeenCalledWith('connectMessagingAppModal', expect.anything());
  });

  it('stays offered when the server’s own apps could not be read, and says only chats are held back', async () => {
    listBridges.mockResolvedValue([
      { ...signal('b-tg', 'Team Telegram', '', null), type: 'telegram', channelIdsRefused: [] },
      signal('b-own', 'Own phone', 'Link the phone to the daemon again.', 'link_again_own_daemon'),
    ]);
    listMessagingApps.mockRejectedValue(new Error('offers unavailable'));
    const el = await render();

    await vi.waitFor(() =>
      expect(el.textContent).toContain(
        'Could not check whether you can add chats here, so adding one is not offered.'
      )
    );
    expect(el.textContent).not.toContain('linking a phone again');
    expect(linkAgainButtons(el)).toHaveLength(1);
  });

  it('is not offered to someone who is not an admin', async () => {
    isAdmin.value = false;
    const el = await render();
    await vi.waitFor(() => expect(el.textContent).toContain('Team phone'));
    expect(linkAgainButtons(el)).toHaveLength(0);
  });
});
