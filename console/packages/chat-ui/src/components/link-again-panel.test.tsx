import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { DeviceLink } from '../contracts/switch-servers';
import { LinkAgainPanel } from './link-again-panel';
import type { DeviceLinkHost } from './link-device-panel';

afterEach(cleanup);

const QR = '<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0h1v1H0z"/></svg>';

function waiting(): DeviceLink {
  return {
    id: 'l-1',
    status: 'waiting_for_scan',
    expiresAt: new Date(Date.now() + 90_000).toISOString(),
    error: null,
    account: null,
    bridgeId: null,
    confirmation: null,
  };
}

describe('LinkAgainPanel', () => {
  it('asks for a code for that connection alone, never its daemon’s address or secret', async () => {
    const host: DeviceLinkHost = {
      scope: 'ws-1',
      platformLabel: () => 'Signal',
      describeError: (_error, fallback) => fallback,
      beginLink: vi.fn(async () => ({
        kind: 'started' as const,
        link: { id: 'l-1', qrSvg: QR, secondsLeft: 90 },
      })),
      readLink: vi.fn(async () => waiting()),
      cancelLink: vi.fn(async () => {}),
    };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <LinkAgainPanel
          host={host}
          platform="signal"
          bridgeId="b-own"
          connectionName="Team Signal"
          onLeftStarting={vi.fn()}
          onDone={vi.fn()}
        />
      </QueryClientProvider>
    );

    expect(
      screen.getByText(/Your daemon no longer has the Signal account Team Signal uses/)
    ).toBeTruthy();
    expect(screen.queryByRole('textbox')).toBeNull();
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Show a code' })));

    expect(host.beginLink).toHaveBeenCalledWith('signal', {
      kind: 'own-connection',
      bridgeId: 'b-own',
    });
    expect(await screen.findByRole('img', { name: 'QR code that links Signal' })).toBeTruthy();
  });
});
