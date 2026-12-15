import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { DeviceLink, DeviceLinkStart, DeviceLinkTarget } from '../contracts/switch-servers';
import {
  type DeviceLinkHost,
  LINK_POLL_INTERVAL_MS,
  LINK_SETUP_STALL_MS,
  LinkDevicePanel,
} from './link-device-panel';

afterEach(cleanup);

const QR = '<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0h1v1H0z"/></svg>';

function inSeconds(seconds: number): string {
  return new Date(Date.now() + seconds * 1000).toISOString();
}

function started(id: string, expiresAt = inSeconds(90)): DeviceLinkStart {
  return { kind: 'started', link: { id, qrSvg: QR, expiresAt } };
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
    onDone = vi.fn(),
    onCancel = null,
  }: {
    target?: DeviceLinkTarget;
    onBridge?: ((bridgeId: string) => void) | null;
    onLinked?: (link: DeviceLink) => void;
    onDone?: ((link: DeviceLink) => void) | null;
    onCancel?: (() => void) | null;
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
  return { ...view, onShown, onBridge, onLinked, onDone };
}

async function start() {
  await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Start' })));
}

describe('LinkDevicePanel', () => {
  it('shows the code as an image, the dedicated-number warning, where to scan and its expiry', async () => {
    const host = fakeHost({
      beginLink: vi.fn(async () => started('l-1', inSeconds(83))),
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
    const past = inSeconds(-5);
    const host = fakeHost({
      beginLink: vi.fn(async () => started('l-1', past)),
      readLink: vi.fn(async () => link({ expiresAt: past })),
    });
    const { unmount } = show(host);
    await start();

    expect(await screen.findByText(/The code expired before the phone linked/)).toBeTruthy();
    unmount();
    // A lapsed code has nothing left to cancel.
    expect(host.cancelLink).not.toHaveBeenCalled();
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

  it('says a link cancelled elsewhere no longer works', async () => {
    const host = fakeHost({ readLink: vi.fn(async () => link({ status: 'cancelled' })) });
    show(host);
    await start();

    expect(await screen.findByText(/This link was cancelled/)).toBeTruthy();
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
    [{ kind: 'official' } as const, /Linked. Starting the connection/],
    [{ kind: 'own-connection', bridgeId: 'b-own' } as const, /Linked. Restarting the connection/],
  ])('says so when the connection takes too long to start (%o)', async (target, waiting) => {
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

      expect(screen.getByText(/taking longer than it should/)).toBeTruthy();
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
});
