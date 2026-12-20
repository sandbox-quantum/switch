import { describe, expect, it } from 'vitest';
import type { GrantableService, ServiceGrant } from '../contracts/service-grants';
import {
  agentConnectionCards,
  connectionCardBlockedReason,
  connectionCardDetail,
  connectionCardStatus,
  connectionCardTrouble,
  noConnectorsSetUp,
  ownerOnlyRequest,
  ownerOnlyWarningText,
  showsOwnerOnlyWarning,
  unconnectedNote,
} from './agent-connections';

function service(slug: string, overrides: Partial<GrantableService> = {}): GrantableService {
  return {
    slug,
    name: slug[0].toUpperCase() + slug.slice(1),
    description: `What ${slug} is.`,
    enabled: true,
    connectable: true,
    status: 'connected',
    unavailable_reason: null,
    read_only_reason: null,
    pass_through: true,
    grant_levels: false,
    levels_from_vendor: false,
    token_lifetime: null,
    key: null,
    workspace_enabled: null,
    custom: null,
    replaced_by: [],
    consent: null,
    connect_levels: [],
    ...overrides,
  };
}

function grant(slug: string, overrides: Partial<ServiceGrant> = {}): ServiceGrant {
  return {
    service: slug,
    name: slug[0].toUpperCase() + slug.slice(1),
    access: 'read',
    resources: {},
    summary: `Uses your ${slug}.`,
    ...overrides,
  };
}

const slugs = (services: GrantableService[], grants: ServiceGrant[]) =>
  agentConnectionCards(services, grants).cards.map((card) => [card.slug, card.kind]);

