import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ChatSummary } from '../contracts/chats';
import type { LinkedIdentity, RemoteBridge } from '../model/buddy-setup-step';
import { type BuddySetupServices, BuddySetupCards } from './buddy-setup-cards';

afterEach(cleanup);

const TEAMS: RemoteBridge = {
  id: 'b-teams',
  type: 'teams',
  displayName: 'Acme Teams',
  status: 'active',
  directorySearchSupported: true,
  channelCreationBlocker: null,
  teamPlacementSupported: true,
};

const NO_TEAM = 'No default team is set for this Teams messaging app.';

const CHAT = { roomId: 'r-teams', name: 'switch-buddy-ada · Acme Teams' } as unknown as ChatSummary;
const CHAT_LINK = 'https://teams.microsoft.com/l/chat/0/0?users=28:app&tenantId=t';
const LINKED: LinkedIdentity[] = [{ bridgeId: 'b-teams', externalUserId: 'aad-1' }];

function services({
  bridge,
  resume,
  handOff,
  refusalOf = () => null,
}: {
  bridge: RemoteBridge;
  resume: () => Promise<ChatSummary | null>;
  handOff: () => Promise<ChatSummary>;
  refusalOf?: BuddySetupServices['refusalOf'];
}): BuddySetupServices {
  return {
    scope: 't1',
    canConnect: true,
    useBridges: () => ({ data: [bridge], isError: false, refetch: async () => undefined }),
    useServerPlatforms: () => null,
    useIdentities: () => ({ identities: LINKED, error: null, refresh: () => {} }),
    resume,
    handOff,
    refusalOf,
    failureText: (cause, fallback) => (cause instanceof Error ? cause.message : fallback),
    // A one-to-one chat has no name of its own.
    roomChannel: async () => ({ channelName: null, channelUrl: CHAT_LINK, createdAt: null }),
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
    inviteCommand: () => <code>!invite-agent @switch-buddy-ada</code>,
    checklist: () => null,
    useTalking: () => ({ inGroup: false, inChannel: false }),
    createdSince: () => null,
    manageTeams: null,
  };
}

function renderCards(given: BuddySetupServices, openOnBridgeId: string | null = null) {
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

describe('BuddySetupCards on Microsoft Teams', () => {
  it('offers to open a chat with the Switch app, not a private channel', async () => {
    renderCards(services({ bridge: TEAMS, resume: async () => null, handOff: async () => CHAT }));

    expect(await screen.findByText('Continue in a Microsoft Teams chat')).toBeTruthy();
    expect(
      screen.getByText(
        'I’ll open a chat with you in Microsoft Teams, through the Switch app, and continue there.'
      )
    ).toBeTruthy();
    expect(screen.getByRole('button', { name: /Open chat and continue/ })).toBeTruthy();
    expect(screen.queryByText(/private Microsoft Teams channel/)).toBeNull();
    expect(screen.queryByText('!invite-agent @switch-buddy-ada')).toBeNull();
  });

  it('hands off and folds into the chat, with a link that opens it', async () => {
    let made = false;
    const given = services({
      bridge: TEAMS,
      resume: async () => (made ? CHAT : null),
      handOff: async () => {
        made = true;
        return CHAT;
      },
    });
    renderCards(given);

    fireEvent.click(await screen.findByRole('button', { name: /Open chat and continue/ }));

    expect(await screen.findByText('Microsoft Teams chat ready')).toBeTruthy();
    expect(screen.getByText('Chat with the Switch app')).toBeTruthy();
    expect(screen.getByText(/only you and switch-buddy-ada are in it/)).toBeTruthy();
    fireEvent.click(await screen.findByRole('button', { name: /Open Microsoft Teams/ }));
    expect(given.openChannel).toHaveBeenCalledWith(CHAT_LINK, 'Microsoft Teams');
  });

  it('says the chat with the Switch app is already a room, and how to go on', async () => {
    const inUse = new Error('in use');
    const message =
      'Your chat with the Switch app in Microsoft Teams is already a room in Switch with other agents.';
    renderCards(
      services({
        bridge: TEAMS,
        resume: async () => null,
        handOff: async () => {
          throw inUse;
        },
        refusalOf: (cause) => (cause === inUse ? { code: 'CHAT_IN_USE', message } : null),
      })
    );

    fireEvent.click(await screen.findByRole('button', { name: /Open chat and continue/ }));

    expect(
      await screen.findByText('Your Microsoft Teams chat with the Switch app is already a room')
    ).toBeTruthy();
    expect(screen.getByText(message)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Retry' })).toBeTruthy();
  });

  it('says why the chat was not opened', async () => {
    renderCards(
      services({
        bridge: TEAMS,
        resume: async () => null,
        handOff: async () => {
          throw new Error('Switch is in no team you are a member of.');
        },
      })
    );

    fireEvent.click(await screen.findByRole('button', { name: /Open chat and continue/ }));

    expect(await screen.findByText('Switch is in no team you are a member of.')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy();
  });

  it('says why when resuming a hand-off that failed fails again, not just that Switch did not answer', async () => {
    renderCards(
      services({
        bridge: TEAMS,
        resume: async () => {
          throw new Error('Switch is in no team you are a member of.');
        },
        handOff: async () => CHAT,
      })
    );

    expect(await screen.findByText('Couldn’t check Microsoft Teams')).toBeTruthy();
    expect(screen.getByText('Switch is in no team you are a member of.')).toBeTruthy();
    expect(screen.queryByText('Switch did not answer.')).toBeNull();
  });

  it('guides by invite while the connection has no default team', async () => {
    renderCards(
      services({
        bridge: { ...TEAMS, channelCreationBlocker: NO_TEAM },
        resume: async () => null,
        handOff: async () => CHAT,
      })
    );

    expect(await screen.findByText('Continue in Microsoft Teams')).toBeTruthy();
    expect(screen.getByText('!invite-agent @switch-buddy-ada')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Open chat and continue/ })).toBeNull();
  });

  it('walks through to the chat for an app just linked elsewhere', async () => {
    renderCards(
      services({ bridge: TEAMS, resume: async () => CHAT, handOff: async () => CHAT }),
      'b-teams'
    );

    const dialog = await screen.findByRole('dialog');
    expect(await within(dialog).findByText('Your Microsoft Teams chat is ready')).toBeTruthy();
    expect(
      within(dialog).getByText(
        'It’s your chat with the Switch app, where only you and switch-buddy-ada are. Just reply there, no @ needed.'
      )
    ).toBeTruthy();
  });
});
