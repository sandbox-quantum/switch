/**
 * Link again on a connection to the workspace's own daemon: a code for that
 * connection, asked for by its id alone, and a "linked again" ending once the
 * server has put the connection back on its account — no confirmation step,
 * and no daemon address or secret anywhere in the dialog.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const beginMessagingAppLink = vi.hoisted(() => vi.fn());
const readMessagingAppLink = vi.hoisted(() => vi.fn());
const cancelMessagingAppLink = vi.hoisted(() => vi.fn(() => Promise.resolve()));

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

vi.mock('@renderer/lib/ipc', () => ({
  rpc: {
    workspaces: { beginMessagingAppLink, readMessagingAppLink, cancelMessagingAppLink },
  },
  events: { on: () => () => {}, emit: () => {} },
}));

import {
  STARTING_REREAD_GAP_MS,
  STARTING_REREADS,
} from '@switch-console/chat-ui/model/device-link';
import { Dialog } from '@switch-console/chat-ui/primitives/dialog';
import { LinkAgainModal } from '@renderer/features/switch-servers/LinkAgainModal';

const QR = '<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0h1v1H0z"/></svg>';
const onSuccess = vi.fn();
const onClose = vi.fn();

let container: HTMLDivElement | null = null;
let root: Root | null = null;
let queryClient: QueryClient | null = null;

beforeEach(() => {
  onSuccess.mockReset();
  onClose.mockReset();
  beginMessagingAppLink.mockReset().mockResolvedValue({
    kind: 'started',
    link: { id: 'l-1', qrSvg: QR, secondsLeft: 90 },
  });
  readMessagingAppLink.mockReset().mockResolvedValue({
    id: 'l-1',
    status: 'linked',
    expiresAt: new Date(Date.now() + 90_000).toISOString(),
    error: null,
    account: { number: '+15550199', aci: 'aci-1' },
    bridgeId: 'b-own',
    confirmation: null,
  });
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
          <LinkAgainModal
            workspaceId="ws-1"
            bridgeId="b-own"
            bridgeDisplayName="Team Signal"
            bridgeType="signal"
            onSuccess={onSuccess}
            onClose={onClose}
          />
        </Dialog>
      </QueryClientProvider>
    )
  );
  return document.body;
}

function button(el: HTMLElement, label: string): HTMLButtonElement {
  const found = [...el.querySelectorAll<HTMLButtonElement>('button')].find(
    (b) => b.textContent?.trim() === label
  );
  if (found === undefined) throw new Error(`no ${label} button`);
  return found;
}

describe('LinkAgainModal', () => {
  it('links the connection again by its id and ends linked again, with no confirmation step', async () => {
    const el = await render();
    expect(el.textContent).toContain('Link Team Signal again');
    expect(el.querySelector('input')).toBeNull();

    await act(async () => button(el, 'Show a code').click());

    expect(beginMessagingAppLink).toHaveBeenCalledWith({
      workspaceId: 'ws-1',
      platform: 'signal',
      target: { kind: 'own-connection', bridgeId: 'b-own' },
    });
    await vi.waitFor(() => expect(el.textContent).toContain('Linked +15550199 again.'));
    expect(el.textContent).not.toContain('Note to Self');
    await act(async () => button(el, 'Done').click());
    expect(onSuccess).toHaveBeenCalledTimes(1);
  });

  it('reads the connection list again however it closes, not only from Done', async () => {
    const el = await render();
    await act(async () => button(el, 'Show a code').click());
    await vi.waitFor(() => expect(el.textContent).toContain('Linked +15550199 again.'));
    const invalidate = vi.spyOn(queryClient!, 'invalidateQueries');

    await act(async () => root!.unmount());
    root = null;

    expect(onSuccess).not.toHaveBeenCalled();
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['remote-bridges', 'ws-1'] });
  });

  it('keeps reading the connection list for about a minute when closed while it restarts', async () => {
    readMessagingAppLink.mockResolvedValue({
      id: 'l-1',
      status: 'linked',
      expiresAt: new Date(Date.now() + 90_000).toISOString(),
      error: null,
      account: { number: '+15550199', aci: 'aci-1' },
      bridgeId: null,
      confirmation: null,
    });
    const el = await render();
    await act(async () => button(el, 'Show a code').click());
    await vi.waitFor(() => expect(el.textContent).toContain('Linked. Restarting the connection'));
    const invalidate = vi.spyOn(queryClient!, 'invalidateQueries');
    vi.useFakeTimers();
    try {
      await act(async () => root!.unmount());
      root = null;
      expect(invalidate).toHaveBeenCalledTimes(1);

      vi.advanceTimersByTime(STARTING_REREAD_GAP_MS * STARTING_REREADS);
      expect(invalidate).toHaveBeenCalledTimes(1 + STARTING_REREADS);
      for (const [filters] of invalidate.mock.calls) {
        expect(filters).toEqual({ queryKey: ['remote-bridges', 'ws-1'] });
      }
    } finally {
      vi.useRealTimers();
    }
  });
});