describe("an agent's connection cards", () => {
  it('has a card for each service you connected, GitHub with its repo picker and the rest on/off', () => {
    expect(
      slugs(
        [service('github', { pass_through: false }), service('atlassian'), service('datadog')],
        []
      )
    ).toEqual([
      ['github', 'github'],
      ['atlassian', 'on-off'],
      ['datadog', 'on-off'],
    ]);
  });

  it('turns GitHub on or off, like the rest, where it was connected with a pasted token', () => {
    expect(slugs([service('github', { pass_through: true }), service('atlassian')], [])).toEqual([
      ['github', 'on-off'],
      ['atlassian', 'on-off'],
    ]);
  });

  it('keeps a card for a connection that needs reconnecting', () => {
    expect(slugs([service('atlassian', { status: 'needs_reauthorization' })], [])).toEqual([
      ['atlassian', 'on-off'],
    ]);
  });

  it('names the services you have not connected instead of giving them cards', () => {
    const { cards, unconnected } = agentConnectionCards(
      [service('datadog'), service('atlassian', { status: 'not_connected' })],
      []
    );
    expect(cards.map((card) => card.slug)).toEqual(['datadog']);
    expect(unconnected).toEqual([{ slug: 'atlassian', name: 'Atlassian' }]);
  });

  it('names only what you could connect and then turn on here', () => {
    const { cards, unconnected } = agentConnectionCards(
      [
        service('datadog', {
          status: 'not_connected',
          connectable: false,
          unavailable_reason: 'Datadog keys do not expire.',
        }),
        service('github', {
          pass_through: false,
          status: 'not_connected',
          connectable: false,
          unavailable_reason: 'GitHub needs an https address.',
        }),
        service('google', {
          status: 'not_connected',
          connectable: false,
          unavailable_reason:
            'Google is not set up here. Whoever runs Switch can set it up in Switch Console, under Settings → Connector apps.',
        }),
        service('box', {
          status: 'not_connected',
          unavailable_reason: 'Box can be connected but not granted.',
        }),
        service('airtable', { status: 'not_connected', workspace_enabled: false }),
        service('atlassian', { status: 'not_connected' }),
      ],
      []
    );
    expect(cards).toEqual([]);
    expect(unconnected).toEqual([{ slug: 'atlassian', name: 'Atlassian' }]);
  });

  it('leaves out coming-soon and switched-off placeholders, and services nothing here can grant', () => {
    const { cards, unconnected } = agentConnectionCards(
      [
        service('notion', { status: 'coming_soon' }),
        service('linear', { enabled: false, status: 'not_connected' }),
        service('gitlab', { pass_through: false }),
      ],
      []
    );
    expect(cards).toEqual([]);
    expect(unconnected).toEqual([]);
  });

  it('does not ask to connect a service others replace, but keeps its card while connected', () => {
    const suite = service('suite', { replaced_by: ['docs'] });
    const { cards, unconnected } = agentConnectionCards(
      [{ ...suite, status: 'not_connected' }, service('docs', { status: 'not_connected' })],
      []
    );
    expect(cards).toEqual([]);
    expect(unconnected).toEqual([{ slug: 'docs', name: 'Docs' }]);
    expect(agentConnectionCards([suite], []).cards.map((card) => card.slug)).toEqual(['suite']);
  });

  it('never hides a grant: one on a disconnected or unlisted service still has a card to remove it', () => {
    expect(
      slugs(
        [
          service('datadog', { status: 'not_connected' }),
          service('gitlab', { pass_through: false }),
        ],
        [grant('datadog'), grant('gitlab'), grant('retired')]
      )
    ).toEqual([
      ['datadog', 'on-off'],
      ['gitlab', 'other'],
      ['retired', 'other'],
    ]);
  });

  it('shows what the agent has: its access level, or off', () => {
    const [github, atlassian, datadog] = agentConnectionCards(
      [service('github', { pass_through: false }), service('atlassian'), service('datadog')],
      [grant('github', { access: 'write' }), grant('atlassian')]
    ).cards;
    expect(connectionCardStatus(github)).toBe('Read and push');
    // A connection at no level Switch knows, such as a pasted key, is just on.
    expect(connectionCardStatus(atlassian)).toBe('On');
    expect(connectionCardStatus(datadog)).toBe('Off');
    const [writes] = agentConnectionCards(
      [service('atlassian', { consent: 'write' })],
      [grant('atlassian', { access: 'write' })]
    ).cards;
    expect(connectionCardStatus(writes)).toBe('Read and write');
    const [readOnly] = agentConnectionCards(
      [service('atlassian', { consent: 'write', read_only_reason: 'Agents may only read here.' })],
      [grant('atlassian', { access: 'write' })]
    ).cards;
    expect(connectionCardStatus(readOnly)).toBe('Read');
    const [connectedAtRead] = agentConnectionCards(
      [service('atlassian', { consent: 'read' })],
      [grant('atlassian', { access: 'write' })]
    ).cards;
    expect(connectionCardStatus(connectedAtRead)).toBe('Read');
  });

  it('shows an on/off grant at the level its connection was raised to', () => {
    const [raised] = agentConnectionCards(
      [service('google-docs', { consent: 'write' })],
      [grant('google-docs', { access: 'read' })]
    ).cards;
    expect(connectionCardStatus(raised)).toBe('Read and write');
  });

  it('shows a leveled on/off grant by its level', () => {
    const [read, write] = agentConnectionCards(
      [service('stripe', { grant_levels: true }), service('sentry', { grant_levels: true })],
      [grant('stripe', { access: 'read' }), grant('sentry', { access: 'write' })]
    ).cards;
    expect([read.kind, write.kind]).toEqual(['on-off', 'on-off']);
    expect(connectionCardStatus(read)).toBe('Read');
    expect(connectionCardStatus(write)).toBe('Read and write');
  });

  it('marks a GitHub grant short of its repositories, and one made as another account', () => {
    const reach = (state: 'ok' | 'partial' | 'no_access', missing: number) => ({
      state,
      repositories: [1, 2, 3, 4].map((id) => ({
        id,
        state: id <= missing ? ('missing' as const) : ('ok' as const),
      })),
    });
    const [partial, none, ok, changed] = agentConnectionCards(
      [service('github', { pass_through: false }), service('atlassian')],
      [
        grant('github', { reach: reach('partial', 1) }),
        grant('atlassian', { account_changed: true }),
      ]
    ).cards.flatMap((card) =>
      card.slug === 'github'
        ? [
            card,
            { ...card, grant: grant('github', { reach: reach('no_access', 4) }) },
            { ...card, grant: grant('github', { reach: reach('ok', 0) }) },
          ]
        : [card]
    );
    expect(connectionCardTrouble(partial)).toEqual({
      label: 'Partial access',
      short: 'It reaches 3 of its 4 repositories.',
    });
    expect(connectionCardTrouble(none)).toEqual({
      label: 'No access',
      short: "It can't reach any of its repositories now.",
    });
    expect(connectionCardTrouble(ok)).toBeNull();
    // Changed or removed from its grant card, which says why.
    expect(connectionCardTrouble(changed)).toEqual({ label: 'No access', short: null });
  });

  it('marks a service needing reauthorization as Reconnect needed, with or without a grant', () => {
    const [granted, ungranted] = agentConnectionCards(
      [
        service('launchdarkly', { name: 'LaunchDarkly', status: 'needs_reauthorization' }),
        service('google', { name: 'Google', status: 'needs_reauthorization' }),
      ],
      [grant('launchdarkly', { access: 'write' })]
    ).cards;
    expect(connectionCardTrouble(granted)).toEqual({ label: 'Reconnect needed', short: null });
    expect(connectionCardDetail(granted)).toBe(
      'Your LaunchDarkly sign-in expired. Reconnect it to restore access.'
    );
    expect(connectionCardTrouble(ungranted)).toEqual({ label: 'Reconnect needed', short: null });
  });

  it("says what a grant does, else why it can't be turned on, else what the service is", () => {
    const [granted, unavailable, stale, plain] = agentConnectionCards(
      [
        service('atlassian'),
        service('datadog', { unavailable_reason: 'Maintenance' }),
        service('google', { status: 'needs_reauthorization' }),
        service('box'),
      ],
      [grant('atlassian')]
    ).cards;
    expect(connectionCardDetail(granted)).toBe('Uses your atlassian.');
    expect(connectionCardDetail(unavailable)).toBe('Maintenance');
    expect(connectionCardDetail(stale)).toBe(
      'Your Google connection needs reconnecting. Reconnect it from Connectors.'
    );
    expect(connectionCardDetail(plain)).toBe('What box is.');
  });

  it('shows a grant made for another account as off, and says why', () => {
    const [changed] = agentConnectionCards(
      [service('atlassian')],
      [grant('atlassian', { account_changed: true })]
    ).cards;
    expect(connectionCardStatus(changed)).toBe('Off');
    expect(connectionCardDetail(changed)).toBe(
      'This was granted for another Atlassian account, so it gives no access now. Turn it on again for the account connected now.'
    );
  });

  it('names only the controls a GitHub or other card has for a grant made for another account', () => {
    const [github, gitlab] = agentConnectionCards(
      [service('github', { pass_through: false }), service('gitlab', { pass_through: false })],
      [grant('github', { account_changed: true }), grant('gitlab', { account_changed: true })]
    ).cards;
    expect(connectionCardDetail(github)).toBe(
      'This was granted for another Github account, so it gives no access now. Change it, or remove it.'
    );
    expect(connectionCardDetail(gitlab)).toBe(
      'This was granted for another Gitlab account, so it gives no access now. Remove it.'
    );
  });

  it('says when the workspace or the server stops a service, even one turned on', () => {
    const [off, stopped] = agentConnectionCards(
      [
        service('atlassian', { workspace_enabled: false }),
        service('box', { unavailable_reason: 'Maintenance' }),
      ],
      [grant('box')]
    ).cards;
    expect(connectionCardDetail(off)).toBe(
      'Atlassian is not enabled in this workspace. Ask a workspace admin; they switch it on under Connectors.'
    );
    expect(connectionCardStatus(stopped)).toBe('On');
    expect(connectionCardDetail(stopped)).toBe('Maintenance');
  });

  it('gives its drawer the reason the card says, and none for a service nothing stops', () => {
    const [github, stopped, stale, retired] = agentConnectionCards(
      [
        service('github', { name: 'GitHub', pass_through: false, workspace_enabled: false }),
        service('box', { unavailable_reason: 'Maintenance' }),
        service('google', { status: 'needs_reauthorization' }),
      ],
      [grant('github', { access: 'write' }), grant('box'), grant('retired')]
    ).cards;
    expect(connectionCardBlockedReason(github)).toBe(connectionCardDetail(github));
    expect(connectionCardBlockedReason(github)).toBe(
      'GitHub is not enabled in this workspace. Ask a workspace admin; they switch it on under Connectors.'
    );
    expect(connectionCardBlockedReason(stopped)).toBe('Maintenance');
    expect(connectionCardBlockedReason(stale)).toBeNull();
    expect(connectionCardBlockedReason(retired)).toBeNull();
  });

  it('says why a write grant gets nothing where the server lets agents read only', () => {
    const reason = "Switch's GitHub App lets agents read only.";
    const github = service('github', { pass_through: false, read_only_reason: reason });
    const [writes] = agentConnectionCards(
      [github],
      [grant('github', { access: 'write', summary: 'Pushes to 1 repository.' })]
    ).cards;
    const [reads] = agentConnectionCards(
      [github],
      [grant('github', { summary: 'Reads 1 repository.' })]
    ).cards;
    expect(connectionCardStatus(writes)).toBe('Read and push');
    expect(connectionCardDetail(writes)).toBe(reason);
    expect(connectionCardDetail(reads)).toBe('Reads 1 repository.');
  });
});

