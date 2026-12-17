import { toDiscoverText } from '@switch-console/chat-ui/components/connectors-catalog';
import { reachSummary } from '@switch-console/chat-ui/components/github-repositories';
import { describe, expect, it } from 'vitest';
import {
  type ConnectFlowState,
  allowListHint,
  canCloseConnectFlow,
  connectFlowReducer,
  initialConnectFlow,
  initialSignInChoices,
  lifetimeText,
  pasteAgainMethod,
  connectWays,
  prefilledAccess,
  pasteReady,
  pastedConnection,
  safetyLine,
  signInChoicesReady,
  signInHint,
  signInProgress,
} from '@renderer/features/connectors/connect-flow';
import {
  type ConnectorViewer,
  connectorAppSetUp,
  connectorCardState,
  connectorCardView,
} from '@renderer/features/connectors/connector-card-state';
import {
  disconnectCopy,
  switchOffConfirmation,
  workspaceSwitchNote,
} from '@renderer/features/connectors/connector-copy';
import {
  cardQuickAction,
  connectedAsLine,
  connectorsInTab,
  connectorsPageAccess,
  keyAccessText,
  moreOnDiscover,
  profileConnectAction,
  signInLabel,
  tokenLifetimeLabel,
  workspaceOffNotice,
} from '@renderer/features/connectors/connectors-catalog';
import {
  emptyGitHubGrant,
  githubAccessOptions,
  githubGrantResources,
  withInstallation,
} from '@renderer/features/connectors/github-grant';
import {
  OPEN_AGENT_NOTE,
  addAgentIntro,
  addableAgents,
  agentsSummary,
  agentsUnlistedText,
  noAddableAgentsText,
  noAgentsText,
  offersAddAgent,
  staleGrantsText,
  usesService,
} from '@renderer/features/connectors/grant-agents';
import { workspaceNavViews } from '@renderer/features/sidebar/workspace-nav-views';
import {
  FLAGS_NOT_READ_YET,
  allFeatureFlagsOff,
  type ServerFeatureFlags,
} from '@shared/core/feature-flags/feature-flags';
import type {
  ConnectionCatalogEntry,
  ServicePasteMethod,
} from '@shared/core/switch-servers/connection-catalog';
import { connectorAppsPagePath } from '@shared/core/switch-servers/dashboard-pages';
import { RpcError, serializeRpcError } from '@shared/lib/ipc/rpc-error';

function entry(overrides: Partial<ConnectionCatalogEntry> = {}): ConnectionCatalogEntry {
  return {
    slug: 'example',
    name: 'Example',
    category: 'Project management',
    description: 'Example work items.',
    publisher: null,
    links: null,
    enabled: true,
    auth_type: 'oauth',
    connectable: true,
    status: 'not_connected',
    unavailable_reason: null,
    unavailable_code: null,
    sign_in_unavailable_reason: null,
    server_setup_needed: false,
    read_only_reason: null,
    pass_through: true,
    grant_levels: false,
    levels_from_vendor: false,
    token_lifetime: 3600,
    agent_access_note: null,
    loopback_ports: null,
    key: null,
    sign_in_choices: null,
    paste: [],
    method: null,
    access_note: null,
    reconnect_code: null,
    reconnect_reason: null,
    external_identity: null,
    choices: null,
    consent: null,
    connect_levels: [],
    replaced_by: [],
    access_limit: null,
    app: null,
    workspace_enabled: true,
    organization_locked: false,
    custom: null,
    ...overrides,
  };
}

const MEMBER: ConnectorViewer = {
  operator: false,
  administers: false,
  onThisComputer: false,
  appSetUp: { by: 'operator' },
};

describe('the state a connector card shows', () => {
  it('shows each state on its own', () => {
    expect(connectorCardState(entry({ status: 'coming_soon', enabled: false }), MEMBER).kind).toBe(
      'coming_soon'
    );
    expect(
      connectorCardState(entry({ unavailable_reason: 'Maintenance', connectable: false }), MEMBER)
    ).toMatchObject({ kind: 'unavailable', detail: 'Maintenance' });
    expect(connectorCardState(entry({ workspace_enabled: false }), MEMBER)).toMatchObject({
      kind: 'workspace_off',
      label: 'Off in this workspace',
      detail: 'Ask a workspace admin to turn it on.',
      fix: null,
    });
    expect(connectorCardState(entry({ status: 'needs_reauthorization' }), MEMBER)).toMatchObject({
      kind: 'reconnect',
      label: 'Reconnect needed',
      detail: 'Switch can no longer use your Example connection. Connect again.',
      tone: 'problem',
    });
    expect(connectorCardState(entry({ status: 'connected' }), MEMBER).kind).toBe('connected');
    expect(connectorCardState(entry(), MEMBER).kind).toBe('connect');
  });

  it("says why a connection must be reconnected in the server's words, where it gives them", () => {
    expect(
      connectorCardState(
        entry({
          status: 'needs_reauthorization',
          reconnect_code: 'choices_missing',
          reconnect_reason: 'Example was connected before it asked for a site. Connect it again.',
        }),
        MEMBER
      )
    ).toMatchObject({
      kind: 'reconnect',
      detail: 'Example was connected before it asked for a site. Connect it again.',
    });
  });

  it('reads a server without the workspace switch as on', () => {
    expect(connectorCardState(entry({ workspace_enabled: null }), MEMBER).kind).toBe('connect');
    expect(
      connectorCardState(entry({ workspace_enabled: null, status: 'connected' }), MEMBER).kind
    ).toBe('connected');
  });

  it('picks the first that applies when several do', () => {
    const everything = entry({
      status: 'needs_reauthorization',
      unavailable_reason: 'Maintenance',
      workspace_enabled: false,
    });
    expect(connectorCardState({ ...everything, status: 'coming_soon' }, MEMBER).kind).toBe(
      'coming_soon'
    );
    // The server's reason wins over the workspace's switch.
    expect(connectorCardState(everything, MEMBER).kind).toBe('unavailable');
    // An app to set up: workspace off wins, turn it on first.
    expect(
      connectorCardState(
        entry({
          unavailable_code: 'app_not_set_up',
          unavailable_reason: 'Not set up.',
          workspace_enabled: false,
        }),
        MEMBER
      ).kind
    ).toBe('workspace_off');
    // Other server reasons still win over workspace off.
    expect(
      connectorCardState(
        entry({
          unavailable_code: 'needs_https',
          unavailable_reason: 'Needs https.',
          workspace_enabled: false,
        }),
        MEMBER
      ).kind
    ).toBe('unavailable');
    // Off in the workspace wins over a sign-in that needs renewing.
    expect(connectorCardState({ ...everything, unavailable_reason: null }, MEMBER).kind).toBe(
      'workspace_off'
    );
    expect(
      connectorCardState({ ...everything, unavailable_reason: null, status: 'connected' }, MEMBER)
        .kind
    ).toBe('workspace_off');
  });
});

