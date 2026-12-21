import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { DeviceLink, DeviceLinkStart, DeviceLinkTarget } from '../contracts/switch-servers';
import {
  type DeviceLinkHost,
  LINK_LATE_FINISH_MS,
  LINK_POLL_INTERVAL_MS,
  LINK_SETUP_STALL_MS,
  LinkDevicePanel,
} from './link-device-panel';

afterEach(cleanup);

const QR = '<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0h1v1H0z"/></svg>';

function inSeconds(seconds: number): string {
  return new Date(Date.now() + seconds * 1000).toISOString();
}

function started(id: string, secondsLeft = 90): DeviceLinkStart {
  return { kind: 'started', link: { id, qrSvg: QR, secondsLeft } };
}

function link(overrides: Partial<DeviceLink>): DeviceLink {
  return {
    id: 'l-1',
    status: 'waiting_for_scan',
    expiresAt: inSeconds(90),
    error: null,
    account: null,
    bridgeId: null,
    confirmation: null,
    ...overrides,
  };
}

function fakeHost(overrides: Partial<DeviceLinkHost> = {}): DeviceLinkHost {
  return {
    scope: 'ws-1',
    platformLabel: (platform) => (platform === 'signal' ? 'Signal' : platform),
    describeError: (error, fallback) =>
      `${fallback} (${error instanceof Error ? error.message : String(error)})`,
    beginLink: vi.fn(async () => started('l-1')),
    readLink: vi.fn(async () => link({})),
    cancelLink: vi.fn(async () => {}),
    ...overrides,
  };
}

function show(
  host: DeviceLinkHost,
  {
    target = { kind: 'official' },
    onBridge = vi.fn(),
    onLinked = vi.fn(),
    onLeftStarting = vi.fn(),
    onDone = vi.fn(),
    onCancel = null,
  }: {
    target?: DeviceLinkTarget;
    onBridge?: ((bridgeId: string) => void) | null;
    onLinked?: (link: DeviceLink) => void;
    onLeftStarting?: (() => void) | null;
    onDone?: ((link: DeviceLink) => void) | null;
    onCancel?: ((ended: DeviceLink | null) => void) | null;
  } = {}
) {
  const onShown = vi.fn();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(
    <QueryClientProvider client={client}>
      <LinkDevicePanel
        host={host}
        platform="signal"
        target={target}
        onShown={onShown}
        onBridge={onBridge}
        onLinked={onLinked}
        onLeftStarting={onLeftStarting}
        onDone={onDone}
        onCancel={onCancel}
        renderStart={({ begin, starting, problem }) => (
          <div>
            <button type="button" disabled={begin === null || starting} onClick={() => begin?.()}>
              Start
            </button>
            {problem}
          </div>
        )}
      />
    </QueryClientProvider>
  );
  return { ...view, onShown, onBridge, onLinked, onLeftStarting, onDone };
}

async function start() {
  await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Start' })));
}

