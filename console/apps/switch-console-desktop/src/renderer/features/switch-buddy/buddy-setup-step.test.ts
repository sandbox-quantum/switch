import type { ChatSummary } from '@switch-console/chat-ui/contracts/chats';
import {
  BUDDY_PLATFORMS,
  buddyBridge,
  buddyHandedOffPlatform,
  buddyHandoffSpace,
  buddyPlatform,
  buddyPlatforms,
  buddyResumeBridges,
  buddySetupCardsEnabled,
  buddySetupStep,
  buddyTiles,
} from '@switch-console/chat-ui/model/buddy-setup-step';
import { describe, expect, it } from 'vitest';
import type { LinkedIdentity, RemoteBridge } from '@shared/core/switch-servers/switch-servers';
import { RpcError } from '@shared/lib/ipc/rpc-error';
import { buddyHandoffRefusal } from './buddy-setup-step';

const slack = {
  id: 'b-1',
  type: 'slack',
  status: 'active',
  channelCreationBlocker: null,
} as RemoteBridge;
const slack2 = { ...slack, id: 'b-2' } as RemoteBridge;
const teams = {
  id: 'b-3',
  type: 'teams',
  status: 'active',
  directorySearchSupported: true,
  channelCreationBlocker: null,
} as RemoteBridge;
// Switch is in no team on it yet, so it has no default team.
const teamlessTeams = {
  ...teams,
  channelCreationBlocker: 'No default team is set for this Teams messaging app.',
} as RemoteBridge;
const telegram = {
  id: 'b-4',
  type: 'telegram',
  status: 'active',
  directorySearchSupported: false,
} as RemoteBridge;
const discord = {
  id: 'b-5',
  type: 'discord',
  status: 'active',
  channelCreationBlocker: null,
} as RemoteBridge;
// Its account search finds people by name, so it links as Slack does; Switch
// opens no chat there, and this connection holds no sign-in to make a space.
const googleChat = {
  id: 'b-8',
  type: 'google_chat',
  status: 'active',
  directorySearchSupported: true,
  channelCreationBlocker: 'Creating a space needs a person signed in on this connection.',
} as RemoteBridge;
const linked = { bridgeId: 'b-1' } as LinkedIdentity;
const linked2 = { bridgeId: 'b-2' } as LinkedIdentity;
const handedOff = { roomId: 'r-2', channelType: 'direct', bridgeType: 'slack' } as ChatSummary;

const base = {
  platform: 'slack' as const,
  bridges: [],
  identities: [],
  resumes: {},
  chosenBridgeId: null,
  failed: false,
  canConnect: true,
};

describe('buddySetupCardsEnabled', () => {
  it('is on only when the server turns the flag on', () => {
    expect(buddySetupCardsEnabled(undefined)).toBe(false);
    expect(buddySetupCardsEnabled({})).toBe(false);
    expect(buddySetupCardsEnabled({ buddy_slack_handoff: false })).toBe(false);
    expect(buddySetupCardsEnabled({ buddy_slack_handoff: true })).toBe(true);
  });
});