describe('what each person is told about a connector that cannot be used', () => {
  const OPERATOR: ConnectorViewer = {
    operator: true,
    administers: true,
    onThisComputer: false,
    appSetUp: { by: 'viewer', at: 'settings' },
  };
  const ADMIN: ConnectorViewer = {
    operator: false,
    administers: true,
    onThisComputer: false,
    appSetUp: { by: 'operator' },
  };
  const viewers = { operator: OPERATOR, admin: ADMIN, member: MEMBER };
  const notSetUp = entry({
    connectable: false,
    unavailable_reason: 'Example is not set up on this server.',
    unavailable_code: 'app_not_set_up',
  });

  it('offers the operator to set up an app a pasted token works without', () => {
    const tokenOnly = entry({
      slug: 'github',
      name: 'GitHub',
      sign_in_unavailable_reason: "GitHub's connector app isn't set up on this server yet.",
      server_setup_needed: true,
    });
    expect(connectorCardState(tokenOnly, OPERATOR)).toMatchObject({
      kind: 'connect',
      fix: 'set_up',
    });
    for (const viewer of [ADMIN, MEMBER])
      expect(connectorCardState(tokenOnly, viewer)).toMatchObject({ kind: 'connect', fix: null });
  });
  const github = entry({
    slug: 'github',
    name: 'GitHub',
    connectable: false,
    unavailable_reason: "GitHub can't be used on this server.",
    unavailable_code: 'needs_https',
  });

  it("says a key that never expires is disabled by policy, in the server's words", () => {
    const marketo = entry({
      slug: 'marketo',
      name: 'Marketo',
      auth_type: 'api_key',
      connectable: false,
      unavailable_reason:
        "Marketo only issues keys that never expire, and this Switch server doesn't allow those.",
      unavailable_code: 'key_never_expires',
    });
    for (const viewer of [OPERATOR, ADMIN, MEMBER])
      expect(connectorCardState(marketo, viewer)).toEqual({
        kind: 'unavailable',
        label: 'Disabled by policy',
        detail:
          "Marketo only issues keys that never expire, and this Switch server doesn't allow those.",
        tone: 'muted',
        fix: null,
      });
  });

  it('tells the operator to set the public address, and everyone else whom to ask', () => {
    const airtable = entry({
      slug: 'airtable',
      name: 'Airtable',
      connectable: false,
      unavailable_reason: "Airtable can't be connected on this server.",
      unavailable_code: 'needs_public_url',
    });
    expect(connectorCardState(airtable, OPERATOR).detail).toBe(
      "Airtable sends people back to this server's public address. Set GATEWAY_PUBLIC_URL, then restart Switch."
    );
    for (const viewer of [ADMIN, MEMBER])
      expect(connectorCardState(airtable, viewer)).toEqual({
        kind: 'unavailable',
        label: 'Unavailable',
        detail:
          "Airtable needs the server's public address. Ask whoever runs your Switch server to set it.",
        tone: 'muted',
        fix: null,
      });
  });

  it('offers the operator to set up an app that is not set up', () => {
    expect(connectorCardState(notSetUp, OPERATOR)).toEqual({
      kind: 'needs_setup',
      label: 'Needs setup',
      detail: 'Set up its app once, and everyone on this server can connect Example.',
      tone: 'muted',
      fix: 'set_up',
    });
  });

  it('tells everyone else who sets it up, without a button', () => {
    for (const viewer of [ADMIN, MEMBER])
      expect(connectorCardState(notSetUp, viewer)).toEqual({
        kind: 'unavailable',
        label: 'Unavailable',
        detail: 'Ask whoever runs your Switch server to set it up.',
        tone: 'muted',
        fix: null,
      });
  });

  it('names the app a connector shares, for whoever sets it up and everyone else', () => {
    const docs = {
      ...notSetUp,
      name: 'Google Docs',
      app: { slug: 'google-workspace', name: 'Google' },
    };
    expect(connectorCardState(docs, OPERATOR).detail).toBe(
      'Set up the Google app once, and everyone on this server can connect Google Docs.'
    );
    expect(connectorCardState(docs, MEMBER).detail).toBe(
      'Ask whoever runs your Switch server to set up the Google app.'
    );
  });

  it('offers Set up to whoever the server says may, operator or not', () => {
    const orgAdmin: ConnectorViewer = {
      ...ADMIN,
      appSetUp: { by: 'viewer', at: 'organization-settings' },
    };
    expect(connectorCardState(notSetUp, orgAdmin)).toMatchObject({
      kind: 'needs_setup',
      fix: 'set_up',
    });
  });

  it("sends anyone who may not set it up to their organization's admin, where its admins do", () => {
    for (const viewer of [ADMIN, MEMBER])
      expect(
        connectorCardState(notSetUp, { ...viewer, appSetUp: { by: 'organization-admin' } })
      ).toEqual({
        kind: 'unavailable',
        label: 'Unavailable',
        detail:
          'An admin of your organization sets it up in Organization settings › Connector apps.',
        tone: 'muted',
        fix: null,
      });
  });

  it('names the command to anyone the server says may not set it up on the web', () => {
    for (const viewer of [ADMIN, MEMBER])
      expect(connectorCardState(notSetUp, { ...viewer, appSetUp: { by: 'command' } })).toEqual({
        kind: 'unavailable',
        label: 'Unavailable',
        detail:
          'Whoever runs your Switch server sets up its app with the switch-connector-apps command, where Switch runs.',
        tone: 'muted',
        fix: null,
      });
  });

  it('offers nobody a fix for a service that cannot work on this server', () => {
    for (const viewer of Object.values(viewers))
      expect(connectorCardState(github, viewer)).toMatchObject({
        kind: 'unavailable',
        label: 'Unavailable',
        detail:
          "GitHub needs a server with an https address, or one on this computer, so it can't work on this one.",
        fix: null,
      });
  });

  it("points at this computer's own GitHub sign-in where the server runs on it", () => {
    const here = { ...MEMBER, onThisComputer: true };
    expect(connectorCardState(github, here).detail).toBe(
      "GitHub needs this server's address to be https, or http at localhost or 127.0.0.1, so it can't work on this one. Agents can use this computer's own GitHub sign-in (gh or git) instead."
    );
    // Only GitHub has a sign-in of its own on the computer to fall back on.
    expect(connectorCardState({ ...github, slug: 'example', name: 'Example' }, here).detail).toBe(
      "Example needs a server with an https address, or one on this computer, so it can't work on this one."
    );
  });

  it('shows any other reason as the server words it, to everyone', () => {
    for (const code of ['switched_off', 'not_set_up', 'not_fully_set_up'] as const)
      for (const viewer of Object.values(viewers))
        expect(
          connectorCardState(
            entry({ unavailable_reason: 'Maintenance', unavailable_code: code }),
            viewer
          )
        ).toMatchObject({ kind: 'unavailable', detail: 'Maintenance', fix: null });
  });

  it('shows the reason as it is from a server that sends no code, guessing nothing', () => {
    const older = entry({
      connectable: false,
      unavailable_reason:
        'Example is not set up on this server. Ask whoever runs your Switch server to add it under Connectors in the Switch dashboard.',
    });
    for (const viewer of Object.values(viewers))
      expect(connectorCardState(older, viewer)).toMatchObject({
        kind: 'unavailable',
        detail: older.unavailable_reason,
        fix: null,
      });
  });

  it('offers workspace admins, and the operator, to turn on a service the workspace has off', () => {
    const off = entry({ workspace_enabled: false });
    for (const viewer of [OPERATOR, ADMIN])
      expect(connectorCardState(off, viewer)).toEqual({
        kind: 'workspace_off',
        label: 'Off in this workspace',
        detail: 'Turn it on so people in this workspace can connect it.',
        tone: 'muted',
        fix: 'turn_on',
      });
    expect(connectorCardState(off, MEMBER)).toMatchObject({
      detail: 'Ask a workspace admin to turn it on.',
      fix: null,
    });
  });

  it('offers no one Turn on for a service the organization locked off', () => {
    const locked = entry({ workspace_enabled: false, organization_locked: true });
    for (const viewer of [OPERATOR, ADMIN, MEMBER]) {
      expect(connectorCardState(locked, viewer)).toEqual({
        kind: 'workspace_off',
        label: 'Off in this workspace',
        detail: 'Set by your organization.',
        tone: 'muted',
        fix: null,
      });
      expect(cardQuickAction(locked, connectorCardState(locked, viewer))).toBeNull();
    }
  });

  it('treats a service the organization locked on as on', () => {
    const locked = entry({ workspace_enabled: true, organization_locked: true });
    expect(workspaceOffNotice(locked, true)).toBeNull();
    const state = connectorCardState(locked, ADMIN);
    expect(state.fix).not.toBe('turn_on');
    expect(state.kind).not.toBe('workspace_off');
  });

  it('puts the fix on the card in place of Connect, and nothing where there is none', () => {
    const quick = (item: ConnectionCatalogEntry, viewer: ConnectorViewer) =>
      cardQuickAction(item, connectorCardState(item, viewer));
    expect(quick(notSetUp, OPERATOR)).toBe('set_up');
    expect(quick(notSetUp, MEMBER)).toBeNull();
    expect(quick(github, OPERATOR)).toBeNull();
    expect(quick(entry({ workspace_enabled: false }), ADMIN)).toBe('turn_on');
    expect(quick(entry({ workspace_enabled: false }), MEMBER)).toBeNull();
    // An app to set up waits on the workspace's switch. Other server reasons win.
    expect(quick({ ...notSetUp, workspace_enabled: false }, OPERATOR)).toBe('turn_on');
    expect(quick({ ...github, workspace_enabled: false }, ADMIN)).toBeNull();
  });

  it('takes Connect off the profile where nothing could be connected', () => {
    expect(profileConnectAction(notSetUp)).toBeNull();
    expect(profileConnectAction(github)).toBeNull();
    expect(profileConnectAction({ ...github, status: 'needs_reauthorization' })).toBeNull();
    // Connectable where it cannot be granted: still offered.
    expect(
      profileConnectAction(
        entry({ unavailable_reason: 'Not fully set up.', unavailable_code: 'not_fully_set_up' })
      )
    ).toBe('connect');
  });

  it('offers no way to connect or replace a key Switch never hands to agents', () => {
    const key = entry({
      auth_type: 'api_key',
      unavailable_reason: 'Datadog keys do not expire.',
      unavailable_code: 'key_never_expires',
    });
    expect(profileConnectAction(entry({ replaced_by: ['docs'] }))).toBeNull();
    expect(
      profileConnectAction(entry({ replaced_by: ['docs'], status: 'needs_reauthorization' }))
    ).toBeNull();
    expect(profileConnectAction(key)).toBeNull();
    expect(profileConnectAction({ ...key, status: 'connected' })).toBeNull();
  });
});

