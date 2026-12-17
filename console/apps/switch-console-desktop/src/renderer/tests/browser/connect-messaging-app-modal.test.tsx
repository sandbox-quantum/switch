/**
 * Connecting a messaging app to a workspace.
 *
 * Where the server has its own app for a platform, the dialog leads with
 * installing it — the consent screen opens in the browser and the dialog
 * watches for the connection it creates — and keeps the paste-your-tokens
 * form one click away. Where it has none, the form is all there is.
 *
 * A claim-based app (Telegram) is offered alongside: its link and code are
 * shown here, and a workspace's first chat is watched for like an install.
 *
 * An app linked as a device (Signal) shows a code to scan with the phone,
 * then a code the phone sends back to confirm it, and is counted once it is
 * confirmed.
 *
 * However the dialog was opened — the server page, a Console link buddy
 * posted, onboarding — adding an app ends with offering to link the person's
 * own account on it, or saying how, where the directory cannot be searched.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type * as UseToast from '@renderer/lib/hooks/use-toast';
import type * as ModalProvider from '@renderer/lib/modal/modal-provider';

const listBridgeTypes = vi.hoisted(() => vi.fn());
const listMessagingApps = vi.hoisted(() => vi.fn());
const beginMessagingAppInstall = vi.hoisted(() => vi.fn());
const beginChatClaim = vi.hoisted(() => vi.fn());
const listBridges = vi.hoisted(() => vi.fn());
const messagingAppInstalled = vi.hoisted(() => vi.fn(() => Promise.resolve()));
const createBridge = vi.hoisted(() => vi.fn());
const beginMessagingAppLink = vi.hoisted(() => vi.fn());
const readMessagingAppLink = vi.hoisted(() => vi.fn());
const cancelMessagingAppLink = vi.hoisted(() => vi.fn(() => Promise.resolve()));
const checkSignalDaemon = vi.hoisted(() => vi.fn());
const openExternalUrl = vi.hoisted(() => vi.fn());
const showModal = vi.hoisted(() => vi.fn());
const toast = vi.hoisted(() => vi.fn());

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

vi.mock('@renderer/lib/ipc', () => ({
  rpc: {
    workspaces: {
      listBridgeTypes,
      listMessagingApps,
      beginMessagingAppInstall,
      beginChatClaim,
      listBridges,
      messagingAppInstalled,
      createBridge,
      beginMessagingAppLink,
      readMessagingAppLink,
      cancelMessagingAppLink,
      checkSignalDaemon,
      slackOwnAppSetup: () =>
        Promise.resolve({ createUrl: 'https://api.slack.com/apps?x', manifestJson: null }),
      checkSlackTokens: () => new Promise(() => {}),
    },
  },
  events: { on: () => () => {}, emit: () => {} },
}));
vi.mock('@renderer/lib/open-external', () => ({ openExternalUrl }));
vi.mock('@renderer/lib/modal/modal-provider', async (importOriginal) => ({
  ...(await importOriginal<typeof ModalProvider>()),
  showModal,
}));
vi.mock('@renderer/lib/hooks/use-toast', async (importOriginal) => ({
  ...(await importOriginal<typeof UseToast>()),
  toast,
}));
vi.mock('@renderer/features/switch-servers/switch-rooms-store', () => ({
  switchRoomsStore: { refreshRoomState: () => Promise.resolve() },
}));
vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: { idOnServerInScope: () => 'ws-1' },
}));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: { activeServerId: 'srv-1', servers: [{ id: 'srv-1', name: 'Dev' }] },
}));
vi.mock('@renderer/features/switch-servers/workspace-admin', () => ({
  mayConnectMessagingApp: () => true,
}));

import {
  STARTING_REREAD_GAP_MS,
  STARTING_REREADS,
} from '@switch-console/chat-ui/model/device-link';
import { Dialog } from '@switch-console/chat-ui/primitives/dialog';
import { ConnectMessagingAppModal } from '@renderer/features/switch-servers/ConnectMessagingAppModal';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';

const onSuccess = vi.fn();
const onClose = vi.fn();

function bridge(id: string, type: string) {
  return {
    id,
    type,
    displayName: `${type} ${id}`,
    status: 'active',
    isDefault: false,
    homeUrl: null,
    channelCreationSupported: true,
    channelCreationEnabled: true,
  };
}

let container: HTMLDivElement | null = null;
let root: Root | null = null;
let queryClient: QueryClient | null = null;

beforeEach(() => {
  listBridgeTypes
    .mockReset()
    .mockResolvedValue([
      { key: 'slack', fields: [], channelCreationSupported: true, directorySearchSupported: true },
    ]);
  listMessagingApps.mockReset().mockResolvedValue({ installable: ['slack'], claimable: [] });
  beginMessagingAppInstall.mockReset().mockResolvedValue('https://slack.example/oauth?state=s');
  messagingAppInstalled.mockClear();
  beginChatClaim.mockReset().mockResolvedValue({
    url: 'https://t.me/example_bot?startgroup=abc',
    code: 'abc',
    botHandle: '@example_bot',
  });
  listBridges.mockReset().mockResolvedValue([bridge('b-old', 'slack')]);
  createBridge.mockReset();
  beginMessagingAppLink.mockReset();
  readMessagingAppLink.mockReset();
  cancelMessagingAppLink.mockClear();
  checkSignalDaemon.mockReset();
  openExternalUrl.mockReset().mockResolvedValue(true);
  showModal.mockReset();
  toast.mockReset();
  onSuccess.mockReset();
  onClose.mockReset();
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

async function render(): Promise<HTMLElement> {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  queryClient = client;
  await act(async () =>
    root!.render(
      <QueryClientProvider client={client}>
        <Dialog open onOpenChange={() => {}}>
          <ConnectMessagingAppModal onSuccess={onSuccess} onClose={onClose} onClosed={() => {}} />
        </Dialog>
      </QueryClientProvider>
    )
  );
  await settle();
  return document.body;
}

async function settle(): Promise<void> {
  for (let i = 0; i < 10; i++) await act(async () => await Promise.resolve());
}

function findButton(el: HTMLElement, label: string): HTMLButtonElement | undefined {
  return [...el.querySelectorAll<HTMLButtonElement>('button')].find((b) =>
    b.textContent?.includes(label)
  );
}

function button(el: HTMLElement, label: string): HTMLButtonElement {
  const found = findButton(el, label);
  expect(found, `no ${label} button`).toBeDefined();
  return found!;
}

describe('the connect-messaging-app dialog', () => {
  it('leads with installing the server’s own app, with no token form', async () => {
    const el = await render();

    expect(findButton(el, 'Connect Slack')).toBeDefined();
    expect(el.textContent).not.toContain('Choose a platform');
    expect(el.querySelector('input')).toBeNull();
  });

  it('opens the consent page and hands back the connection it creates', async () => {
    const el = await render();
    listBridges
      .mockResolvedValueOnce([bridge('b-old', 'slack')])
      .mockResolvedValue([bridge('b-old', 'slack'), bridge('b-new', 'slack')]);

    await act(async () => button(el, 'Connect Slack').click());
    await settle();

    expect(beginMessagingAppInstall).toHaveBeenCalledWith({
      workspaceId: 'ws-1',
      platform: 'slack',
    });
    expect(openExternalUrl).toHaveBeenCalledWith(
      'https://slack.example/oauth?state=s',
      'Could not open Slack'
    );
    expect(onSuccess).toHaveBeenCalledWith({
      bridgeId: 'b-new',
      displayName: 'slack b-new',
      directorySearchSupported: true,
    });
    // The install finished in the browser: this is where it is counted.
    expect(messagingAppInstalled).toHaveBeenCalledWith({ workspaceId: 'ws-1', bridgeId: 'b-new' });
  });

  it('keeps waiting while only connections that already existed are listed', async () => {
    const el = await render();

    await act(async () => button(el, 'Connect Slack').click());
    await settle();

    expect(el.textContent).toContain('Waiting for Slack');
    expect(onSuccess).not.toHaveBeenCalled();
    expect(messagingAppInstalled).not.toHaveBeenCalled();
  });

  it('stays put when the browser could not be opened', async () => {
    openExternalUrl.mockResolvedValue(false);
    const el = await render();

    await act(async () => button(el, 'Connect Slack').click());
    await settle();

    expect(el.textContent).not.toContain('Waiting for Slack');
    expect(findButton(el, 'Connect Slack')).toBeDefined();
  });

  it('says so when the install could not be started', async () => {
    beginMessagingAppInstall.mockRejectedValue(new Error('install refused'));
    const el = await render();

    await act(async () => button(el, 'Connect Slack').click());
    await settle();

    expect(el.textContent).toContain('Could not start adding Slack');
    expect(openExternalUrl).not.toHaveBeenCalled();
  });

  it('offers the token form behind "use your own app"', async () => {
    const el = await render();

    await act(async () => button(el, 'Use your own app instead').click());
    await settle();

    expect(el.textContent).toContain('Choose a platform');
    expect(findButton(el, 'Connect Slack')).toBeUndefined();
  });

  it('shows only the token form when the server has no app of its own', async () => {
    listMessagingApps.mockResolvedValue({ installable: [], claimable: [] });
    const el = await render();

    expect(el.textContent).toContain('Choose a platform');
    expect(findButton(el, 'Connect Slack')).toBeUndefined();
  });

  it('falls back to the token form, and says why, when the check fails', async () => {
    listMessagingApps.mockRejectedValue(new Error('boom'));
    const el = await render();

    expect(el.textContent).toContain('Could not check which messaging apps');
    expect(el.textContent).toContain('Choose a platform');
  });
});

describe('connecting a Telegram chat from the dialog', () => {
  function telegram(connected: boolean, canAddChat = true) {
    return {
      installable: [],
      claimable: [{ platform: 'telegram', connected, canAddChat }],
    };
  }

  it('is offered for a claim-based app, with no token form', async () => {
    listMessagingApps.mockResolvedValue(telegram(false));
    const el = await render();

    expect(findButton(el, 'Connect Telegram')).toBeDefined();
    expect(el.textContent).not.toContain('Choose a platform');
  });

  it('is not offered when the server says this user may not add a chat', async () => {
    listMessagingApps.mockResolvedValue(telegram(false, false));
    const el = await render();

    expect(findButton(el, 'Connect Telegram')).toBeUndefined();
    expect(el.textContent).toContain('Choose a platform');
  });

  it('shows the link, bot handle and command, and hands back the first chat’s connection', async () => {
    listMessagingApps.mockResolvedValue(telegram(false));
    const el = await render();
    listBridges
      .mockResolvedValueOnce([bridge('b-old', 'slack')])
      .mockResolvedValue([bridge('b-old', 'slack'), bridge('b-tg', 'telegram')]);

    await act(async () => button(el, 'Connect Telegram').click());
    await settle();

    expect(beginChatClaim).toHaveBeenCalledWith({ workspaceId: 'ws-1', platform: 'telegram' });
    expect(el.textContent).toContain('@example_bot');
    expect(el.textContent).toContain('/connect abc');
    expect(el.textContent).toContain('work once, for ten minutes');
    expect(onSuccess).toHaveBeenCalledWith({
      bridgeId: 'b-tg',
      displayName: 'telegram b-tg',
      directorySearchSupported: true,
    });
  });

  it('leaves only that chat on screen once its link is shown', async () => {
    listMessagingApps.mockResolvedValue({
      installable: ['slack'],
      claimable: [{ platform: 'telegram', connected: true, canAddChat: true }],
    });
    const el = await render();
    expect(findButton(el, 'Connect Slack')).toBeDefined();

    await act(async () => button(el, 'Connect Telegram').click());
    await settle();

    expect(findButton(el, 'Connect Slack')).toBeUndefined();
    expect(findButton(el, 'Use your own app instead')).toBeUndefined();
    expect(el.textContent).toContain('Add to Telegram');
    expect(findButton(el, 'Close')).toBeDefined();
  });

  it('opens the group link in the browser', async () => {
    listMessagingApps.mockResolvedValue(telegram(true));
    const el = await render();

    await act(async () => button(el, 'Connect Telegram').click());
    await settle();
    await act(async () => button(el, 'Add to a Telegram group').click());

    expect(openExternalUrl).toHaveBeenCalledWith(
      'https://t.me/example_bot?startgroup=abc',
      'Could not open Telegram'
    );
  });

  it('does not wait for a connection once the workspace has one', async () => {
    listMessagingApps.mockResolvedValue(telegram(true));
    const el = await render();

    await act(async () => button(el, 'Connect Telegram').click());
    await settle();

    expect(el.textContent).toContain('/connect abc');
    expect(listBridges).not.toHaveBeenCalled();
    expect(onSuccess).not.toHaveBeenCalled();
  });

  it('says so when the claim could not be started', async () => {
    listMessagingApps.mockResolvedValue(telegram(true));
    beginChatClaim.mockRejectedValue(new Error('claim refused'));
    const el = await render();

    await act(async () => button(el, 'Connect Telegram').click());
    await settle();

    expect(el.textContent).toContain('Could not start connecting a Telegram chat');
    expect(findButton(el, 'Connect Telegram')).toBeDefined();
  });
});

describe('linking Signal from the dialog', () => {
  const QR = '<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0h1v1H0z"/></svg>';
  const inMinutes = (minutes: number) => new Date(Date.now() + minutes * 60_000).toISOString();
  const SIGNAL_TYPE = {
    key: 'signal',
    displayName: 'Signal',
    docsSlug: 'signal',
    iconSvg: null,
    fields: [],
    channelCreationSupported: false,
    directorySearchSupported: false,
  };

  function link(overrides: Record<string, unknown>) {
    return {
      id: 'l-1',
      status: 'waiting_for_scan',
      expiresAt: inMinutes(2),
      error: null,
      account: null,
      bridgeId: null,
      confirmation: null,
      ...overrides,
    };
  }

  const linked = (confirmed: boolean) =>
    link({
      status: 'linked',
      account: { number: '+15550100', aci: 'aci-1' },
      bridgeId: 'b-sig',
      confirmation: { code: '482913', confirmed },
    });

  async function until(check: () => void): Promise<void> {
    await vi.waitFor(async () => {
      await settle();
      check();
    });
  }

  beforeEach(() => {
    listBridgeTypes.mockResolvedValue([SIGNAL_TYPE]);
    listMessagingApps.mockResolvedValue({ installable: [], claimable: [], linkable: ['signal'] });
    beginMessagingAppLink.mockResolvedValue({
      kind: 'started',
      link: { id: 'l-1', qrSvg: QR, secondsLeft: 120 },
    });
    readMessagingAppLink.mockResolvedValue(link({}));
  });

  it('is offered, with no token form, and starts only when asked', async () => {
    const el = await render();

    expect(findButton(el, 'Connect Signal')).toBeDefined();
    expect(el.textContent).not.toContain('Choose a platform');
    expect(beginMessagingAppLink).not.toHaveBeenCalled();
  });

  it('shows the code as an image with where to scan it and when it expires', async () => {
    const el = await render();

    await act(async () => button(el, 'Connect Signal').click());
    await until(() => expect(readMessagingAppLink).toHaveBeenCalled());

    expect(beginMessagingAppLink).toHaveBeenCalledWith({
      workspaceId: 'ws-1',
      platform: 'signal',
      target: { kind: 'official' },
    });
    expect(readMessagingAppLink).toHaveBeenCalledWith({
      workspaceId: 'ws-1',
      platform: 'signal',
      linkId: 'l-1',
    });
    const qr = el.querySelector<HTMLImageElement>('img[alt="QR code that links Signal"]');
    expect(qr?.src.startsWith('data:image/svg+xml;base64,')).toBe(true);
    expect(el.querySelector('svg path[d="M0 0h1v1H0z"]')).toBeNull();
    expect(el.textContent).toContain('Settings → Linked devices → Link new device');
    expect(el.textContent).toMatch(/expires in [12]:\d\d/);
    expect(findButton(el, 'Use your own app instead')).toBeUndefined();
    expect(findButton(el, 'Close')).toBeDefined();
  });

  it('cancels a code still waiting for its scan when the dialog closes', async () => {
    const el = await render();
    await act(async () => button(el, 'Connect Signal').click());
    await until(() => expect(readMessagingAppLink).toHaveBeenCalled());

    await act(async () => root!.unmount());
    root = null;

    expect(cancelMessagingAppLink).toHaveBeenCalledWith({
      workspaceId: 'ws-1',
      platform: 'signal',
      linkId: 'l-1',
    });
  });

  it('asks for the confirmation code, counting the install from the scan', async () => {
    readMessagingAppLink.mockResolvedValue(linked(false));
    const el = await render();

    await act(async () => button(el, 'Connect Signal').click());
    await until(() => expect(el.textContent).toContain('482913'));

    expect(el.textContent).toContain('Note to Self');
    expect(el.textContent).toContain('Messages sent before you confirm are not delivered later');
    // The server installed it at the scan; the phone's confirmation unpauses it.
    expect(messagingAppInstalled).toHaveBeenCalledTimes(1);
    expect(messagingAppInstalled).toHaveBeenCalledWith({ workspaceId: 'ws-1', bridgeId: 'b-sig' });
    expect(onSuccess).not.toHaveBeenCalled();
  });

  it('reads the connection list again when closed before the phone confirms', async () => {
    // The connection exists from the scan, and the dialog says it may be
    // closed: the list behind it has to show the new connection and its code.
    readMessagingAppLink.mockResolvedValue(linked(false));
    const el = await render();
    await act(async () => button(el, 'Connect Signal').click());
    await until(() => expect(el.textContent).toContain('You can close this'));
    const invalidate = vi.spyOn(queryClient!, 'invalidateQueries');

    await act(async () => root!.unmount());
    root = null;

    expect(onSuccess).not.toHaveBeenCalled();
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['remote-bridges', 'ws-1'] });
  });

  it('keeps reading the connection list for about a minute when closed while it is starting', async () => {
    // The stall note says the connection shows under Messaging apps once it
    // starts; nothing on screen watches for it after the dialog closes.
    readMessagingAppLink.mockResolvedValue(
      link({ status: 'linked', account: { number: '+15550100', aci: 'aci-1' } })
    );
    const el = await render();
    await act(async () => button(el, 'Connect Signal').click());
    await until(() => expect(el.textContent).toContain('Linked. Starting the connection'));
    const invalidate = vi.spyOn(queryClient!, 'invalidateQueries');
    const reads = () =>
      invalidate.mock.calls.filter(
        ([filters]) =>
          JSON.stringify(filters?.queryKey) === JSON.stringify(['remote-bridges', 'ws-1'])
      ).length;
    vi.useFakeTimers();
    try {
      await act(async () => root!.unmount());
      root = null;
      expect(reads()).toBe(1);

      vi.advanceTimersByTime(STARTING_REREAD_GAP_MS * STARTING_REREADS);
      expect(reads()).toBe(1 + STARTING_REREADS);
      vi.advanceTimersByTime(STARTING_REREAD_GAP_MS * STARTING_REREADS);
      expect(reads()).toBe(1 + STARTING_REREADS);
    } finally {
      vi.useRealTimers();
    }
  });

  it('reads the connection list once when closed with the code on screen', async () => {
    readMessagingAppLink.mockResolvedValue(linked(false));
    const el = await render();
    await act(async () => button(el, 'Connect Signal').click());
    await until(() => expect(el.textContent).toContain('482913'));
    const invalidate = vi.spyOn(queryClient!, 'invalidateQueries');
    vi.useFakeTimers();
    try {
      await act(async () => root!.unmount());
      root = null;

      vi.advanceTimersByTime(STARTING_REREAD_GAP_MS * STARTING_REREADS);
      expect(invalidate).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('counts nothing before the scan', async () => {
    const el = await render();

    await act(async () => button(el, 'Connect Signal').click());
    await until(() => expect(readMessagingAppLink).toHaveBeenCalled());

    expect(messagingAppInstalled).not.toHaveBeenCalled();
  });

  it('counts the install once, and hands back the connection on Done', async () => {
    readMessagingAppLink.mockResolvedValue(linked(true));
    const el = await render();

    await act(async () => button(el, 'Connect Signal').click());
    await until(() => expect(findButton(el, 'Done')).toBeDefined());

    expect(messagingAppInstalled).toHaveBeenCalledTimes(1);
    expect(messagingAppInstalled).toHaveBeenCalledWith({ workspaceId: 'ws-1', bridgeId: 'b-sig' });
    await act(async () => button(el, 'Done').click());
    expect(onSuccess).toHaveBeenCalledWith({
      bridgeId: 'b-sig',
      displayName: '+15550100',
      directorySearchSupported: false,
    });
  });

  it('does not count linking a connection the workspace already has as an install', async () => {
    // Link again on a connection whose account the daemon lost: the server
    // puts the account back into that connection.
    listBridges.mockResolvedValue([bridge('b-sig', 'signal')]);
    readMessagingAppLink.mockResolvedValue(linked(true));
    const el = await render();

    await act(async () => button(el, 'Connect Signal').click());
    await until(() => expect(findButton(el, 'Done')).toBeDefined());

    expect(listBridges).toHaveBeenCalled();
    expect(messagingAppInstalled).not.toHaveBeenCalled();
  });

  it('says another link is under way, in plain words', async () => {
    beginMessagingAppLink.mockResolvedValue({
      kind: 'busy',
      message: 'Another link is under way.',
      retryAfterSeconds: 30,
    });
    const el = await render();

    await act(async () => button(el, 'Connect Signal').click());
    await settle();

    expect(el.textContent).toContain('Another link is under way.');
    expect(el.textContent).toMatch(/You can get a new code in 0:[23]\d\./);
    expect(button(el, 'Connect Signal').disabled).toBe(true);
  });
});

describe('connecting your own Signal daemon', () => {
  const field = (key: string, label: string, secret: boolean, required: boolean) => ({
    key,
    label,
    description: null,
    required,
    secret,
    kind: 'string',
    default: null,
  });

  beforeEach(() => {
    listBridgeTypes.mockResolvedValue([
      {
        key: 'signal',
        displayName: 'Signal',
        docsSlug: 'signal',
        iconSvg: null,
        fields: [
          field('daemon_url', 'Daemon Url', false, true),
          field('daemon_secret', 'Daemon Secret', true, false),
          field('account', 'Account', false, true),
        ],
        channelCreationSupported: false,
        directorySearchSupported: false,
        receivesWebhooks: false,
        publicAddress: null,
      },
    ]);
    listMessagingApps.mockResolvedValue({ installable: [], claimable: [], linkable: [] });
    checkSignalDaemon.mockResolvedValue({
      version: '0.14.11',
      accounts: [{ number: '+15550100', aci: 'aci-1' }],
    });
  });

  async function renderForSignal(): Promise<HTMLElement> {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    await act(async () =>
      root!.render(
        <QueryClientProvider client={client}>
          <Dialog open onOpenChange={() => {}}>
            <ConnectMessagingAppModal
              platform="signal"
              onSuccess={onSuccess}
              onClose={onClose}
              onClosed={() => {}}
            />
          </Dialog>
        </QueryClientProvider>
      )
    );
    await settle();
    return document.body;
  }

  async function type(input: HTMLInputElement, value: string): Promise<void> {
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
      setter.call(input, value);
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
  }

  it('checks the daemon, offers its accounts, and connects the one picked', async () => {
    createBridge.mockResolvedValue({
      kind: 'created',
      bridge: { ...bridge('b-own', 'signal'), receivesWebhooks: false, webhookUrl: null },
    });
    const el = await renderForSignal();

    expect(el.querySelector<HTMLInputElement>('#own-app-daemon_secret')?.type).toBe('password');
    await type(
      el.querySelector<HTMLInputElement>('#own-app-daemon_url')!,
      'https://signal.example.com'
    );
    await type(el.querySelector<HTMLInputElement>('#own-app-daemon_secret')!, 'not-a-real-secret');
    await act(async () => button(el, 'Check').click());
    await settle();

    expect(checkSignalDaemon).toHaveBeenCalledWith({
      workspaceId: 'ws-1',
      daemonUrl: 'https://signal.example.com',
      daemonSecret: 'not-a-real-secret',
    });
    expect(el.textContent).toContain('signal-cli 0.14.11 answered, with one account.');
    const radio = [...el.querySelectorAll<HTMLElement>('[role="radio"]')].find((r) =>
      document
        .getElementById(r.getAttribute('aria-labelledby') ?? '')
        ?.textContent?.includes('+15550100')
    );
    await act(async () => radio!.click());
    await settle();
    await act(async () => button(el, 'Connect').click());
    await settle();

    expect(createBridge).toHaveBeenCalledWith(
      expect.objectContaining({
        workspaceId: 'ws-1',
        bridgeType: 'signal',
        connectionConfig: {
          daemon_url: 'https://signal.example.com',
          daemon_secret: 'not-a-real-secret',
          account: 'aci-1',
        },
      })
    );
  });

  it('asks for the daemon’s details itself on a server that predates the check', async () => {
    checkSignalDaemon.mockResolvedValue(null);
    createBridge.mockResolvedValue({
      kind: 'created',
      bridge: { ...bridge('b-own', 'signal'), receivesWebhooks: false, webhookUrl: null },
    });
    const el = await renderForSignal();
    await type(
      el.querySelector<HTMLInputElement>('#own-app-daemon_url')!,
      'https://signal.example.com'
    );

    await act(async () => button(el, 'Check').click());
    await settle();

    expect(el.textContent).toContain(
      'This server runs an older version that can’t check Signal details, so enter them below.'
    );
    expect(el.querySelector('#own-app-daemon_url')).toBeNull();
    const input = (label: string) => {
      const found = [...el.querySelectorAll('label')].find(
        (l) => l.textContent?.replace('(optional)', '').trim() === label
      );
      return document.getElementById(found?.htmlFor ?? '') as HTMLInputElement;
    };
    expect(input('Daemon address').value).toBe('https://signal.example.com');
    await type(input('Signal account'), '+15550100');
    await act(async () => button(el, 'Connect').click());
    await settle();

    expect(createBridge).toHaveBeenCalledWith(
      expect.objectContaining({
        bridgeType: 'signal',
        connectionConfig: { daemon_url: 'https://signal.example.com', account: '+15550100' },
      })
    );
  });

  it('says in plain words why the daemon did not answer', async () => {
    checkSignalDaemon.mockRejectedValue(new Error('The daemon refused the secret.'));
    const el = await renderForSignal();

    await type(
      el.querySelector<HTMLInputElement>('#own-app-daemon_url')!,
      'https://signal.example.com'
    );
    await act(async () => button(el, 'Check').click());
    await settle();

    expect(checkSignalDaemon).toHaveBeenCalledWith({
      workspaceId: 'ws-1',
      daemonUrl: 'https://signal.example.com',
      daemonSecret: null,
    });
    expect(el.textContent).toContain('The daemon refused the secret.');
    expect(createBridge).not.toHaveBeenCalled();
  });
});

describe('linking your account once an app is added', () => {
  // The Console link buddy posts opens the dialog with nothing but the server
  // and a close callback, so the step has to come from the dialog itself.
  async function renderFromConsoleLink(): Promise<HTMLElement> {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    await act(async () =>
      root!.render(
        <QueryClientProvider client={client}>
          <Dialog open onOpenChange={() => {}}>
            <ConnectMessagingAppModal
              serverId="srv-1"
              onClosed={() => {}}
              onSuccess={() => {}}
              onClose={() => {}}
            />
          </Dialog>
        </QueryClientProvider>
      )
    );
    await settle();
    return document.body;
  }

  it('offers to link your Slack account after adding Slack', async () => {
    const el = await renderFromConsoleLink();
    listBridges
      .mockResolvedValueOnce([bridge('b-old', 'slack')])
      .mockResolvedValue([bridge('b-old', 'slack'), bridge('b-new', 'slack')]);

    await act(async () => button(el, 'Connect Slack').click());
    await settle();

    expect(showModal).toHaveBeenCalledWith('claimIdentityModal', {
      workspaceId: 'ws-1',
      bridgeId: 'b-new',
      offerBuddy: true,
    });
    expect(toast).not.toHaveBeenCalled();
  });

  it('says which tokens are still needed, though Slack asks for them in its steps', async () => {
    listMessagingApps.mockResolvedValue({ installable: [], claimable: [] });
    const token = (key: string, label: string) => ({
      key,
      label,
      description: null,
      required: true,
      secret: true,
      kind: 'string',
      default: null,
    });
    listBridgeTypes.mockResolvedValue([
      {
        key: 'slack',
        fields: [token('bot_token', 'Bot token'), token('app_token', 'App-level token')],
        channelCreationSupported: true,
        directorySearchSupported: true,
      },
    ]);
    const el = await renderFromConsoleLink();

    await act(async () => {
      el.querySelector<HTMLElement>('[role="combobox"]')!.click();
    });
    await settle();
    const option = [...document.querySelectorAll<HTMLElement>('[role="option"]')].find((o) =>
      o.textContent?.includes('Slack')
    );
    await act(async () => option!.click());
    await settle();

    expect(el.textContent).toContain('Bot token, App-level token are required to connect.');
  });

  it('offers it after connecting your own app with tokens too', async () => {
    listMessagingApps.mockResolvedValue({ installable: [], claimable: [] });
    createBridge.mockResolvedValue({
      kind: 'created',
      bridge: { ...bridge('b-own', 'slack'), receivesWebhooks: false, webhookUrl: null },
    });
    const el = await renderFromConsoleLink();

    await act(async () => {
      const trigger = el.querySelector<HTMLElement>('[role="combobox"]');
      trigger!.click();
    });
    await settle();
    const option = [...document.querySelectorAll<HTMLElement>('[role="option"]')].find((o) =>
      o.textContent?.includes('Slack')
    );
    await act(async () => option!.click());
    await settle();
    const name = el.querySelector<HTMLInputElement>('input[placeholder^="e.g."]')!;
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
      setter.call(name, 'Our Slack');
      name.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => button(el, 'Connect').click());
    await settle();

    expect(showModal).toHaveBeenCalledWith('claimIdentityModal', {
      workspaceId: 'ws-1',
      bridgeId: 'b-own',
      offerBuddy: true,
    });
  });

  it('neither searches nor toasts after connecting Telegram, which has no directory', async () => {
    listBridgeTypes.mockResolvedValue([
      { key: 'slack', fields: [], channelCreationSupported: true, directorySearchSupported: true },
      {
        key: 'telegram',
        fields: [],
        channelCreationSupported: false,
        directorySearchSupported: false,
      },
    ]);
    listMessagingApps.mockResolvedValue({
      installable: [],
      claimable: [{ platform: 'telegram', connected: false, canAddChat: true }],
    });
    const el = await renderFromConsoleLink();
    listBridges
      .mockResolvedValueOnce([bridge('b-old', 'slack')])
      .mockResolvedValue([bridge('b-old', 'slack'), bridge('b-tg', 'telegram')]);

    await act(async () => button(el, 'Connect Telegram').click());
    await settle();

    expect(showModal).not.toHaveBeenCalledWith('claimIdentityModal', expect.anything());
    // Said where it stays put (the app's row, the buddy's checklist), not in a
    // toast that vanishes.
    expect(toast).not.toHaveBeenCalled();
  });
});

describe('the connect form for a platform with no guided setup', () => {
  const field = (key: string, label: string, secret = false) => ({
    key,
    label,
    description: null,
    required: true,
    secret,
    kind: 'string',
    default: null,
  });
  const TYPES = [
    {
      key: 'discord',
      fields: [field('bot_token', 'Bot Token', true), field('guild_id', 'Guild Id')],
      channelCreationSupported: true,
      directorySearchSupported: true,
      receivesWebhooks: false,
      publicAddress: null,
    },
    {
      key: 'telegram',
      fields: [field('bot_token', 'Bot Token', true), field('bot_username', 'Bot Username')],
      channelCreationSupported: false,
      directorySearchSupported: false,
      receivesWebhooks: false,
      publicAddress: null,
    },
    {
      key: 'teams',
      fields: [
        field('app_id', 'App Id'),
        field('app_password', 'App Password', true),
        field('tenant_id', 'Tenant Id'),
        field('team_id', 'Team Id'),
        field('public_base_url', 'Public Base Url'),
      ],
      channelCreationSupported: true,
      directorySearchSupported: true,
      receivesWebhooks: false,
      publicAddress: null,
    },
    {
      key: 'whatsapp',
      displayName: 'WhatsApp',
      fields: [field('access_token', 'Access Token', true)],
      channelCreationSupported: false,
      directorySearchSupported: false,
      receivesWebhooks: true,
      publicAddress: null,
    },
  ];
  const servers = switchServersStore.servers as unknown as Array<Record<string, unknown>>;
  const dev = { ...servers[0] };

  beforeEach(() => {
    listBridgeTypes.mockResolvedValue(TYPES);
    listMessagingApps.mockResolvedValue({ installable: [], claimable: [] });
    servers[0] = { ...dev };
  });

  async function renderFor(platform: string): Promise<HTMLElement> {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    await act(async () =>
      root!.render(
        <QueryClientProvider client={client}>
          <Dialog open onOpenChange={() => {}}>
            <ConnectMessagingAppModal
              platform={platform}
              onSuccess={onSuccess}
              onClose={onClose}
              onClosed={() => {}}
            />
          </Dialog>
        </QueryClientProvider>
      )
    );
    await settle();
    return document.body;
  }

  /** Each text input with the words its label gives it, as a screen reader announces it. */
  function labelledInputs(el: HTMLElement): string[] {
    return typedInputs(el).map((input) => input.labels?.[0]?.textContent?.trim() ?? '(no label)');
  }

  /** The fields a person types into: not the platform picker's hidden value. */
  function typedInputs(el: HTMLElement): HTMLInputElement[] {
    return [...el.querySelectorAll<HTMLInputElement>('input')].filter(
      (input) => input.getAttribute('aria-hidden') !== 'true' && input.tabIndex !== -1
    );
  }

  it('labels every Discord field in plain words, tied to its input', async () => {
    const el = await renderFor('discord');

    expect(labelledInputs(el)).toEqual(['Name', 'Bot token', 'Server ID']);
    expect(el.textContent).not.toContain('Guild Id');
  });

  it('labels the Telegram fields, and says to link before inviting, with Group Privacy off', async () => {
    const el = await renderFor('telegram');

    expect(labelledInputs(el)).toEqual(['Name', 'Bot token', 'Bot username']);
    const note = el.querySelector('[role="note"]')!.textContent ?? '';
    expect(note).toContain('turn off its Group Privacy');
    expect(note).toContain('/setprivacy');
    expect(note).toContain('Remove it and add it back, or make it an admin');
    expect(note.indexOf('link your Telegram account first')).toBeLessThan(
      note.indexOf('/invite_agent')
    );
  });

  it('says Teams needs a public HTTPS address on a server running on this computer', async () => {
    servers[0] = { ...dev, url: 'http://127.0.0.1:8123', managed: true, managementKind: 'local' };
    const el = await renderFor('teams');

    const note = el.querySelector('[role="note"]');
    expect(note?.textContent).toContain(
      'needs a public HTTPS address that Microsoft Teams can reach'
    );
    expect(findButton(el, 'Microsoft Teams setup guide')).toBeDefined();
    // Before the first thing it asks for.
    expect(
      note!.compareDocumentPosition(typedInputs(el)[0]!) & Node.DOCUMENT_POSITION_FOLLOWING
    ).toBeTruthy();
    expect(labelledInputs(el)).toEqual([
      'Name',
      'App ID',
      'App password (client secret)',
      'Directory (tenant) ID',
      'Team ID',
      'Public HTTPS address',
    ]);
  });

  it('says the same of any platform that receives webhooks, naming it', async () => {
    servers[0] = { ...dev, url: 'http://127.0.0.1:8123', managed: true, managementKind: 'local' };
    const el = await renderFor('whatsapp');

    const note = el.querySelector('[role="note"]');
    expect(note?.textContent).toContain('WhatsApp sends every message to');
    expect(note?.textContent).toContain('needs a public HTTPS address that WhatsApp can reach');
    expect(findButton(el, 'WhatsApp setup guide')).toBeDefined();
  });

  it('goes by the server where it says whether it has a public address', async () => {
    servers[0] = { ...dev, url: 'http://127.0.0.1:8123', managed: true, managementKind: 'local' };
    listBridgeTypes.mockResolvedValue(
      TYPES.map((t) => (t.key === 'whatsapp' ? { ...t, publicAddress: true } : t))
    );
    const el = await renderFor('whatsapp');

    expect(el.textContent).not.toContain('needs a public HTTPS address');
  });

  it('says to set the address where the server has none, wherever it runs', async () => {
    servers[0] = {
      ...dev,
      url: 'https://switch.example.com',
      managed: false,
      managementKind: null,
    };
    listBridgeTypes.mockResolvedValue(
      TYPES.map((t) => (t.key === 'whatsapp' ? { ...t, publicAddress: false } : t))
    );
    const el = await renderFor('whatsapp');

    const note = el.querySelector('[role="note"]');
    expect(note?.textContent).toContain('needs a public HTTPS address that WhatsApp can reach');
    expect(note?.textContent).toContain('This server has none configured');
    expect(note?.textContent).toContain('Set MESSAGING_PUBLIC_URL on the server first');
  });

  it('says nothing of the kind for a server at a public address', async () => {
    servers[0] = {
      ...dev,
      url: 'https://switch.example.com',
      managed: false,
      managementKind: null,
    };
    const el = await renderFor('teams');

    expect(el.textContent).not.toContain('needs a public HTTPS address');
  });

  it('brings the server’s refusal into view, at the end of a form that scrolls', async () => {
    createBridge.mockResolvedValue({
      kind: 'invalid',
      message: 'the bot token was not accepted',
    });
    const scrolled = vi.spyOn(Element.prototype, 'scrollIntoView');
    const el = await renderFor('discord');

    for (const input of typedInputs(el).slice(1)) {
      await act(async () => {
        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
        setter.call(input, 'typed');
        input.dispatchEvent(new Event('input', { bubbles: true }));
      });
    }
    scrolled.mockClear();
    await act(async () => button(el, 'Connect').click());
    await settle();

    const refusal = el.querySelector('[role="alert"]');
    expect(refusal?.textContent).toBe(
      'The server rejected these details: the bot token was not accepted'
    );
    // Pressing Connect must not look like it did nothing.
    expect(scrolled.mock.contexts).toContain(refusal);
    scrolled.mockRestore();
  });

  it('names the connection after the platform and focuses its first credential', async () => {
    const token = (key: string, label: string) => ({
      key,
      label,
      description: null,
      required: true,
      secret: true,
      kind: 'string',
      default: null,
    });
    listMessagingApps.mockResolvedValue({ installable: [], claimable: [] });
    listBridgeTypes.mockResolvedValue([
      {
        key: 'discord',
        fields: [token('bot_token', 'Bot Token'), token('guild_id', 'Guild Id')],
        channelCreationSupported: true,
        directorySearchSupported: false,
      },
      {
        key: 'telegram',
        fields: [token('bot_token', 'Bot Token')],
        channelCreationSupported: true,
        directorySearchSupported: false,
      },
    ]);
    const el = await render();

    await act(async () => {
      el.querySelector<HTMLElement>('[role="combobox"]')!.click();
    });
    await settle();
    const discordOption = [...document.querySelectorAll<HTMLElement>('[role="option"]')].find((o) =>
      o.textContent?.includes('Discord')
    );
    await act(async () => discordOption!.click());
    await settle();

    const name = el.querySelector<HTMLInputElement>('input[placeholder^="e.g."]')!;
    expect(name.value).toBe('Discord');
    const firstPasswordInput = el.querySelector<HTMLInputElement>('input[type="password"]');
    expect(document.activeElement).toBe(firstPasswordInput);

    await act(async () => {
      el.querySelector<HTMLElement>('[role="combobox"]')!.click();
    });
    await settle();
    const telegramOption = [...document.querySelectorAll<HTMLElement>('[role="option"]')].find(
      (o) => o.textContent?.includes('Telegram')
    );
    await act(async () => telegramOption!.click());
    await settle();

    expect(name.value).toBe('Telegram');
    const telegramPasswordInput = el.querySelector<HTMLInputElement>('input[type="password"]');
    expect(document.activeElement).toBe(telegramPasswordInput);

    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
      setter.call(name, 'My bot');
      name.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => {
      el.querySelector<HTMLElement>('[role="combobox"]')!.click();
    });
    await settle();
    const discordOption2 = [...document.querySelectorAll<HTMLElement>('[role="option"]')].find(
      (o) => o.textContent?.includes('Discord')
    );
    await act(async () => discordOption2!.click());
    await settle();

    expect(name.value).toBe('My bot');
  });
});
