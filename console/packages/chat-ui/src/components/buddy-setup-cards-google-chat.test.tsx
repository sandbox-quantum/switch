import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { LinkedIdentity, RemoteBridge } from '../model/buddy-setup-step';
import { type BuddySetupServices, BuddySetupCards } from './buddy-setup-cards';

afterEach(cleanup);

// Its search finds people by name, so it links as Slack does. This connection
// holds no person's sign-in, so Switch can make no space on it.
const GOOGLE_CHAT: RemoteBridge = {
  id: 'b-gchat',
  type: 'google_chat',
  displayName: 'Acme Google Chat',
  status: 'active',
  directorySearchSupported: true,
  channelCreationBlocker: 'Creating a space needs a person signed in on this connection.',
  teamPlacementSupported: false,
};

const SLACK: RemoteBridge = {
  id: 'b-slack',
  type: 'slack',
  displayName: 'Acme Slack',
  status: 'active',
  directorySearchSupported: true,
  channelCreationBlocker: null,
  teamPlacementSupported: false,
};

const LINKED: LinkedIdentity[] = [{ bridgeId: 'b-gchat', externalUserId: 'users/1' }];

function services({
  serverPlatforms,
  bridges,
  identities = [],
  canConnect = true,
}: {
  serverPlatforms: readonly string[] | null;
  bridges: RemoteBridge[];
  identities?: LinkedIdentity[];
  canConnect?: boolean;
}): BuddySetupServices {
  return {
    scope: 't1',
    canConnect,
    useBridges: () => ({ data: bridges, isError: false, refetch: async () => undefined }),
    useServerPlatforms: () => serverPlatforms,
    useIdentities: () => ({ identities, error: null, refresh: () => {} }),
    resume: async () => null,
    handOff: vi.fn(),
    refusalOf: () => null,
    failureText: (_cause, fallback) => fallback,
    roomChannel: async () => ({ channelName: null, channelUrl: null, createdAt: null }),
    steps: {
      kind: 'dialog',
      renderConnect: ({ platform }) => <p>Connect screen for {platform}</p>,
      renderLinkAccount: () => <p>Link screen</p>,
    },
    manageLinkedAccounts: () => {},
    openChannel: vi.fn(),
    channelInBrowser: () => null,
    stay: { icon: null, name: 'Switch', message: 'I stay' },
    stayed: false,
    onStay: () => {},
    bridgeIcon: () => null,
    platformLabel: (bridgeType) => (bridgeType === 'google_chat' ? 'Google Chat' : bridgeType),
    info: null,
    inviteCommand: () => <code>!invite-agent @switch-buddy-ada</code>,
    checklist: () => null,
    useTalking: () => ({ inGroup: false, inChannel: false }),
    createdSince: () => null,
    manageTeams: null,
  };
}

function renderCards(given: BuddySetupServices) {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <BuddySetupCards
        services={given}
        agentId="a1"
        agentName="switch-buddy-ada"
        openOnBridgeId={null}
      />
    </QueryClientProvider>
  );
}

/** The names on the tiles, in order, staying here included. */
function tileNames(): string[] {
  return [...screen.getByTestId('buddy-setup-cards').querySelectorAll('.grid > button')].map(
    (tile) => tile.querySelector('.font-semibold')?.textContent ?? ''
  );
}

describe('BuddySetupCards and Google Chat', () => {
  it('has no Google Chat tile on a server that does not list it', async () => {
    renderCards(services({ serverPlatforms: ['slack', 'telegram'], bridges: [] }));

    await screen.findByText('Where does your team chat?');
    expect(tileNames()).toEqual(['Slack', 'Microsoft Teams', 'Discord', 'Telegram', 'Switch']);
  });

  it('has no Google Chat tile while the server list is unread', async () => {
    renderCards(services({ serverPlatforms: null, bridges: [] }));

    await screen.findByText('Where does your team chat?');
    expect(tileNames()).not.toContain('Google Chat');
  });

  it('offers an admin a Google Chat tile, last, on a server that lists it', async () => {
    renderCards(
      services({ serverPlatforms: ['slack', 'google_chat', 'whatsapp', 'zulip'], bridges: [] })
    );

    await screen.findByText('Where does your team chat?');
    expect(tileNames()).toEqual([
      'Slack',
      'Microsoft Teams',
      'Discord',
      'Telegram',
      'Google Chat',
      'Switch',
    ]);
    expect(screen.getByText('Spaces & direct chats')).toBeTruthy();
  });

  it('opens the connect screen on Google Chat for an admin who picks it', async () => {
    renderCards(services({ serverPlatforms: ['google_chat'], bridges: [] }));

    fireEvent.click(await screen.findByRole('button', { name: /Google Chat/ }));
    fireEvent.click(await screen.findByRole('button', { name: 'Connect Google Chat' }));

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('Connect screen for google_chat')).toBeTruthy();
  });

  it('never offers a member Google Chat to connect', async () => {
    renderCards(
      services({ serverPlatforms: ['google_chat'], bridges: [SLACK], canConnect: false })
    );

    await screen.findByText('Where does your team chat?');
    expect(tileNames()).toEqual(['Slack', 'Switch']);
  });

  it('says to open a direct chat with the Switch app before linking', async () => {
    renderCards(services({ serverPlatforms: ['google_chat'], bridges: [GOOGLE_CHAT] }));

    expect(await screen.findByText('Link your Google Chat account')).toBeTruthy();
    expect(
      screen.getByText(
        'So I recognise you in Acme Google Chat. First open a direct chat with the Switch app in Google Chat (New chat, then find the app by its name) and send it any message, so Switch can find you and confirm the link there.'
      )
    ).toBeTruthy();
  });

  it('guides to the direct chat with the Switch app once linked, with no hand-off', async () => {
    const given = services({
      serverPlatforms: ['google_chat'],
      bridges: [GOOGLE_CHAT],
      identities: LINKED,
    });
    renderCards(given);

    expect(await screen.findByText('Continue in Google Chat')).toBeTruthy();
    expect(
      screen.getByText(
        'Send this in your direct chat with the Switch app in Google Chat. Then mention switch-buddy-ada there with a short note on what you work on. To use a space instead, add the Switch app to it (Add apps) and mention the Switch app in every message there, this one included: in a space, Google Chat hands Switch only messages that mention it.'
      )
    ).toBeTruthy();
    expect(screen.getByText('!invite-agent @switch-buddy-ada')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /and continue/ })).toBeNull();
    expect(given.handOff).not.toHaveBeenCalled();
  });

  it('walks a connection of it through even when the server list could not be read', async () => {
    renderCards(services({ serverPlatforms: null, bridges: [GOOGLE_CHAT], identities: LINKED }));

    expect(await screen.findByText('Continue in Google Chat')).toBeTruthy();
    expect(screen.queryByText(/setup here covers/)).toBeNull();
  });

  it('leaves the link card of the other apps as it was', async () => {
    renderCards(services({ serverPlatforms: ['google_chat'], bridges: [SLACK] }));

    expect(await screen.findByText('So I recognise you in Acme Slack.')).toBeTruthy();
  });
});