describe('who sets up a connector app, and where', () => {
  const setUp = (
    operator: boolean,
    servesDashboard: boolean,
    canManage: boolean | null,
    inDashboard: boolean | null = null
  ) => connectorAppSetUp({ operator, servesDashboard, canManage, inDashboard });

  it("lets the server's answer decide", () => {
    for (const operator of [true, false]) {
      for (const inDashboard of [true, false, null]) {
        expect(setUp(operator, true, true, inDashboard)).toEqual({
          by: 'viewer',
          at: 'organization-settings',
        });
      }
    }
  });

  it("sends anyone else to their organization's admin on a one-organization server", () => {
    expect(setUp(false, true, false, true)).toEqual({ by: 'organization-admin' });
  });

  it('names the command to anyone else on a server with several organizations', () => {
    expect(setUp(false, true, false, false)).toEqual({ by: 'command' });
  });

  it('names the command to anyone else on a server that does not say where', () => {
    expect(setUp(false, true, false, null)).toEqual({ by: 'command' });
  });

  it('leaves it to the operator, under Platform, on a server that does not say who may', () => {
    expect(setUp(true, true, null)).toEqual({ by: 'viewer', at: 'platform' });
    expect(setUp(false, true, null)).toEqual({ by: 'operator' });
  });

  it('leaves it to the operator in Admin without a dashboard, whatever the server says', () => {
    for (const canManage of [true, false, null]) {
      for (const inDashboard of [true, false, null]) {
        expect(setUp(true, false, canManage, inDashboard)).toEqual({
          by: 'viewer',
          at: 'settings',
        });
        expect(setUp(false, false, canManage, inDashboard)).toEqual({ by: 'operator' });
      }
    }
  });

  it('opens each at the path the dashboard keeps it on', () => {
    expect(connectorAppsPagePath('organization-settings')).toBe('settings/org/connector-apps');
    expect(connectorAppsPagePath('platform')).toBe('platform/connectors');
  });
});

describe('the Yours and Discover tabs', () => {
  const catalog = [
    entry({ slug: 'atlassian', name: 'Atlassian', category: 'Project management' }),
    entry({
      slug: 'datadog',
      name: 'Datadog',
      category: 'Observability',
      description: 'Monitors, logs and incidents.',
      status: 'connected',
    }),
    entry({
      slug: 'github',
      name: 'GitHub',
      category: 'Source control',
      status: 'needs_reauthorization',
    }),
    entry({
      slug: 'jira-ish',
      name: 'Linear',
      category: 'Project management',
      status: 'needs_reauthorization',
    }),
    entry({ slug: 'notion', name: 'Notion', category: 'Docs', status: 'coming_soon' }),
  ];
  const names = (list: ConnectionCatalogEntry[]) => list.map((item) => item.name);

  it('puts every connection the person has on Yours, working or not', () => {
    expect(names(connectorsInTab(catalog, 'yours', ''))).toEqual(['Datadog', 'GitHub', 'Linear']);
  });

  it('puts the whole catalog on Discover, connected services and coming soon included', () => {
    expect(names(connectorsInTab(catalog, 'discover', ''))).toEqual([
      'Atlassian',
      'Datadog',
      'GitHub',
      'Linear',
      'Notion',
    ]);
  });

  it('searches within the tab by name, publisher, category or description', () => {
    expect(names(connectorsInTab(catalog, 'discover', 'project'))).toEqual(['Atlassian', 'Linear']);
    expect(names(connectorsInTab(catalog, 'yours', 'project'))).toEqual(['Linear']);
    expect(names(connectorsInTab(catalog, 'yours', 'atlas'))).toEqual([]);
    expect(names(connectorsInTab(catalog, 'discover', ' NOTION '))).toEqual(['Notion']);
    expect(names(connectorsInTab(catalog, 'discover', 'incidents'))).toEqual(['Datadog']);
    const bigquery = entry({ slug: 'bigquery', name: 'BigQuery', publisher: 'Google' });
    expect(names(connectorsInTab([...catalog, bigquery], 'discover', 'google'))).toEqual([
      'BigQuery',
    ]);
  });

  it('searches by resolved taxonomy category labels and search keywords', () => {
    const rich = [
      entry({
        slug: 'atlassian',
        name: 'Atlassian',
        category: 'Project management',
        categories: [
          { id: 'projects', label: 'Projects' },
          { id: 'docs_files', label: 'Docs & Files' },
        ],
        keywords: ['jira', 'confluence', 'wiki'],
      }),
      entry({
        slug: 'stripe',
        name: 'Stripe',
        category: 'Payments',
        categories: [{ id: 'business', label: 'Business' }],
        keywords: ['billing', 'invoices'],
      }),
    ];
    expect(names(connectorsInTab(rich, 'discover', 'docs & files'))).toEqual(['Atlassian']);
    expect(names(connectorsInTab(rich, 'discover', 'wiki'))).toEqual(['Atlassian']);
    expect(names(connectorsInTab(rich, 'discover', 'billing'))).toEqual(['Stripe']);
    expect(names(connectorsInTab(rich, 'discover', 'business'))).toEqual(['Stripe']);
  });

  it('knows whether Discover has more than Yours for a search, coming soon included', () => {
    expect(moreOnDiscover(catalog, '')).toBe(true);
    expect(moreOnDiscover(catalog, 'notion')).toBe(true);
    expect(moreOnDiscover(catalog, 'datadog')).toBe(false);
    expect(moreOnDiscover(catalog, 'zzz')).toBe(false);
    expect(moreOnDiscover([entry({ status: 'connected' })], '')).toBe(false);
  });

  it('lists a connector others replace only while the person still has it connected', () => {
    const replaced = entry({ slug: 'suite', name: 'Suite', replaced_by: ['docs'] });
    const docs = entry({ slug: 'docs', name: 'Docs' });
    expect(names(connectorsInTab([replaced, docs], 'discover', ''))).toEqual(['Docs']);
    const kept = { ...replaced, status: 'connected' as const };
    expect(names(connectorsInTab([kept, docs], 'discover', ''))).toEqual(['Suite', 'Docs']);
    expect(names(connectorsInTab([kept, docs], 'yours', ''))).toEqual(['Suite']);
    expect(moreOnDiscover([replaced], '')).toBe(false);
  });

  it('words the way to Discover with and without a search', () => {
    expect(toDiscoverText('')).toBe('Browse all connectors');
    expect(toDiscoverText(' google ')).toBe('Search Discover for “google”');
  });
});