describe('buddySetupStep', () => {
  it('waits for the reads, and says unknown when one failed, never not connected', () => {
    expect(buddySetupStep({ ...base, bridges: null })).toEqual({ kind: 'loading' });
    expect(buddySetupStep({ ...base, bridges: null, failed: true })).toEqual({ kind: 'unknown' });
  });

  it('walks connect, link, resuming, create', () => {
    expect(buddySetupStep(base)).toEqual({ kind: 'connect', platform: 'slack' });
    expect(buddySetupStep({ ...base, bridges: [{ ...slack, status: 'error' }] }).kind).toBe(
      'connect'
    );
    expect(buddySetupStep({ ...base, bridges: [slack], identities: null })).toEqual({
      kind: 'loading',
    });
    expect(buddySetupStep({ ...base, bridges: [slack] })).toEqual({ kind: 'link', bridge: slack });
    expect(buddySetupStep({ ...base, bridges: [slack], identities: [linked] })).toEqual({
      kind: 'resuming',
    });
    expect(
      buddySetupStep({ ...base, bridges: [slack], identities: [linked], resumes: { 'b-1': null } })
    ).toEqual({ kind: 'create', bridge: slack });
  });

  it('offers to create, never assumes, when no hand-off was started, even with a Slack chat made by hand', () => {
    expect(
      buddySetupStep({
        ...base,
        bridges: [slack, slack2],
        identities: [linked, linked2],
        resumes: { 'b-1': null, 'b-2': null },
      })
    ).toEqual({ kind: 'create', bridge: slack });
  });

  it('is done with the room of the hand-off on whichever connection made it', () => {
    expect(
      buddySetupStep({
        ...base,
        bridges: [slack, slack2],
        identities: [linked, linked2],
        resumes: { 'b-1': null, 'b-2': handedOff },
      })
    ).toEqual({ kind: 'done', chat: handedOff });
  });

  it('says unknown when a resume failed', () => {
    expect(
      buddySetupStep({
        ...base,
        bridges: [slack],
        identities: [linked],
        resumes: { 'b-1': 'failed' },
      })
    ).toEqual({ kind: 'unknown' });
  });

  it('asks for a choice when none was made and nothing is connected', () => {
    expect(buddySetupStep({ ...base, platform: null })).toEqual({ kind: 'choose' });
  });

  it('never asks someone who may not connect an app to connect one: they choose again', () => {
    const member = { ...base, canConnect: false };
    expect(buddySetupStep(member)).toEqual({ kind: 'choose' });
    expect(buddySetupStep({ ...member, bridges: [{ ...slack, status: 'error' }] })).toEqual({
      kind: 'choose',
    });
    expect(buddySetupStep({ ...member, platform: 'teams', bridges: [slack] })).toEqual({
      kind: 'choose',
    });
    expect(buddySetupStep({ ...member, bridges: [slack] })).toEqual({
      kind: 'link',
      bridge: slack,
    });
    expect(buddySetupStep({ ...member, bridges: null })).toEqual({ kind: 'loading' });
    expect(buddySetupStep({ ...member, bridges: null, failed: true })).toEqual({ kind: 'unknown' });
  });

  it('walks Teams through connect and link to opening its chat with the Switch app, on its own connection only', () => {
    const teamsBase = { ...base, platform: 'teams' as const, bridges: [slack] };
    const linkedTeams = { bridgeId: 'b-3' } as LinkedIdentity;
    expect(buddySetupStep(teamsBase)).toEqual({ kind: 'connect', platform: 'teams' });
    expect(buddySetupStep({ ...teamsBase, bridges: [slack, teams] })).toEqual({
      kind: 'link',
      bridge: teams,
    });
    expect(
      buddySetupStep({ ...teamsBase, bridges: [slack, teams], identities: [linkedTeams] })
    ).toEqual({ kind: 'resuming' });
    expect(
      buddySetupStep({
        ...teamsBase,
        bridges: [slack, teams],
        identities: [linked, linkedTeams],
        resumes: { 'b-1': handedOff, 'b-3': null },
      })
    ).toEqual({ kind: 'create', bridge: teams });
  });

  it('guides Teams by invite while it has no default team, yet finds a hand-off already made', () => {
    const teamless = {
      ...base,
      platform: 'teams' as const,
      bridges: [teamlessTeams],
      identities: [{ bridgeId: 'b-3' } as LinkedIdentity],
    };
    expect(buddySetupStep({ ...teamless, resumes: { 'b-3': null } })).toEqual({
      kind: 'guide',
      bridge: teamlessTeams,
    });
    const chat = { roomId: 'r-3', channelType: 'direct', bridgeType: 'teams' } as ChatSummary;
    expect(buddySetupStep({ ...teamless, resumes: { 'b-3': chat } })).toEqual({
      kind: 'done',
      chat,
    });
    expect(buddySetupStep({ ...teamless, resumes: { 'b-3': 'failed' } })).toEqual({
      kind: 'unknown',
    });
  });

  it('walks Telegram through one checklist, linked or not, since it has no directory', () => {
    const telegramBase = { ...base, platform: 'telegram' as const };
    expect(buddySetupStep(telegramBase)).toEqual({ kind: 'connect', platform: 'telegram' });
    expect(buddySetupStep({ ...telegramBase, bridges: [telegram] })).toEqual({
      kind: 'checklist',
      bridge: telegram,
    });
    expect(
      buddySetupStep({
        ...telegramBase,
        bridges: [telegram],
        identities: [{ bridgeId: 'b-4' } as LinkedIdentity],
      })
    ).toEqual({ kind: 'checklist', bridge: telegram });
  });
  it('walks Discord to the same private channel hand-off as Slack, on its own connections only', () => {
    const discordBase = { ...base, platform: 'discord' as const };
    const linkedDiscord = { bridgeId: 'b-5' } as LinkedIdentity;
    expect(buddySetupStep({ ...discordBase, bridges: [slack] })).toEqual({
      kind: 'connect',
      platform: 'discord',
    });
    expect(buddySetupStep({ ...discordBase, bridges: [slack, discord] })).toEqual({
      kind: 'link',
      bridge: discord,
    });
    expect(
      buddySetupStep({
        ...discordBase,
        bridges: [slack, discord],
        identities: [linked, linkedDiscord],
        resumes: { 'b-1': handedOff, 'b-5': null },
      })
    ).toEqual({ kind: 'create', bridge: discord });
  });
});