describe('LinkDevicePanel', () => {
  it('shows the code as an image, the dedicated-number warning, where to scan and its expiry', async () => {
    const host = fakeHost({
      beginLink: vi.fn(async () => started('l-1', 83)),
      readLink: vi.fn(async () => link({ expiresAt: inSeconds(83) })),
    });
    const { onShown } = show(host);
    await start();

    const qr = await screen.findByRole('img', { name: 'QR code that links Signal' });
    expect(host.beginLink).toHaveBeenCalledWith('signal', { kind: 'official' });
    expect(onShown).toHaveBeenCalledTimes(1);
    // Drawn through an image, so nothing in the markup runs.
    expect(qr.getAttribute('src')).toBe(`data:image/svg+xml;base64,${btoa(QR)}`);
    expect(document.querySelector('svg path[d="M0 0h1v1H0z"]')).toBeNull();
    expect(
      screen.getByText(
        /Use a Signal account just for Switch: a spare number, or an account created without a phone number\. Not anyone’s personal Signal\./
      )
    ).toBeTruthy();
    expect(
      screen.getByText(
        'On the phone with your team’s Switch account: Settings → Linked devices → Link new device.'
      )
    ).toBeTruthy();
    expect(screen.getByText(/works once and expires in 1:2\d/)).toBeTruthy();
    await waitFor(() => expect(host.readLink).toHaveBeenCalledWith('signal', 'l-1'));
  });

  it('offers no new code while the one on screen still works', async () => {
    const host = fakeHost();
    show(host, { onCancel: vi.fn() });
    await start();
    await screen.findByRole('img');

    // A new code would cancel this one as the phone may be scanning it, and
    // the daemon keeps waiting on it regardless.
    expect(screen.queryByRole('button', { name: 'Get a new code' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeTruthy();
  });

  it('cancels a code made after it went away, and never says it was shown', async () => {
    let made: (value: DeviceLinkStart) => void = () => {};
    const host = fakeHost({
      beginLink: vi.fn(
        () =>
          new Promise<DeviceLinkStart>((resolve) => {
            made = resolve;
          })
      ),
    });
    const { onShown, unmount } = show(host);
    await start();

    unmount();
    await act(async () => made(started('l-late')));

    expect(host.cancelLink).toHaveBeenCalledWith('signal', 'l-late');
    expect(onShown).not.toHaveBeenCalled();
  });

  it('cancels a code still waiting for its scan when it goes away', async () => {
    const host = fakeHost();
    const { unmount } = show(host);
    await start();
    await screen.findByRole('img');

    unmount();

    expect(host.cancelLink).toHaveBeenCalledWith('signal', 'l-1');
  });

  it('leaves a link alone once the phone has scanned it', async () => {
    const host = fakeHost({
      readLink: vi.fn(async () =>
        link({ status: 'linked', bridgeId: 'b-1', confirmation: { code: '1', confirmed: false } })
      ),
    });
    const { unmount } = show(host);
    await start();
    await screen.findByText(/One more step/);

    unmount();

    expect(host.cancelLink).not.toHaveBeenCalled();
  });

  it.each([
    [
      'official, before its connection exists',
      { kind: 'official' } as const,
      link({ status: 'linked' }),
    ],
    [
      'official, before its code is made',
      { kind: 'official' } as const,
      link({ status: 'linked', bridgeId: 'b-1' }),
    ],
    [
      'own connection, before it restarts',
      { kind: 'own-connection', bridgeId: 'b-own' } as const,
      link({ status: 'linked', account: { number: '+15550199', aci: 'aci-1' } }),
    ],
  ])(
    'says it went away while the connection was still starting (%s)',
    async (_case, target, starting) => {
      const host = fakeHost({ readLink: vi.fn(async () => starting) });
      const { unmount, onLeftStarting } = show(host, { target });
      await start();
      await screen.findByText(/Linked. (Starting|Restarting) the connection/);
      expect(onLeftStarting).not.toHaveBeenCalled();

      unmount();

      expect(onLeftStarting).toHaveBeenCalledTimes(1);
      expect(host.cancelLink).not.toHaveBeenCalled();
    }
  );

  it.each([
    [
      'the code waits for its scan',
      { kind: 'official' } as const,
      link({}),
      /Waiting for the phone/,
    ],
    [
      'the phone has the code to send',
      { kind: 'official' } as const,
      link({ status: 'linked', bridgeId: 'b-1', confirmation: { code: '1', confirmed: false } }),
      /One more step/,
    ],
    [
      'the connection is back on its account',
      { kind: 'own-connection', bridgeId: 'b-own' } as const,
      link({ status: 'linked', account: { number: '+15550199', aci: 'aci-1' }, bridgeId: 'b-own' }),
      /again\./,
    ],
    [
      'the link failed',
      { kind: 'official' } as const,
      link({ status: 'failed', error: 'Signal refused the link.' }),
      /Signal refused the link/,
    ],
  ])('says nothing of going away once %s', async (_case, target, read, shown) => {
    const host = fakeHost({ readLink: vi.fn(async () => read) });
    const { unmount, onLeftStarting } = show(host, { target });
    await start();
    await screen.findAllByText(shown);

    unmount();

    expect(onLeftStarting).not.toHaveBeenCalled();
  });

  it('says the code expired, and offers a new one', async () => {
    const host = fakeHost({ readLink: vi.fn(async () => link({ status: 'expired' })) });
    show(host);
    await start();

    expect(await screen.findByText(/The code expired before the phone linked/)).toBeTruthy();
    expect(screen.getByText(/a new one can take a moment/)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Get a new code' })).toBeTruthy();
  });

  it('counts down to when a new code can be made, after an expired one', async () => {
    const beginLink = vi
      .fn<DeviceLinkHost['beginLink']>()
      .mockResolvedValueOnce(started('l-1'))
      .mockResolvedValueOnce({
        kind: 'busy',
        message: 'Signal is still waiting for a phone to scan this workspace’s last code.',
        retryAfterSeconds: 35,
      });
    const host = fakeHost({ beginLink, readLink: vi.fn(async () => link({ status: 'expired' })) });
    show(host);
    await start();
    await screen.findByText(/The code expired before the phone linked/);

    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Get a new code' })));

    expect(host.cancelLink).not.toHaveBeenCalled();
    expect(screen.getByText(/still waiting for a phone to scan/)).toBeTruthy();
    expect(screen.getByText(/You can get a new code in 0:3\d\./)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Start' })).toHaveProperty('disabled', true);
  });

  it('says so when the countdown runs out before the server does', async () => {
    const host = fakeHost({
      beginLink: vi.fn(async () => started('l-1', 0)),
      readLink: vi.fn(async () => link({ expiresAt: inSeconds(-5) })),
    });
    const { unmount } = show(host);
    await start();

    expect(await screen.findByText(/The code expired before the phone linked/)).toBeTruthy();
    unmount();
    // A lapsed code has nothing left to cancel.
    expect(host.cancelLink).not.toHaveBeenCalled();
  });

  it('cancels a code that ran out back to the start with nothing to cancel', async () => {
    const host = fakeHost({
      beginLink: vi.fn(async () => started('l-1', 0)),
      readLink: vi.fn(async () => link({ expiresAt: inSeconds(-5) })),
    });
    const onCancel = vi.fn();
    show(host, { onCancel });
    await start();
    await screen.findByText(/The code expired before the phone linked/);

    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Cancel' })));

    expect(onCancel).toHaveBeenCalledWith(null);
    expect(host.cancelLink).not.toHaveBeenCalled();
  });

  it('counts down from when the code arrived, whatever this machine’s clock says', async () => {
    // This machine's clock is two minutes fast: by it, the server's expiry
    // has passed already. The server said the code has 90 seconds left.
    const host = fakeHost({
      beginLink: vi.fn(async () => started('l-1', 90)),
      readLink: vi.fn(async () => link({ expiresAt: inSeconds(-30) })),
    });
    const { unmount } = show(host);
    await start();

    expect(await screen.findByRole('img', { name: 'QR code that links Signal' })).toBeTruthy();
    await waitFor(() => expect(host.readLink).toHaveBeenCalled());
    expect(screen.getByText(/works once and expires in 1:[23]\d/)).toBeTruthy();
    expect(screen.queryByText(/The code expired/)).toBeNull();
    unmount();
    // Still waiting for its scan, so closing cancels it.
    expect(host.cancelLink).toHaveBeenCalledWith('signal', 'l-1');
  });

  it('says why linking failed, in the server’s words, and offers to try again', async () => {
    const host = fakeHost({
      readLink: vi.fn(async () =>
        link({ status: 'failed', error: 'That number is already connected here.' })
      ),
    });
    show(host);
    await start();

    expect(await screen.findByText('That number is already connected here.')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy();
  });

  it.each([
    [{ kind: 'official' } as const, /remove Switch from its linked devices/],
    [
      {
        kind: 'own-daemon',
        daemon: { daemonUrl: 'https://signal.example.com', daemonSecret: null },
      } as const,
      /your daemon may still have added the account/,
    ],
  ])(
    'says a cancelled link may still have been scanned, and what that leaves (%o)',
    async (target, leaves) => {
      const host = fakeHost({ readLink: vi.fn(async () => link({ status: 'cancelled' })) });
      show(host, { target });
      await start();

      expect(await screen.findByText(/This link was cancelled/)).toBeTruthy();
      expect(screen.getByText(leaves)).toBeTruthy();
      expect(screen.queryByText(/no longer works/)).toBeNull();
    }
  );

  it.each(['expired', 'cancelled'] as const)(
    'says what the phone still shows when a link ended (%s) as the phone finished',
    async (status) => {
      const said =
        'The phone finished linking after this link ended. Switch deletes what this link made from its daemon, so remove the new “Switch” device under Linked devices on the phone.';
      const host = fakeHost({ readLink: vi.fn(async () => link({ status, error: said })) });
      show(host);
      await start();

      expect(await screen.findByText(said)).toBeTruthy();
      expect(screen.queryByText(/The code expired before the phone linked/)).toBeNull();
      expect(screen.queryByText(/This link was cancelled/)).toBeNull();
    }
  );

  it('keeps reading a link that ended until it says the phone finished, for a while', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const said =
        'Switch deletes what this link made from its daemon, so remove the new “Switch” device.';
      const readLink = vi
        .fn<DeviceLinkHost['readLink']>()
        .mockResolvedValueOnce(link({ status: 'cancelled' }))
        .mockResolvedValue(link({ status: 'cancelled', error: said }));
      show(fakeHost({ readLink }));
      await start();
      await screen.findByText(/This link was cancelled/);

      await act(async () => vi.advanceTimersByTime(LINK_POLL_INTERVAL_MS));

      expect(await screen.findByText(said)).toBeTruthy();
      const reads = readLink.mock.calls.length;
      await act(async () => vi.advanceTimersByTime(4 * LINK_POLL_INTERVAL_MS));
      expect(readLink).toHaveBeenCalledTimes(reads);
    } finally {
      vi.useRealTimers();
    }
  });

  it('stops reading a link that ended once the phone could no longer finish it', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const readLink = vi.fn(async () => link({ status: 'expired' }));
      show(fakeHost({ beginLink: vi.fn(async () => started('l-1', 90)), readLink }));
      await start();
      await screen.findByText(/The code expired before the phone linked/);

      await act(async () => vi.advanceTimersByTime(90_000 + LINK_LATE_FINISH_MS));
      const reads = readLink.mock.calls.length;
      await act(async () => vi.advanceTimersByTime(4 * LINK_POLL_INTERVAL_MS));

      expect(readLink).toHaveBeenCalledTimes(reads);
    } finally {
      vi.useRealTimers();
    }
  });

  it('says another link is under way, and holds the button until the server’s wait is over', async () => {
    const host = fakeHost({
      beginLink: vi.fn(async () => ({
        kind: 'busy' as const,
        message: 'The Signal daemon is linking another workspace.',
        retryAfterSeconds: 42,
      })),
    });
    const { onShown } = show(host);
    await start();

    expect(screen.getByText('The Signal daemon is linking another workspace.')).toBeTruthy();
    expect(screen.getByText(/You can get a new code in 0:4\d\./)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Start' })).toHaveProperty('disabled', true);
    expect(onShown).not.toHaveBeenCalled();
  });

  it.each([
    [
      { kind: 'rate-limited', message: 'Too many links this hour.', retryAfterSeconds: null },
      'Too many links this hour.',
    ],
    [
      { kind: 'refused', message: 'The daemon could not be reached.' },
      'The daemon could not be reached.',
    ],
  ] as const)('says why no code was made (%o)', async (refusal, said) => {
    const host = fakeHost({ beginLink: vi.fn(async () => refusal) });
    show(host);
    await start();

    expect(screen.getByText(said)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Start' })).toHaveProperty('disabled', false);
  });

  it('says so when the link could not be started at all', async () => {
    const host = fakeHost({
      beginLink: vi.fn(async () => {
        throw new Error('network down');
      }),
    });
    show(host);
    await start();

    expect(screen.getByText('Could not start linking Signal. (network down)')).toBeTruthy();
  });

  it('waits for the phone’s confirmation, saying messages until then are dropped', async () => {
    const host = fakeHost({
      readLink: vi
        .fn<DeviceLinkHost['readLink']>()
        .mockResolvedValueOnce(
          link({
            status: 'linked',
            bridgeId: 'b-1',
            account: { number: '+15550100', aci: 'aci-1' },
            confirmation: { code: '482913', confirmed: false },
          })
        )
        .mockResolvedValue(
          link({
            status: 'linked',
            bridgeId: 'b-1',
            account: { number: '+15550100', aci: 'aci-1' },
            confirmation: { code: '482913', confirmed: true },
          })
        ),
    });
    const { onBridge, onLinked, onDone } = show(host);
    await start();

    expect(await screen.findByText('482913')).toBeTruthy();
    // The connection exists from the scan, confirmed or not: reported once.
    expect(onBridge).toHaveBeenCalledTimes(1);
    expect(onBridge).toHaveBeenCalledWith('b-1');
    expect(screen.getByText(/Send this code to Note to Self in Signal on that phone/)).toBeTruthy();
    expect(
      screen.getByText(/Messages sent before you confirm are not delivered later/)
    ).toBeTruthy();
    expect(onLinked).not.toHaveBeenCalled();

    const done = await screen.findByRole(
      'button',
      { name: 'Done' },
      { timeout: LINK_POLL_INTERVAL_MS + 2000 }
    );
    expect(screen.getByText(/Signal is connected and confirmed/)).toBeTruthy();
    expect(screen.getByText(/link your own Signal account/)).toBeTruthy();
    expect(onLinked).toHaveBeenCalledTimes(1);
    expect(onLinked).toHaveBeenCalledWith(expect.objectContaining({ bridgeId: 'b-1' }));
    expect(onBridge).toHaveBeenCalledTimes(1);
    fireEvent.click(done);
    expect(onDone).toHaveBeenCalledWith(expect.objectContaining({ bridgeId: 'b-1' }));
  }, 10_000);

  it('says it is starting the connection while the server has not made its code yet', async () => {
    const host = fakeHost({ readLink: vi.fn(async () => link({ status: 'linked' })) });
    show(host);
    await start();

    expect(await screen.findByText(/Linked. Starting the connection/)).toBeTruthy();
  });

  it.each([
    [
      { kind: 'official' } as const,
      /Linked. Starting the connection/,
      /a minute after you close this, reload the page; if it shows but doesn’t start, restart it from there/,
    ],
    [
      { kind: 'own-connection', bridgeId: 'b-own' } as const,
      /Linked. Restarting the connection/,
      /restart the connection under Messaging apps/,
    ],
  ])('says so when the connection takes too long to start (%o)', async (target, waiting, next) => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const host = fakeHost({ readLink: vi.fn(async () => link({ status: 'linked' })) });
      show(host, { target });
      await start();
      expect(await screen.findByText(waiting)).toBeTruthy();
      expect(screen.queryByText(/taking longer than it should/)).toBeNull();

      await act(async () => {
        vi.advanceTimersByTime(LINK_SETUP_STALL_MS);
      });

      const note = screen.getByText(/taking longer than it should/, { selector: 'p:not([role])' });
      // The phone has linked, so a new code from it would be refused.
      expect(note.textContent).toMatch(/already linked, so don’t scan a new code/);
      expect(note.textContent).toMatch(next);
      expect(note.textContent).not.toMatch(/try again/);
      expect(screen.getByRole('status').textContent).toMatch(/taking longer than it should/);
    } finally {
      vi.useRealTimers();
    }
  });

  it('hands back the account of a phone linked to the workspace’s own daemon, with no confirmation step', async () => {
    const target: DeviceLinkTarget = {
      kind: 'own-daemon',
      daemon: { daemonUrl: 'https://signal.example.com', daemonSecret: null },
    };
    const host = fakeHost({
      readLink: vi.fn(async () =>
        link({ status: 'linked', account: { number: '+15550199', aci: 'aci-new' } })
      ),
    });
    const onCancel = vi.fn();
    const onBridge = vi.fn();
    const { onLinked } = show(host, { target, onBridge, onDone: null, onCancel });
    await start();

    expect(await screen.findByText('Linked +15550199.')).toBeTruthy();
    expect(onBridge).not.toHaveBeenCalled();
    expect(host.beginLink).toHaveBeenCalledWith('signal', target);
    expect(onLinked).toHaveBeenCalledWith(
      expect.objectContaining({ account: { number: '+15550199', aci: 'aci-new' } })
    );
    expect(screen.queryByText(/Note to Self/)).toBeNull();
  });

  it('links an own connection again by its id, and ends once it is back on its account', async () => {
    const target: DeviceLinkTarget = { kind: 'own-connection', bridgeId: 'b-own' };
    const readLink = vi
      .fn<DeviceLinkHost['readLink']>()
      .mockResolvedValueOnce(
        link({ status: 'linked', account: { number: '+15550199', aci: 'aci-1' } })
      )
      .mockResolvedValue(
        link({
          status: 'linked',
          account: { number: '+15550199', aci: 'aci-1' },
          bridgeId: 'b-own',
        })
      );
    const host = fakeHost({ readLink });
    const onBridge = vi.fn();
    const { onLinked, onDone } = show(host, { target, onBridge });
    await start();

    expect(host.beginLink).toHaveBeenCalledWith('signal', target);
    expect(await screen.findByText(/Linked. Restarting the connection/)).toBeTruthy();
    expect(onLinked).not.toHaveBeenCalled();

    const done = await screen.findByRole(
      'button',
      { name: 'Done' },
      { timeout: LINK_POLL_INTERVAL_MS + 2000 }
    );
    expect(screen.getByText('Linked +15550199 again.')).toBeTruthy();
    expect(onLinked).toHaveBeenCalledTimes(1);
    expect(onBridge).not.toHaveBeenCalled();
    expect(screen.queryByText(/Note to Self/)).toBeNull();
    expect(screen.queryByText(/confirm it from the phone/)).toBeNull();
    fireEvent.click(done);
    expect(onDone).toHaveBeenCalledWith(expect.objectContaining({ bridgeId: 'b-own' }));
  }, 10_000);

  it('says why an own connection was not linked again, in the server’s words', async () => {
    const error =
      'That phone linked Signal account +15550123, but this connection uses +15550199. Switch left +15550123 on your daemon.';
    const host = fakeHost({
      readLink: vi.fn(async () => link({ status: 'failed', error })),
    });
    show(host, { target: { kind: 'own-connection', bridgeId: 'b-own' } });
    await start();

    expect(await screen.findByText(error)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy();
  });

  it('names an account created without a phone number by the start of its ACI', async () => {
    const host = fakeHost({
      readLink: vi.fn(async () =>
        link({
          status: 'linked',
          account: { number: null, aci: '3f2a9c1e-7b40-4d2a-9e1f-0a1b2c3d4e5f' },
        })
      ),
    });
    show(host, {
      target: {
        kind: 'own-daemon',
        daemon: { daemonUrl: 'https://signal.example.com', daemonSecret: null },
      },
    });
    await start();

    expect(await screen.findByText('Linked Signal account 3f2a9c1e.')).toBeTruthy();
    expect(document.body.textContent).not.toContain('null');
  });

  it('cancels back to the start from its own button', async () => {
    const host = fakeHost();
    const onCancel = vi.fn();
    show(host, { onCancel });
    await start();
    await screen.findByRole('img');

    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Cancel' })));

    expect(host.cancelLink).toHaveBeenCalledWith('signal', 'l-1');
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('button', { name: 'Start' })).toBeTruthy();
  });

  it('goes back to the start only once the server has cancelled the code', async () => {
    let cancelled: () => void = () => {};
    const host = fakeHost({
      cancelLink: vi.fn(
        () =>
          new Promise<void>((resolve) => {
            cancelled = resolve;
          })
      ),
    });
    const onCancel = vi.fn();
    const { unmount } = show(host, { onCancel });
    await start();
    await screen.findByRole('img');

    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Cancel' })));
    // The guide's own Cancel unmounts the panel: it must wait for the answer.
    expect(onCancel).not.toHaveBeenCalled();
    expect(screen.getByText('Cancelling the code…')).toBeTruthy();

    await act(async () => cancelled());
    expect(onCancel).toHaveBeenCalledTimes(1);
    unmount();
    // Cancelled once, not again on the way out.
    expect(host.cancelLink).toHaveBeenCalledTimes(1);
  });

  describe('when the phone finishes as the code is cancelled', () => {
    const target: DeviceLinkTarget = {
      kind: 'own-daemon',
      daemon: { daemonUrl: 'https://signal.example.com', daemonSecret: null },
    };
    const account = { number: '+15550199', aci: 'aci-new' };

    it('stays on a link the phone finished before the cancel, and hands back its account', async () => {
      let current = link({});
      const host = fakeHost({
        readLink: vi.fn(async () => current),
        // The server answers a cancel of a link that already ended as it
        // answers any other.
        cancelLink: vi.fn(async () => {
          current = link({ status: 'linked', account });
        }),
      });
      const onCancel = vi.fn();
      const { onLinked } = show(host, { target, onDone: null, onCancel });
      await start();
      await screen.findByRole('img');

      await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Cancel' })));

      expect(await screen.findByText('Linked +15550199.')).toBeTruthy();
      expect(onLinked).toHaveBeenCalledTimes(1);
      expect(onLinked).toHaveBeenCalledWith(expect.objectContaining({ account }));
      expect(onCancel).not.toHaveBeenCalled();
    });

    it('goes back to the start once the cancel ended the link first', async () => {
      let current = link({});
      const host = fakeHost({
        readLink: vi.fn(async () => current),
        cancelLink: vi.fn(async () => {
          current = link({ status: 'cancelled' });
        }),
      });
      const onCancel = vi.fn();
      const { onLinked } = show(host, { target, onDone: null, onCancel });
      await start();
      await screen.findByRole('img');

      await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Cancel' })));

      expect(onCancel).toHaveBeenCalledTimes(1);
      expect(onCancel).toHaveBeenCalledWith(expect.objectContaining({ status: 'cancelled' }));
      expect(screen.getByRole('button', { name: 'Start' })).toBeTruthy();
      expect(onLinked).not.toHaveBeenCalled();
    });

    it('keeps checking, with no code to scan, when it cannot be read back after the cancel', async () => {
      let cancelled = false;
      const host = fakeHost({
        readLink: vi.fn(async () => {
          if (cancelled) throw new Error('gateway unreachable');
          return link({});
        }),
        cancelLink: vi.fn(async () => {
          cancelled = true;
        }),
      });
      const onCancel = vi.fn();
      const { unmount } = show(host, { target, onDone: null, onCancel });
      await start();
      await screen.findByRole('img');

      await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Cancel' })));

      expect(onCancel).not.toHaveBeenCalled();
      expect(screen.getByRole('alert').textContent).toBe(
        'Cancelled the code, but could not check whether the phone had already linked it; still checking. (gateway unreachable)'
      );
      expect(
        screen.getByText('Code cancelled. Checking whether the phone linked it first…')
      ).toBeTruthy();
      // The server stopped the code: nothing offers it for a scan.
      expect(screen.queryByRole('img')).toBeNull();
      expect(screen.queryByText(/Waiting for the phone to scan/)).toBeNull();
      unmount();
      // Cancelled already, so leaving does not cancel it again.
      expect(host.cancelLink).toHaveBeenCalledTimes(1);
    });

    it('reads the link back again from a second Cancel, and hands back an account the phone linked first', async () => {
      const readLink = vi
        .fn<DeviceLinkHost['readLink']>()
        .mockResolvedValueOnce(link({}))
        .mockRejectedValueOnce(new Error('gateway unreachable'))
        .mockResolvedValue(link({ status: 'linked', account }));
      const host = fakeHost({ readLink });
      const onCancel = vi.fn();
      const { onLinked } = show(host, { target, onDone: null, onCancel });
      await start();
      await screen.findByRole('img');
      await waitFor(() => expect(readLink).toHaveBeenCalledTimes(1));
      await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Cancel' })));
      await screen.findByRole('alert');

      await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Cancel' })));

      expect(await screen.findByText('Linked +15550199.')).toBeTruthy();
      expect(readLink).toHaveBeenLastCalledWith('signal', 'l-1');
      expect(onLinked).toHaveBeenCalledTimes(1);
      expect(onLinked).toHaveBeenCalledWith(expect.objectContaining({ account }));
      expect(onCancel).not.toHaveBeenCalled();
      expect(host.cancelLink).toHaveBeenCalledTimes(1);
    });

    it.each([
      ['hands back an account the phone linked first', link({ status: 'linked', account })],
      ['goes back to the start once it says the cancel ended it', link({ status: 'cancelled' })],
    ])(
      'takes the next poll as the read-back when it could not be read after the cancel: %s',
      async (_, landed) => {
        vi.useFakeTimers({ shouldAdvanceTime: true });
        try {
          let cancelled = false;
          let failed = false;
          const host = fakeHost({
            readLink: vi.fn(async () => {
              if (!cancelled) return link({});
              if (!failed) {
                failed = true;
                throw new Error('gateway unreachable');
              }
              return landed;
            }),
            cancelLink: vi.fn(async () => {
              cancelled = true;
            }),
          });
          const onCancel = vi.fn();
          const { onLinked } = show(host, { target, onDone: null, onCancel });
          await start();
          await screen.findByRole('img');
          await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Cancel' })));
          await screen.findByRole('alert');

          await act(async () => vi.advanceTimersByTime(LINK_POLL_INTERVAL_MS));

          if (landed.status === 'linked') {
            expect(await screen.findByText('Linked +15550199.')).toBeTruthy();
            expect(onLinked).toHaveBeenCalledTimes(1);
            expect(onCancel).not.toHaveBeenCalled();
          } else {
            await waitFor(() => expect(onCancel).toHaveBeenCalledTimes(1));
            expect(onCancel).toHaveBeenCalledWith(expect.objectContaining({ status: 'cancelled' }));
            expect(screen.getByRole('button', { name: 'Start' })).toBeTruthy();
            expect(onLinked).not.toHaveBeenCalled();
          }
          expect(host.cancelLink).toHaveBeenCalledTimes(1);
        } finally {
          vi.useRealTimers();
        }
      }
    );

    it('goes back once when a poll and the read-back both say the cancel ended it', async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        let cancelled = false;
        let readsAfter = 0;
        let answer: (value: DeviceLink) => void = () => {};
        const host = fakeHost({
          beginLink: vi
            .fn<DeviceLinkHost['beginLink']>()
            .mockResolvedValueOnce(started('l-1'))
            .mockResolvedValue(started('l-2')),
          readLink: vi.fn((_, id) => {
            if (id === 'l-2') return Promise.resolve(link({ id }));
            if (!cancelled) return Promise.resolve(link({}));
            readsAfter += 1;
            if (readsAfter > 1) return Promise.resolve(link({ status: 'cancelled' }));
            return new Promise<DeviceLink>((resolve) => {
              answer = resolve;
            });
          }),
          cancelLink: vi.fn(async () => {
            cancelled = true;
          }),
        });
        const onCancel = vi.fn();
        show(host, { target, onDone: null, onCancel });
        await start();
        await screen.findByRole('img');
        await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Cancel' })));

        await act(async () => vi.advanceTimersByTime(LINK_POLL_INTERVAL_MS));
        await waitFor(() => expect(onCancel).toHaveBeenCalledTimes(1));
        // A new code straight away is not hidden behind the cancel still being read.
        await start();
        expect(await screen.findByRole('img')).toBeTruthy();
        await act(async () => answer(link({ status: 'cancelled' })));

        expect(onCancel).toHaveBeenCalledTimes(1);
        expect(screen.getByRole('img')).toBeTruthy();
      } finally {
        vi.useRealTimers();
      }
    });
  });

  it('keeps the code on screen and says why when it could not be cancelled', async () => {
    const host = fakeHost({
      cancelLink: vi.fn(async () => {
        throw new Error('gateway unreachable');
      }),
    });
    const onCancel = vi.fn();
    const { unmount } = show(host, { onCancel });
    await start();
    await screen.findByRole('img');

    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Cancel' })));

    expect(onCancel).not.toHaveBeenCalled();
    expect(screen.getByRole('alert').textContent).toBe(
      'Could not cancel the code; it stops working at its expiry regardless. (gateway unreachable)'
    );
    expect(screen.getByRole('img', { name: 'QR code that links Signal' })).toBeTruthy();
    unmount();
    // Still waiting for its scan, so leaving tries once more.
    expect(host.cancelLink).toHaveBeenCalledTimes(2);
  });

  it('keeps the countdowns out of what a screen reader announces', async () => {
    const host = fakeHost();
    show(host, { onCancel: vi.fn() });
    await start();
    await screen.findByRole('img');

    const countdownLine = screen.getByText(/works once and expires in/);
    expect(countdownLine.closest('[aria-live], [role="status"], [role="alert"]')).toBeNull();
    expect(screen.getByRole('status').textContent).toBe('A code to scan is on screen.');
  });

  it('announces why a new code can’t be made, but not its ticking wait', async () => {
    const host = fakeHost({
      beginLink: vi.fn(async () => ({
        kind: 'busy' as const,
        message: 'The Signal daemon is linking another workspace.',
        retryAfterSeconds: 42,
      })),
    });
    show(host);
    await start();

    expect(screen.getByRole('alert').textContent).toBe(
      'The Signal daemon is linking another workspace.'
    );
    expect(
      screen.getByText(/You can get a new code in/).closest('[aria-live], [role="alert"]')
    ).toBeNull();
  });

  it('announces the scan landing with the code to send, then the confirmation', async () => {
    const host = fakeHost({
      readLink: vi
        .fn<DeviceLinkHost['readLink']>()
        .mockResolvedValueOnce(
          link({
            status: 'linked',
            bridgeId: 'b-1',
            confirmation: { code: '482913', confirmed: false },
          })
        )
        .mockResolvedValue(
          link({
            status: 'linked',
            bridgeId: 'b-1',
            confirmation: { code: '482913', confirmed: true },
          })
        ),
    });
    show(host);
    await start();
    const status = screen.getByRole('status');

    await screen.findByText(/One more step/);
    // The same region, so the change is announced rather than a new one appearing.
    expect(screen.getByRole('status')).toBe(status);
    expect(status.textContent).toBe(
      'Phone linked. Confirm it from the phone with the code 482913.'
    );

    await screen.findByRole('button', { name: 'Done' }, { timeout: LINK_POLL_INTERVAL_MS + 2000 });
    expect(screen.getByRole('status')).toBe(status);
    expect(status.textContent).toBe('Confirmed. Signal is connected.');
  }, 10_000);
});