describe("a card's own control", () => {
  const quick = (overrides: Partial<ConnectionCatalogEntry>) => {
    const item = entry(overrides);
    return cardQuickAction(item, connectorCardState(item, MEMBER));
  };

  it('connects where the profile would offer Connect', () => {
    expect(quick({})).toBe('connect');
    // Connectable where it cannot be granted: still offered, as on the profile.
    expect(quick({ unavailable_reason: 'Not fully set up.' })).toBe('connect');
  });

  it('marks a connection only when the card shows it connected, never offering to disconnect', () => {
    expect(quick({ status: 'connected' })).toBe('connected');
    expect(quick({ status: 'connected', workspace_enabled: null })).toBe('connected');
  });

  it('shows the state, not the mark, for a connection that cannot be used', () => {
    expect(quick({ status: 'connected', workspace_enabled: false })).toBeNull();
    expect(quick({ status: 'connected', unavailable_reason: 'Not set up on this server.' })).toBe(
      null
    );
    expect(quick({ status: 'connected', unavailable_reason: 'Gone.', connectable: false })).toBe(
      null
    );
  });

  it('offers nothing it would be refused, or that needs the profile', () => {
    expect(quick({ connectable: false })).toBeNull();
    expect(quick({ workspace_enabled: false })).toBeNull();
    expect(quick({ status: 'coming_soon' })).toBeNull();
    expect(quick({ status: 'needs_reauthorization' })).toBeNull();
  });
});

describe('a custom connector', () => {
  const custom = {
    audience: 'personal' as const,
    added_by: { id: 'u2', name: 'Grace' },
    added_at: '2026-12-01T10:00:00Z',
    url: 'https://mcp.acme.example/mcp',
    header_name: null,
    header_prefix: null,
    icon_data_url: 'data:image/png;base64,AAAA',
    can_edit: true,
    can_change_audience: false,
  };

  it('shows its own icon, whose it is and who added it on its card', () => {
    expect(connectorCardView(entry({ custom }), MEMBER, false)).toMatchObject({
      iconUrl: custom.icon_data_url,
      badge: null,
      tags: [
        { label: 'Custom', tone: 'muted' },
        { label: 'Only you', tone: 'good' },
      ],
      detail: 'Added by Grace',
      quick: 'connect',
    });
  });

  it('shows its host for a missing description, and no category beside whose it is', () => {
    expect(
      connectorCardView(entry({ custom, description: '', category: null }), MEMBER, false)
    ).toMatchObject({ description: 'mcp.acme.example', meta: '' });
  });

  it('offers to connect one that takes no credentials, and nothing to redo once connected', () => {
    expect(profileConnectAction(entry({ auth_type: 'none', custom }))).toBe('connect');
    expect(
      profileConnectAction(entry({ auth_type: 'none', custom, status: 'connected' }))
    ).toBeNull();
  });
});