describe('a platform with one connection linked and another not', () => {
  const mixed = { ...base, bridges: [slack, slack2], identities: [linked] };

  it('defaults to the linked one and offers to create there', () => {
    expect(buddySetupStep({ ...mixed, resumes: { 'b-1': null } })).toEqual({
      kind: 'create',
      bridge: slack,
    });
  });

  it('asks to link the unlinked one when it is chosen, and creates on the linked one when that is', () => {
    expect(buddySetupStep({ ...mixed, resumes: { 'b-1': null }, chosenBridgeId: 'b-2' })).toEqual({
      kind: 'link',
      bridge: slack2,
    });
    expect(buddySetupStep({ ...mixed, resumes: { 'b-1': null }, chosenBridgeId: 'b-1' })).toEqual({
      kind: 'create',
      bridge: slack,
    });
  });

  it('shows a hand-off made on one connection, and the other connection its own state when chosen', () => {
    const both = { ...mixed, identities: [linked, linked2] };
    expect(buddySetupStep({ ...both, resumes: { 'b-1': null, 'b-2': handedOff } })).toEqual({
      kind: 'done',
      chat: handedOff,
    });
    expect(
      buddySetupStep({ ...both, resumes: { 'b-1': null, 'b-2': handedOff }, chosenBridgeId: 'b-1' })
    ).toEqual({ kind: 'create', bridge: slack });
    expect(buddySetupStep({ ...mixed, resumes: { 'b-1': handedOff } })).toEqual({
      kind: 'done',
      chat: handedOff,
    });
  });

  it('follows the Teams connection chosen, linked or not', () => {
    const teams2 = { ...teams, id: 'b-6' } as RemoteBridge;
    const teamsMixed = {
      ...base,
      platform: 'teams' as const,
      bridges: [teams2, teams],
      identities: [{ bridgeId: 'b-3' } as LinkedIdentity],
      resumes: { 'b-3': null },
    };
    expect(buddySetupStep(teamsMixed)).toEqual({ kind: 'create', bridge: teams });
    expect(buddySetupStep({ ...teamsMixed, chosenBridgeId: 'b-6' })).toEqual({
      kind: 'link',
      bridge: teams2,
    });
  });
});

