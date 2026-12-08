import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ChatSummary } from '../contracts/chats';
import type { LinkedIdentity, RemoteBridge } from '../model/buddy-setup-step';
import { type BuddySetupServices, BuddySetupCards } from './buddy-setup-cards';

afterEach(cleanup);

const DISCORD: RemoteBridge = {
  id: 'b1',
  type: 'discord',
  displayName: 'Acme Discord',
  status: 'active',
  directorySearchSupported: true,
  channelCreationBlocker: null,
  teamPlacementSupported: false,
};

const CHANNEL = { roomId: 'r2', name: 'dm' } as unknown as ChatSummary;

function services({
  identities,
  resumed,
}: {
  identities: LinkedIdentity[];
  resumed: ChatSummary | null;
}): BuddySetupServices {
  return {
    scope: 't1',
    canConnect: true,
    useBridges: () => ({ data: [DISCORD], isError: false, refetch: async () => undefined }),
    useIdentities: () => ({ identities, error: null, refresh: () => {} }),
    resume: async () => resumed,
    handOff: async () => CHANNEL,
    refusalOf: () => null,
    failureText: (_cause, fallback) => fallback,
    roomChannel: async () => ({
      channelName: 'buddy-ada',
      channelUrl: 'https://discord.com/channels/1/2',
      createdAt: null,
    }),
    steps: {
      kind: 'dialog',
      renderConnect: () => <p>Connect screen</p>,
      renderLinkAccount: () => <p>Link screen</p>,
    },
    manageLinkedAccounts: () => {},
    openChannel: vi.fn(),
    channelInBrowser: () => null,
    stay: { icon: null, name: 'Switch', message: 'I stay' },
    stayed: false,
    onStay: () => {},
    bridgeIcon: () => null,
    platformLabel: (bridgeType) => bridgeType,
    info: null,
    inviteCommand: () => null,
    checklist: () => null,
    useTalking: () => ({ inGroup: false, inChannel: false }),
    createdSince: () => null,
  };
}

function renderCards(given: BuddySetupServices, openOnBridgeId: string | null) {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <BuddySetupCards
        services={given}
        agentId="a1"
        agentName="switch-buddy-ada"
        openOnBridgeId={openOnBridgeId}
      />
    </QueryClientProvider>
  );
}

const LINKED: LinkedIdentity[] = [{ bridgeId: 'b1', externalUserId: 'U1' }];

describe('BuddySetupCards', () => {
  it('folds into one line with the channel once it is made, with no picker', async () => {
    renderCards(services({ identities: LINKED, resumed: CHANNEL }), null);

    expect(await screen.findByText('buddy-ada ready')).toBeTruthy();
    expect(screen.queryByText('Where does your team chat?')).toBeNull();
    expect(screen.queryByText(/Continue in a private/)).toBeNull();
    expect(screen.getByRole('button', { name: /Open Discord/ })).toBeTruthy();
  });

  it('opens the picker again to connect another app', async () => {
    renderCards(services({ identities: LINKED, resumed: CHANNEL }), null);

    fireEvent.click(await screen.findByRole('button', { name: 'Connect another app' }));

    expect(await screen.findByText('Where does your team chat?')).toBeTruthy();
  });

  it('shows the picker and the create card while no channel is made', async () => {
    renderCards(services({ identities: LINKED, resumed: null }), null);

    expect(await screen.findByText('Where does your team chat?')).toBeTruthy();
    expect(await screen.findByText('Continue in a private Discord channel')).toBeTruthy();
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('opens the walk-through on the channel step for an app just linked elsewhere', async () => {
    renderCards(services({ identities: LINKED, resumed: null }), 'b1');

    const dialog = await screen.findByRole('dialog');
    expect(await within(dialog).findByText('Continue in a private Discord channel')).toBeTruthy();
    expect(
      within(dialog).getByRole('button', { name: /Create channel and continue/ })
    ).toBeTruthy();
  });

  it('opens the walk-through on the channel already made for an app just linked elsewhere', async () => {
    renderCards(services({ identities: LINKED, resumed: CHANNEL }), 'b1');

    const dialog = await screen.findByRole('dialog');
    expect(await within(dialog).findByText('buddy-ada is ready')).toBeTruthy();
  });

  it('does not open the walk-through until the account shows as linked', async () => {
    renderCards(services({ identities: [], resumed: null }), 'b1');

    expect(await screen.findByText('Link your Discord account')).toBeTruthy();
    expect(screen.queryByRole('dialog')).toBeNull();
  });
});