describe('the profile', () => {
  it('says who the connection is as, and what was allowed', () => {
    expect(connectedAsLine(entry())).toBeNull();
    expect(
      connectedAsLine(entry({ status: 'connected', external_identity: 'ada', consent: 'write' }))
    ).toBe('Connected as ada · Read and write');
    expect(
      connectedAsLine(entry({ status: 'connected', external_identity: 'ada', consent: 'read' }))
    ).toBe('Connected as ada · Read');
    expect(connectedAsLine(entry({ status: 'needs_reauthorization', consent: null }))).toBe(
      'Connected'
    );
    expect(
      connectedAsLine(
        entry({
          auth_type: 'none',
          status: 'connected',
          external_identity: 'Deepwiki',
          consent: 'write',
        })
      )
    ).toBe('Connected · Read and write');
    expect(
      connectedAsLine(
        entry({
          status: 'connected',
          auth_type: 'api_key',
          external_identity: 'Key · example.test',
        })
      )
    ).toBe('Connected with Key · example.test');
  });

  it('names the site a sign-in was made at beside the account', () => {
    expect(
      connectedAsLine(
        entry({
          status: 'connected',
          external_identity: 'ada@example.test',
          choices: { site: 'datadoghq.eu' },
          consent: 'read',
        })
      )
    ).toBe('Connected as ada@example.test · datadoghq.eu · Read');
    expect(
      connectedAsLine(
        entry({
          status: 'needs_reauthorization',
          external_identity: 'ada@example.test',
          choices: { site: 'us5.datadoghq.com' },
        })
      )
    ).toBe('Connected as ada@example.test · us5.datadoghq.com');
    expect(
      connectedAsLine(
        entry({ status: 'connected', external_identity: 'ada', choices: {}, consent: 'write' })
      )
    ).toBe('Connected as ada · Read and write');
  });

  it('claims no access level for a key, and says what agents can do with one', () => {
    const key = entry({
      status: 'connected',
      auth_type: 'api_key',
      external_identity: 'Key · example.test',
      consent: 'write',
    });
    expect(connectedAsLine(key)).toBe('Connected with Key · example.test');
    expect(connectedAsLine({ ...key, external_identity: null })).toBe('Connected with your key');
    expect(keyAccessText(key)).toBe(
      "Whatever the key allows at Example. Switch can't read a key's scopes."
    );
    expect(keyAccessText(entry({ status: 'connected', consent: 'write' }))).toBeNull();
  });

  it('names the sign-in type and how long access lasts', () => {
    expect(signInLabel(entry())).toBe('Sign in at Example');
    // Signing in happens at the vendor, which can be named apart from the service.
    expect(signInLabel(entry({ name: 'Jira', publisher: 'Atlassian' }))).toBe(
      'Sign in at Atlassian'
    );
    expect(signInLabel(entry({ auth_type: 'api_key' }))).toBe('Key');
    expect(signInLabel(entry({ publisher: 'Google', sign_in_app: 'server' }))).toBe(
      "Sign in at Google, through Switch's app"
    );
    expect(signInLabel(entry({ publisher: 'Google', sign_in_app: 'organization' }))).toBe(
      "Sign in at Google, through your organization's app"
    );
    expect(signInLabel(entry({ slug: 'github', pass_through: false }))).toBe('Sign in with GitHub');
    expect(
      signInLabel(
        entry({
          slug: 'github',
          pass_through: false,
          app_source: 'organization',
          github_app_slug: 'acme-switch',
        })
      )
    ).toBe("Sign in with GitHub, through your organization's app (acme-switch)");
    expect(signInLabel(entry({ slug: 'github', pass_through: false, app_source: 'server' }))).toBe(
      "Sign in with GitHub, through Switch's app"
    );
    const pat: ServicePasteMethod = {
      method: 'token',
      label: 'Personal access token',
      fields: [{ name: 'pat', label: 'Token', secret: true, help: null, choices: null }],
      help_url: null,
      create_url: null,
      tip: null,
      expires: 'vendor',
      access_note: 'Reaches what your token allows.',
    };
    const github = entry({ slug: 'github', name: 'GitHub', pass_through: false, paste: [pat] });
    expect(signInLabel(github)).toBe('Switch GitHub App, or a personal access token');
    expect(signInLabel({ ...github, status: 'connected' })).toBe('Sign in with GitHub');
    expect(signInLabel({ ...github, sign_in_unavailable_reason: 'Not set up.' })).toBe(
      'A personal access token (the Switch GitHub App isn’t set up here)'
    );
    expect(
      signInLabel({
        ...github,
        status: 'connected',
        method: 'token',
        access_note: 'Reaches what your token allows.',
      })
    ).toBe('Personal access token');
    expect(tokenLifetimeLabel(entry({ token_lifetime: 3600 }))).toBe('1 hour');
    expect(tokenLifetimeLabel(entry({ token_lifetime: 28_800 }))).toBe('8 hours');
    expect(tokenLifetimeLabel(entry({ token_lifetime: 900 }))).toBe('15 minutes');
    expect(tokenLifetimeLabel(entry({ token_lifetime: 172_800 }))).toBe('2 days');
    expect(tokenLifetimeLabel(entry({ token_lifetime: null }))).toBe('Not stated');
    expect(tokenLifetimeLabel(entry({ auth_type: 'api_key' }))).toBe(
      "The key itself, which doesn't expire"
    );
  });

  it('says agents added to keys handed to their machines share an integration identity', () => {
    expect(addAgentIntro(entry({ name: 'Linear' }))).toBe(
      'An agent you add acts as you at Linear, with what your connection allows.'
    );
    expect(
      addAgentIntro(entry({ name: 'Marketo', auth_type: 'api_key', token_lifetime: 3600 }))
    ).toBe(
      'Agents share an integration identity in Marketo. Individual requests are not attributed to your personal account.'
    );
  });

  it('offers connecting, signing in again, or replacing a key', () => {
    expect(profileConnectAction(entry())).toBe('connect');
    expect(profileConnectAction(entry({ status: 'needs_reauthorization' }))).toBe('reconnect');
    // A connected sign-in can be made again, to switch account or consent again.
    expect(profileConnectAction(entry({ status: 'connected' }))).toBe('reconnect');
    expect(profileConnectAction(entry({ slug: 'github', status: 'connected' }))).toBeNull();
    expect(
      profileConnectAction(entry({ status: 'connected', workspace_enabled: false }))
    ).toBeNull();
    expect(
      profileConnectAction(entry({ status: 'connected', unavailable_code: 'app_not_set_up' }))
    ).toBeNull();
    expect(profileConnectAction(entry({ status: 'connected', auth_type: 'api_key' }))).toBe(
      'replace'
    );
    expect(profileConnectAction(entry({ status: 'not_connected', auth_type: 'api_key' }))).toBe(
      'connect'
    );
    expect(profileConnectAction(entry({ status: 'coming_soon' }))).toBeNull();
    // Connectable where it cannot be granted: the server's reason does not hide Connect.
    expect(
      profileConnectAction(entry({ slug: 'github', unavailable_reason: 'Not fully set up.' }))
    ).toBe('connect');
    // Off in the workspace: the notice, not a button that would be refused.
    expect(profileConnectAction(entry({ workspace_enabled: false }))).toBeNull();
    expect(
      profileConnectAction(entry({ workspace_enabled: false, status: 'needs_reauthorization' }))
    ).toBeNull();
  });

  it('says what a pasted connection reaches and how long it lasts, in place of a level', () => {
    const token: ServicePasteMethod = {
      method: 'token',
      label: 'Personal access token',
      fields: [
        { name: 'pat', label: 'Personal access token', secret: true, help: null, choices: null },
      ],
      help_url: null,
      create_url: null,
      tip: null,
      expires: 'vendor',
      access_note: 'Reaches what your token allows.',
    };
    const pasted = entry({
      name: 'Datadog',
      status: 'connected',
      paste: [token],
      method: 'token',
      access_note: 'Reaches what your token allows.',
      external_identity: 'ada@example.test',
      choices: { site: 'datadoghq.eu' },
      consent: 'write',
    });
    expect(connectedAsLine(pasted)).toBe('Connected with ada@example.test · datadoghq.eu');
    expect(pastedConnection(pasted)).toEqual({
      reach: 'Reaches what your token allows.',
      way: 'Personal access token',
      lasts: 'Expires: on the date you set in Datadog',
    });
    expect(signInLabel(pasted)).toBe('Personal access token');
    // Keys the server no longer offers here are still named, and the site
    // their name already says is not said twice.
    const keys = {
      ...pasted,
      method: 'keys',
      access_note: 'Reaches what your keys allow.',
      external_identity: 'Datadog keys · datadoghq.eu',
    };
    expect(connectedAsLine(keys)).toBe('Connected with Datadog keys · datadoghq.eu');
    expect(pastedConnection(keys)).toEqual({
      reach: 'Reaches what your keys allow.',
      way: 'Pasted keys',
      lasts: 'Never expires; only Datadog can revoke it',
    });
    // A sign-in says its level, as before.
    const signedIn = { ...pasted, method: 'oauth', access_note: null };
    expect(pastedConnection(signedIn)).toBeNull();
    expect(connectedAsLine(signedIn)).toBe(
      'Connected as ada@example.test · datadoghq.eu · Read and write'
    );
    expect(signInLabel(signedIn)).toBe('Sign in at Datadog');
    // A service connected with a key form says so, as before.
    const keyed = { ...keys, auth_type: 'api_key' as const, paste: [] };
    expect(pastedConnection(keyed)).toBeNull();
    expect(signInLabel(keyed)).toBe('Key');
    expect(lifetimeText(3600)).toBe('1 hour');
  });

  it('offers to paste a new token where the vendor refused the one pasted', () => {
    const refused = entry({
      status: 'needs_reauthorization',
      method: 'token',
      reconnect_code: 'token_refused',
      paste: [
        {
          method: 'token',
          label: 'Personal access token',
          fields: [{ name: 'pat', label: 'Token', secret: true, help: null, choices: null }],
          help_url: null,
          create_url: null,
          tip: null,
          expires: 'vendor',
          access_note: 'Reaches what your token allows.',
        },
      ],
    });
    expect(profileConnectAction(refused)).toBe('paste_again');
    expect(profileConnectAction({ ...refused, paste: [] })).toBe('reconnect');
    expect(profileConnectAction({ ...refused, reconnect_code: 'choices_missing' })).toBe(
      'reconnect'
    );
  });

  it('tells a member who can switch it on, and offers an admin the switch', () => {
    const off = entry({ workspace_enabled: false });
    expect(workspaceOffNotice(off, false)).toEqual({
      text: 'Not enabled in this workspace. Ask a workspace admin.',
      canEnable: false,
    });
    expect(workspaceOffNotice(off, true)).toEqual({
      text: 'Example is switched off for this workspace.',
      canEnable: true,
    });
    expect(workspaceOffNotice(entry(), true)).toBeNull();
    // No workspace layer on this server: nothing to say.
    expect(workspaceOffNotice(entry({ workspace_enabled: null }), false)).toBeNull();
  });

  it("offers an admin no switch the server can't serve, or the organization locked", () => {
    expect(
      workspaceOffNotice(
        entry({
          workspace_enabled: false,
          unavailable_reason: 'Example is not set up on this server.',
          unavailable_code: 'app_not_set_up',
        }),
        true
      )
    ).toEqual({ text: 'Example is switched off for this workspace.', canEnable: false });
    const locked = entry({ workspace_enabled: false, organization_locked: true });
    for (const administers of [true, false])
      expect(workspaceOffNotice(locked, administers)).toEqual({
        text: 'Set by your organization.',
        canEnable: false,
      });
  });
});