describe('buddyBridge', () => {
  it('is the one chosen, else a handed-off one, else a linked one, else the first connected', () => {
    const bridges = [slack, slack2, discord];
    expect(buddyBridge('slack', bridges, [], {}, 'b-2')).toBe(slack2);
    expect(buddyBridge('slack', bridges, [], {}, 'b-5')).toBe(slack);
    expect(buddyBridge('slack', bridges, [linked2], {}, null)).toBe(slack2);
    expect(buddyBridge('slack', bridges, [linked, linked2], { 'b-2': handedOff }, null)).toBe(
      slack2
    );
    expect(buddyBridge('slack', [{ ...slack, status: 'error' }, slack2], [linked], {}, null)).toBe(
      slack2
    );
    expect(buddyBridge('teams', bridges, [], {}, null)).toBeUndefined();
  });
});

describe('buddyResumeBridges', () => {
  it('is the linked, active Slack, Discord and Teams connections, whether Teams has a default team or not', () => {
    expect(
      buddyResumeBridges(
        [slack, teams, discord, { ...slack2, status: 'error' }],
        [
          linked,
          linked2,
          { bridgeId: 'b-3' } as LinkedIdentity,
          { bridgeId: 'b-5' } as LinkedIdentity,
        ]
      )
    ).toEqual([slack, teams, discord]);
    expect(
      buddyResumeBridges(
        [teamlessTeams, telegram],
        [{ bridgeId: 'b-3' } as LinkedIdentity, { bridgeId: 'b-4' } as LinkedIdentity]
      )
    ).toEqual([teamlessTeams]);
  });
});

describe('buddyHandoffSpace', () => {
  it('is a chat with the Switch app on Teams, a private channel elsewhere', () => {
    expect(buddyHandoffSpace('teams')).toBe('chat');
    expect(buddyHandoffSpace('slack')).toBe('channel');
    expect(buddyHandoffSpace('discord')).toBe('channel');
  });
});

describe('buddyPlatform', () => {
  it('is the one picked, else the first app already connected', () => {
    expect(buddyPlatform('teams', [slack], true, BUDDY_PLATFORMS)).toBe('teams');
    expect(buddyPlatform(null, null, true, BUDDY_PLATFORMS)).toBe(null);
    expect(buddyPlatform(null, [], true, BUDDY_PLATFORMS)).toBe(null);
    expect(buddyPlatform(null, [telegram, teams], true, BUDDY_PLATFORMS)).toBe('teams');
    expect(
      buddyPlatform(null, [{ ...slack, status: 'error' }, telegram], true, BUDDY_PLATFORMS)
    ).toBe('telegram');
  });

  it('holds a pick of an app not connected only for someone who may connect it', () => {
    expect(buddyPlatform('teams', [slack], false, BUDDY_PLATFORMS)).toBe('slack');
    expect(buddyPlatform('teams', [], false, BUDDY_PLATFORMS)).toBe(null);
    expect(buddyPlatform('teams', null, false, BUDDY_PLATFORMS)).toBe(null);
    expect(buddyPlatform('slack', [{ ...slack, status: 'error' }], false, BUDDY_PLATFORMS)).toBe(
      null
    );
    expect(buddyPlatform('discord', [slack, discord], false, BUDDY_PLATFORMS)).toBe('discord');
  });
});