describe('the note naming unconnected services', () => {
  it('sends them to Connectors', () => {
    const atlassian = { slug: 'atlassian', name: 'Atlassian' };
    expect(unconnectedNote([atlassian])).toBe(
      'Not connected yet. Connect it in Connectors to turn it on here.'
    );
    expect(unconnectedNote([atlassian, { slug: 'linear', name: 'Linear' }])).toBe(
      'Not connected yet. Connect one in Connectors to turn it on here.'
    );
  });

  it('is absent when everything is connected', () => {
    expect(unconnectedNote([])).toBeNull();
  });
});

describe('whether the owner has any connector set up', () => {
  it('is none while every service is unconnected or coming soon', () => {
    expect(
      noConnectorsSetUp([
        service('atlassian', { status: 'not_connected' }),
        service('notion', { status: 'coming_soon' }),
      ])
    ).toBe(true);
    expect(noConnectorsSetUp([])).toBe(true);
  });

  it('counts a connection that needs reconnecting as set up', () => {
    expect(
      noConnectorsSetUp([
        service('atlassian', { status: 'not_connected' }),
        service('datadog', { status: 'needs_reauthorization' }),
      ])
    ).toBe(false);
    expect(noConnectorsSetUp([service('github', { status: 'connected' })])).toBe(false);
  });
});

describe('the owner-only warning', () => {
  it('shows for an open agent that holds a grant', () => {
    expect(showsOwnerOnlyWarning({ addressing_open: true, grants: [grant('datadog')] })).toBe(true);
  });

  it('does not show for an owner-only agent, or an open one with nothing granted', () => {
    expect(showsOwnerOnlyWarning({ addressing_open: false, grants: [grant('datadog')] })).toBe(
      false
    );
    expect(showsOwnerOnlyWarning({ addressing_open: true, grants: [] })).toBe(false);
  });

  it('says owner-only means only you can address it, and what it still does in shared rooms', () => {
    expect(ownerOnlyWarningText('m2')).toBe(
      'Anyone who can address m2 can have it use these grants. Owner-only stops that: only you can address it. It still reads what others write in shared rooms and posts results there.'
    );
  });

  it("makes the agent its owner's alone, not reachable through the owner's other agents", () => {
    const request = ownerOnlyRequest('workspace', 'agent');
    expect(request).toMatchObject({ workspaceId: 'workspace', agentId: 'agent' });
    expect(request.policy.rules).toHaveLength(1);
    expect(request.policy.rules[0]).toMatchObject({ owner: true, owner_agents: false, agents: [] });
  });
});