describe('the agents on a connector page', () => {
  const agents = [
    { agent_id: 'm2', name: 'M2', granted: false, grant: null, addressing_open: true },
    { agent_id: 'm1', name: 'M1', granted: false, grant: null, addressing_open: false },
    { agent_id: 'm3', name: 'M3', granted: true, grant: null, addressing_open: true },
  ];

  it('can be added from the page for a service a grant switches on, and for GitHub', () => {
    expect(offersAddAgent(entry({ pass_through: true }))).toBe(true);
    expect(offersAddAgent(entry({ pass_through: false }))).toBe(false);
    expect(offersAddAgent(entry({ slug: 'github', pass_through: false }))).toBe(true);
  });

  it('says an agent added to a service with levels starts at Read', () => {
    expect(addAgentIntro(entry({ pass_through: true }))).toContain(
      'with what your connection allows'
    );
    expect(addAgentIntro(entry({ pass_through: true, grant_levels: true }))).toContain(
      'with Read: only the tools that look things up'
    );
    const labelled = addAgentIntro(
      entry({ pass_through: true, grant_levels: true, levels_from_vendor: true })
    );
    expect(labelled).toContain('with Read: only the tools Example marks as read-only');
    expect(labelled).toContain('based on Example-provided tool classifications');
  });

  it('starts a GitHub choice at the first account with nothing chosen, read only', () => {
    expect(emptyGitHubGrant(undefined)).toEqual({
      installationId: null,
      repositoryIds: [],
      access: 'read',
    });
    const github = {
      status: 'connected' as const,
      login: 'ada',
      install_url: 'https://example.test',
      installations: [
        {
          id: 7,
          account: 'ada',
          repositories: [
            { id: 1, name: 'ada/one' },
            { id: 2, name: 'ada/two' },
          ],
        },
        { id: 8, account: 'org', repositories: [{ id: 3, name: 'org/three' }] },
      ],
    };
    const empty = emptyGitHubGrant(github);
    expect(empty).toEqual({ installationId: 7, repositoryIds: [], access: 'read' });
    // Nothing to send until a repository is chosen.
    expect(githubGrantResources(empty)).toBeNull();

    const both = { ...empty, repositoryIds: [2, 1] };
    expect(githubGrantResources(both)).toEqual({ installation_id: 7, repository_ids: [2, 1] });
    // Another account starts over: its repositories are different ones.
    expect(withInstallation(both, 8)).toEqual({
      installationId: 8,
      repositoryIds: [],
      access: 'read',
    });
  });

  it('offers pushing only where the server lets agents write', () => {
    expect(githubAccessOptions(null)).toEqual([
      { value: 'read', label: 'Read', disabled: false },
      { value: 'write', label: 'Read and push', disabled: false },
    ]);
    expect(
      githubAccessOptions("Switch's GitHub App lets agents read only.").map((option) => [
        option.value,
        option.disabled,
      ])
    ).toEqual([
      ['read', false],
      ['write', true],
    ]);
  });

  it('says what Switch can reach on one account, then across several', () => {
    expect(reachSummary([])).toBe('No repositories yet');
    expect(reachSummary([{ account: 'ada', repositories: [{ id: 1, name: 'ada/one' }] }])).toBe(
      '1 repository on ada'
    );
    expect(
      reachSummary([
        { account: 'ada', repositories: [{ id: 1, name: 'ada/one' }] },
        {
          account: 'org',
          repositories: [
            { id: 2, name: 'org/two' },
            { id: 3, name: 'org/three' },
          ],
        },
      ])
    ).toBe('3 repositories across 2 accounts');
  });

  it('counts the agents using it beside the heading', () => {
    expect(agentsSummary(0)).toBe('0 agents');
    expect(agentsSummary(1)).toBe('1 agent');
    expect(agentsSummary(3)).toBe('3 agents');
  });

  it('offers the agents without the service, narrowed by the search', () => {
    expect(addableAgents(agents, '').map((agent) => agent.agent_id)).toEqual(['m2', 'm1']);
    expect(addableAgents(agents, ' m1 ').map((agent) => agent.agent_id)).toEqual(['m1']);
    expect(addableAgents(agents, 'M3')).toEqual([]);
    expect(OPEN_AGENT_NOTE).toBe('Others can address it; it would act as you.');
  });

  it('counts a grant made for another account as not in use, and offers it again', () => {
    const changed = {
      agent_id: 'm4',
      name: 'M4',
      granted: true,
      grant: null,
      account_changed: true,
    };
    const listed = [...agents, { ...changed, addressing_open: false }];
    expect(listed.filter(usesService).map((agent) => agent.agent_id)).toEqual(['m3']);
    expect(addableAgents(listed, 'M4').map((agent) => agent.agent_id)).toEqual(['m4']);
    expect(staleGrantsText(['M4'], 'Example')).toBe(
      'M4: granted for another Example account, so it has no access now. Turn Example on again for it.'
    );
    expect(staleGrantsText(['M4', 'M5'], 'Example')).toBe(
      'M4, M5: granted for another Example account, so they have no access now. Turn Example on again for them.'
    );
  });

  it("sends the person to the agent's Connectors where the server cannot list agents", () => {
    expect(agentsUnlistedText('Example')).toBe(
      "This server can't list your agents here. Turn Example on for an agent from the agent's Connectors."
    );
  });

  it('says so when the person has no agents yet', () => {
    expect(noAgentsText('Example')).toBe(
      "You have no agents in this workspace yet. Once you add one, turn Example on for it from the agent's Connectors."
    );
  });

  it('says why the search offers no agent, and nothing more when there are none', () => {
    expect(noAddableAgentsText(agents, 'Example', '')).toBe(
      'Every one of your agents already uses Example.'
    );
    expect(noAddableAgentsText(agents, 'Example', 'M3')).toBe('No agent here matches “M3”.');
    expect(noAddableAgentsText([], 'Example', '')).toBeNull();
  });
});

/** A refusal as it reaches the renderer from the gateway. */
function refusal(status: number, retryable?: boolean): RpcError {
  return new RpcError(
    serializeRpcError(
      Object.assign(new Error(`Switch gateway returned ${status}`), {
        name: 'GatewayError',
        kind: 'http',
        status,
        detail: 'Refused.',
        ...(retryable === undefined ? {} : { retryable }),
      })
    )
  );
}

describe('the sign-in flow', () => {
  const waiting: ConnectFlowState = {
    ...initialConnectFlow({ connected: false, pasting: null }),
    flowId: 'flow-1',
    flow: { status: 'pending', account: null, error: null, warning: null },
  };
  const run = (state: ConnectFlowState, ...events: Parameters<typeof connectFlowReducer>[1][]) =>
    events.reduce(connectFlowReducer, state);

  it('asks for the browser only while the sign-in can still finish there', () => {
    const flow = { account: null, error: null, warning: null };
    expect(signInProgress({ ...flow, status: 'pending' }, 'Example')).toBe(
      'Finish signing in in your browser, then return here.'
    );
    expect(signInProgress(null, 'Example')).toBe(
      'Finish signing in in your browser, then return here.'
    );
    expect(signInProgress({ ...flow, status: 'checking' }, 'Example')).toBe('Connecting Example…');
    expect(signInProgress({ ...flow, status: 'failed', error: 'Refused.' }, 'Example')).toBeNull();
  });

  it('suggests what to check only while the browser has not come back', () => {
    const flow = { account: null, error: null, warning: null };
    const hint =
      'If Example showed an error, cancel, and ask the person who set up Example for Switch to check its redirect URI and scopes.';
    expect(signInHint({ ...flow, status: 'pending' }, 'Example')).toBe(hint);
    expect(signInHint(null, 'Example')).toBe(hint);
    expect(signInHint({ ...flow, status: 'checking' }, 'Example')).toBeNull();
    expect(signInHint({ ...flow, status: 'failed', error: 'Refused.' }, 'Example')).toBeNull();
    expect(signInHint({ ...flow, status: 'connected' }, 'Example')).toBeNull();
  });

  it('cannot be closed while waiting for the browser, or mid-call', () => {
    expect(canCloseConnectFlow(initialConnectFlow({ connected: false, pasting: null }))).toBe(true);
    expect(canCloseConnectFlow(waiting)).toBe(false);
    expect(
      canCloseConnectFlow(
        run(initialConnectFlow({ connected: false, pasting: null }), { type: 'act' })
      )
    ).toBe(false);
  });

  it('counts a cancel answered 410 as cancelled, not as an error', () => {
    expect(
      run(waiting, { type: 'act' }, { type: 'cancel_failed', cause: refusal(410), error: 'Gone.' })
    ).toMatchObject({ flowId: null, flow: null, busy: false, error: null });
    expect(
      run(waiting, { type: 'act' }, { type: 'cancel_failed', cause: refusal(503), error: 'Down.' })
    ).toMatchObject({ flowId: 'flow-1', error: 'Down.' });
  });

  it("says why a sign-in failed, in the server's words where it has them, and lets the dialog close", () => {
    const failed = run(waiting, {
      type: 'polled',
      flow: { status: 'failed', account: null, error: null, warning: null },
      failure: 'Signing in failed.',
    });
    expect(failed.error).toBe('Signing in failed.');
    expect(failed.flowId).toBe('flow-1');
    expect(canCloseConnectFlow(failed)).toBe(true);
    const refused = run(waiting, {
      type: 'polled',
      flow: { status: 'failed', account: null, error: 'Already linked elsewhere.', warning: null },
      failure: 'Signing in failed.',
    });
    expect(refused.error).toBe('Already linked elsewhere.');
  });

  it('names the server’s callback to allow-list only while a sign-in returning through it waits on the browser', () => {
    const callback =
      'https://switch.example.test/gateway/service-connections/example/flows/callback';
    const started = run(
      initialConnectFlow({ connected: false, pasting: null }),
      { type: 'act' },
      { type: 'started', flowId: 'flow-1', callbackUrl: callback }
    );
    const hint = {
      summary: 'Atlassian showed an error?',
      text: 'An admin at Atlassian may need to allow this address first:',
      url: callback,
    };
    expect(allowListHint(started, 'Atlassian')).toEqual(hint);
    const pending = run(started, {
      type: 'polled',
      flow: { status: 'pending', account: null, error: null, warning: null },
      failure: 'Signing in failed.',
    });
    expect(allowListHint(pending, 'Atlassian')).toEqual(hint);
    for (const status of ['checking', 'failed'] as const)
      expect(
        allowListHint(
          run(started, {
            type: 'polled',
            flow: { status, account: null, error: null, warning: null },
            failure: 'Signing in failed.',
          }),
          'Atlassian'
        )
      ).toBeNull();
    expect(allowListHint(run(started, { type: 'cancelled' }), 'Atlassian')).toBeNull();
    expect(
      allowListHint(run(started, { type: 'connected', warning: null }), 'Atlassian')
    ).toBeNull();
    const loopback = run(initialConnectFlow({ connected: false, pasting: null }), {
      type: 'started',
      flowId: 'flow-1',
      callbackUrl: null,
    });
    expect(allowListHint(loopback, 'Atlassian')).toBeNull();
  });

  it('is connected, with the warning, once the server has kept the account', () => {
    const after = run(waiting, { type: 'connected', warning: 'Access stays a while.' });
    expect(after).toMatchObject({
      connected: true,
      flowId: null,
      flow: null,
      busy: false,
      error: null,
      warning: 'Access stays a while.',
    });
    expect(canCloseConnectFlow(after)).toBe(true);
  });
});