describe('buddyTiles', () => {
  const errored = { ...slack, status: 'error' } as RemoteBridge;

  it('offers an admin with apps connected those first, then every other app to connect', () => {
    expect(buddyTiles([discord, telegram], true, BUDDY_PLATFORMS)).toEqual({
      connected: ['discord', 'telegram'],
      toConnect: ['slack', 'teams'],
      inactive: [],
      outsideSetup: [],
    });
  });

  it('offers an admin with nothing connected every app to connect', () => {
    expect(buddyTiles([], true, BUDDY_PLATFORMS)).toEqual({
      connected: [],
      toConnect: ['slack', 'teams', 'discord', 'telegram'],
      inactive: [],
      outsideSetup: [],
    });
  });

  it('offers anyone else only the apps connected, nothing to connect', () => {
    expect(buddyTiles([slack, slack2, telegram], false, BUDDY_PLATFORMS)).toEqual({
      connected: ['slack', 'telegram'],
      toConnect: [],
      inactive: [],
      outsideSetup: [],
    });
  });

  it('offers anyone else nothing when nothing is connected', () => {
    expect(buddyTiles([], false, BUDDY_PLATFORMS)).toEqual({
      connected: [],
      toConnect: [],
      inactive: [],
      outsideSetup: [],
    });
  });

  it('counts an app as connected only by an active connection, naming the stopped ones', () => {
    expect(buddyTiles([errored], false, BUDDY_PLATFORMS)).toEqual({
      connected: [],
      toConnect: [],
      inactive: ['slack'],
      outsideSetup: [],
    });
    expect(buddyTiles([errored], true, BUDDY_PLATFORMS)).toEqual({
      connected: [],
      toConnect: ['slack', 'teams', 'discord', 'telegram'],
      inactive: ['slack'],
      outsideSetup: [],
    });
    expect(buddyTiles([errored, slack2], false, BUDDY_PLATFORMS).connected).toEqual(['slack']);
    expect(buddyTiles([errored, slack2], false, BUDDY_PLATFORMS).inactive).toEqual([]);
  });

  it('names the apps connected that have no tile, each once and only while active, never as a tile', () => {
    const mattermost = { id: 'b-6', type: 'mattermost', status: 'active' } as RemoteBridge;
    const mattermost2 = { ...mattermost, id: 'b-7' } as RemoteBridge;
    expect(buddyTiles([mattermost, mattermost2], false, BUDDY_PLATFORMS)).toEqual({
      connected: [],
      toConnect: [],
      inactive: [],
      outsideSetup: ['mattermost'],
    });
    expect(buddyTiles([mattermost, slack], true, BUDDY_PLATFORMS)).toEqual({
      connected: ['slack'],
      toConnect: ['teams', 'discord', 'telegram'],
      inactive: [],
      outsideSetup: ['mattermost'],
    });
    expect(
      buddyTiles([{ ...mattermost, status: 'error' } as RemoteBridge], false, BUDDY_PLATFORMS)
    ).toEqual({
      connected: [],
      toConnect: [],
      inactive: [],
      outsideSetup: [],
    });
  });
});

describe('buddyPlatforms', () => {
  const fixed = ['slack', 'teams', 'discord', 'telegram'];

  it('is the fixed apps on a server that does not offer Google Chat', () => {
    expect(buddyPlatforms(null, null)).toEqual(fixed);
    expect(buddyPlatforms([], [])).toEqual(fixed);
    expect(buddyPlatforms(['slack', 'mattermost', 'telegram'], [slack, telegram])).toEqual(fixed);
  });

  it('adds Google Chat when the server lists it, and no other platform it lists', () => {
    expect(buddyPlatforms(['slack', 'google_chat', 'whatsapp', 'zulip'], [])).toEqual([
      ...fixed,
      'google_chat',
    ]);
  });

  it('adds Google Chat when the workspace has a connection of it, whatever the list says', () => {
    expect(buddyPlatforms(null, [googleChat])).toEqual([...fixed, 'google_chat']);
    expect(buddyPlatforms(['slack'], [{ ...googleChat, status: 'error' }])).toEqual([
      ...fixed,
      'google_chat',
    ]);
  });
});

