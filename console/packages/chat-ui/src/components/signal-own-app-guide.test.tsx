import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { DeviceLink } from '../contracts/switch-servers';
import { type SignalGuideHost, SignalOwnAppGuide } from './signal-own-app-guide';

afterEach(cleanup);

const QR = '<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0h1v1H0z"/></svg>';
const ON_DAEMON = { number: '+15550100', aci: 'aci-on-daemon' };
const NEW_PHONE = { number: '+15550199', aci: 'aci-new-phone' };

function linkedNewPhone(): DeviceLink {
  return {
    id: 'l-1',
    status: 'linked',
    expiresAt: new Date(Date.now() + 90_000).toISOString(),
    error: null,
    account: NEW_PHONE,
    bridgeId: null,
    confirmation: null,
  };
}

function fakeHost(overrides: Partial<SignalGuideHost> = {}): SignalGuideHost {
  return {
    scope: 'ws-1',
    platformLabel: () => 'Signal',
    describeError: (error, fallback) =>
      `${fallback} (${error instanceof Error ? error.message : String(error)})`,
    beginLink: vi.fn(async () => ({
      kind: 'started' as const,
      link: { id: 'l-1', qrSvg: QR, secondsLeft: 90 },
    })),
    readLink: vi.fn(async () => linkedNewPhone()),
    cancelLink: vi.fn(async () => {}),
    checkDaemon: vi.fn(async () => ({ version: '0.14.11', accounts: [ON_DAEMON] })),
    docsUrl: 'https://docs.example.com/signal',
    openExternal: vi.fn(async () => true),
    ...overrides,
  };
}

/** The guide inside a form that keeps what it fills in, as the connect dialog does. */
function Form({ host, unavailable }: { host: SignalGuideHost; unavailable: () => void }) {
  const [config, setConfig] = useState<Record<string, string | boolean>>({
    daemon_url: 'https://signal.example.com',
  });
  const set = (key: string, value: string | null) =>
    setConfig((prior) => {
      const next = { ...prior };
      if (value === null) delete next[key];
      else next[key] = value;
      return next;
    });
  return (
    <>
      <SignalOwnAppGuide
        host={host}
        config={config}
        fields={[]}
        setField={set}
        setInput={set}
        unavailable={unavailable}
      />
      <output data-testid="account">{String(config.account ?? '')}</output>
    </>
  );
}

function show(host: SignalGuideHost) {
  const unavailable = vi.fn();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <Form host={host} unavailable={unavailable} />
    </QueryClientProvider>
  );
  return { unavailable };
}

async function check() {
  await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Check' })));
}

describe('SignalOwnAppGuide', () => {
  it('lists a phone linked here once, after checking the daemon again', async () => {
    const checkDaemon = vi
      .fn<SignalGuideHost['checkDaemon']>()
      .mockResolvedValueOnce({ version: '0.14.11', accounts: [ON_DAEMON] })
      .mockResolvedValue({ version: '0.14.11', accounts: [ON_DAEMON, NEW_PHONE] });
    const host = fakeHost({ checkDaemon });
    show(host);
    await check();

    await act(async () => fireEvent.click(screen.getByRole('radio', { name: 'Link a new phone' })));
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Show the code' })));
    await screen.findByRole('radio', { name: '+15550199' });
    expect(screen.getByTestId('account').textContent).toBe('aci-new-phone');

    // The daemon's own list now holds the new phone as well.
    await check();

    expect(screen.getAllByRole('radio')).toHaveLength(3);
    expect(screen.getAllByRole('radio', { name: '+15550199' })).toHaveLength(1);
    expect(screen.getAllByRole('radio', { name: '+15550100' })).toHaveLength(1);
  });

  it('says the daemon may still add the phone after a code cancelled from here, until it is checked again', async () => {
    let current: DeviceLink = { ...linkedNewPhone(), status: 'waiting_for_scan', account: null };
    const host = fakeHost({
      readLink: vi.fn(async () => current),
      cancelLink: vi.fn(async () => {
        current = { ...current, status: 'cancelled' };
      }),
    });
    show(host);
    await check();
    await act(async () => fireEvent.click(screen.getByRole('radio', { name: 'Link a new phone' })));
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Show the code' })));
    await screen.findByRole('img', { name: 'QR code that links Signal' });

    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Cancel' })));

    expect(host.cancelLink).toHaveBeenCalledWith('signal', 'l-1');
    expect(screen.queryByRole('img', { name: 'QR code that links Signal' })).toBeNull();
    expect(screen.getByRole('note').textContent).toBe(
      'This link was cancelled. If the phone scanned the code anyway, your daemon may still have added the account: check the daemon again to see it, and remove it there if you don’t want it.'
    );
    expect(screen.getByTestId('account').textContent).toBe('');

    await check();

    expect(screen.queryByRole('note')).toBeNull();
  });

  it('hands back to the form where the server predates the check', async () => {
    const host = fakeHost({ checkDaemon: vi.fn(async () => null) });
    const { unavailable } = show(host);

    await check();

    expect(unavailable).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/Could not check the daemon/)).toBeNull();
  });
});