describe('the paste step', () => {
  const token: ServicePasteMethod = {
    method: 'token',
    label: 'Personal access token',
    fields: [
      { name: 'pat', label: 'Personal access token', secret: true, help: null, choices: null },
    ],
    help_url: null,
    create_url: null,
    tip: null,
    expires: 'vendor',
    access_note: 'Reaches what your token allows.',
  };
  const keys: ServicePasteMethod = {
    method: 'keys',
    label: 'API and application keys',
    fields: [
      { name: 'api_key', label: 'API key', secret: true, help: null, choices: null },
      {
        name: 'application_key',
        label: 'Application key',
        secret: true,
        help: null,
        choices: null,
      },
    ],
    help_url: null,
    create_url: null,
    tip: null,
    expires: 'never',
    access_note: 'Reaches what your keys allow.',
  };
  const run = (state: ConnectFlowState, ...events: Parameters<typeof connectFlowReducer>[1][]) =>
    events.reduce(connectFlowReducer, state);
  const signIn = initialConnectFlow({ connected: false, pasting: null });

  it('opens in place of the sign-in, and goes back to it, each time with no stale reason', () => {
    const pasting = run(signIn, { type: 'paste', method: 'token' });
    expect(pasting.pasting).toBe('token');
    const refused = run(pasting, { type: 'act' }, { type: 'failed', error: 'Refused.' });
    expect(refused).toMatchObject({ pasting: 'token', busy: false, error: 'Refused.' });
    expect(canCloseConnectFlow(refused)).toBe(true);
    expect(run(refused, { type: 'paste', method: null })).toMatchObject({
      pasting: null,
      error: null,
    });
  });

  it('can be where the dialog opens, to paste a new credential', () => {
    expect(initialConnectFlow({ connected: false, pasting: 'keys' }).pasting).toBe('keys');
  });

  it('is done once the server keeps what was pasted', () => {
    const after = run(
      signIn,
      { type: 'paste', method: 'keys' },
      { type: 'act' },
      { type: 'connected', warning: 'Some access may remain.' }
    );
    expect(after).toMatchObject({
      connected: true,
      pasting: null,
      busy: false,
      warning: 'Some access may remain.',
    });
  });

  it('lists the sign-in first, then each way the server lists, with who each suits', () => {
    const datadog = entry({
      slug: 'datadog',
      name: 'Datadog',
      token_lifetime: 3600,
      paste: [token, keys],
    });
    const ways = connectWays(datadog);
    expect(ways.map((way) => way.way)).toEqual(['sign_in', 'token', 'keys']);
    expect(ways[0]).toMatchObject({
      title: 'Sign in with Datadog',
      lasts: 'Expires: 1 hour, refreshed by Switch',
      bestFor: 'Best for most people',
      recommended: true,
    });
    expect(ways.slice(1).map((way) => way.recommended)).toEqual([false, false]);
    expect(ways[2]).toMatchObject({
      title: keys.label,
      line: keys.access_note,
      lasts: 'Never expires; only Datadog can revoke it',
    });
    // A server that does not take keys that never expire lists only the token.
    expect(connectWays({ ...datadog, paste: [token] }).map((way) => way.way)).toEqual([
      'sign_in',
      'token',
    ]);
    expect(connectWays(entry({ slug: 'other', paste: [token] }))[1]!.bestFor).toBeNull();
  });

  it('reads what a prefilled form for a new token asks for off its link', () => {
    expect(
      prefilledAccess(
        'https://github.com/settings/personal-access-tokens/new?name=Switch&expires_in=30&contents=write&pull_requests=read'
      )
    ).toEqual(['Code: read and write', 'Pull requests: read', 'Expires in 30 days']);
    expect(prefilledAccess('https://vendor.example.test/new?expires_in=none&issues=write')).toEqual(
      ['Issues: read and write']
    );
  });

  it('says in one line how long what Switch keeps lasts, each way', () => {
    const datadog = entry({ name: 'Datadog', token_lifetime: 3600 });
    expect(safetyLine(datadog, 'sign_in')).toBe('Expires: 1 hour, refreshed by Switch');
    expect(safetyLine(datadog, token)).toBe('Expires: on the date you set in Datadog');
    expect(safetyLine(datadog, keys)).toBe('Never expires; only Datadog can revoke it');
    expect(safetyLine(entry({ token_lifetime: null }), 'sign_in')).toBeNull();
  });

  it('sends every field, trimmed, with the site, and nothing before both are there', () => {
    const site = { site: 'datadoghq.eu' };
    expect(pasteReady(keys, { api_key: ' a ', application_key: 'b' }, site)).toEqual({
      method: 'keys',
      fields: { api_key: 'a', application_key: 'b' },
      choices: site,
    });
    expect(pasteReady(keys, { api_key: 'a', application_key: '  ' }, site)).toBeNull();
    expect(pasteReady(token, { pat: 'a' }, null)).toBeNull();
    expect(pasteReady(token, { pat: 'a', other: 'b' }, {})).toEqual({
      method: 'token',
      fields: { pat: 'a' },
      choices: {},
    });
  });

  it('opens on the way a refused credential was pasted, where the server still offers it', () => {
    const refused = { reconnect_code: 'token_refused', method: 'token', paste: [token, keys] };
    expect(pasteAgainMethod(refused)).toBe('token');
    expect(pasteAgainMethod({ ...refused, method: 'keys', paste: [token] })).toBeNull();
    expect(pasteAgainMethod({ ...refused, reconnect_code: 'choices_missing' })).toBeNull();
    expect(pasteAgainMethod({ ...refused, reconnect_code: null })).toBeNull();
    expect(pasteAgainMethod({ ...refused, reconnect_code: 'token_never_expires' })).toBe('token');
    expect(
      pasteAgainMethod({ ...refused, method: 'oauth', reconnect_code: 'sign_in_unavailable' })
    ).toBe('token');
  });
});