describe('Google Chat, on a server that offers it', () => {
  const offered = buddyPlatforms(['google_chat'], null);
  const mine = { bridgeId: 'b-8' } as LinkedIdentity;

  it('has a tile to connect for an admin, after the fixed apps', () => {
    expect(buddyTiles([slack], true, offered)).toEqual({
      connected: ['slack'],
      toConnect: ['teams', 'discord', 'telegram', 'google_chat'],
      inactive: [],
      outsideSetup: [],
    });
  });

  it('is a tile once connected, not an app outside setup', () => {
    expect(buddyTiles([googleChat], false, offered)).toEqual({
      connected: ['google_chat'],
      toConnect: [],
      inactive: [],
      outsideSetup: [],
    });
    expect(buddyPlatform(null, [googleChat], false, offered)).toBe('google_chat');
  });

  it('is an app outside setup, as Mattermost is, where the cards were not told of it', () => {
    expect(buddyTiles([googleChat], false, BUDDY_PLATFORMS).outsideSetup).toEqual(['google_chat']);
    expect(buddyPlatform('google_chat', [googleChat], true, BUDDY_PLATFORMS)).toBe(null);
  });

  it('asks an admin to connect it, then to link, then guides by invite, never a hand-off', () => {
    const on = { ...base, platform: 'google_chat' as const };
    expect(buddySetupStep(on)).toEqual({ kind: 'connect', platform: 'google_chat' });
    expect(buddySetupStep({ ...on, canConnect: false })).toEqual({ kind: 'choose' });
    expect(buddySetupStep({ ...on, bridges: [googleChat] })).toEqual({
      kind: 'link',
      bridge: googleChat,
    });
    expect(buddySetupStep({ ...on, bridges: [googleChat], identities: [mine] })).toEqual({
      kind: 'guide',
      bridge: googleChat,
    });
  });

  it('guides by invite even on a connection that can make a space', () => {
    const signedIn = { ...googleChat, channelCreationBlocker: null } as RemoteBridge;
    expect(
      buddySetupStep({
        ...base,
        platform: 'google_chat',
        bridges: [signedIn],
        identities: [mine],
        resumes: { 'b-8': null },
      })
    ).toEqual({ kind: 'guide', bridge: signedIn });
    expect(buddyResumeBridges([signedIn], [mine])).toEqual([]);
  });
});

describe('buddyHandedOffPlatform', () => {
  it('waits for every app to answer before naming the one handed off in', () => {
    const discordChat = { ...handedOff, bridgeType: 'discord' } as ChatSummary;
    expect(buddyHandedOffPlatform([slack, discord], { 'b-1': null })).toBe(undefined);
    expect(buddyHandedOffPlatform([slack, discord], { 'b-1': null, 'b-5': discordChat })).toBe(
      'discord'
    );
    expect(buddyHandedOffPlatform([slack, discord], { 'b-1': 'failed', 'b-5': null })).toBe(null);
    expect(buddyHandedOffPlatform([], {})).toBe(null);
  });
});

function chatApiError(apiCode: string, message: string) {
  return new RpcError({
    __switchConsoleRpcError: true,
    code: 'ChatApiError',
    message,
    data: { apiCode },
  });
}

describe('buddyHandoffRefusal', () => {
  it('is the linked-account refusals, with the server reason; null for anything else', () => {
    expect(buddyHandoffRefusal(chatApiError('ACCOUNTS_AMBIGUOUS', 'Unlink one.'))).toEqual({
      code: 'ACCOUNTS_AMBIGUOUS',
      message: 'Unlink one.',
    });
    expect(buddyHandoffRefusal(chatApiError('LINKED_ACCOUNT_CHANGED', 'Changed.'))).toEqual({
      code: 'LINKED_ACCOUNT_CHANGED',
      message: 'Changed.',
    });
    expect(buddyHandoffRefusal(chatApiError('NOT_A_MEMBER', 'No.'))).toBeNull();
    expect(buddyHandoffRefusal(new Error('down'))).toBeNull();
  });
});

describe('buddySetupStep refusals', () => {
  it('a refused resume is its own step, never done or create', () => {
    const refusal = { code: 'LINKED_ACCOUNT_CHANGED' as const, message: 'Changed.' };
    expect(
      buddySetupStep({
        ...base,
        bridges: [slack],
        identities: [linked],
        resumes: { 'b-1': refusal },
      })
    ).toEqual({ kind: 'refused', bridge: slack, refusal });
  });
});