describe('what a sign-in asks the person to pick first', () => {
  const SITES = ['datadoghq.com', 'datadoghq.eu', 'us5.datadoghq.com'];
  const site = { name: 'site', label: 'Datadog site', secret: false, help: null, choices: SITES };

  it('starts on nothing picked, so the sign-in waits for a site', () => {
    const datadog = entry({ slug: 'datadog', name: 'Datadog', sign_in_choices: [site] });
    const picked = initialSignInChoices(datadog);
    expect(picked).toEqual({});
    expect(signInChoicesReady(datadog.sign_in_choices, picked)).toBeNull();
  });

  it('starts on the site the person connected at, to connect again there', () => {
    const datadog = entry({
      status: 'needs_reauthorization',
      sign_in_choices: [site],
      choices: { site: 'datadoghq.eu' },
    });
    const picked = initialSignInChoices(datadog);
    expect(picked).toEqual({ site: 'datadoghq.eu' });
    expect(signInChoicesReady(datadog.sign_in_choices, picked)).toEqual({ site: 'datadoghq.eu' });
  });

  it('takes the one account an app pins without asking', () => {
    const account = {
      name: 'account',
      label: 'Account',
      secret: false,
      help: null,
      choices: ['acme-xy123'],
      pinned: true,
    };
    expect(signInChoicesReady([account], {})).toEqual({ account: 'acme-xy123' });
    expect(signInChoicesReady([account, site], {})).toBeNull();
    // A list that happens to hold one value is still the person's to pick.
    expect(signInChoicesReady([{ ...account, pinned: false }], {})).toBeNull();
  });

  it('forgets a site the service no longer offers', () => {
    expect(
      initialSignInChoices(entry({ sign_in_choices: [site], choices: { site: 'ddog-gov.com' } }))
    ).toEqual({});
  });

  it('starts once each is picked from its list, with that and nothing else', () => {
    expect(signInChoicesReady([site], { site: 'us5.datadoghq.com' })).toEqual({
      site: 'us5.datadoghq.com',
    });
    expect(signInChoicesReady([site], { site: '' })).toBeNull();
    expect(signInChoicesReady([site], { site: 'elsewhere.test' })).toBeNull();
    expect(signInChoicesReady([site], { site: 'datadoghq.com', region: 'eu' })).toEqual({
      site: 'datadoghq.com',
    });
  });

  it('asks nothing of a service whose sign-in takes no choice', () => {
    expect(initialSignInChoices(entry())).toEqual({});
    expect(signInChoicesReady(null, {})).toEqual({});
  });
});

describe('the disconnect dialog', () => {
  it('leads with how many agents lose the service, then names them', () => {
    expect(disconnectCopy(entry({ name: 'Atlassian' }), ['m1-cc']).lines[0]).toBe(
      'm1-cc loses Atlassian.'
    );
    expect(disconnectCopy(entry(), ['M1', 'M3']).lines[0]).toBe(
      '2 agents lose Example: M1 and M3. Disconnecting removes their access.'
    );
    expect(
      disconnectCopy(entry({ name: 'Atlassian' }), ['m1-cc', 'm3-oc', 'm4', 'test']).lines[0]
    ).toBe(
      '4 agents lose Atlassian: m1-cc, m3-oc, m4 and test. Disconnecting removes their access.'
    );
  });

  it('names at most four agents, and counts the rest', () => {
    expect(disconnectCopy(entry(), ['A', 'B', 'C', 'D', 'E']).lines[0]).toBe(
      '5 agents lose Example: A, B, C, D and 1 more. Disconnecting removes their access.'
    );
    expect(disconnectCopy(entry(), ['A', 'B', 'C', 'D', 'E', 'F', 'G']).lines[0]).toBe(
      '7 agents lose Example: A, B, C, D and 3 more. Disconnecting removes their access.'
    );
  });

  it('says nobody loses it when no agent uses it', () => {
    expect(disconnectCopy(entry(), []).lines[0]).toBe('None of your agents use Example.');
    expect(disconnectCopy(entry(), []).title).toBe('Disconnect Example?');
  });

  it('says every agent loses it where the server cannot say which', () => {
    expect(disconnectCopy(entry(), null).lines[0]).toBe(
      "Disconnecting removes every agent's access to Example."
    );
  });

  it('adds that the key cannot be revoked only for a key', () => {
    const note = "Switch can't revoke this key at Example; delete it there.";
    expect(disconnectCopy(entry({ auth_type: 'api_key' }), ['M1']).lines).toContain(note);
    expect(disconnectCopy(entry({ auth_type: 'oauth' }), ['M1']).lines).not.toContain(note);
  });

  it('says a pasted credential is forgotten, not revoked, and keeps working until deleted', () => {
    const until = {
      token: 'it expires or you delete it there',
      keys: 'you delete it there',
    } as const;
    for (const auth_type of ['oauth', 'api_key'] as const) {
      for (const method of ['token', 'keys'] as const) {
        const lines = disconnectCopy(entry({ auth_type, method }), ['M1']).lines;
        expect(lines).toEqual([
          'M1 loses Example.',
          `Switch forgets what you pasted for Example but can't revoke it, so it keeps working in Example until ${until[method]}.`,
        ]);
      }
    }
  });

  it('keeps the vendor-revocation warning for pasted API-key credentials', () => {
    for (const method of ['token', 'keys']) {
      const lines = disconnectCopy(entry({ auth_type: 'api_key', method }), ['M1']).lines;
      expect(lines.join(' ')).toContain("can't revoke it");
      expect(lines).not.toContain("Switch can't revoke this key at Example; delete it there.");
    }
  });

  it('describes a browser OAuth credential as a sign-in', () => {
    const lines = disconnectCopy(entry({ auth_type: 'oauth', method: 'oauth' }), ['M1']).lines;
    expect(lines).toContain('Switch removes the sign-in it keeps for Example.');
  });
});

describe('an admin switching a service off', () => {
  const service = { name: 'Example', connected_members: 0, granted_agents: 0 };

  it('does not ask when the server keeps who it reaches to admins, and will refuse', () => {
    expect(
      switchOffConfirmation({ ...service, connected_members: null, granted_agents: null })
    ).toBeNull();
  });

  it('asks first when anyone is connected or any agent uses it, naming both counts', () => {
    expect(switchOffConfirmation({ ...service, connected_members: 3, granted_agents: 5 })).toEqual({
      title: 'Switch Example off for this workspace?',
      description:
        '3 members are connected and 5 agents use it. Their sessions lose it within a minute.',
    });
    expect(
      switchOffConfirmation({ ...service, connected_members: 1, granted_agents: 0 })?.description
    ).toBe('1 member is connected and 0 agents use it. Their sessions lose it within a minute.');
    expect(
      switchOffConfirmation({ ...service, connected_members: 0, granted_agents: 1 })?.description
    ).toBe('0 members are connected and 1 agent uses it. Their sessions lose it within a minute.');
  });

  it('does not ask when nobody is connected and no agent uses it', () => {
    expect(switchOffConfirmation(service)).toBeNull();
  });

  it('says who last switched it, or that nobody has', () => {
    const at = (iso: string) => `at ${iso}`;
    expect(
      workspaceSwitchNote({ enabled: true, updated_by_name: null, updated_at: null }, at)
    ).toBe('On by default.');
    expect(
      workspaceSwitchNote({ enabled: false, updated_by_name: null, updated_at: null }, at)
    ).toBe('Off by default.');
    expect(
      workspaceSwitchNote({ enabled: false, updated_by_name: 'Ada', updated_at: 'T' }, at)
    ).toBe('Switched off by Ada, at T.');
  });
});

describe('with the service_connections flag off', () => {
  const flags = (on: boolean): ServerFeatureFlags => ({
    serverId: 'server',
    flags: { ...allFeatureFlagsOff(), service_connections: on },
    fetchedAt: 1,
    error: null,
  });

  it('leaves Connectors out of the nav with the flag off, and never shows Admin', () => {
    expect(workspaceNavViews({ serviceConnections: false })).toEqual([
      'server',
      'serverAgents',
      'serverRooms',
      'library',
      'templates',
    ]);
    expect(workspaceNavViews({ serviceConnections: true })).toEqual([
      'server',
      'serverAgents',
      'serverRooms',
      'library',
      'templates',
      'connectors',
    ]);
  });

  it('has no page to show, rather than an empty one', () => {
    expect(connectorsPageAccess(flags(false))).toBe('absent');
    // Flags that could never be read are said to be, not taken as off.
    expect(connectorsPageAccess({ ...flags(false), fetchedAt: null, error: 'down' })).toBe(
      'unreadable'
    );
    // Once read, the last values read stand while a later read fails.
    expect(connectorsPageAccess({ ...flags(true), error: 'down' })).toBe('shown');
    expect(connectorsPageAccess(null)).toBe('loading');
    expect(
      connectorsPageAccess({ ...flags(false), fetchedAt: null, error: FLAGS_NOT_READ_YET })
    ).toBe('loading');
    expect(connectorsPageAccess(flags(true))).toBe('shown');
  });
});
