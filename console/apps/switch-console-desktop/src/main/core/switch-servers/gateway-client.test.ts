import { ownerOnlyPolicy } from '@switch-console/chat-ui/model/owner-policy';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cloudVersionSchema } from '@shared/core/cloud-agents/cloud-agents';
import {
  type LocalServerPhase,
  ManagedServerStoppedError,
} from '@shared/core/managed-switch-server/managed-switch-server';
import {
  type HostReachability,
  HostUnreachableError,
  unknownHostReachability,
} from '@shared/core/remote-hosts/reachability';
import type { NewRoomChannel, RoomAccess } from '@shared/core/switch-servers/switch-servers';

const getSessionCookie = vi.hoisted(() => vi.fn());
const refreshSession = vi.hoisted(() => vi.fn());
const reauthenticateManagedServer = vi.hoisted(() => vi.fn());
const setSessionCookie = vi.hoisted(() => vi.fn());
/** The real cookie parse, so a missing cookie is read the way the client reads it. */
const extractAuthCookie = vi.hoisted(() =>
  vi.fn((setCookies: string[]) => {
    for (const raw of setCookies) {
      const [pair] = raw.split(';');
      if (pair?.startsWith('switch_auth=')) return pair.slice('switch_auth='.length);
    }
    return null;
  })
);

const managedServerHostBlocked = vi.hoisted(() => vi.fn<() => HostReachability | null>(() => null));
const managedServerStoppedPhase = vi.hoisted(() =>
  vi.fn<() => LocalServerPhase | null>(() => null)
);
const noteManagedServerUnanswered = vi.hoisted(() => vi.fn());

vi.mock('@main/core/managed-switch-server/managed-server-status', () => ({
  managedServerHostBlocked,
  managedServerStoppedPhase,
  noteManagedServerUnanswered,
}));

vi.mock('./servers-store', () => ({ getSessionCookie, setSessionCookie }));
vi.mock('./auth', () => ({ refreshSession, reauthenticateManagedServer, extractAuthCookie }));
vi.mock('./console-identity', () => ({
  consoleIdentityHeaders: async (server: { managed: boolean }) =>
    server.managed
      ? { 'X-Switch-Console-Id': 'console-1', 'X-Switch-Console-Name': 'alice@laptop' }
      : {},
}));

const {
  cloudMachineLifecycle,
  listCloudMachines,
  updateCloudMachine,
  getConnectionCatalog,
  fetchConnectionAgents,
  fetchServiceGrants,
  fetchWorkspaceServices,
  setWorkspaceService,
  fetchConnectorApps,
  saveConnectorApp,
  fetchConnectorAppImpact,
  removeConnectorApp,
  removeServiceGrant,
  checkServiceGrant,
  dropServiceGrantRepositories,
  setServiceGrant,
  getGitHubConnection,
  startGitHubConnection,
  completeGitHubConnection,
  startServiceConnection,
  completeServiceConnection,
  failServiceConnection,
  connectServiceWithKey,
  connectServiceWithPaste,
  disconnectService,
  createCustomConnector,
  removeCustomConnector,
  fetchCustomConnectorTools,
  testCustomConnector,
  acceptInvitation,
  acceptPendingInvitation,
  addBridgeTeam,
  beginChatClaim,
  beginMessagingAppInstall,
  beginMessagingAppLink,
  cancelMessagingAppLink,
  checkSignalDaemon,
  fetchMessagingAppLink,
  checkZulipAccount,
  checkZulipBot,
  checkZulipServer,
  deleteMessagingAppInstall,
  disconnectChat,
  fetchConnectedChats,
  fetchMessagingApps,
  fetchPendingInvitations,
  fetchJoinableWorkspaces,
  fetchBridgeTeams,
  fetchMessagingAppInstalls,
  fetchMyIdentities,
  fetchMyPendingIdentities,
  fetchUnconfirmedLinks,
  requireLinkConfirmation,
  searchBridgeDirectory,
  fetchTeamsPackage,
  joinWorkspaceByDomain,
  fetchJoinDomains,
  addJoinDomain,
  removeJoinDomain,
  removeBridgeTeam,
  createInvitation,
  fetchInvitations,
  createOrganization,
  createOrganizationWorkspace,
  fetchOrganizationNames,
  fetchTenants,
  fetchWorkspaceCreation,
  fetchInviteEmailEnabled,
  fetchFreeBetaSeen,
  markFreeBetaSeen,
  fetchConnectorAppManagement,
  createRoom,
  deleteBridge,
  deleteRoom,
  CloudBoxesFullError,
  CloudMachineRefusedError,
  ensureCloudMachine,
  fetchAuthConfig,
  probeGateway,
  fetchBridges,
  fetchMe,
  gatewayFetch,
  ownsOwnerAddressedAgent,
  recordTemplateRun,
  registerKnownAgent,
  updateAgentDisplayName,
  renameAgent,
  updateBridge,
  AgentManagementUnavailableError,
  enrollConsoleController,
  fetchAdvancedConfigSchema,
  fetchManagedAgent,
  fetchManagedAgents,
  managementErrorCode,
  managementErrorMessage,
  revokeManagementController,
  updateManagementController,
  fetchControllerRelease,
  fetchManagementControllers,
  fetchMachineListedLogins,
  giveMachineLogin,
  recheckMachineProvider,
  fetchMachineOperation,
  startMachineBrowserSignIn,
  fetchMachineBrowserSignIn,
  sendMachineSignInCode,
  setAgentSecretExpiry,
  fetchAgentManagementAccess,
  updateCanManageAgents,
  updateManagedAgent,
  fetchAvatarSettings,
  fetchAgentIconChoices,
  fetchAddressingPolicy,
} = await import('./gateway-client');

const SERVER = {
  id: 'srv-1',
  name: 'S',
  url: 'https://switch.example.com',
  dashboardUrl: null,
  managed: false,
} as never;
const MANAGED = {
  id: 'srv-local',
  name: 'Local',
  url: 'https://switch.example.com',
  managed: true,
} as never;

/** `SERVER` under a different id — `SERVER` is typed `as never` so TypeScript
 * can hand it to every call expecting a full `SwitchServer`, but that also
 * means it cannot be spread. Used where a test needs several distinct servers
 * (e.g. the per-server avatar-settings cache) without redeclaring every field. */
function serverWithId(id: string): typeof SERVER {
  return { id, name: 'S', url: 'https://switch.example.com', managed: false } as never;
}

/** A structurally-valid JWT whose payload `exp` is `secondsFromNow` in the
 * future (or past when negative). Signature is a placeholder — the client only
 * base64-decodes the payload to read `exp`. */
function makeJwt(secondsFromNow: number): string {
  const header = Buffer.from(JSON.stringify({ alg: 'HS256', typ: 'JWT' })).toString('base64url');
  const exp = Math.floor(Date.now() / 1000) + secondsFromNow;
  const payload = Buffer.from(JSON.stringify({ sub: 'u1', exp })).toString('base64url');
  return `${header}.${payload}.sig`;
}

function okMeResponse(): Response {
  return {
    status: 200,
    ok: true,
    json: async () => ({ id: 'u1', name: 'Ada', email: 'ada@example.com', role: 'user' }),
    headers: { get: () => null, getSetCookie: () => [] },
    text: async () => '',
  } as unknown as Response;
}

function unauthorizedResponse(): Response {
  return {
    status: 401,
    ok: false,
    json: async () => ({}),
    headers: { get: () => null, getSetCookie: () => [] },
    text: async () => 'Token expired',
  } as unknown as Response;
}

function cookieHeaderOf(call: unknown[]): string {
  const init = call[1] as { headers: Record<string, string> };
  return init.headers.Cookie;
}

const fetchMock = vi.fn(async () => okMeResponse());

const CONNECTOR_APP = {
  slug: 'github',
  name: 'GitHub',
  kind: 'github_app',
  source: 'saved',
  configuration_variables: ['GITHUB_CONNECTIONS_CONFIG_PATH'],
  deprecated: false,
  client_id: 'Iv1',
  saved_client_id: 'Iv1',
  fields: { slug: 'switch-example' },
  secrets: {
    client_secret: { set: true, last4: 'ab12' },
    private_key: { set: true, fingerprint: 'SHA256:abc' },
  },
  saved_ignored: false,
  unreadable: false,
  load_error: null,
  redirect_uri: 'https://switch.example.com/gateway/provider-connections/github/callback',
  redirect_uris: ['https://switch.example.com/gateway/provider-connections/github/callback'],
  needs_public_url: true,
  scopes: [],
  serves: [],
  setup_blocked: null,
  read_only: false,
  lacks_write: [],
  install_url: 'https://github.com/apps/switch-example/installations/new',
  updated_by_name: 'Ada',
  updated_at: '2026-10-16T09:00:00+00:00',
  connected_members: 3,
  workspaces: 1,
  stale_connections: 0,
  choice_fields: [],
  choices: {},
};

describe('gatewayFetch proactive session renewal', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    fetchMock.mockImplementation(async () => okMeResponse());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('attaches the stored token without renewing when it is far from expiry', async () => {
    const jwt = makeJwt(2 * 60 * 60); // 2h out, beyond the 1h leeway
    getSessionCookie.mockResolvedValue(jwt);

    await fetchMe(SERVER);

    expect(refreshSession).not.toHaveBeenCalled();
    expect(cookieHeaderOf(fetchMock.mock.calls[0])).toBe(`switch_auth=${jwt}`);
  });

  it('renews and attaches the fresh token when the stored token is near expiry', async () => {
    const stale = makeJwt(10 * 60); // 10min out, inside the 1h leeway
    const fresh = makeJwt(24 * 60 * 60);
    getSessionCookie.mockResolvedValue(stale);
    refreshSession.mockResolvedValue(fresh);

    await fetchMe(SERVER);

    expect(refreshSession).toHaveBeenCalledExactlyOnceWith(SERVER, stale);
    expect(cookieHeaderOf(fetchMock.mock.calls[0])).toBe(`switch_auth=${fresh}`);
  });

  it('falls back to the current token when renewal does not succeed', async () => {
    const stale = makeJwt(5 * 60);
    getSessionCookie.mockResolvedValue(stale);
    refreshSession.mockResolvedValue(null);

    await fetchMe(SERVER);

    expect(refreshSession).toHaveBeenCalledOnce();
    // Call still goes out (with the stale token) — it will 401 and the caller
    // prompts an interactive sign-in rather than the renewal silently faking it.
    expect(cookieHeaderOf(fetchMock.mock.calls[0])).toBe(`switch_auth=${stale}`);
  });

  it('dedupes concurrent renewals into a single refresh round-trip', async () => {
    const stale = makeJwt(5 * 60);
    const fresh = makeJwt(24 * 60 * 60);
    getSessionCookie.mockResolvedValue(stale);
    let resolveRefresh: (value: string) => void = () => {};
    refreshSession.mockReturnValue(
      new Promise<string>((resolve) => {
        resolveRefresh = resolve;
      })
    );

    const calls = Promise.all([fetchMe(SERVER), fetchMe(SERVER), fetchMe(SERVER)]);
    resolveRefresh(fresh);
    await calls;

    expect(refreshSession).toHaveBeenCalledOnce();
    for (const call of fetchMock.mock.calls) {
      expect(cookieHeaderOf(call)).toBe(`switch_auth=${fresh}`);
    }
  });

  it('throws unauthorized without renewing when no token is stored', async () => {
    getSessionCookie.mockResolvedValue(null);

    await expect(fetchMe(SERVER)).rejects.toMatchObject({ kind: 'unauthorized' });
    expect(refreshSession).not.toHaveBeenCalled();
    expect(reauthenticateManagedServer).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe('gatewayFetch console attribution', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    fetchMock.mockImplementation(async () => okMeResponse());
    getSessionCookie.mockResolvedValue(makeJwt(2 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  function headersOf(call: unknown[] | undefined): Record<string, string> {
    return ((call?.[1] as RequestInit | undefined)?.headers ?? {}) as Record<string, string>;
  }

  it('says which Console is calling a server it manages', async () => {
    await fetchMe(MANAGED);

    expect(headersOf(fetchMock.mock.calls[0])).toMatchObject({
      'X-Switch-Console-Id': 'console-1',
      'X-Switch-Console-Name': 'alice@laptop',
    });
  });

  it('keeps saying so on the retry after a silent re-login', async () => {
    reauthenticateManagedServer.mockResolvedValue(makeJwt(24 * 60 * 60));
    fetchMock.mockResolvedValueOnce(unauthorizedResponse());

    await fetchMe(MANAGED);

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(headersOf(fetchMock.mock.calls[1])).toMatchObject({
      'X-Switch-Console-Id': 'console-1',
    });
  });

  it('asks for the host to be read again when a managed server does not answer', async () => {
    fetchMock.mockRejectedValueOnce(new TypeError('fetch failed'));

    await expect(fetchMe(MANAGED)).rejects.toThrow(/Can.t reach/);

    expect(noteManagedServerUnanswered).toHaveBeenCalledExactlyOnceWith(MANAGED);
  });

  it('tells a server someone else runs nothing about the desktop', async () => {
    await fetchMe(SERVER);

    const headers = headersOf(fetchMock.mock.calls[0]);
    expect(headers).not.toHaveProperty('X-Switch-Console-Id');
    expect(headers).not.toHaveProperty('X-Switch-Console-Name');
  });
});

describe('gatewayFetch managed-server silent re-auth', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    fetchMock.mockImplementation(async () => okMeResponse());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('mints a session for the managed server when none is stored', async () => {
    const minted = makeJwt(24 * 60 * 60);
    getSessionCookie.mockResolvedValue(null);
    reauthenticateManagedServer.mockResolvedValue(minted);

    await fetchMe(MANAGED);

    expect(reauthenticateManagedServer).toHaveBeenCalledExactlyOnceWith(MANAGED);
    expect(cookieHeaderOf(fetchMock.mock.calls[0])).toBe(`switch_auth=${minted}`);
  });

  it('re-logins and retries once on a 401 for the managed server', async () => {
    const stored = makeJwt(24 * 60 * 60); // fresh, so no proactive renewal
    const reissued = makeJwt(24 * 60 * 60);
    getSessionCookie.mockResolvedValue(stored);
    reauthenticateManagedServer.mockResolvedValue(reissued);
    fetchMock.mockResolvedValueOnce(unauthorizedResponse());

    const user = await fetchMe(MANAGED);

    expect(user.id).toBe('u1');
    expect(reauthenticateManagedServer).toHaveBeenCalledOnce();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(cookieHeaderOf(fetchMock.mock.calls[0])).toBe(`switch_auth=${stored}`);
    expect(cookieHeaderOf(fetchMock.mock.calls[1])).toBe(`switch_auth=${reissued}`);
  });

  it('surfaces unauthorized when the managed re-login fails', async () => {
    const stored = makeJwt(24 * 60 * 60);
    getSessionCookie.mockResolvedValue(stored);
    reauthenticateManagedServer.mockResolvedValue(null);
    fetchMock.mockResolvedValue(unauthorizedResponse());

    await expect(fetchMe(MANAGED)).rejects.toMatchObject({ kind: 'unauthorized' });
    expect(reauthenticateManagedServer).toHaveBeenCalledOnce();
    // Only the initial attempt — no retry when re-login yields no token.
    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it('does not attempt re-login on a 401 for a non-managed server', async () => {
    const stored = makeJwt(24 * 60 * 60);
    getSessionCookie.mockResolvedValue(stored);
    fetchMock.mockResolvedValue(unauthorizedResponse());

    await expect(fetchMe(SERVER)).rejects.toMatchObject({ kind: 'unauthorized' });
    expect(reauthenticateManagedServer).not.toHaveBeenCalled();
    expect(fetchMock).toHaveBeenCalledOnce();
  });
});

describe('gatewayFetch host reachability gate', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
  });

  afterEach(() => {
    managedServerHostBlocked.mockReturnValue(null);
    vi.unstubAllGlobals();
  });

  it('fails with the host state, without touching the network or the session', async () => {
    managedServerHostBlocked.mockReturnValue({
      ...unknownHostReachability('vm'),
      status: 'unreachable',
      lastError: 'connect ETIMEDOUT',
    });

    await expect(fetchMe(MANAGED)).rejects.toBeInstanceOf(HostUnreachableError);
    expect(fetchMock).not.toHaveBeenCalled();
    expect(getSessionCookie).not.toHaveBeenCalled();
  });
});

describe('gatewayFetch managed-stack gate', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
  });

  afterEach(() => {
    managedServerStoppedPhase.mockReturnValue(null);
    vi.unstubAllGlobals();
  });

  it('fails with the lifecycle state, without touching the network or the session', async () => {
    managedServerStoppedPhase.mockReturnValue('stopped');

    await expect(fetchMe(MANAGED)).rejects.toBeInstanceOf(ManagedServerStoppedError);
    expect(fetchMock).not.toHaveBeenCalled();
    // The renewal that would otherwise warn about the same absence never runs.
    expect(getSessionCookie).not.toHaveBeenCalled();
    expect(refreshSession).not.toHaveBeenCalled();
  });

  it('names the server, so the failure reads as the state the user is looking at', async () => {
    managedServerStoppedPhase.mockReturnValue('stopped');
    await expect(fetchMe(MANAGED)).rejects.toThrow(/Local's Switch stack is not running/);
  });

  it('lets calls through while the stack is up', async () => {
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
    fetchMock.mockResolvedValue(okMeResponse());
    await fetchMe(MANAGED);
    expect(fetchMock).toHaveBeenCalledOnce();
  });
});

function jsonResponse(body: unknown): Response {
  return {
    status: 200,
    ok: true,
    json: async () => body,
    headers: { get: () => null, getSetCookie: () => [] },
    text: async () => JSON.stringify(body),
  } as unknown as Response;
}

function errorResponse(status: number, body: string): Response {
  return {
    status,
    ok: false,
    json: async () => ({}),
    headers: { get: () => null, getSetCookie: () => [] },
    text: async () => body,
  } as unknown as Response;
}

function bodyOf(call: unknown[]): Record<string, unknown> {
  const init = call[1] as { body: string };
  return JSON.parse(init.body) as Record<string, unknown>;
}

describe('recordTemplateRun', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('counts a run of the template it names', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ template_id: 'official:switch-expert', run_count: 3 }) as never
    );

    await expect(recordTemplateRun(SERVER, 'official:switch-expert')).resolves.toBe(true);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toMatch(/\/templates\/official%3Aswitch-expert\/runs$/);
    expect(init.method).toBe('POST');
  });

  it('says a run went uncounted on a server that does not count runs', async () => {
    fetchMock.mockResolvedValue(errorResponse(404, '{"detail":"Not Found"}') as never);
    await expect(recordTemplateRun(SERVER, 't-1')).resolves.toBe(false);
  });

  it('fails on anything else', async () => {
    fetchMock.mockResolvedValue(errorResponse(500, 'boom') as never);
    await expect(recordTemplateRun(SERVER, 't-1')).rejects.toMatchObject({ status: 500 });
  });
});

describe('room creation', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('maps the bridge list, defaulting is_default, preconfigured and home_url when absent', async () => {
    // `home_url` post-dates the pinned switch-core, so a current server omits
    // it entirely — that has to read as "no link", not undefined.
    fetchMock.mockResolvedValue(
      jsonResponse([
        {
          bridge_id: 'b1',
          bridge_type: 'mattermost',
          display_name: 'Mattermost',
          status: 'active',
          is_default: true,
          preconfigured: true,
          home_url: 'mattermost://chat.example.com/switch',
          channel_creation_supported: true,
          channel_creation_enabled: true,
          directory_search_hint: 'Your name, handle or email',
        },
        { bridge_id: 'b2', bridge_type: 'slack', display_name: 'Slack', status: 'stopped' },
      ]) as never
    );

    await expect(fetchBridges(SERVER)).resolves.toEqual([
      {
        id: 'b1',
        type: 'mattermost',
        displayName: 'Mattermost',
        status: 'active',
        isDefault: true,
        preconfigured: true,
        homeUrl: 'mattermost://chat.example.com/switch',
        channelCreationSupported: true,
        canCreateChannels: true,
        channelCreationBlocker: null,
        directorySearchSupported: true,
        directorySearchHint: 'Your name, handle or email',
        attention: null,
        attentionAction: null,
        agentBotsOwner: null,
        teamPlacementSupported: false,
        channelIdsRefused: null,
        privateChannels: null,
        privateChannelNeedsLinkedAccount: false,
        publicChannelAddsCreator: false,
        receivesWebhooks: false,
        webhookUrl: null,
        commands: {},
        keepsRoomsOnDelete: false,
      },
      {
        id: 'b2',
        type: 'slack',
        displayName: 'Slack',
        status: 'stopped',
        isDefault: false,
        // Absent on a server predating the flag: unknown, not "a person connected it".
        preconfigured: null,
        homeUrl: null,
        // Both fields post-date the pinned switch-core too, defaulting the
        // same way home_url does: absent reads as the pre-capability world,
        // where every bridge could create a channel.
        channelCreationSupported: true,
        canCreateChannels: true,
        channelCreationBlocker: null,
        directorySearchSupported: true,
        directorySearchHint: 'Your name or handle',
        attention: null,
        attentionAction: null,
        agentBotsOwner: null,
        teamPlacementSupported: false,
        channelIdsRefused: null,
        privateChannels: null,
        privateChannelNeedsLinkedAccount: false,
        publicChannelAddsCreator: false,
        receivesWebhooks: false,
        webhookUrl: null,
        commands: {},
        keepsRoomsOnDelete: false,
      },
    ]);
  });

  it('carries an attention note and the distributed-Teams flag when the server reports them', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse([
        {
          bridge_id: 'b1',
          bridge_type: 'teams',
          display_name: 'Contoso Teams',
          status: 'active',
          attention: 'The organisation’s admin withdrew approval for this app.',
          team_placement_supported: true,
        },
      ]) as never
    );

    const [bridge] = await fetchBridges(SERVER);

    expect(bridge).toMatchObject({
      attention: 'The organisation’s admin withdrew approval for this app.',
      teamPlacementSupported: true,
    });
  });

  it('carries Link again only when the server says a new link resolves the attention', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse([
        {
          bridge_id: 'b1',
          bridge_type: 'signal',
          display_name: 'Team phone',
          status: 'active',
          attention: 'Link this Signal account again.',
          attention_action: 'link_again',
        },
        {
          bridge_id: 'b2',
          bridge_type: 'signal',
          display_name: 'Other phone',
          status: 'active',
          attention: 'Send 123456 to Note to Self.',
          attention_action: null,
        },
        {
          bridge_id: 'b3',
          bridge_type: 'signal',
          display_name: 'Older server',
          status: 'active',
          attention: 'Something.',
        },
        {
          bridge_id: 'b4',
          bridge_type: 'signal',
          display_name: 'Own phone',
          status: 'active',
          attention: 'Link the phone to the daemon again.',
          attention_action: 'link_again_own_daemon',
        },
        {
          bridge_id: 'b5',
          bridge_type: 'signal',
          display_name: 'Newer server',
          status: 'active',
          attention: 'Something new.',
          attention_action: 'something_this_build_does_not_know',
        },
      ]) as never
    );

    const bridges = await fetchBridges(SERVER);

    expect(bridges.map((b) => b.attentionAction)).toEqual([
      'link_again',
      null,
      null,
      'link_again_own_daemon',
      null,
    ]);
  });

  it('carries whose account makes the agent bots on a Zulip connection', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse([
        {
          bridge_id: 'b1',
          bridge_type: 'zulip',
          display_name: 'Example Zulip',
          status: 'active',
          agent_bots_owner: 'ada@zulip.example.com',
        },
      ]) as never
    );

    const [bridge] = await fetchBridges(SERVER);

    expect(bridge.agentBotsOwner).toBe('ada@zulip.example.com');
  });

  it('carries why a Teams connection cannot make a channel yet, leaving the switch as set', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse([
        {
          bridge_id: 'b1',
          bridge_type: 'teams',
          display_name: 'Contoso Teams',
          status: 'active',
          channel_creation_supported: true,
          channel_creation_enabled: true,
          channel_creation_blocker: 'No default team is set for this Teams messaging app.',
          team_placement_supported: true,
        },
      ]) as never
    );

    const [bridge] = await fetchBridges(SERVER);

    expect(bridge).toMatchObject({
      canCreateChannels: true,
      channelCreationBlocker: 'No default team is set for this Teams messaging app.',
    });
  });

  it('carries why a connection binds no chat by id', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse([
        {
          bridge_id: 'b1',
          bridge_type: 'telegram',
          display_name: 'Telegram',
          status: 'active',
          channel_ids_refused: 'Rooms come from connecting a chat.',
        },
      ]) as never
    );

    const [bridge] = await fetchBridges(SERVER);
    expect(bridge.channelIdsRefused).toBe('Rooms come from connecting a chat.');
  });

  it('carries whether a connection can make a private channel and whether it needs a linked account', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse([
        {
          bridge_id: 'b1',
          bridge_type: 'teams',
          display_name: 'Teams',
          status: 'active',
          private_channels_supported: true,
          private_channel_needs_linked_account: true,
        },
        { bridge_id: 'b2', bridge_type: 'teams', display_name: 'Older', status: 'active' },
      ]) as never
    );

    const [current, older] = await fetchBridges(SERVER);
    expect(current.privateChannels).toBe(true);
    expect(current.privateChannelNeedsLinkedAccount).toBe(true);
    expect(older.privateChannels).toBeNull();
    expect(older.privateChannelNeedsLinkedAccount).toBe(false);
  });

  it('carries whether a new public channel puts its creator in it', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse([
        {
          bridge_id: 'b1',
          bridge_type: 'slack',
          display_name: 'Slack',
          status: 'active',
          public_channel_adds_creator: true,
        },
        { bridge_id: 'b2', bridge_type: 'slack', display_name: 'Older', status: 'active' },
      ]) as never
    );

    const [current, older] = await fetchBridges(SERVER);
    expect(current.publicChannelAddsCreator).toBe(true);
    expect(older.publicChannelAddsCreator).toBe(false);
  });

  it('reads the effective answer as the platform ceiling ANDed with the operator switch', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse([
        {
          bridge_id: 'b1',
          bridge_type: 'telegram',
          display_name: 'Telegram',
          status: 'active',
          channel_creation_supported: false,
          channel_creation_enabled: true,
        },
        {
          bridge_id: 'b2',
          bridge_type: 'slack',
          display_name: 'Slack',
          status: 'active',
          channel_creation_supported: true,
          channel_creation_enabled: false,
        },
      ]) as never
    );

    const [telegram, slack] = await fetchBridges(SERVER);

    // Telegram: the platform ceiling is the binding constraint, regardless of
    // what an operator's switch says.
    expect(telegram).toMatchObject({ channelCreationSupported: false, canCreateChannels: false });
    // Slack: the platform can, but the operator withheld it from this connection.
    expect(slack).toMatchObject({ channelCreationSupported: true, canCreateChannels: false });
  });

  it('makes a room with no bridge internal, not one on the default app', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        id: 'room-1',
        name: 'design',
        description: 'd',
        channel_type: 'channel_public',
        agent_count: 0,
        bridge_display_name: null,
        archived: false,
        created_at: '2026-01-01T00:00:00Z',
      }) as never
    );

    await createRoom(SERVER, {
      name: 'design',
      description: 'd',
      bridgeId: null,
      agentIds: [],
      channel: null,
      groupId: null,
      access: null,
    });

    expect(bodyOf(fetchMock.mock.calls[0])).toMatchObject({ bridge_id: null, internal_only: true });
  });

  it('names a chosen bridge and a channel type, never the internal-only escape hatch', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        id: 'room-1',
        name: 'design',
        description: 'd',
        channel_type: 'channel_public',
        agent_count: 1,
        bridge_display_name: 'Mattermost',
        owner_id: 'u1',
        archived: false,
        created_at: '2026-01-01T00:00:00Z',
      }) as never
    );

    const room = await createRoom(SERVER, {
      name: 'design',
      description: 'd',
      bridgeId: 'b1',
      agentIds: ['a1'],
      channel: null,
      groupId: null,
      access: null,
    });

    const body = bodyOf(fetchMock.mock.calls[0]);
    expect(body).toMatchObject({
      name: 'design',
      description: 'd',
      bridge_id: 'b1',
      channel_type: 'channel_public',
      agent_ids: ['a1'],
    });
    expect(body).not.toHaveProperty('internal_only');
    expect(room.ownerId).toBe('u1');
  });

  it('asks for a private channel, a group and an access level when chosen', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        id: 'room-1',
        name: 'design',
        description: 'd',
        channel_type: 'channel_private',
        agent_count: 0,
        bridge_display_name: 'Slack',
        archived: false,
        created_at: '2026-01-01T00:00:00Z',
      }) as never
    );

    await createRoom(SERVER, {
      name: 'design',
      description: 'd',
      bridgeId: 'b1',
      agentIds: [],
      channel: { kind: 'new', private: true },
      groupId: 'g1',
      access: 'public',
    });

    const body = bodyOf(fetchMock.mock.calls[0]);
    expect(body).toMatchObject({
      channel_type: 'channel_private',
      group_id: 'g1',
      read_visibility: 'public',
    });
    expect(body).not.toHaveProperty('write_visibility');
  });

  it('binds an existing channel by id and leaves its type and access to the server', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        id: 'room-1',
        name: 'design',
        description: 'd',
        channel_type: 'channel_public',
        agent_count: 0,
        bridge_display_name: 'Slack',
        archived: false,
        created_at: '2026-01-01T00:00:00Z',
      }) as never
    );

    await createRoom(SERVER, {
      name: 'design',
      description: 'd',
      bridgeId: 'b1',
      agentIds: [],
      channel: { kind: 'existing', externalChannelId: 'C123' },
      groupId: null,
      access: null,
    });

    const body = bodyOf(fetchMock.mock.calls[0]);
    expect(body).toMatchObject({ external_channel_id: 'C123' });
    expect(body).not.toHaveProperty('channel_type');
    expect(body).not.toHaveProperty('read_visibility');
    expect(body).not.toHaveProperty('group_id');
  });

  it("sends a new channel's visibility, and a private room's write visibility, for an older server", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        id: 'room-1',
        name: 'design',
        description: 'd',
        channel_type: 'channel_private',
        agent_count: 0,
        bridge_display_name: 'Slack',
        archived: false,
        created_at: '2026-01-01T00:00:00Z',
      }) as never
    );
    const create = (channel: NewRoomChannel, access: RoomAccess | null) =>
      createRoom(SERVER, {
        name: 'design',
        description: 'd',
        bridgeId: 'b1',
        agentIds: [],
        channel,
        groupId: null,
        access,
      });

    // Nothing picked: what the dialog shows, rather than the server's default.
    await create({ kind: 'new', private: true }, null);
    expect(bodyOf(fetchMock.mock.calls[0])).toMatchObject({
      read_visibility: 'private',
      write_visibility: 'private',
    });

    await create({ kind: 'new', private: false }, 'private');
    expect(bodyOf(fetchMock.mock.calls[1])).toMatchObject({
      read_visibility: 'private',
      write_visibility: 'private',
    });

    await create({ kind: 'new', private: true }, 'public');
    const body = bodyOf(fetchMock.mock.calls[2]);
    expect(body).toMatchObject({ read_visibility: 'public' });
    expect(body).not.toHaveProperty('write_visibility');
  });

  it('sends blank instructions as null rather than an empty string', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        id: 'room-1',
        name: 'design',
        description: 'd',
        channel_type: 'channel_public',
        agent_count: 0,
        bridge_display_name: null,
        archived: false,
        created_at: '2026-01-01T00:00:00Z',
      }) as never
    );

    await createRoom(SERVER, {
      name: 'design',
      description: 'd',
      instructions: '   ',
      bridgeId: 'b1',
      agentIds: [],
      channel: null,
      groupId: null,
      access: null,
    });

    expect(bodyOf(fetchMock.mock.calls[0]).instructions).toBeNull();
  });

  it("unwraps the gateway's detail envelope so a failure can be shown in the user's terms", async () => {
    fetchMock.mockResolvedValue(errorResponse(400, '{"detail":"Bridge not running: b1"}') as never);

    await expect(
      createRoom(SERVER, {
        name: 'x',
        description: 'y',
        bridgeId: 'b1',
        agentIds: [],
        channel: null,
        groupId: null,
        access: null,
      })
    ).rejects.toMatchObject({ status: 400, detail: 'Bridge not running: b1' });
  });

  it('carries the code of a coded refusal beside its detail', async () => {
    fetchMock.mockResolvedValue(
      errorResponse(
        409,
        '{"detail":"The owner stopped the cloud machine. Start it in Switch Console.","code":"machine_stopped"}'
      ) as never
    );

    await expect(cloudMachineLifecycle(SERVER, 'machine', 'start', 3)).rejects.toMatchObject({
      status: 409,
      detail: 'The owner stopped the cloud machine. Start it in Switch Console.',
      code: 'machine_stopped',
    });
  });

  it('leaves detail unset when the error body is not a detail envelope', async () => {
    fetchMock.mockResolvedValue(errorResponse(502, '<html>bad gateway</html>') as never);

    await expect(
      createRoom(SERVER, {
        name: 'x',
        description: 'y',
        bridgeId: 'b1',
        agentIds: [],
        channel: null,
        groupId: null,
        access: null,
      })
    ).rejects.toMatchObject({ status: 502, detail: undefined });
  });
});

describe('registerKnownAgent', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
    fetchMock.mockImplementation(
      async () =>
        ({
          status: 200,
          ok: true,
          json: async () => ({ id: 'sw-1', api_key: 'tok-123' }),
          headers: { get: () => null, getSetCookie: () => [] },
          text: async () => '',
        }) as unknown as Response
    );
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('sends the caller-supplied agent_type rather than a hardcoded default', async () => {
    // The type governs the agent's provider label and the replies the gateway
    // builds for it, so a default here would silently mislabel every
    // non-Claude agent (CHOO-1436).
    const registered = await registerKnownAgent(SERVER, {
      name: 'codex-agent',
      description: 'Codex running in repo',
      agentType: 'codex',
      options: { channels_enabled: true, repo_dir: '/repo' },
      iconUrl: null,
      displayName: null,
    });

    expect(registered).toEqual({ id: 'sw-1', apiKey: 'tok-123' });
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, { body: string }];
    expect(JSON.parse(init.body)).toEqual({
      agent_type: 'codex',
      name: 'codex-agent',
      description: 'Codex running in repo',
      options: { channels_enabled: true, repo_dir: '/repo' },
      icon_url: null,
      display_name: null,
      overwrite: false,
    });
  });

  it('sends the human display name alongside the identifier', async () => {
    // The two are different strings on purpose: `name` routes, `display_name`
    // is what a chat platform renders. Dropping the label here would leave the
    // create form's field with nowhere to land.
    await registerKnownAgent(SERVER, {
      name: 'switch-dev',
      description: 'Codex running in repo',
      agentType: 'codex',
      options: { channels_enabled: true, repo_dir: '/repo' },
      iconUrl: null,
      displayName: 'Switch Dev',
    });

    const [, init] = fetchMock.mock.calls[0] as unknown as [string, { body: string }];
    expect(JSON.parse(init.body)).toMatchObject({
      name: 'switch-dev',
      display_name: 'Switch Dev',
    });
  });
});

describe('ownsOwnerAddressedAgent', () => {
  let listedAgents: unknown[] = [];
  const routedFetch = vi.fn<(url: string) => Promise<Response>>();

  /** An agent as `GET /agents` returns it, with only the fields the probe uses
   * spelled out per case. */
  function listedAgent(fields: {
    id: string;
    owner_id: string | null;
    addressing_policy?: unknown;
  }): unknown {
    return {
      name: fields.id,
      description: '',
      connector_type: 'http',
      owner_name: null,
      known_agent_type: null,
      created_at: '2026-01-01T00:00:00Z',
      ...fields,
    };
  }

  beforeEach(() => {
    vi.clearAllMocks();
    listedAgents = [];
    // `GET /auth/me` answers as `u1`; everything else is the agent list.
    routedFetch.mockImplementation(async (url: string) =>
      url.endsWith('/auth/me') ? okMeResponse() : jsonResponse(listedAgents)
    );
    vi.stubGlobal('fetch', routedFetch);
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('reads the whole answer off the agent list', async () => {
    // The policy is on the list response now, so the probe costs `/auth/me`
    // plus `/agents` and nothing per agent — however many the user owns
    // (CHOO-2137).
    listedAgents = Array.from({ length: 20 }, (_, i) =>
      listedAgent({
        id: `a${i}`,
        owner_id: 'u1',
        addressing_policy: ownerOnlyPolicy(),
      })
    );

    await expect(ownsOwnerAddressedAgent(SERVER)).resolves.toBe(true);
    expect(routedFetch).toHaveBeenCalledTimes(2);
  });

  it('ignores an owner-restricted agent belonging to somebody else', async () => {
    listedAgents = [
      listedAgent({ id: 'theirs', owner_id: 'u2', addressing_policy: ownerOnlyPolicy() }),
    ];

    await expect(ownsOwnerAddressedAgent(SERVER)).resolves.toBe(false);
  });

  it('ignores an agent of the user’s that anyone may address', async () => {
    listedAgents = [
      listedAgent({ id: 'open', owner_id: 'u1', addressing_policy: null }),
      listedAgent({ id: 'rule-less', owner_id: 'u1', addressing_policy: { rules: [] } }),
    ];

    await expect(ownsOwnerAddressedAgent(SERVER)).resolves.toBe(false);
  });

  it('counts a hand-built policy that names the owner, not just the shortcut', async () => {
    // A rule set the chooser calls `custom` still leans on owner recognition,
    // so an unlinked account costs the user just as much there.
    listedAgents = [
      listedAgent({
        id: 'scoped',
        owner_id: 'u1',
        addressing_policy: {
          rules: [
            { rooms: ['room-1'], room_groups: '*', users: [], agents: [], owner: true },
            { rooms: '*', room_groups: '*', users: ['u9'], agents: [], owner: false },
          ],
        },
      }),
    ];

    await expect(ownsOwnerAddressedAgent(SERVER)).resolves.toBe(true);
  });

  it('stays quiet against a server that does not report policies on the list', async () => {
    // Older switch-core carries `addressing_policy` only on `GET /agents/{id}`.
    // Absent has to read as "nothing to warn about" rather than warn on a guess.
    listedAgents = [listedAgent({ id: 'unknown-policy', owner_id: 'u1' })];

    await expect(ownsOwnerAddressedAgent(SERVER)).resolves.toBe(false);
  });

  it('propagates a failed list read instead of answering false', async () => {
    // The caller turns a rejection into a log line and no warning; a false here
    // would be indistinguishable from a real "you own nothing restricted".
    routedFetch.mockImplementation(async (url: string) =>
      url.endsWith('/auth/me') ? okMeResponse() : errorResponse(503, 'gateway down')
    );

    await expect(ownsOwnerAddressedAgent(SERVER)).rejects.toMatchObject({ status: 503 });
  });
});

describe('agent display name', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('PUTs a display name, or null to clear it', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        id: 'a1',
        name: 'helper',
        display_name: 'Helper',
        description: '',
        connector_type: 'mcp',
        owner_name: 'Ada',
        known_agent_type: null,
        created_at: '2026-01-01T00:00:00Z',
      }) as never
    );

    const agent = await updateAgentDisplayName(SERVER, 'a1', 'Helper');
    await updateAgentDisplayName(SERVER, 'a1', null);

    const [url, init] = fetchMock.mock.calls[0] as unknown as [
      string,
      { method: string; body: string },
    ];
    expect(url).toBe('https://switch.example.com/gateway/agents/a1/display-name');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(init.body)).toEqual({ display_name: 'Helper' });
    const [, cleared] = fetchMock.mock.calls[1] as unknown as [string, { body: string }];
    expect(JSON.parse(cleared.body)).toEqual({ display_name: null });
    expect(agent.displayName).toBe('Helper');
  });
});

describe('fetchAddressingPolicy', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("reads the agent's policy, and whether the signed-in user may let more in", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ addressing_policy: ownerOnlyPolicy(), can_widen_addressing: false }) as never
    );

    expect(await fetchAddressingPolicy(SERVER, 'a1')).toEqual({
      policy: ownerOnlyPolicy(),
      canWiden: false,
    });
    expect((fetchMock.mock.calls[0] as unknown as [string])[0]).toBe(
      'https://switch.example.com/gateway/agents/a1'
    );
  });

  it('lets anyone who may change it widen it on a server too old to say, as that server does', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ addressing_policy: null }) as never);

    expect(await fetchAddressingPolicy(SERVER, 'a1')).toEqual({ policy: null, canWiden: true });
  });
});

describe('renameAgent', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('PUTs the name with the display name, and reads back what the rename did', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        agent: {
          id: 'a1',
          name: 'meeting-scribe',
          display_name: 'Meeting Scribe',
          description: '',
          connector_type: 'mcp',
          owner_name: 'Ada',
          known_agent_type: null,
          created_at: '2026-01-01T00:00:00Z',
        },
        old_name: 'notes-taker',
        bridge_failures: ['slack: Slack is down'],
        templates_mentioning_old_name: ['weekly'],
      }) as never
    );

    const outcome = await renameAgent(SERVER, 'a1', 'meeting-scribe', 'Meeting Scribe');

    const [url, init] = fetchMock.mock.calls[0] as unknown as [
      string,
      { method: string; body: string },
    ];
    expect(url).toBe('https://switch.example.com/gateway/agents/a1/name');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(init.body)).toEqual({
      name: 'meeting-scribe',
      display_name: 'Meeting Scribe',
    });
    expect(outcome.agent.name).toBe('meeting-scribe');
    expect(outcome.agent.displayName).toBe('Meeting Scribe');
    expect(outcome.oldName).toBe('notes-taker');
    expect(outcome.bridgeFailures).toEqual(['slack: Slack is down']);
    expect(outcome.templatesMentioningOldName).toEqual(['weekly']);
  });
});

describe('updateBridge', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('PATCHes only the field given, leaving an unset one out of the body', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        bridge_id: 'b1',
        bridge_type: 'slack',
        display_name: 'Slack',
        status: 'active',
        channel_creation_supported: true,
        channel_creation_enabled: false,
      }) as never
    );

    const bridge = await updateBridge(SERVER, 'b1', { channelCreationEnabled: false });

    const [url, init] = fetchMock.mock.calls[0] as unknown as [
      string,
      { method: string; body: string },
    ];
    expect(url).toBe('https://switch.example.com/gateway/collaborations/b1');
    expect(init.method).toBe('PATCH');
    expect(JSON.parse(init.body)).toEqual({ channel_creation_enabled: false });
    expect(bridge).toMatchObject({ canCreateChannels: false, channelCreationSupported: true });
  });

  it('sends no field at all when nothing changed', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        bridge_id: 'b1',
        bridge_type: 'slack',
        display_name: 'Slack',
        status: 'active',
      }) as never
    );

    await updateBridge(SERVER, 'b1', {});

    const [, init] = fetchMock.mock.calls[0] as unknown as [string, { body: string }];
    expect(JSON.parse(init.body)).toEqual({});
  });

  it('sends connection_config only when given, for choosing a distributed Teams default team', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        bridge_id: 'b1',
        bridge_type: 'teams',
        display_name: 'Contoso Teams',
        status: 'active',
      }) as never
    );

    await updateBridge(SERVER, 'b1', {
      channelCreationEnabled: true,
      connectionConfig: { team_id: 'team-1' },
    });

    const [, init] = fetchMock.mock.calls[0] as unknown as [string, { body: string }];
    expect(JSON.parse(init.body)).toEqual({
      channel_creation_enabled: true,
      connection_config: { team_id: 'team-1' },
    });
  });
});

describe('deleteBridge', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('DELETEs the bridge and reports it deleted', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ ok: true }) as never);

    await expect(deleteBridge(SERVER, 'b1')).resolves.toEqual({
      kind: 'deleted',
      leftBehind: null,
    });

    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, { method: string }];
    expect(url).toBe('https://switch.example.com/gateway/collaborations/b1');
    expect(init.method).toBe('DELETE');
  });

  it('escapes the bridge id into the path', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ ok: true }) as never);

    await deleteBridge(SERVER, 'b/1 2');

    const [url] = fetchMock.mock.calls[0] as unknown as [string];
    expect(url).toBe('https://switch.example.com/gateway/collaborations/b%2F1%202');
  });

  it('reports a non-admin as forbidden', async () => {
    fetchMock.mockResolvedValue(errorResponse(403, '{"detail":"Admin only"}') as never);

    await expect(deleteBridge(SERVER, 'b1')).resolves.toEqual({ kind: 'forbidden' });
  });

  it('reports an unknown bridge as not-found rather than deleted', async () => {
    // Somebody else's deletion, or a stale list — either way the rooms this
    // call would have taken with it were not this call's to take.
    fetchMock.mockResolvedValue(errorResponse(404, '{"detail":"Bridge not found"}') as never);

    await expect(deleteBridge(SERVER, 'gone')).resolves.toEqual({ kind: 'not-found' });
  });

  it('reports an expired session as unauthenticated', async () => {
    fetchMock.mockResolvedValue(unauthorizedResponse() as never);

    await expect(deleteBridge(SERVER, 'b1')).resolves.toEqual({ kind: 'unauthenticated' });
  });

  it('propagates a failure it has no case for instead of claiming success', async () => {
    fetchMock.mockResolvedValue(errorResponse(500, 'adapter shutdown failed') as never);

    await expect(deleteBridge(SERVER, 'b1')).rejects.toMatchObject({ status: 500 });
  });
});

describe('deleteRoom', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('keeps the channel unless asked, leaving the request as it was', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ ok: true, channel: null }) as never);

    await expect(deleteRoom(SERVER, 'r/1')).resolves.toBeNull();

    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, { method: string }];
    expect(url).toBe('https://switch.example.com/gateway/rooms/r%2F1');
    expect(init.method).toBe('DELETE');
  });

  it('asks for the channel to be retired, and reports what became of it', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ ok: true, channel: { outcome: 'failed', reason: 'not in channel' } }) as never
    );

    await expect(deleteRoom(SERVER, 'r1', { retireChannel: true })).resolves.toEqual({
      outcome: 'failed',
      reason: 'not in channel',
    });

    const [url] = fetchMock.mock.calls[0] as unknown as [string];
    expect(url).toBe('https://switch.example.com/gateway/rooms/r1?retire_channel=true');
  });
});

describe('GitHub connection transport', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(7200));
  });
  afterEach(() => vi.unstubAllGlobals());
  it('sends objects, encoded once, for start and complete, and reads the account back', async () => {
    const state = 'a'.repeat(43);
    const input = { port: 12345, state, completion_secret: 'b'.repeat(43) };
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          id: state,
          url: `https://switch.example.com/gateway/provider-connections/github/authorize?state=${state}`,
        })
      )
    );
    await startGitHubConnection(SERVER, input);
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ warning: null, login: 'example-user' }))
    );
    expect(
      await completeGitHubConnection(SERVER, state, 'SYNTHETIC-CODE', input.completion_secret)
    ).toEqual({ warning: null, login: 'example-user' });
    const bodies = (fetchMock.mock.calls as unknown[][]).map((call) =>
      JSON.parse((call[1] as RequestInit).body as string)
    );
    expect(bodies).toEqual([
      input,
      { code: 'SYNTHETIC-CODE', completion_secret: input.completion_secret },
    ]);
  });
  it('only accepts authorization URLs on the authenticated server', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          id: 'a'.repeat(43),
          url:
            'https://other.example.com/gateway/provider-connections/github/authorize?state=' +
            'a'.repeat(43),
        })
      )
    );
    await expect(
      startGitHubConnection(SERVER, {
        port: 12345,
        state: 'a'.repeat(43),
        completion_secret: 'b'.repeat(43),
      })
    ).rejects.toThrow('invalid GitHub authorization URL');
  });
  it('accepts the server’s own address on an older server that keeps its dashboard apart', async () => {
    const state = 'a'.repeat(43);
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          id: state,
          url: `https://switch-api.example.com/gateway/provider-connections/github/authorize?state=${state}`,
        })
      )
    );
    const split = {
      ...(SERVER as object),
      url: 'https://switch-api.example.com',
      dashboardUrl: 'https://switch.example.com',
    } as never;
    await expect(
      startGitHubConnection(split, { port: 12345, state, completion_secret: 'b'.repeat(43) })
    ).resolves.toMatchObject({ id: state });
  });
  it('checks state matches the returned authorization id', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          id: 'a'.repeat(43),
          url: 'https://switch.example.com/gateway/provider-connections/github/authorize?state=wrong',
        })
      )
    );
    await expect(
      startGitHubConnection(SERVER, {
        port: 12345,
        state: 'a'.repeat(43),
        completion_secret: 'b'.repeat(43),
      })
    ).rejects.toThrow('invalid GitHub authorization URL');
  });
  it('validates repository status and strips unexpected secrets', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          status: 'connected',
          login: 'example-user',
          install_url: 'https://github.com/apps/example/installations/new',
          installations: [],
          access_token: 'SYNTHETIC',
        })
      )
    );
    expect(await getGitHubConnection(SERVER)).not.toHaveProperty('access_token');
  });
  it('reads the service connections, mapped onto the catalog', async () => {
    const entry = {
      slug: 'github',
      name: 'GitHub',
      category: 'Source control',
      description: 'Repositories.',
      enabled: true,
      auth_type: 'oauth',
      connectable: true,
      configured: false,
      unavailable_reason: 'GitHub can be connected on this server but not granted to agents.',
      status: 'needs_reauthorization',
      consent: 'write',
      connect_levels: ['read', 'write'],
      external_identity: 'ada-gh',
    };
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          connections: [
            entry,
            { ...entry, slug: 'jira', name: 'Jira', enabled: false, status: 'not_connected' },
            {
              ...entry,
              slug: 'example',
              name: 'Example',
              status: 'active',
              pass_through: true,
              token_lifetime: 7200,
              agent_access_note: 'Agents have it for the hour after each sign-in.',
              publisher: 'Example Inc.',
              links: {
                documentation: 'https://docs.example.com',
                support: 'https://example.com/support',
                privacy: 'https://example.com/privacy',
              },
            },
          ],
        })
      )
    );
    expect(await getConnectionCatalog(SERVER)).toEqual([
      {
        slug: 'github',
        name: 'GitHub',
        category: 'Source control',
        description: 'Repositories.',
        publisher: null,
        links: null,
        enabled: true,
        auth_type: 'oauth',
        connectable: true,
        status: 'needs_reauthorization',
        unavailable_reason: entry.unavailable_reason,
        // A server that predates them says none of these.
        unavailable_code: null,
        sign_in_unavailable_reason: null,
        server_setup_needed: false,
        app_source: null,
        github_app_slug: null,
        read_only_reason: null,
        pass_through: false,
        grant_levels: false,
        levels_from_vendor: false,
        token_lifetime: null,
        agent_access_note: null,
        loopback_ports: null,
        key: null,
        sign_in_choices: null,
        paste: [],
        external_identity: 'ada-gh',
        method: null,
        access_note: null,
        reconnect_code: null,
        reconnect_reason: null,
        choices: null,
        consent: 'write',
        connect_levels: ['read', 'write'],
        replaced_by: [],
        access_limit: null,
        app: null,
        // A server without the workspace switch: no workspace layer.
        workspace_enabled: null,
        organization_locked: false,
        custom: null,
        sign_in_app: null,
        app_in_review: false,
        beta: false,
      },
      expect.objectContaining({ slug: 'jira', status: 'coming_soon', unavailable_reason: null }),
      expect.objectContaining({
        slug: 'example',
        status: 'connected',
        pass_through: true,
        token_lifetime: 7200,
        agent_access_note: 'Agents have it for the hour after each sign-in.',
        publisher: 'Example Inc.',
        links: {
          documentation: 'https://docs.example.com',
          support: 'https://example.com/support',
          privacy: 'https://example.com/privacy',
        },
      }),
    ]);
    const [url] = fetchMock.mock.calls.at(-1) as unknown as [string];
    expect(url).toBe('https://switch.example.com/gateway/service-connections');
  });
  it('reads why a service cannot be used as a code, dropping one it does not know', async () => {
    const entry = {
      slug: 'github',
      name: 'GitHub',
      category: 'Source control',
      description: 'Repositories.',
      enabled: true,
      auth_type: 'oauth',
      connectable: false,
      configured: false,
      unavailable_reason: "GitHub can't be used on this server.",
      unavailable_code: 'needs_https',
      status: 'not_connected',
    };
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          connections: [
            entry,
            { ...entry, slug: 'example', unavailable_code: 'some_later_reason' },
            { ...entry, slug: 'jira', enabled: false, unavailable_code: 'coming_soon' },
          ],
        })
      )
    );
    const catalog = await getConnectionCatalog(SERVER);
    expect(
      catalog.map((item) => [item.slug, item.unavailable_code, item.unavailable_reason])
    ).toEqual([
      ['github', 'needs_https', entry.unavailable_reason],
      // A newer server's code this Console doesn't know: its reason is shown as it is.
      ['example', null, entry.unavailable_reason],
      ['jira', null, null],
    ]);
  });
  it('reads what a sign-in asks the person to pick first, and the site they connected at', async () => {
    const site = {
      name: 'site',
      label: 'Datadog site',
      secret: false,
      help: null,
      choices: ['datadoghq.com', 'datadoghq.eu'],
    };
    const entry = {
      slug: 'datadog',
      name: 'Datadog',
      category: 'Observability',
      description: 'Metrics.',
      enabled: true,
      auth_type: 'oauth',
      connectable: true,
      unavailable_reason: null,
      status: 'active',
      sign_in_choices: [site],
      method: 'oauth',
      choices: { site: 'datadoghq.eu' },
    };
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ connections: [entry] })));
    expect(await getConnectionCatalog(SERVER)).toEqual([
      expect.objectContaining({
        slug: 'datadog',
        status: 'connected',
        sign_in_choices: [site],
        choices: { site: 'datadoghq.eu' },
      }),
    ]);
  });
  it('reads what a service takes pasted, and how and why a connection was made', async () => {
    const token = {
      method: 'token',
      label: 'Personal access token',
      fields: [
        { name: 'pat', label: 'Personal access token', secret: true, help: null, choices: null },
      ],
      help_url: 'https://docs.example.test/tokens',
      expires: 'vendor',
      access_note: 'Reaches what your token allows.',
    };
    const keys = {
      ...token,
      method: 'keys',
      label: 'API and application keys',
      expires: 'never',
      access_note: 'Reaches what your keys allow.',
    };
    const entry = {
      slug: 'datadog',
      name: 'Datadog',
      category: 'Observability',
      description: 'Metrics.',
      enabled: true,
      auth_type: 'oauth',
      connectable: true,
      unavailable_reason: null,
      status: 'needs_reauthorization',
      // A newer server's method, and one that ends some other way, are left out.
      paste: [token, keys, { ...token, method: 'certificate' }, { ...token, expires: 'yearly' }],
      method: 'token',
      choices: { site: 'datadoghq.eu' },
      access_note: 'Reaches what your token allows.',
      reconnect_code: 'token_refused',
      reconnect_reason: 'Datadog refused the pasted token. Paste a new one.',
    };
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ connections: [entry] })));
    expect(await getConnectionCatalog(SERVER)).toEqual([
      expect.objectContaining({
        slug: 'datadog',
        status: 'needs_reauthorization',
        paste: [
          { ...token, create_url: null, tip: null },
          { ...keys, create_url: null, tip: null },
        ],
        method: 'token',
        access_note: 'Reaches what your token allows.',
        reconnect_code: 'token_refused',
        reconnect_reason: 'Datadog refused the pasted token. Paste a new one.',
      }),
    ]);
  });
  it('reads why a service can be granted for reading only', async () => {
    const reason =
      "Switch's GitHub App lets agents read only, so GitHub can't be granted for writing.";
    const entry = {
      slug: 'github',
      name: 'GitHub',
      category: 'Source control',
      description: 'Repositories.',
      enabled: true,
      auth_type: 'oauth',
      connectable: true,
      configured: true,
      unavailable_reason: null,
      read_only_reason: reason,
      status: 'active',
    };
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          connections: [entry, { ...entry, slug: 'jira', enabled: false }],
        })
      )
    );
    const catalog = await getConnectionCatalog(SERVER);
    expect(catalog.map((item) => [item.slug, item.read_only_reason])).toEqual([
      ['github', reason],
      ['jira', null],
    ]);
  });
  it('reads the older catalog from a server without service connections', async () => {
    const github = {
      slug: 'github',
      name: 'GitHub',
      category: 'Source control',
      description: 'Repositories.',
      enabled: true,
      auth_type: 'oauth',
      status: 'connected',
    };
    fetchMock
      .mockResolvedValueOnce(new Response('{"detail":"Not Found"}', { status: 404 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ connections: [github] })));
    expect(await getConnectionCatalog(SERVER)).toEqual([
      {
        ...github,
        publisher: null,
        links: null,
        connectable: true,
        unavailable_reason: null,
        unavailable_code: null,
        sign_in_unavailable_reason: null,
        server_setup_needed: false,
        app_source: null,
        github_app_slug: null,
        read_only_reason: null,
        pass_through: false,
        grant_levels: false,
        levels_from_vendor: false,
        token_lifetime: null,
        agent_access_note: null,
        loopback_ports: null,
        key: null,
        sign_in_choices: null,
        paste: [],
        external_identity: null,
        method: null,
        access_note: null,
        reconnect_code: null,
        reconnect_reason: null,
        choices: null,
        consent: null,
        connect_levels: [],
        replaced_by: [],
        access_limit: null,
        app: null,
        workspace_enabled: null,
        organization_locked: false,
        custom: null,
        sign_in_app: null,
        app_in_review: false,
      },
    ]);
    const [url] = fetchMock.mock.calls.at(-1) as unknown as [string];
    expect(url).toBe('https://switch.example.com/gateway/provider-connections/catalog');
    fetchMock
      .mockResolvedValueOnce(new Response('{"detail":"Not Found"}', { status: 404 }))
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ connections: [{ ...github, status: 'pending' }] }))
      );
    await expect(getConnectionCatalog(SERVER)).rejects.toThrow();
  });
  it('reads whether the workspace has each service switched on', async () => {
    const entry = {
      slug: 'example',
      name: 'Example',
      category: 'Observability',
      description: 'Metrics.',
      enabled: true,
      auth_type: 'oauth',
      connectable: true,
      configured: true,
      unavailable_reason: null,
      status: 'not_connected',
      consent: null,
    };
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          connections: [
            { ...entry, workspace_enabled: false, organization_locked: true },
            { ...entry, slug: 'other', workspace_enabled: true, status: 'active', consent: 'read' },
          ],
        })
      )
    );
    expect(
      (await getConnectionCatalog(SERVER)).map(
        ({ slug, workspace_enabled, organization_locked, consent }) => ({
          slug,
          workspace_enabled,
          organization_locked,
          consent,
        })
      )
    ).toEqual([
      { slug: 'example', workspace_enabled: false, organization_locked: true, consent: null },
      { slug: 'other', workspace_enabled: true, organization_locked: false, consent: 'read' },
    ]);
  });
  it("reads the person's own agents for a service", async () => {
    const agents = [
      { agent_id: 'a1', name: 'Helper', granted: true, addressing_open: false },
      { agent_id: 'a2', name: 'Open one', granted: false, addressing_open: true },
    ];
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(agents)));
    // An older server names no grant.
    expect(await fetchConnectionAgents(SERVER, 'google workspace')).toEqual(
      agents.map((agent) => ({ ...agent, grant: null }))
    );
    expect((fetchMock.mock.calls.at(-1) as unknown as [string])[0]).toBe(
      'https://switch.example.com/gateway/service-connections/google%20workspace/agents'
    );

    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify([{ agent_id: 'a1', name: 'Helper', granted: 'yes' }]))
    );
    await expect(fetchConnectionAgents(SERVER, 'example')).rejects.toThrow();

    // A server from before the list: the page says it cannot list them.
    fetchMock.mockResolvedValueOnce(new Response('{"detail":"Not Found"}', { status: 404 }));
    expect(await fetchConnectionAgents(SERVER, 'example')).toBeNull();
    fetchMock.mockResolvedValueOnce(new Response('{"detail":"boom"}', { status: 500 }));
    await expect(fetchConnectionAgents(SERVER, 'example')).rejects.toMatchObject({ status: 500 });
  });
  it("reads the workspace's switches, and none from a server without them", async () => {
    const services = [
      {
        slug: 'example',
        name: 'Example',
        enabled: false,
        updated_by_name: 'Ada',
        updated_at: '2026-01-02T03:04:05+00:00',
        connected_members: 3,
        granted_agents: 5,
        unavailable_code: 'app_not_set_up',
        unavailable_reason: 'Example is not set up on this server.',
        can_change: false,
        organization_locked: true,
        replaced_by: ['new-example'],
      },
      {
        slug: 'other',
        name: 'Other',
        enabled: true,
        updated_by_name: null,
        updated_at: null,
        connected_members: 0,
        granted_agents: 0,
      },
    ];
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ services })));
    expect(await fetchWorkspaceServices(SERVER)).toEqual([
      services[0],
      // A server that predates them says nothing of why a service can't be
      // used, and has no organization to lock it.
      {
        ...services[1],
        unavailable_code: null,
        unavailable_reason: null,
        can_change: true,
        organization_locked: false,
        replaced_by: [],
      },
    ]);
    expect((fetchMock.mock.calls.at(-1) as unknown as [string])[0]).toBe(
      'https://switch.example.com/gateway/workspace/services'
    );

    // No workspace switch on this server: the page shows no workspace layer.
    fetchMock.mockResolvedValueOnce(new Response('{"detail":"Not Found"}', { status: 404 }));
    expect(await fetchWorkspaceServices(SERVER)).toBeNull();
  });
  it('reads the switches as a member sees them, without who each reaches', async () => {
    const service = {
      slug: 'example',
      name: 'Example',
      enabled: true,
      updated_by_name: null,
      updated_at: null,
      connected_members: null,
      granted_agents: null,
      unavailable_code: null,
      unavailable_reason: null,
      can_change: false,
      organization_locked: false,
      replaced_by: [],
    };
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ can_change: false, services: [service] }))
    );
    expect(await fetchWorkspaceServices(SERVER)).toEqual([service]);
  });
  it('raises a refusal or a failure of the switches, never an empty list', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({ detail: 'Workspace admins only.', code: 'forbidden', retryable: false }),
        { status: 403 }
      )
    );
    await expect(fetchWorkspaceServices(SERVER)).rejects.toMatchObject({
      status: 403,
      detail: 'Workspace admins only.',
    });

    fetchMock.mockResolvedValueOnce(new Response('{"detail":"boom"}', { status: 500 }));
    await expect(fetchWorkspaceServices(SERVER)).rejects.toMatchObject({ status: 500 });
  });
  it('switches a service for the workspace and keeps the warning', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({ slug: 'github', enabled: false, warning: 'Access stays a while.' })
      )
    );
    expect(await setWorkspaceService(SERVER, 'github', false)).toEqual({
      slug: 'github',
      enabled: false,
      warning: 'Access stays a while.',
    });
    const [url, init] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/workspace/services/github');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(String(init.body))).toEqual({ enabled: false });
  });
  it("reads the server's connector apps, and none from a server without them", async () => {
    const apps = { public_url: 'https://switch.example.com', apps: [CONNECTOR_APP] };
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ ...apps, registered: [{ slug: 'linear' }] }))
    );
    expect(await fetchConnectorApps(SERVER)).toEqual(apps);
    expect((fetchMock.mock.calls.at(-1) as unknown as [string])[0]).toBe(
      'https://switch.example.com/gateway/connector-apps'
    );

    fetchMock.mockResolvedValueOnce(new Response('{"detail":"Not Found"}', { status: 404 }));
    expect(await fetchConnectorApps(SERVER)).toBeNull();

    fetchMock.mockResolvedValueOnce(new Response('{"detail":"Admins only."}', { status: 403 }));
    await expect(fetchConnectorApps(SERVER)).rejects.toMatchObject({ status: 403 });
  });
  it("answers a vendor's refusal of a save with the value to look at, and throws the rest", async () => {
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(CONNECTOR_APP)));
    expect(await saveConnectorApp(SERVER, 'github', { client_id: 'Iv1', replace: false })).toEqual({
      kind: 'saved',
      app: CONNECTOR_APP,
      checks: [],
    });
    const passed = {
      name: 'client',
      ok: true,
      message: 'GitHub accepts this client secret.',
      field: null,
      note: 'Connect once to confirm.',
    };
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ ...CONNECTOR_APP, checks: [passed] }))
    );
    expect(await saveConnectorApp(SERVER, 'github', { client_id: 'Iv1', replace: false })).toEqual({
      kind: 'saved',
      app: CONNECTOR_APP,
      checks: [passed],
    });
    const [url, init] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/connector-apps/github');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(String(init.body))).toEqual({ client_id: 'Iv1', replace: false });

    const check = {
      name: 'secret',
      ok: false,
      message: 'GitHub refused the secret.',
      field: 'client_secret',
      note: null,
    };
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          detail: 'GitHub refused the secret.',
          field: 'client_secret',
          checks: [check],
        }),
        { status: 422 }
      )
    );
    expect(
      await saveConnectorApp(SERVER, 'github', {
        client_id: 'Iv1',
        client_secret: 'x',
        replace: false,
      })
    ).toEqual({
      kind: 'refused',
      message: 'GitHub refused the secret.',
      field: 'client_secret',
      checks: [check],
    });

    // A 422 that is not the vendor's (a missing secret) is a failure like any other.
    fetchMock.mockResolvedValueOnce(
      new Response('{"detail":"Enter the client secret."}', { status: 422 })
    );
    await expect(
      saveConnectorApp(SERVER, 'github', { client_id: 'Iv1', replace: false })
    ).rejects.toMatchObject({ status: 422, detail: 'Enter the client secret.' });
  });
  it('asks who would reconnect, and who was connected through a removed app', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ connected_members: 4, workspaces: 2 }))
    );
    expect(await fetchConnectorAppImpact(SERVER, 'google-workspace', 'a b', false)).toEqual({
      connected_members: 4,
      workspaces: 2,
    });
    expect((fetchMock.mock.calls.at(-1) as unknown as [string])[0]).toBe(
      'https://switch.example.com/gateway/connector-apps/google-workspace/impact?client_id=a+b&new_pins=false'
    );

    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ connected_members: 0, workspaces: 0 }))
    );
    expect(await removeConnectorApp(SERVER, 'github')).toEqual({
      connected_members: 0,
      workspaces: 0,
    });
    expect((fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit])[1].method).toBe(
      'DELETE'
    );
  });
  it("reads someone else's agent's grants as none, and any other failure as one", async () => {
    fetchMock.mockResolvedValueOnce(new Response('{"detail":"Agent not found."}', { status: 404 }));
    expect(await fetchServiceGrants(SERVER, 'theirs')).toBeNull();

    fetchMock.mockResolvedValueOnce(new Response('{"detail":"boom"}', { status: 500 }));
    await expect(fetchServiceGrants(SERVER, 'mine')).rejects.toMatchObject({ status: 500 });
  });
  it('keeps the reason code and whether a retry can help from a coded refusal', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          detail: 'The connection is busy. Please retry.',
          code: 'internal',
          retryable: true,
        }),
        { status: 503 }
      )
    );
    await expect(
      setServiceGrant(SERVER, 'agent', 'github', { access: 'read', resources: {} })
    ).rejects.toMatchObject({
      status: 503,
      detail: 'The connection is busy. Please retry.',
      code: 'internal',
      retryable: true,
    });
  });
  it("reads, sets and removes an agent's service grants", async () => {
    const listed = {
      grants: [
        {
          service: 'github',
          name: 'GitHub',
          access: 'read',
          tool_mode: 'allow',
          tools: [],
          effective_tools: [],
          resources: { installation_id: 7, repository_ids: [70] },
          summary: 'helper can read 1 repository, acting as the GitHub App.',
        },
      ],
      addressing_open: true,
    };
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(listed)));
    expect((await fetchServiceGrants(SERVER, 'agent 1'))?.grants[0]?.summary).toBe(
      listed.grants[0]!.summary
    );
    expect((fetchMock.mock.calls.at(-1) as unknown as [string])[0]).toBe(
      'https://switch.example.com/gateway/agents/agent%201/service-grants'
    );
    // A grant made for another account keeps the server's mark through parsing.
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({ ...listed, grants: [{ ...listed.grants[0], account_changed: true }] })
      )
    );
    expect((await fetchServiceGrants(SERVER, 'agent 1'))?.grants[0]?.account_changed).toBe(true);

    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ grant: listed.grants[0], warning: 'Access stays a while.' }))
    );
    expect(
      await setServiceGrant(SERVER, 'agent 1', 'github', {
        access: 'write',
        resources: { installation_id: 7, repository_ids: [70] },
      })
    ).toBe('Access stays a while.');
    const [url, init] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/agents/agent%201/service-grants/github');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(String(init.body))).toEqual({
      access: 'write',
      resources: { installation_id: 7, repository_ids: [70] },
    });

    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ warning: null })));
    expect(await removeServiceGrant(SERVER, 'agent 1', 'github')).toBeNull();
    expect((fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit])[1].method).toBe(
      'DELETE'
    );

    // Checking a GitHub grant with GitHub again, and dropping what it no longer reaches.
    const reach = {
      state: 'ok',
      checked_at: '2026-12-01T09:00:00Z',
      repositories: [{ id: 70, name: 'example/app', state: 'ok', reason: null, fix_url: null }],
    };
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ grant: { ...listed.grants[0], reach } }))
    );
    expect((await checkServiceGrant(SERVER, 'agent 1', 'github')).reach?.state).toBe('ok');
    const [checkUrl, checkInit] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(checkUrl).toBe(
      'https://switch.example.com/gateway/agents/agent%201/service-grants/github/check'
    );
    expect(checkInit.method).toBe('POST');

    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ grant: { ...listed.grants[0], reach } }))
    );
    await dropServiceGrantRepositories(SERVER, 'agent 1', 'github', [72]);
    const [dropUrl, dropInit] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(dropUrl).toBe(
      'https://switch.example.com/gateway/agents/agent%201/service-grants/github/drop'
    );
    expect(JSON.parse(String(dropInit.body))).toEqual({ repository_ids: [72] });
  });
});

describe('a service sign-in', () => {
  const state = 'a'.repeat(43);
  const start = { port: 12345, state, completion_secret: 'b'.repeat(43) };
  const input = { ...start, choices: {}, level: null };
  const flows = 'https://switch.example.com/gateway/service-connections/example/flows';
  // An older server that still keeps its dashboard on a host of its own.
  const SPLIT = {
    ...(SERVER as object),
    dashboardUrl: 'https://switch-dashboard.example.com',
  } as never;
  const vendor = (query: Record<string, string>) =>
    `https://auth.example.test/authorize?${new URLSearchParams(query)}`;
  const answer = (body: object) =>
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(body)));
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(7200));
  });
  afterEach(() => vi.unstubAllGlobals());

  it('starts and completes on the service’s own routes, and reads the account back', async () => {
    answer({
      id: state,
      mode: 'loopback',
      url: vendor({ state, redirect_uri: 'http://127.0.0.1:12345/switch-services/callback' }),
    });
    expect((await startServiceConnection(SERVER, 'example', input)).mode).toBe('loopback');
    answer({ warning: null, consent: 'write', account: 'ada@example.test' });
    expect(
      await completeServiceConnection(SERVER, 'example', state, 'SYNTHETIC-CODE', 'b'.repeat(43))
    ).toEqual({ warning: null, consent: 'write', account: 'ada@example.test' });
    const calls = fetchMock.mock.calls as unknown as [string, RequestInit][];
    expect(calls.map(([url]) => url)).toEqual([flows, `${flows}/${state}/complete`]);
    // A service that asks for nothing first is started without choices, as a
    // server from before them takes it.
    expect(calls.map(([, init]) => JSON.parse(init.body as string))).toEqual([
      start,
      { code: 'SYNTHETIC-CODE', completion_secret: 'b'.repeat(43) },
    ]);
  });

  it('sends what the person picked before signing in', async () => {
    answer({
      id: state,
      mode: 'loopback',
      url: vendor({ state, redirect_uri: 'http://127.0.0.1:12345/switch-services/callback' }),
    });
    await startServiceConnection(SERVER, 'example', {
      ...start,
      choices: { site: 'datadoghq.eu' },
      level: null,
    });
    const [url, init] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(url).toBe(flows);
    expect(JSON.parse(init.body as string)).toEqual({
      ...start,
      choices: { site: 'datadoghq.eu' },
    });
  });

  it('sends the level the person picked, and none where they picked none', async () => {
    answer({
      id: state,
      mode: 'loopback',
      url: vendor({ state, redirect_uri: 'http://127.0.0.1:12345/switch-services/callback' }),
    });
    await startServiceConnection(SERVER, 'example', { ...input, level: 'read' });
    const [, picked] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(JSON.parse(picked.body as string)).toEqual({ ...start, level: 'read' });

    answer({
      id: state,
      mode: 'loopback',
      url: vendor({ state, redirect_uri: 'http://127.0.0.1:12345/switch-services/callback' }),
    });
    await startServiceConnection(SERVER, 'example', input);
    const [, unpicked] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(JSON.parse(unpicked.body as string)).toEqual(start);
  });

  it('hands on the vendor’s refusal on the service’s own route', async () => {
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 204 }));
    await failServiceConnection(
      SERVER,
      'example',
      state,
      'server_error',
      'Denied here',
      'b'.repeat(43)
    );
    const [url, init] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(url).toBe(`${flows}/${state}/fail`);
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body as string)).toEqual({
      error: 'server_error',
      error_description: 'Denied here',
      completion_secret: 'b'.repeat(43),
    });
  });

  it('accepts Core’s own authorize step on this server in core mode', async () => {
    answer({ id: state, mode: 'core', url: `${flows}/authorize?state=${state}` });
    expect(await startServiceConnection(SERVER, 'example', input)).toEqual({
      id: state,
      mode: 'core',
      url: `${flows}/authorize?state=${state}`,
      callback_url: null,
      callback_service: null,
    });
  });

  it('reads the callback Core’s authorize step returns the browser to, in core mode', async () => {
    answer({
      id: state,
      mode: 'core',
      url: `${flows}/authorize?state=${state}`,
      callback_url: `${flows}/callback`,
    });
    expect((await startServiceConnection(SERVER, 'example', input)).callback_url).toBe(
      `${flows}/callback`
    );
  });

  it('accepts the callback of the app the service signs in through, where the server names it', async () => {
    const shared = `${flows.replace('/example/', '/example-suite/')}/callback`;
    answer({
      id: state,
      mode: 'core',
      url: `${flows}/authorize?state=${state}`,
      callback_url: shared,
      callback_service: 'example-suite',
    });
    expect((await startServiceConnection(SERVER, 'example', input)).callback_url).toBe(shared);
  });

  it('refuses a callback other than the one of the service the server names', async () => {
    answer({
      id: state,
      mode: 'core',
      url: `${flows}/authorize?state=${state}`,
      callback_url: `${flows.replace('/example/', '/other/')}/callback`,
      callback_service: 'example-suite',
    });
    await expect(startServiceConnection(SERVER, 'example', input)).rejects.toThrow(
      'invalid sign-in URL'
    );
  });

  it.each([
    [
      'on another server',
      'core',
      'https://other.example.com/gateway/service-connections/example/flows/callback',
    ],
    ['for another service', 'core', `${flows.replace('/example/', '/other/')}/callback`],
    ['with a query', 'core', `${flows}/callback?next=elsewhere`],
    ['that is not a URL', 'core', 'not a url'],
    ['in loopback mode', 'loopback', `${flows}/callback`],
  ])('refuses a callback %s', async (_name, mode, callback) => {
    answer({
      id: state,
      mode,
      url:
        mode === 'core'
          ? `${flows}/authorize?state=${state}`
          : vendor({ state, redirect_uri: 'http://127.0.0.1:12345/switch-services/callback' }),
      callback_url: callback,
    });
    await expect(startServiceConnection(SERVER, 'example', input)).rejects.toThrow(
      'invalid sign-in URL'
    );
  });

  it('accepts Core’s authorize step on the separate dashboard host an older server keeps', async () => {
    const url = `https://switch-dashboard.example.com/gateway/service-connections/example/flows/authorize?state=${state}`;
    answer({ id: state, mode: 'core', url });
    expect((await startServiceConnection(SPLIT, 'example', input)).url).toBe(url);
  });

  it.each([
    [
      'the separate dashboard host over plain HTTP',
      'core',
      `http://switch-dashboard.example.com/gateway/service-connections/example/flows/authorize?state=${state}`,
    ],
    [
      'another server in core mode',
      'core',
      `https://other.example.com/gateway/service-connections/example/flows/authorize?state=${state}`,
    ],
    [
      'a vendor page returning elsewhere',
      'loopback',
      vendor({ state, redirect_uri: 'https://attacker.example/cb' }),
    ],
    [
      'a vendor page returning to another port',
      'loopback',
      vendor({ state, redirect_uri: 'http://127.0.0.1:1/switch-services/callback' }),
    ],
    [
      'a vendor page with another state',
      'loopback',
      vendor({ state: 'wrong', redirect_uri: 'http://127.0.0.1:12345/switch-services/callback' }),
    ],
    [
      'a vendor page over plain HTTP',
      'loopback',
      `http://auth.example.test/authorize?state=${state}&redirect_uri=${encodeURIComponent('http://127.0.0.1:12345/switch-services/callback')}`,
    ],
  ])('refuses %s', async (_name, mode, url) => {
    answer({ id: state, mode, url });
    await expect(startServiceConnection(SPLIT, 'example', input)).rejects.toThrow(
      'invalid sign-in URL'
    );
  });

  it('connects with a key on the service’s key route, and reads its form from the catalog', async () => {
    const key = {
      fields: [
        { name: 'api_key', label: 'API key', secret: true, help: 'Org settings.', choices: null },
        { name: 'site', label: 'Site', secret: false, help: null, choices: ['example.test'] },
      ],
      help_url: 'https://docs.example.test/keys',
    };
    answer({
      connections: [
        {
          slug: 'example',
          name: 'Example',
          category: 'Observability',
          description: 'Metrics.',
          enabled: true,
          auth_type: 'api_key',
          connectable: true,
          configured: true,
          unavailable_reason: null,
          status: 'not_connected',
          pass_through: true,
          token_lifetime: 3600,
          key,
          external_identity: null,
        },
      ],
    });
    expect(await getConnectionCatalog(SERVER)).toEqual([
      expect.objectContaining({ slug: 'example', auth_type: 'api_key', key }),
    ]);

    answer({ warning: null, external_identity: 'Example key · example.test' });
    const fields = { api_key: 'synthetic-example-key', site: 'example.test' };
    expect(await connectServiceWithKey(SERVER, 'example', fields)).toEqual({
      warning: null,
      external_identity: 'Example key · example.test',
    });
    const [url, init] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/service-connections/example/key');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(init.body as string)).toEqual({ fields });
  });

  it('throws the vendor’s refusal of a key with Switch’s detail', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          detail: 'Example refused the key (HTTP 403).',
          code: 'validation_error',
          retryable: false,
        }),
        { status: 422 }
      )
    );
    await expect(
      connectServiceWithKey(SERVER, 'example', { api_key: 'synthetic-wrong-key' })
    ).rejects.toMatchObject({
      status: 422,
      detail: 'Example refused the key (HTTP 403).',
      code: 'validation_error',
    });
  });

  it('connects with a pasted credential on the service’s paste route', async () => {
    answer({
      warning: null,
      external_identity: 'ada@example.test',
      method: 'token',
      choices: { site: 'datadoghq.eu' },
    });
    const paste = {
      method: 'token' as const,
      fields: { pat: 'synthetic-example-token' },
      choices: { site: 'datadoghq.eu' },
    };
    expect(await connectServiceWithPaste(SERVER, 'datadog', paste)).toEqual({
      warning: null,
      external_identity: 'ada@example.test',
      method: 'token',
      choices: { site: 'datadoghq.eu' },
    });
    const [url, init] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/service-connections/datadog/paste');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(init.body as string)).toEqual(paste);
  });

  it('throws the refusal of a pasted credential with Switch’s detail', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          detail: 'Example keys do not expire and only Example can revoke them.',
          code: 'forbidden',
          retryable: false,
        }),
        { status: 403 }
      )
    );
    await expect(
      connectServiceWithPaste(SERVER, 'example', {
        method: 'keys',
        fields: { api_key: 'synthetic-key', application_key: 'synthetic-app-key' },
        choices: {},
      })
    ).rejects.toMatchObject({
      status: 403,
      detail: 'Example keys do not expire and only Example can revoke them.',
      code: 'forbidden',
      retryable: false,
    });
  });

  it('disconnects through the service’s connection', async () => {
    answer({ warning: 'Revoke it in your Example settings.' });
    expect(await disconnectService(SERVER, 'example')).toEqual({
      warning: 'Revoke it in your Example settings.',
    });
    const [url, init] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/service-connections/example');
    expect(init.method).toBe('DELETE');
  });
});

describe('custom connectors', () => {
  const answer = (body: object) =>
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(body)));
  const lastCall = () => fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(7200));
  });
  afterEach(() => vi.unstubAllGlobals());

  const custom = {
    audience: 'personal',
    added_by: { id: 'u1', name: 'Ada' },
    added_at: '2026-12-01T10:00:00Z',
    url: 'https://mcp.acme.example/mcp',
    header_name: null,
    header_prefix: null,
    icon_data_url: null,
    can_edit: true,
    can_change_audience: false,
  };

  it('adds one and reads back the new entry as the catalog lists it', async () => {
    answer({
      slug: 'custom-0a1b2c3d',
      name: 'Acme',
      category: 'Data',
      description: 'Public tools.',
      enabled: true,
      auth_type: 'none',
      connectable: true,
      unavailable_reason: null,
      status: 'active',
      custom,
    });
    const connector = {
      url: 'https://mcp.acme.example/mcp',
      auth_type: 'none' as const,
      header_name: null,
      header_prefix: null,
      api_key: null,
      name: 'Acme',
      description: 'Public tools.',
      category: 'Data',
      links: null,
      icon_data_url: null,
      audience: 'personal' as const,
    };
    expect(await createCustomConnector(SERVER, connector)).toMatchObject({
      slug: 'custom-0a1b2c3d',
      status: 'connected',
      custom,
    });
    const [url, init] = lastCall();
    expect(url).toBe('https://switch.example.com/gateway/custom-connectors');
    expect(init.method).toBe('POST');
    expect(bodyOf(lastCall())).toEqual(connector);
  });

  it('tries a server, lists its tools, and removes one with what could not be revoked', async () => {
    const tools = [{ name: 'read_wiki', description: 'Reads.', changes_data: false }];
    answer({ tools, sign_in_ready: null });
    const auth = {
      url: 'https://mcp.acme.example/mcp',
      auth_type: 'api_key' as const,
      header_name: 'Authorization',
      header_prefix: 'Bearer ',
      api_key: 'synthetic-key',
    };
    expect(await testCustomConnector(SERVER, auth)).toEqual({ tools, sign_in_ready: null });
    expect(bodyOf(lastCall())).toEqual(auth);

    answer({ tools });
    expect(await fetchCustomConnectorTools(SERVER, 'custom-0a1b2c3d')).toEqual(tools);
    expect(lastCall()[0]).toBe(
      'https://switch.example.com/gateway/custom-connectors/custom-0a1b2c3d/tools'
    );

    answer({ warnings: ['Revoke the key in Acme.'] });
    expect(await removeCustomConnector(SERVER, 'custom-0a1b2c3d')).toEqual([
      'Revoke the key in Acme.',
    ]);
    expect(lastCall()[1].method).toBe('DELETE');
  });
});

describe('sign-up support', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(7200));
  });
  afterEach(() => vi.unstubAllGlobals());

  const config = {
    password_login_enabled: true,
    oidc_enabled: false,
    oidc_provider_label: null,
  };

  it('reads whether the server allows sign-up', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ ...config, signup_enabled: true }));
    await expect(fetchAuthConfig(SERVER)).resolves.toEqual({
      passwordLoginEnabled: true,
      oidcEnabled: false,
      oidcProviderLabel: null,
      signupEnabled: true,
      accountDeletionEnabled: false,
      testAccountResetEnabled: false,
      oidcLoginOptions: [],
      oidcBrowserHandoff: false,
      signInProvider: null,
      deploymentKind: null,
    });
  });

  it('reads who signs people in, and nothing it does not know', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ ...config, sign_in_provider: 'workos' }));
    expect((await fetchAuthConfig(SERVER)).signInProvider).toBe('workos');
    fetchMock.mockResolvedValueOnce(jsonResponse({ ...config, sign_in_provider: 'oidc' }));
    expect((await fetchAuthConfig(SERVER)).signInProvider).toBe('oidc');
    fetchMock.mockResolvedValueOnce(jsonResponse({ ...config, sign_in_provider: 'okta' }));
    expect((await fetchAuthConfig(SERVER)).signInProvider).toBeNull();
  });

  it('reads which kind of server it says it is, and nothing it does not know', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ ...config, deployment_kind: 'switch_cloud' }));
    await expect(fetchAuthConfig(SERVER)).resolves.toMatchObject({
      deploymentKind: 'switch_cloud',
    });
    fetchMock.mockResolvedValueOnce(jsonResponse({ ...config, deployment_kind: 'mainframe' }));
    await expect(fetchAuthConfig(SERVER)).resolves.toMatchObject({ deploymentKind: null });
  });

  it("says every request is Console's, to any server", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(config));
    await fetchAuthConfig(SERVER);
    const [, init] = fetchMock.mock.calls.at(-1) as unknown as [
      string,
      { headers: Record<string, string> },
    ];
    expect(init.headers['X-Switch-Client']).toBe('console');
  });

  it('reads the sign-in buttons and whether the browser can be used', async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({
        ...config,
        oidc_enabled: true,
        oidc_login_options: [{ id: 'google', label: 'Google' }],
        oidc_browser_handoff: true,
      })
    );
    const read = await fetchAuthConfig(SERVER);
    expect(read.oidcLoginOptions).toEqual([{ id: 'google', label: 'Google' }]);
    expect(read.oidcBrowserHandoff).toBe(true);
  });

  it.each([true, false, undefined])('reads account deletion support: %s', async (enabled) => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ ...config, account_deletion_enabled: enabled }));
    expect((await fetchAuthConfig(SERVER)).accountDeletionEnabled).toBe(enabled === true);
  });

  it.each([true, false, undefined])('reads test-account reset support: %s', async (enabled) => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({ ...config, test_account_reset_enabled: enabled })
    );
    expect((await fetchAuthConfig(SERVER)).testAccountResetEnabled).toBe(enabled === true);
  });

  it('treats a server predating sign-up as not offering it', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(config));
    expect((await fetchAuthConfig(SERVER)).signupEnabled).toBe(false);
  });

  it.each([200, 404])(
    'says the address does not route /gateway when a web page answers it (HTTP %i)',
    async (status) => {
      fetchMock.mockResolvedValueOnce(
        new Response('<!doctype html><title>dashboard</title>', {
          status,
          headers: { 'content-type': 'text/html; charset=utf-8' },
        })
      );
      await expect(fetchAuthConfig(SERVER)).rejects.toMatchObject({
        name: 'NoManagementApiError',
        message: expect.stringContaining('route /gateway on https://switch.example.com'),
      });
    }
  );

  it('says an address that redirects elsewhere is not a Switch server', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response('<html><title>302 Found</title></html>', {
        status: 302,
        headers: { 'content-type': 'text/html', location: 'https://elsewhere.example.org/x' },
      })
    );
    await expect(fetchAuthConfig(SERVER)).rejects.toMatchObject({
      name: 'RedirectedAddressError',
      message:
        "switch.example.com doesn't answer as a Switch server: it redirects to " +
        'elsewhere.example.org. Check the address.',
    });
  });

  it('leaves a signed-in call that is redirected as a plain refusal', async () => {
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
    fetchMock.mockResolvedValueOnce(
      new Response('<html>Sign in</html>', {
        status: 302,
        headers: { 'content-type': 'text/html', location: 'https://login.example.org/' },
      })
    );
    await expect(fetchMe(SERVER)).rejects.toMatchObject({
      name: 'GatewayError',
      kind: 'http',
      status: 302,
      message: 'Switch gateway returned 302',
    });
  });

  it('says an address that redirects on its own host is not answering as a Switch server', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(null, { status: 302, headers: { location: '/login' } })
    );
    await expect(fetchAuthConfig(SERVER)).rejects.toMatchObject({
      name: 'RedirectedAddressError',
      message:
        'switch.example.com redirects instead of answering as a Switch server. Check the address.',
    });
  });

  it('keeps the path of the address entered in the https suggestion', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(null, {
        status: 301,
        headers: { location: 'https://example.com/switch/gateway/auth/config' },
      })
    );
    await expect(
      fetchAuthConfig({ ...(SERVER as object), url: 'http://example.com/switch' } as never)
    ).rejects.toMatchObject({
      message:
        'example.com only answers over https. Enter the address as https://example.com/switch.',
    });
  });

  it('says to use https when plain http redirects to the same host on another port', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(null, {
        status: 308,
        headers: { location: 'https://switch.example.com:8443/gateway/auth/config' },
      })
    );
    await expect(
      fetchAuthConfig({ ...(SERVER as object), url: 'http://switch.example.com:8080' } as never)
    ).rejects.toMatchObject({
      message:
        'switch.example.com:8080 only answers over https. ' +
        'Enter the address as https://switch.example.com:8443.',
    });
  });

  it('says to use https when plain http redirects to the same host', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(null, {
        status: 301,
        headers: { location: 'https://switch.example.com/gateway/auth/config' },
      })
    );
    await expect(
      fetchAuthConfig({ ...(SERVER as object), url: 'http://switch.example.com' } as never)
    ).rejects.toMatchObject({
      name: 'RedirectedAddressError',
      message:
        'switch.example.com only answers over https. Enter the address as https://switch.example.com.',
    });
  });

  it('gives up on a server that has not answered the reachability check in five seconds', async () => {
    const timeout = new AbortController();
    const timeoutSpy = vi.spyOn(AbortSignal, 'timeout').mockReturnValueOnce(timeout.signal);
    const hangingFetch = vi.fn(
      (_url: string, init: RequestInit) =>
        new Promise<Response>((_resolve, reject) => {
          init.signal?.addEventListener('abort', () => reject(init.signal?.reason));
        })
    );
    vi.stubGlobal('fetch', hangingFetch);
    try {
      const probe = probeGateway(SERVER);
      await vi.waitFor(() => expect(hangingFetch).toHaveBeenCalled());
      timeout.abort(new DOMException('The operation timed out.', 'TimeoutError'));
      await expect(probe).rejects.toMatchObject({
        name: 'GatewayError',
        kind: 'network',
        message: "Can't reach switch.example.com: the server didn't answer in time.",
      });
      expect(timeoutSpy).toHaveBeenCalledWith(5_000);
    } finally {
      timeoutSpy.mockRestore();
    }
  });

  it('counts any answer to the reachability check, a refusal included', async () => {
    fetchMock.mockResolvedValueOnce(new Response('nope', { status: 503 }));
    await expect(probeGateway(SERVER)).resolves.toBeUndefined();
  });

  it('does not count a redirect as an answer to the reachability check', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(null, { status: 302, headers: { location: 'https://elsewhere.example.org/' } })
    );
    await expect(probeGateway(SERVER)).rejects.toMatchObject({ name: 'RedirectedAddressError' });
  });

  it('does not count a web page in place of the API as an answer to the reachability check', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response('<html>app</html>', { status: 200, headers: { 'content-type': 'text/html' } })
    );
    await expect(probeGateway(SERVER)).rejects.toMatchObject({ name: 'NoManagementApiError' });
  });

  it('reports a proxy’s 502 page as the failure it is, not as a missing route', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response('<html>Bad Gateway</html>', {
        status: 502,
        headers: { 'content-type': 'text/html' },
      })
    );
    await expect(fetchAuthConfig(SERVER)).rejects.toMatchObject({
      name: 'GatewayError',
      status: 502,
      message: 'Switch gateway returned 502',
      body: '<html>Bad Gateway</html>',
    });
  });

  it('hands back a page someone uploaded from a route that serves files', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response('<!doctype html><title>report</title>', {
        status: 200,
        headers: { 'content-type': 'text/html', 'content-disposition': 'attachment' },
      })
    );
    const response = await gatewayFetch(SERVER, '/chats/room-1/media?uri=mxc%3A%2F%2Fx%2Fy', {
      authenticated: true,
      servesFiles: true,
    });
    expect(await response.text()).toBe('<!doctype html><title>report</title>');
  });

  it('still says a route that serves files is not routed when a proxy’s 404 page answers', async () => {
    fetchMock.mockResolvedValueOnce(
      new Response('<html>Not Found</html>', {
        status: 404,
        headers: { 'content-type': 'text/html' },
      })
    );
    await expect(
      gatewayFetch(SERVER, '/chats/room-1/media?uri=mxc%3A%2F%2Fx%2Fy', {
        authenticated: true,
        servesFiles: true,
      })
    ).rejects.toMatchObject({ name: 'NoManagementApiError' });
  });

  it('warms the cloud machine with an authenticated POST', async () => {
    const machine = {
      machine_id: 'm-1',
      state: 'provisioning',
      desired_state: 'running',
      stop_reason: null,
      stopped_by_admin: false,
      sleeping: false,
      revision: 1,
      instance_type: null,
      error: null,
      error_code: null,
      retain_until: null,
      heartbeat_at: null,
      disk: null,
      memory: null,
      agents: [],
      controller_id: null,
    };
    fetchMock.mockResolvedValueOnce(jsonResponse(machine));
    await expect(ensureCloudMachine(SERVER)).resolves.toEqual(machine);
    const [url, options] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/hosted-machines/ensure');
    expect(options.method).toBe('POST');
    expect(cookieHeaderOf(fetchMock.mock.calls[0])).toContain('switch_auth=');
  });

  it('reads the controller a machine enrolled as', async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({
        machine_id: 'm-1',
        state: 'ready',
        desired_state: 'running',
        stop_reason: null,
        stopped_by_admin: false,
        sleeping: false,
        revision: 2,
        instance_type: 'c7i.large',
        error: null,
        error_code: null,
        retain_until: null,
        heartbeat_at: null,
        disk: null,
        memory: null,
        agents: ['agent-1'],
        controller_id: 'controller-7',
      })
    );
    await expect(ensureCloudMachine(SERVER)).resolves.toMatchObject({
      controller_id: 'controller-7',
    });
  });

  it('lists the caller’s cloud machines, and none on a server without them', async () => {
    const machine = {
      machine_id: 'm-1',
      state: 'ready',
      desired_state: 'running',
      stop_reason: null,
      stopped_by_admin: false,
      sleeping: false,
      revision: 2,
      instance_type: null,
      error: null,
      error_code: null,
      retain_until: null,
      heartbeat_at: null,
      disk: null,
      memory: null,
      agents: [],
      controller_id: null,
    };
    fetchMock.mockResolvedValueOnce(jsonResponse({ machines: [machine] }));
    await expect(listCloudMachines(SERVER)).resolves.toEqual([machine]);
    const [url] = fetchMock.mock.calls[0] as unknown as [string];
    expect(url).toBe('https://switch.example.com/gateway/hosted-machines');
    fetchMock.mockResolvedValueOnce(errorResponse(404, '{"detail":"Not Found"}'));
    await expect(listCloudMachines(SERVER)).resolves.toBeNull();
  });

  describe('Try again on a box slow to start', () => {
    const starting = {
      machine_id: 'm-1',
      state: 'provisioning',
      desired_state: 'running',
      stop_reason: null,
      stopped_by_admin: false,
      sleeping: false,
      revision: 4,
      instance_type: null,
      error: null,
      error_code: null,
      retain_until: null,
      heartbeat_at: null,
      disk: null,
      memory: null,
      agents: [],
      controller_id: null,
    };
    const actionsSent = () => fetchMock.mock.calls.map((call) => bodyOf(call).action);

    it('sends Start to a server from before Retry could start a slow start over', async () => {
      fetchMock.mockResolvedValueOnce(
        errorResponse(409, JSON.stringify({ detail: 'Only a machine in error can be retried.' }))
      );
      fetchMock.mockResolvedValueOnce(jsonResponse({ machine: { ...starting, revision: 5 } }));

      await expect(cloudMachineLifecycle(SERVER, 'm-1', 'retry', 4)).resolves.toMatchObject({
        revision: 5,
      });
      expect(actionsSent()).toEqual(['retry', 'start']);
      expect(fetchMock.mock.calls.map((call) => bodyOf(call).revision)).toEqual([4, 4]);
    });

    it('keeps a current server’s refusal of Retry as it came', async () => {
      const detail = 'Your cloud box started less than 2 minutes ago. Give it a moment longer.';
      fetchMock.mockResolvedValueOnce(errorResponse(409, JSON.stringify({ detail })));

      await expect(cloudMachineLifecycle(SERVER, 'm-1', 'retry', 4)).rejects.toMatchObject({
        status: 409,
        detail,
      });
      expect(actionsSent()).toEqual(['retry']);
    });

    it('does not turn a refused Start into anything else', async () => {
      fetchMock.mockResolvedValueOnce(
        errorResponse(409, JSON.stringify({ detail: 'Only a machine in error can be retried.' }))
      );

      await expect(cloudMachineLifecycle(SERVER, 'm-1', 'start', 4)).rejects.toMatchObject({
        status: 409,
      });
      expect(actionsSent()).toEqual(['start']);
    });
  });

  it('reads no cloud machines where the server says this workspace cannot claim one', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ available: false, machines: [] }));
    await expect(listCloudMachines(SERVER)).resolves.toBeNull();
    fetchMock.mockResolvedValueOnce(jsonResponse({ available: true, machines: [] }));
    await expect(listCloudMachines(SERVER)).resolves.toEqual([]);
  });

  it('still reads the machine the person has where the server says no new one can be claimed', async () => {
    const machine = {
      machine_id: 'm-1',
      state: 'ready',
      desired_state: 'running',
      stop_reason: null,
      stopped_by_admin: false,
      sleeping: false,
      revision: 2,
      instance_type: null,
      error: null,
      error_code: null,
      retain_until: null,
      heartbeat_at: null,
      disk: null,
      memory: null,
      agents: [],
      controller_id: null,
    };
    fetchMock.mockResolvedValueOnce(jsonResponse({ available: false, machines: [machine] }));
    await expect(listCloudMachines(SERVER)).resolves.toEqual([machine]);
  });

  it('raises the server’s explanation when no machine can be had', async () => {
    fetchMock.mockResolvedValueOnce(
      errorResponse(503, JSON.stringify({ detail: 'Cloud machines are not offered here.' }))
    );
    const refusal = await ensureCloudMachine(SERVER).catch((error: unknown) => error);
    expect(refusal).toBeInstanceOf(CloudMachineRefusedError);
    expect(refusal).toMatchObject({ message: 'Cloud machines are not offered here.', status: 503 });
  });

  it('keeps a failure without the server’s explanation as it came, for the form to retry', async () => {
    fetchMock.mockResolvedValueOnce(errorResponse(504, '<html>Gateway Timeout</html>'));
    await expect(ensureCloudMachine(SERVER)).rejects.toMatchObject({
      name: 'GatewayError',
      status: 504,
    });
  });

  it('raises the per-person cloud box limit as its own refusal, with the server’s number', async () => {
    const detail = 'You have a cloud box in 2 workspaces, which is the most you can have.';
    fetchMock.mockResolvedValueOnce(
      errorResponse(409, JSON.stringify({ detail, code: 'person_boxes_full', max: 2 }))
    );
    const refusal = await ensureCloudMachine(SERVER).catch((error: unknown) => error);
    expect(refusal).toBeInstanceOf(CloudBoxesFullError);
    expect(refusal).toMatchObject({ name: 'CloudBoxesFullError', message: detail, max: 2 });
  });

  it('leaves the limit unnumbered when the refusal carries no usable number', async () => {
    for (const max of [undefined, 0, -1, 2.5, '8']) {
      fetchMock.mockResolvedValueOnce(
        errorResponse(409, JSON.stringify({ detail: 'Full.', code: 'person_boxes_full', max }))
      );
      await expect(ensureCloudMachine(SERVER)).rejects.toMatchObject({
        name: 'CloudBoxesFullError',
        max: null,
      });
    }
  });

  it('no longer has a refusal of its own for a box serving another workspace', async () => {
    fetchMock.mockResolvedValueOnce(
      errorResponse(409, JSON.stringify({ detail: 'In use.', code: 'box_one_workspace' }))
    );
    await expect(ensureCloudMachine(SERVER)).rejects.toThrow(
      new CloudMachineRefusedError('In use.', 409)
    );
  });

  it('raises any other coded refusal as the server’s explanation, as before', async () => {
    fetchMock.mockResolvedValueOnce(
      errorResponse(409, JSON.stringify({ detail: 'None free.', code: 'no_machine_free' }))
    );
    const refusal = await ensureCloudMachine(SERVER).catch((error: unknown) => error);
    expect(refusal).not.toBeInstanceOf(CloudBoxesFullError);
    expect(refusal).toEqual(new CloudMachineRefusedError('None free.', 409));
  });
});

describe('distributed Teams team placement', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('lists the teams, the chosen default, and the catalogue state', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        teams: [
          { team_id: 't1', name: 'Engineering', has_switch: true, is_default: true },
          { team_id: 't2', name: 'Sales', has_switch: false, is_default: false },
        ],
        default_team_id: 't1',
        in_catalog: true,
        catalog_problem: null,
      }) as never
    );

    await expect(fetchBridgeTeams(SERVER, 'b1')).resolves.toEqual({
      kind: 'listed',
      teams: [
        { teamId: 't1', name: 'Engineering', hasSwitch: true, isDefault: true },
        { teamId: 't2', name: 'Sales', hasSwitch: false, isDefault: false },
      ],
      defaultTeamId: 't1',
      inCatalog: true,
      catalogProblem: null,
    });
    expect((fetchMock.mock.calls[0] as unknown as [string])[0]).toBe(
      'https://switch.example.com/gateway/collaborations/b1/teams'
    );
  });

  it('reports a bridge this never applies to, rather than throwing', async () => {
    fetchMock.mockResolvedValue(errorResponse(404, '{"detail":"Not Found"}') as never);

    await expect(fetchBridgeTeams(SERVER, 'b1')).resolves.toEqual({
      kind: 'not-distributed-teams',
    });
  });

  it('reports a stopped bridge with the detail naming it', async () => {
    fetchMock.mockResolvedValue(
      errorResponse(503, '{"detail":"The bridge is not running"}') as never
    );

    await expect(fetchBridgeTeams(SERVER, 'b1')).resolves.toEqual({
      kind: 'not-running',
      message: 'The bridge is not running',
    });
  });

  it("reports Microsoft Graph's own refusal in its words", async () => {
    fetchMock.mockResolvedValue(
      errorResponse(502, '{"detail":"Microsoft Graph refused the request"}') as never
    );

    await expect(fetchBridgeTeams(SERVER, 'b1')).resolves.toEqual({
      kind: 'microsoft-refused',
      message: 'Microsoft Graph refused the request',
    });
  });

  it('reports a non-admin as forbidden', async () => {
    fetchMock.mockResolvedValue(errorResponse(403, '{"detail":"Admin only"}') as never);

    await expect(fetchBridgeTeams(SERVER, 'b1')).resolves.toEqual({ kind: 'forbidden' });
  });

  it('reports an expired session as unauthenticated', async () => {
    fetchMock.mockResolvedValue(unauthorizedResponse() as never);

    await expect(fetchBridgeTeams(SERVER, 'b1')).resolves.toEqual({ kind: 'unauthenticated' });
  });

  it('reports an unreachable gateway as an error rather than throwing', async () => {
    fetchMock.mockRejectedValue(new TypeError('fetch failed'));

    await expect(fetchBridgeTeams(SERVER, 'b1')).resolves.toMatchObject({ kind: 'error' });
  });

  it('rethrows a server fault rather than flattening it into a result', async () => {
    fetchMock.mockResolvedValue(errorResponse(500, 'Internal Server Error') as never);

    await expect(fetchBridgeTeams(SERVER, 'b1')).rejects.toMatchObject({ status: 500 });
  });

  it('adds Switch to a team', async () => {
    fetchMock.mockResolvedValue(jsonResponse({}) as never);

    await expect(addBridgeTeam(SERVER, 'b1', 't2')).resolves.toEqual({ kind: 'added' });

    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, { method: string }];
    expect(url).toBe('https://switch.example.com/gateway/collaborations/b1/teams/t2');
    expect(init.method).toBe('POST');
  });

  it('reports a team outside the catalogued app as its own case, with the next step', async () => {
    fetchMock.mockResolvedValue(
      errorResponse(
        409,
        '{"detail":"The app is not yet in this organisation\'s catalogue"}'
      ) as never
    );

    await expect(addBridgeTeam(SERVER, 'b1', 't2')).resolves.toEqual({
      kind: 'not-in-catalog',
      message: "The app is not yet in this organisation's catalogue",
    });
  });

  it.each([
    [503, 'The Teams connection is not running; try again in a moment.'],
    [502, 'Microsoft refused: AADSTS7000112'],
    [404, 'No connection on the distributed Teams app has that id.'],
  ])(
    'reports a %s adding a team as an error in the gateway’s words, not a catalogue problem',
    async (status, detail) => {
      fetchMock.mockResolvedValue(errorResponse(status, JSON.stringify({ detail })) as never);

      await expect(addBridgeTeam(SERVER, 'b1', 't2')).resolves.toEqual({
        kind: 'error',
        message: detail,
      });
    }
  );

  it.each([
    [503, 'The Teams connection is not running; try again in a moment.'],
    [502, 'Microsoft refused: AADSTS7000112'],
    [404, 'No connection on the distributed Teams app has that id.'],
  ])('reports a %s removing a team as an error in the gateway’s words', async (status, detail) => {
    fetchMock.mockResolvedValue(errorResponse(status, JSON.stringify({ detail })) as never);

    await expect(removeBridgeTeam(SERVER, 'b1', 't1')).resolves.toEqual({
      kind: 'error',
      message: detail,
    });
  });

  it('reports a non-admin adding a team as forbidden', async () => {
    fetchMock.mockResolvedValue(errorResponse(403, '{"detail":"Admin only"}') as never);

    await expect(addBridgeTeam(SERVER, 'b1', 't2')).resolves.toEqual({ kind: 'forbidden' });
  });

  it('reports an expired session adding a team as unauthenticated', async () => {
    fetchMock.mockResolvedValue(unauthorizedResponse() as never);

    await expect(addBridgeTeam(SERVER, 'b1', 't2')).resolves.toEqual({ kind: 'unauthenticated' });
  });

  it('reports an unreachable gateway adding a team as an error rather than throwing', async () => {
    fetchMock.mockRejectedValue(new TypeError('fetch failed'));

    await expect(addBridgeTeam(SERVER, 'b1', 't2')).resolves.toMatchObject({ kind: 'error' });
  });

  it('rethrows a server fault adding a team rather than flattening it into a result', async () => {
    fetchMock.mockResolvedValue(errorResponse(500, 'Internal Server Error') as never);

    await expect(addBridgeTeam(SERVER, 'b1', 't2')).rejects.toMatchObject({ status: 500 });
  });

  it('removes Switch from a team', async () => {
    fetchMock.mockResolvedValue(jsonResponse({}) as never);

    await expect(removeBridgeTeam(SERVER, 'b1', 't1')).resolves.toEqual({ kind: 'removed' });

    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, { method: string }];
    expect(url).toBe('https://switch.example.com/gateway/collaborations/b1/teams/t1');
    expect(init.method).toBe('DELETE');
  });

  it('reports a non-admin removing a team as forbidden', async () => {
    fetchMock.mockResolvedValue(errorResponse(403, '{"detail":"Admin only"}') as never);

    await expect(removeBridgeTeam(SERVER, 'b1', 't1')).resolves.toEqual({ kind: 'forbidden' });
  });

  it('reports an expired session removing a team as unauthenticated', async () => {
    fetchMock.mockResolvedValue(unauthorizedResponse() as never);

    await expect(removeBridgeTeam(SERVER, 'b1', 't1')).resolves.toEqual({
      kind: 'unauthenticated',
    });
  });

  it('reports an unreachable gateway removing a team as an error rather than throwing', async () => {
    fetchMock.mockRejectedValue(new TypeError('fetch failed'));

    await expect(removeBridgeTeam(SERVER, 'b1', 't1')).resolves.toMatchObject({ kind: 'error' });
  });

  it('rethrows a server fault removing a team rather than flattening it into a result', async () => {
    fetchMock.mockResolvedValue(errorResponse(500, 'Internal Server Error') as never);

    await expect(removeBridgeTeam(SERVER, 'b1', 't1')).rejects.toMatchObject({ status: 500 });
  });

  it('reads the install package as raw bytes', async () => {
    const bytes = new TextEncoder().encode('zip-bytes').buffer;
    fetchMock.mockResolvedValue({
      status: 200,
      ok: true,
      json: async () => ({}),
      headers: { get: () => null, getSetCookie: () => [] },
      text: async () => '',
      arrayBuffer: async () => bytes,
    } as unknown as Response);

    await expect(fetchTeamsPackage(SERVER, 'b1')).resolves.toBe(bytes);

    const [url] = fetchMock.mock.calls[0] as unknown as [string];
    expect(url).toBe('https://switch.example.com/gateway/collaborations/b1/teams-package');
  });

  it('leaves a bridge this does not apply to as a throw — there is no result form for it', async () => {
    fetchMock.mockResolvedValue(errorResponse(404, '{"detail":"Not Found"}') as never);

    await expect(fetchTeamsPackage(SERVER, 'b1')).rejects.toMatchObject({ status: 404 });
  });
});

describe('messaging-app installs', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('lists installs, active and ended alike', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        installs: [
          {
            id: 'install-1',
            platform: 'teams',
            external_workspace_id: 'tenant-1',
            status: 'active',
            scopes: 'Team.Create',
            bridge_id: 'b1',
            installed_at: '2026-01-01T00:00:00Z',
            ended_at: null,
          },
        ],
      }) as never
    );

    await expect(fetchMessagingAppInstalls(SERVER)).resolves.toEqual([
      {
        id: 'install-1',
        platform: 'teams',
        externalWorkspaceId: 'tenant-1',
        status: 'active',
        scopes: 'Team.Create',
        bridgeId: 'b1',
        installedAt: '2026-01-01T00:00:00Z',
        endedAt: null,
      },
    ]);
  });

  it('reads a server without the route as having no installs to report', async () => {
    fetchMock.mockResolvedValue(errorResponse(404, '{"detail":"Not Found"}') as never);

    await expect(fetchMessagingAppInstalls(SERVER)).resolves.toEqual([]);
  });

  it('raises on any other failure', async () => {
    fetchMock.mockResolvedValue(errorResponse(403, '{"detail":"Forbidden"}') as never);

    await expect(fetchMessagingAppInstalls(SERVER)).rejects.toMatchObject({ status: 403 });
  });

  it('ends an install by id', async () => {
    fetchMock.mockResolvedValue(jsonResponse({}) as never);

    await deleteMessagingAppInstall(SERVER, 'install-1');

    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, { method: string }];
    expect(url).toBe('https://switch.example.com/gateway/messaging-apps/installs/install-1');
    expect(init.method).toBe('DELETE');
  });
});

/**
 * Links have to be confirmed with a code posted from the account (CHOO-3881).
 * A server from before that sends none of the new fields, and every link it
 * reports counts — so a missing `verified` reads as confirmed and a missing
 * pending route as nothing pending.
 */
describe('linked messaging accounts', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  const LINKED = {
    id: 'eu-1',
    bridge_id: 'b1',
    bridge_display_name: 'Acme',
    bridge_type: 'slack',
    external_user_id: 'U1',
    external_username: 'ada',
  };

  it('reads whether each link is confirmed', async () => {
    fetchMock.mockResolvedValue(jsonResponse([{ ...LINKED, verified: false }]) as never);

    await expect(fetchMyIdentities(SERVER)).resolves.toMatchObject([{ verified: false }]);
  });

  it('reads a link from a server that predates confirming as confirmed', async () => {
    fetchMock.mockResolvedValue(jsonResponse([LINKED]) as never);

    await expect(fetchMyIdentities(SERVER)).resolves.toMatchObject([{ verified: true }]);
  });

  it('lists the links waiting for a code', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse([
        { ...LINKED, requested_by_name: 'Grace', code_expires_at: '2026-10-27T12:30:00Z' },
      ]) as never
    );

    await expect(fetchMyPendingIdentities(SERVER)).resolves.toEqual([
      {
        id: 'eu-1',
        bridgeId: 'b1',
        bridgeDisplayName: 'Acme',
        bridgeType: 'slack',
        externalUserId: 'U1',
        externalUsername: 'ada',
        externalDisplayName: 'ada',
        hasHandle: true,
        requestedByName: 'Grace',
        codeExpiresAt: '2026-10-27T12:30:00Z',
      },
    ]);
    const [url] = fetchMock.mock.calls[0] as unknown as [string];
    expect(url).toBe('https://switch.example.com/gateway/auth/me/identities/pending');
  });

  it('carries the name of an account whose handle Switch made up', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse([
        {
          ...LINKED,
          external_username: 'MM_42',
          external_display_name: 'M M',
          has_handle: false,
        },
      ]) as never
    );

    const [linked] = await fetchMyIdentities(SERVER);

    expect(linked).toMatchObject({ externalDisplayName: 'M M', hasHandle: false });
  });

  it('reads a server without the pending route as having none pending', async () => {
    fetchMock.mockResolvedValue(errorResponse(404, '{"detail":"Not Found"}') as never);

    await expect(fetchMyPendingIdentities(SERVER)).resolves.toEqual([]);
  });

  it('raises on any other failure to list them', async () => {
    fetchMock.mockResolvedValue(errorResponse(500, '{"detail":"boom"}') as never);

    await expect(fetchMyPendingIdentities(SERVER)).rejects.toMatchObject({ status: 500 });
  });

  it('reads who has confirmed a directory entry, old servers as confirmed', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        users: [
          {
            external_user_id: 'U1',
            username: 'ada',
            display_name: 'Ada',
            claimed_by: [
              { user_id: 'u1', user_name: 'Ada', verified: false },
              { user_id: 'u2', user_name: 'Grace' },
            ],
          },
        ],
      }) as never
    );

    const { users } = await searchBridgeDirectory(SERVER, 'b1', 'ada');

    expect(users[0]!.claimedBy).toEqual([
      { userId: 'u1', userName: 'Ada', verified: false },
      { userId: 'u2', userName: 'Grace', verified: true },
    ]);
  });
});

/**
 * An admin can stop trusting a messaging app's links made before links had to
 * be confirmed (CHOO-3881). A server from before that has neither route.
 */
describe('older links an admin can require confirming', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('lists them for one app', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse([
        {
          id: 'eu-1',
          external_user_id: 'U1',
          external_username: 'ada',
          user_id: 'u1',
          user_name: 'Ada',
        },
      ]) as never
    );

    await expect(fetchUnconfirmedLinks(SERVER, 'b1')).resolves.toEqual([
      { id: 'eu-1', externalUserId: 'U1', externalUsername: 'ada', userId: 'u1', userName: 'Ada' },
    ]);
    const [url] = fetchMock.mock.calls[0] as unknown as [string];
    expect(url).toBe('https://switch.example.com/gateway/collaborations/b1/identities/unconfirmed');
  });

  it('reads a server without the route as having none', async () => {
    fetchMock.mockResolvedValue(errorResponse(404, '{"detail":"Not Found"}') as never);

    await expect(fetchUnconfirmedLinks(SERVER, 'b1')).resolves.toEqual([]);
  });

  it('raises when the caller may not see them', async () => {
    fetchMock.mockResolvedValue(errorResponse(403, '{"detail":"Admins only"}') as never);

    await expect(fetchUnconfirmedLinks(SERVER, 'b1')).rejects.toMatchObject({ status: 403 });
  });

  it('requires confirming the links named, and says how many moved', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ moved: 1 }) as never);

    await expect(
      requireLinkConfirmation(SERVER, 'b1', [{ id: 'eu-1', userId: 'u-1' }])
    ).resolves.toBe(1);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [
      string,
      { method: string; body: string },
    ];
    expect(url).toBe(
      'https://switch.example.com/gateway/collaborations/b1/identities/require-confirmation'
    );
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body)).toEqual({ links: [{ id: 'eu-1', user_id: 'u-1' }] });
  });
});

describe('organizations', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  const WORKSPACE_JSON = {
    id: 't1',
    slug: 'acme',
    name: 'Acme',
    role: 'admin',
    organization_id: 'o1',
    organization_role: 'org_admin',
  };
  const WORKSPACE = {
    id: 't1',
    slug: 'acme',
    name: 'Acme',
    role: 'admin',
    organizationId: 'o1',
    organizationRole: 'org_admin',
  };

  function requests(): Array<{ url: string; method: string; body: unknown }> {
    return (
      fetchMock.mock.calls as unknown as Array<[string, { method?: string; body?: string }]>
    ).map(([url, init]) => ({
      url,
      method: init.method ?? 'GET',
      body: init.body === undefined ? undefined : JSON.parse(init.body),
    }));
  }

  it('reads each membership’s organization and the caller’s role in it', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse([
        WORKSPACE_JSON,
        { id: 't2', slug: 'old', name: 'Old', role: 'member' },
      ]) as never
    );

    await expect(fetchTenants(SERVER)).resolves.toEqual([
      WORKSPACE,
      {
        id: 't2',
        slug: 'old',
        name: 'Old',
        role: 'member',
        organizationId: null,
        organizationRole: null,
      },
    ]);
  });

  it('refuses an organization role it does not know', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse([{ ...WORKSPACE_JSON, organization_role: 'billing' }]) as never
    );
    await expect(fetchTenants(SERVER)).rejects.toThrow(/unknown organization role: billing/);
  });

  it('names the organizations by id', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse([{ id: 'o1', slug: 'acme', name: 'Acme Inc', role: 'org_admin' }]) as never
    );
    await expect(fetchOrganizationNames(SERVER)).resolves.toEqual(new Map([['o1', 'Acme Inc']]));
  });

  it('creates an organization and answers with its first workspace', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        organization: { id: 'o1', slug: 'acme', name: 'Acme', role: 'org_admin' },
        workspace: WORKSPACE_JSON,
      }) as never
    );

    await expect(createOrganization(SERVER, 'Acme')).resolves.toEqual(WORKSPACE);
    expect(requests()).toEqual([
      {
        url: 'https://switch.example.com/gateway/organizations',
        method: 'POST',
        body: { name: 'Acme' },
      },
    ]);
  });

  it('creates a workspace on a server from before organizations', async () => {
    fetchMock
      .mockResolvedValueOnce(errorResponse(404, '{"detail":"Not Found"}') as never)
      .mockResolvedValueOnce(
        jsonResponse({ id: 't1', slug: 'acme', name: 'Acme', role: 'owner' }) as never
      );

    await expect(createOrganization(SERVER, 'Acme')).resolves.toEqual({
      id: 't1',
      slug: 'acme',
      name: 'Acme',
      role: 'admin',
      organizationId: null,
      organizationRole: null,
    });
    expect(requests().map((r) => r.url)).toEqual([
      'https://switch.example.com/gateway/organizations',
      'https://switch.example.com/gateway/tenants',
    ]);
  });

  it('passes on a refusal rather than retrying under the old route', async () => {
    fetchMock.mockResolvedValue(
      errorResponse(403, '{"detail":"Creating organizations is turned off"}') as never
    );

    await expect(createOrganization(SERVER, 'Acme')).rejects.toMatchObject({ status: 403 });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('carries the code of a refusal for the license beside its sentence', async () => {
    fetchMock.mockResolvedValue(
      errorResponse(
        409,
        JSON.stringify({
          detail: 'Accept the Switch license before setting up your organization.',
          code: 'license_first',
          retryable: false,
        })
      ) as never
    );

    await expect(createOrganization(SERVER, 'Acme')).rejects.toMatchObject({
      status: 409,
      code: 'license_first',
      detail: 'Accept the Switch license before setting up your organization.',
      retryable: false,
    });
  });

  it('adds a workspace to the selected workspace’s organization', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ ...WORKSPACE_JSON, id: 't3' }) as never);

    await expect(createOrganizationWorkspace(SERVER, 'Labs')).resolves.toEqual({
      ...WORKSPACE,
      id: 't3',
    });
    expect(requests()).toEqual([
      {
        url: 'https://switch.example.com/gateway/organizations/current/workspaces',
        method: 'POST',
        body: { name: 'Labs' },
      },
    ]);
  });
});

describe('acceptInvitation', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  function acceptedResponse(setCookies: string[]): Response {
    return {
      status: 200,
      ok: true,
      json: async () => ({ id: 't1', slug: 'cryo', name: 'Cryo Team', role: 'member' }),
      headers: { get: () => null, getSetCookie: () => setCookies },
      text: async () => '',
    } as unknown as Response;
  }

  it('sends the token in the body and keeps the workspace-scoped cookie', async () => {
    fetchMock.mockResolvedValue(
      acceptedResponse(['switch_auth=scoped; Path=/; HttpOnly']) as never
    );

    const tenant = await acceptInvitation(SERVER, 'tok-1');

    const [url, init] = fetchMock.mock.calls[0] as unknown as [
      string,
      { method: string; body: string },
    ];
    expect(url).toBe('https://switch.example.com/gateway/invitations/accept');
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body)).toEqual({ token: 'tok-1' });
    expect(setSessionCookie).toHaveBeenCalledExactlyOnceWith('srv-1', 'scoped');
    expect(tenant).toEqual({
      id: 't1',
      slug: 'cryo',
      name: 'Cryo Team',
      role: 'member',
      organizationId: null,
      organizationRole: null,
    });
  });

  it('raises when the server joins the workspace but sends no cookie', async () => {
    fetchMock.mockResolvedValue(acceptedResponse([]) as never);

    await expect(acceptInvitation(SERVER, 'tok-1')).rejects.toThrow(/no session cookie/);
    expect(setSessionCookie).not.toHaveBeenCalled();
  });

  it("surfaces the server's reason for refusing", async () => {
    fetchMock.mockResolvedValue(
      errorResponse(403, JSON.stringify({ detail: 'This invitation has expired' })) as never
    );

    await expect(acceptInvitation(SERVER, 'tok-1')).rejects.toMatchObject({
      status: 403,
      detail: 'This invitation has expired',
    });
  });
});

describe("installing the deployment's own messaging app", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('lists the platforms the deployment has an app for, of every kind', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        platforms: ['slack'],
        claimable: [{ platform: 'telegram', connected: true, can_add_chat: true }],
        linkable: ['signal'],
      }) as never
    );

    await expect(fetchMessagingApps(SERVER)).resolves.toEqual({
      installable: ['slack'],
      claimable: [{ platform: 'telegram', connected: true, canAddChat: true }],
      linkable: ['signal'],
    });
    expect((fetchMock.mock.calls[0] as unknown as [string])[0]).toBe(
      'https://switch.example.com/gateway/messaging-apps'
    );
  });

  it('reads a server from before claim-based and linked apps as offering none', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ platforms: ['slack'] }) as never);

    await expect(fetchMessagingApps(SERVER)).resolves.toEqual({
      installable: ['slack'],
      claimable: [],
      linkable: [],
    });
  });

  it('reads a server without the route as having no app to install', async () => {
    fetchMock.mockResolvedValue(errorResponse(404, '{"detail":"Not Found"}') as never);

    await expect(fetchMessagingApps(SERVER)).resolves.toEqual({
      installable: [],
      claimable: [],
      linkable: [],
    });
  });

  it('raises on any other failure', async () => {
    fetchMock.mockResolvedValue(errorResponse(403, '{"detail":"Forbidden"}') as never);

    await expect(fetchMessagingApps(SERVER)).rejects.toMatchObject({ status: 403 });
  });

  it('starts an install and returns the consent URL', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ authorize_url: 'https://slack.example/oauth?state=s' }) as never
    );

    await expect(beginMessagingAppInstall(SERVER, 'slack')).resolves.toBe(
      'https://slack.example/oauth?state=s'
    );
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/messaging-apps/slack/install');
    expect(init.method).toBe('POST');
  });

  it('raises when the deployment has no app for the platform', async () => {
    fetchMock.mockResolvedValue(errorResponse(501, '{"detail":"no app"}') as never);

    await expect(beginMessagingAppInstall(SERVER, 'slack')).rejects.toMatchObject({ status: 501 });
  });

  it('starts connecting a chat and returns its link, code and bot handle', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        url: 'https://t.me/example_bot?startgroup=abc',
        code: 'abc',
        bot_handle: '@example_bot',
      }) as never
    );

    await expect(beginChatClaim(SERVER, 'telegram')).resolves.toEqual({
      url: 'https://t.me/example_bot?startgroup=abc',
      code: 'abc',
      botHandle: '@example_bot',
    });
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/messaging-apps/telegram/claim');
    expect(init.method).toBe('POST');
  });

  it('starts a link against the server’s own app with an empty body', async () => {
    // The server's clock, whatever this machine's says: its Date is what the
    // code's time left is counted against.
    const body = {
      id: 'l-1',
      status: 'waiting_for_scan',
      qr_svg: '<svg/>',
      expires_at: '2026-12-14T12:01:30Z',
    };
    fetchMock.mockResolvedValue({
      status: 201,
      ok: true,
      json: async () => body,
      headers: {
        get: (name: string) => (name === 'date' ? 'Mon, 14 Dec 2026 12:00:00 GMT' : null),
        getSetCookie: () => [],
      },
      text: async () => JSON.stringify(body),
    } as never);

    await expect(beginMessagingAppLink(SERVER, 'signal', { kind: 'official' })).resolves.toEqual({
      kind: 'started',
      link: { id: 'l-1', qrSvg: '<svg/>', secondsLeft: 89 },
    });
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/messaging-apps/signal/links');
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body as string)).toEqual({});
  });

  it('starts a link against the workspace’s own daemon, naming it', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        id: 'l-2',
        status: 'waiting_for_scan',
        qr_svg: '<svg/>',
        expires_at: '2026-12-14T12:01:30Z',
      }) as never
    );

    await beginMessagingAppLink(SERVER, 'signal', {
      kind: 'own-daemon',
      daemon: { daemonUrl: 'https://signal.example.com', daemonSecret: 'not-a-real-secret' },
    });

    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({
      own_daemon: { daemon_url: 'https://signal.example.com', daemon_secret: 'not-a-real-secret' },
    });
  });

  it('links an own connection again by its id alone', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        id: 'l-3',
        status: 'waiting_for_scan',
        qr_svg: '<svg/>',
        expires_at: '2026-12-14T12:01:30Z',
      }) as never
    );

    await beginMessagingAppLink(SERVER, 'signal', { kind: 'own-connection', bridgeId: 'b-own' });

    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({ own_bridge_id: 'b-own' });
  });

  it.each([
    [
      409,
      { detail: 'Another link is waiting for its scan.', retry_after_seconds: 30 },
      { kind: 'busy', message: 'Another link is waiting for its scan.', retryAfterSeconds: 30 },
    ],
    [
      409,
      {
        detail: { message: 'The daemon is linking another workspace.', retry_after_seconds: 12.2 },
      },
      { kind: 'busy', message: 'The daemon is linking another workspace.', retryAfterSeconds: 13 },
    ],
    [
      429,
      { detail: 'Too many links this hour.' },
      { kind: 'rate-limited', message: 'Too many links this hour.', retryAfterSeconds: null },
    ],
    [
      502,
      { detail: 'The Signal daemon could not be reached.' },
      { kind: 'refused', message: 'The Signal daemon could not be reached.' },
    ],
  ])('reads a %i refusal to start a link as one to act on', async (status, body, expected) => {
    fetchMock.mockResolvedValue(errorResponse(status, JSON.stringify(body)) as never);

    await expect(beginMessagingAppLink(SERVER, 'signal', { kind: 'official' })).resolves.toEqual(
      expected
    );
  });

  it('raises on any other refusal to start a link', async () => {
    fetchMock.mockResolvedValue(errorResponse(403, '{"detail":"Forbidden"}') as never);

    await expect(
      beginMessagingAppLink(SERVER, 'signal', { kind: 'official' })
    ).rejects.toMatchObject({
      status: 403,
    });
  });

  it('reads where a link has got to', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        id: 'l-1',
        status: 'linked',
        expires_at: '2026-12-14T12:01:30Z',
        error: null,
        account: { number: '+15550100', aci: 'aci-1' },
        bridge_id: 'b-sig',
        confirmation: { code: '482913', confirmed: false },
      }) as never
    );

    await expect(fetchMessagingAppLink(SERVER, 'signal', 'l-1')).resolves.toEqual({
      id: 'l-1',
      status: 'linked',
      expiresAt: '2026-12-14T12:01:30Z',
      error: null,
      account: { number: '+15550100', aci: 'aci-1' },
      bridgeId: 'b-sig',
      confirmation: { code: '482913', confirmed: false },
    });
    expect((fetchMock.mock.calls[0] as unknown as [string])[0]).toBe(
      'https://switch.example.com/gateway/messaging-apps/signal/links/l-1'
    );
  });

  it('refuses a link state it does not know rather than guess at it', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        id: 'l-1',
        status: 'paused',
        expires_at: '2026-12-14T12:01:30Z',
        error: null,
        account: null,
        bridge_id: null,
        confirmation: null,
      }) as never
    );

    await expect(fetchMessagingAppLink(SERVER, 'signal', 'l-1')).rejects.toThrow();
  });

  it('cancels a link', async () => {
    fetchMock.mockResolvedValue(new Response(null, { status: 204 }) as never);

    await cancelMessagingAppLink(SERVER, 'signal', 'l-1');

    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/messaging-apps/signal/links/l-1');
    expect(init.method).toBe('DELETE');
  });

  it('checks a workspace’s own Signal daemon', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ version: '0.14.11', accounts: [{ number: null, aci: 'aci-1' }] }) as never
    );

    await expect(
      checkSignalDaemon(SERVER, { daemonUrl: 'https://signal.example.com', daemonSecret: null })
    ).resolves.toEqual({ version: '0.14.11', accounts: [{ number: null, aci: 'aci-1' }] });
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/collaborations/setup/signal/check');
    expect(JSON.parse(init.body as string)).toEqual({
      daemon_url: 'https://signal.example.com',
      daemon_secret: null,
    });
  });

  it('raises the server’s sentence when it refuses the daemon', async () => {
    fetchMock.mockResolvedValue(
      errorResponse(422, '{"detail":"The daemon was started for one account (-a)."}') as never
    );

    await expect(
      checkSignalDaemon(SERVER, { daemonUrl: 'https://signal.example.com', daemonSecret: 'x' })
    ).rejects.toThrow('The daemon was started for one account (-a).');
  });

  it('waits for the daemon check as long as the server waits for the daemon', async () => {
    // The server gives a daemon that does not answer a while before saying
    // so; the default wait could give up first and blame the Switch server.
    const timeoutSpy = vi.spyOn(AbortSignal, 'timeout');
    fetchMock.mockResolvedValue(jsonResponse({ version: '0.14.11', accounts: [] }) as never);
    try {
      await checkSignalDaemon(SERVER, {
        daemonUrl: 'https://signal.example.com',
        daemonSecret: null,
      });
      expect(timeoutSpy).toHaveBeenCalledWith(120_000);
      expect(timeoutSpy).not.toHaveBeenCalledWith(30_000);
    } finally {
      timeoutSpy.mockRestore();
    }
  });

  it('answers null from a server that predates the daemon check', async () => {
    fetchMock.mockResolvedValue(errorResponse(404, '{"detail":"Not Found"}') as never);

    await expect(
      checkSignalDaemon(SERVER, { daemonUrl: 'https://signal.example.com', daemonSecret: null })
    ).resolves.toBeNull();
  });

  it('raises the check’s own 404, which says the server offers no Signal', async () => {
    fetchMock.mockResolvedValue(
      errorResponse(404, '{"detail":"This server does not offer Signal."}') as never
    );

    await expect(
      checkSignalDaemon(SERVER, { daemonUrl: 'https://signal.example.com', daemonSecret: null })
    ).rejects.toThrow('This server does not offer Signal.');
  });

  it('raises when the server refuses the claim', async () => {
    fetchMock.mockResolvedValue(
      errorResponse(403, '{"detail":"Only an admin can connect the first chat"}') as never
    );

    await expect(beginChatClaim(SERVER, 'telegram')).rejects.toMatchObject({ status: 403 });
  });

  it('lists the chats still connected to one connection', async () => {
    const install = {
      bridge_id: 'b-tg',
      external_workspace_id: '-1001',
      name: 'Ops',
      status: 'active',
      scopes: '',
      installed_at: '2026-09-01T10:00:00Z',
      ended_at: null,
    };
    fetchMock.mockResolvedValue(
      jsonResponse({
        installs: [
          { ...install, id: 'i-1' },
          { ...install, id: 'i-2', name: null, external_workspace_id: '-1002' },
          { ...install, id: 'i-3', status: 'disconnected' },
          { ...install, id: 'i-4', bridge_id: 'b-other' },
        ],
      }) as never
    );

    await expect(fetchConnectedChats(SERVER, 'b-tg')).resolves.toEqual([
      { id: 'i-1', name: 'Ops', externalId: '-1001', connectedAt: '2026-09-01T10:00:00Z' },
      { id: 'i-2', name: null, externalId: '-1002', connectedAt: '2026-09-01T10:00:00Z' },
    ]);
    expect((fetchMock.mock.calls[0] as unknown as [string])[0]).toBe(
      'https://switch.example.com/gateway/messaging-apps/installs'
    );
  });

  it('disconnects a chat by its install', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ id: 'i-1', status: 'disconnected' }) as never);

    await disconnectChat(SERVER, 'i-1');

    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/messaging-apps/installs/i-1');
    expect(init.method).toBe('DELETE');
  });

  it('raises with the reason when the bot could not leave the chat', async () => {
    fetchMock.mockResolvedValue(
      errorResponse(502, '{"detail":"Telegram would not let the bot leave; try again"}') as never
    );

    await expect(disconnectChat(SERVER, 'i-1')).rejects.toMatchObject({ status: 502 });
  });
});

describe('checking a Zulip bot of your own', () => {
  const ORG = {
    realm_url: 'https://zulip.example.com',
    realm_name: 'Example',
    zulip_version: '11.2',
    feature_level: 400,
    supported: true,
  };

  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('asks the server about an organization by its address', async () => {
    fetchMock.mockResolvedValue(jsonResponse(ORG) as never);

    await expect(checkZulipServer(SERVER, 'https://zulip.example.com')).resolves.toEqual({
      realmUrl: 'https://zulip.example.com',
      realmName: 'Example',
      zulipVersion: '11.2',
      featureLevel: 400,
      supported: true,
    });
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/collaborations/setup/zulip/server');
    expect(init.method).toBe('POST');
    expect(bodyOf(fetchMock.mock.calls[0])).toEqual({ server_url: 'https://zulip.example.com' });
  });

  it('checks the account Switch is to make its bot with, reading its name and the turn mode', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ ...ORG, full_name: 'Grace Hopper', turn_mode: 'reactions' }) as never
    );

    await expect(
      checkZulipAccount(SERVER, {
        serverUrl: 'https://zulip.example.com',
        email: 'grace@zulip.example.com',
        apiKey: 'not-a-real-owner-key',
      })
    ).resolves.toMatchObject({ fullName: 'Grace Hopper', turnMode: 'reactions' });
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/collaborations/setup/zulip/account');
    expect(init.method).toBe('POST');
    expect(bodyOf(fetchMock.mock.calls[0])).toEqual({
      server_url: 'https://zulip.example.com',
      email: 'grace@zulip.example.com',
      api_key: 'not-a-real-owner-key',
    });
  });

  it("raises the server's sentence when it refuses the account, without the key", async () => {
    fetchMock.mockResolvedValue(
      errorResponse(
        422,
        '{"detail":"You\'re a guest in this Zulip organization, and guests can\'t make bots."}'
      ) as never
    );

    const refused = checkZulipAccount(SERVER, {
      serverUrl: 'https://zulip.example.com',
      email: 'grace@zulip.example.com',
      apiKey: 'not-a-real-owner-key',
    });

    await expect(refused).rejects.toThrow("You're a guest in this Zulip organization");
    await expect(refused).rejects.not.toThrow(/not-a-real-owner-key/);
  });

  it('checks a bot, reading its owner and the turn mode it gets', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        ...ORG,
        bot_full_name: 'Switch',
        bot_email: 'switch-bot@zulip.example.com',
        owner_name: null,
        agent_bots_owner_name: null,
        turn_mode: 'reactions',
      }) as never
    );

    await expect(
      checkZulipBot(SERVER, {
        serverUrl: 'https://zulip.example.com',
        botEmail: 'switch-bot@zulip.example.com',
        apiKey: 'not-a-real-key',
        owner: null,
      })
    ).resolves.toMatchObject({ botFullName: 'Switch', ownerName: null, turnMode: 'reactions' });
    const [url] = fetchMock.mock.calls[0] as unknown as [string];
    expect(url).toBe('https://switch.example.com/gateway/collaborations/setup/zulip/check');
    expect(bodyOf(fetchMock.mock.calls[0])).toEqual({
      server_url: 'https://zulip.example.com',
      bot_email: 'switch-bot@zulip.example.com',
      api_key: 'not-a-real-key',
    });
  });

  it('checks the agent bots owner with the bot, and reads the name Zulip gives them', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        ...ORG,
        bot_full_name: 'Switch',
        bot_email: 'switch-bot@zulip.example.com',
        owner_name: 'Ada Lovelace',
        agent_bots_owner_name: 'Grace Hopper',
        turn_mode: 'live',
      }) as never
    );

    await expect(
      checkZulipBot(SERVER, {
        serverUrl: 'https://zulip.example.com',
        botEmail: 'switch-bot@zulip.example.com',
        apiKey: 'not-a-real-key',
        owner: { email: 'grace@zulip.example.com', apiKey: 'not-a-real-owner-key' },
      })
    ).resolves.toMatchObject({ ownerName: 'Ada Lovelace', agentBotsOwnerName: 'Grace Hopper' });
    expect(bodyOf(fetchMock.mock.calls[0])).toEqual({
      server_url: 'https://zulip.example.com',
      bot_email: 'switch-bot@zulip.example.com',
      api_key: 'not-a-real-key',
      owner_email: 'grace@zulip.example.com',
      owner_api_key: 'not-a-real-owner-key',
    });
  });

  it("raises the server's sentence when it refuses the agent bots owner, without either key", async () => {
    fetchMock.mockResolvedValue(
      errorResponse(
        422,
        '{"detail":"The agent bots owner is a bot. Use the zuliprc of a person\'s account."}'
      ) as never
    );

    const refused = checkZulipBot(SERVER, {
      serverUrl: 'https://zulip.example.com',
      botEmail: 'switch-bot@zulip.example.com',
      apiKey: 'not-a-real-key',
      owner: { email: 'grace@zulip.example.com', apiKey: 'not-a-real-owner-key' },
    });

    await expect(refused).rejects.toThrow(
      "The agent bots owner is a bot. Use the zuliprc of a person's account."
    );
    await expect(refused).rejects.not.toThrow(/not-a-real-(owner-)?key/);
  });

  it("raises the server's sentence when it refuses the bot, without the key", async () => {
    fetchMock.mockResolvedValue(
      errorResponse(
        422,
        '{"detail":"That bot is a webhook bot. Make a Generic bot instead."}'
      ) as never
    );

    const refused = checkZulipBot(SERVER, {
      serverUrl: 'https://zulip.example.com',
      botEmail: 'switch-bot@zulip.example.com',
      apiKey: 'not-a-real-key',
      owner: null,
    });

    await expect(refused).rejects.toThrow('That bot is a webhook bot. Make a Generic bot instead.');
    await expect(refused).rejects.not.toThrow(/not-a-real-key/);
  });

  it('says a server from before the guided setup is too old, rather than "Not Found"', async () => {
    fetchMock.mockResolvedValue(errorResponse(404, '{"detail":"Not Found"}') as never);

    await expect(checkZulipServer(SERVER, 'https://zulip.example.com')).rejects.toThrow(
      'This Switch server is too old to connect Zulip. Ask whoever runs it to update it, then try again.'
    );
  });

  it('says the server is too old when the 404 carries no sentence at all', async () => {
    fetchMock.mockResolvedValue(errorResponse(404, '<html><h1>404</h1></html>') as never);

    await expect(checkZulipServer(SERVER, 'https://zulip.example.com')).rejects.toThrow(
      'This Switch server is too old to connect Zulip. Ask whoever runs it to update it, then try again.'
    );
  });

  it("passes on a current server's own 404 sentence instead of calling it too old", async () => {
    fetchMock.mockResolvedValue(
      errorResponse(404, '{"detail":"This server does not offer Zulip."}') as never
    );

    const refused = checkZulipServer(SERVER, 'https://zulip.example.com');

    await expect(refused).rejects.toThrow('This server does not offer Zulip.');
    await expect(refused).rejects.not.toThrow(/too old/);
  });

  it('waits as long as a long call, so the server says when Zulip does not answer', async () => {
    const timeoutSpy = vi.spyOn(AbortSignal, 'timeout');
    try {
      fetchMock.mockResolvedValueOnce(jsonResponse(ORG) as never);
      await checkZulipServer(SERVER, 'https://zulip.example.com');
      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          ...ORG,
          bot_full_name: 'Switch',
          bot_email: 'switch-bot@zulip.example.com',
          owner_name: null,
          agent_bots_owner_name: null,
          turn_mode: 'live',
        }) as never
      );
      await checkZulipBot(SERVER, {
        serverUrl: 'https://zulip.example.com',
        botEmail: 'switch-bot@zulip.example.com',
        apiKey: 'not-a-real-key',
        owner: null,
      });

      expect(timeoutSpy.mock.calls).toEqual([[120_000], [120_000]]);
    } finally {
      timeoutSpy.mockRestore();
    }
  });
});

describe('invitations addressed to the signed-in account', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('lists them with the workspace and who invited you', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse([
        {
          id: 'inv-1',
          tenant_id: 't1',
          tenant_slug: 'cryo',
          tenant_name: 'Cryo Team',
          role: 'admin',
          expires_at: '2026-12-01T00:00:00+00:00',
          invited_by: 'Ada',
          created_at: '2026-11-24T00:00:00+00:00',
        },
      ]) as never
    );

    const listed = await fetchPendingInvitations(SERVER);

    expect((fetchMock.mock.calls[0] as unknown as [string])[0]).toBe(
      'https://switch.example.com/gateway/invitations/mine'
    );
    expect(listed).toEqual({
      kind: 'listed',
      invitations: [
        {
          id: 'inv-1',
          tenantId: 't1',
          workspaceName: 'Cryo Team',
          role: 'admin',
          expiresAt: '2026-12-01T00:00:00.000Z',
          invitedBy: 'Ada',
        },
      ],
    });
  });

  it('reads a server without the route as unable to say, not as none', async () => {
    fetchMock.mockResolvedValue(errorResponse(404, '{"detail":"Not Found"}') as never);

    await expect(fetchPendingInvitations(SERVER)).resolves.toEqual({ kind: 'unsupported' });
  });

  it("reads a refusal for an unconfirmed address as that, with the server's words", async () => {
    const body =
      '{"detail":{"error":"email_unverified","message":"Confirm your email address first."}}';
    fetchMock.mockResolvedValue(errorResponse(403, body) as never);
    await expect(fetchPendingInvitations(SERVER)).resolves.toEqual({
      kind: 'email_unverified',
      message: 'Confirm your email address first.',
    });

    fetchMock.mockResolvedValue(errorResponse(403, body) as never);
    await expect(fetchJoinableWorkspaces(SERVER)).resolves.toEqual({
      kind: 'email_unverified',
      message: 'Confirm your email address first.',
    });
  });

  it('raises on any other failure', async () => {
    fetchMock.mockResolvedValue(errorResponse(500, 'boom') as never);

    await expect(fetchPendingInvitations(SERVER)).rejects.toMatchObject({ status: 500 });
  });

  it('accepts one by its workspace and id and keeps the workspace-scoped cookie', async () => {
    fetchMock.mockResolvedValue({
      status: 200,
      ok: true,
      json: async () => ({ id: 't1', slug: 'cryo', name: 'Cryo Team', role: 'member' }),
      headers: { get: () => null, getSetCookie: () => ['switch_auth=scoped; Path=/; HttpOnly'] },
      text: async () => '',
    } as never);

    const tenant = await acceptPendingInvitation(SERVER, 't1', 'inv-1');

    const [url, init] = fetchMock.mock.calls[0] as unknown as [
      string,
      { method: string; body: string },
    ];
    expect(url).toBe('https://switch.example.com/gateway/invitations/mine/accept');
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body)).toEqual({ tenant_id: 't1', invitation_id: 'inv-1' });
    expect(setSessionCookie).toHaveBeenCalledExactlyOnceWith('srv-1', 'scoped');
    expect(tenant).toEqual({
      id: 't1',
      slug: 'cryo',
      name: 'Cryo Team',
      role: 'member',
      organizationId: null,
      organizationRole: null,
    });
  });
});

describe('joining a workspace by e-mail domain', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('lists the workspaces open to your domain', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse([
        {
          tenant_id: 't9',
          tenant_slug: 'skunk',
          tenant_name: 'Skunkworks',
          organization_name: 'Acme',
          domain: 'acme.example',
        },
        // A server from before it named the organization.
        { tenant_id: 't10', tenant_slug: 'old', tenant_name: 'Old', domain: 'acme.example' },
      ]) as never
    );

    const listed = await fetchJoinableWorkspaces(SERVER);

    expect((fetchMock.mock.calls[0] as unknown as [string])[0]).toBe(
      'https://switch.example.com/gateway/joinable-tenants'
    );
    expect(listed).toEqual({
      kind: 'listed',
      workspaces: [
        {
          tenantId: 't9',
          workspaceName: 'Skunkworks',
          organizationName: 'Acme',
          domain: 'acme.example',
        },
        { tenantId: 't10', workspaceName: 'Old', organizationName: null, domain: 'acme.example' },
      ],
    });
  });

  it('reads a server without the route as unable to say, not as none', async () => {
    fetchMock.mockResolvedValue(errorResponse(404, '{"detail":"Not Found"}') as never);

    await expect(fetchJoinableWorkspaces(SERVER)).resolves.toEqual({ kind: 'unsupported' });
    await expect(fetchJoinDomains(SERVER, 't1')).resolves.toEqual({ kind: 'unsupported' });
  });

  it('joins one and keeps the workspace-scoped cookie', async () => {
    fetchMock.mockResolvedValue({
      status: 200,
      ok: true,
      json: async () => ({
        id: 't9',
        slug: 'skunk',
        name: 'Skunkworks',
        role: 'member',
        organization_id: 'o1',
        organization_role: 'member',
      }),
      headers: { get: () => null, getSetCookie: () => ['switch_auth=scoped; Path=/; HttpOnly'] },
      text: async () => '',
    } as never);

    const tenant = await joinWorkspaceByDomain(SERVER, 't9');

    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, { method: string }];
    expect(url).toBe('https://switch.example.com/gateway/joinable-tenants/t9/join');
    expect(init.method).toBe('POST');
    expect(setSessionCookie).toHaveBeenCalledExactlyOnceWith('srv-1', 'scoped');
    expect(tenant).toEqual({
      id: 't9',
      slug: 'skunk',
      name: 'Skunkworks',
      role: 'member',
      organizationId: 'o1',
      organizationRole: 'member',
    });
  });

  it("reads a workspace's domains and the admin's own", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        domains: [
          { domain: 'acme.example', created_by: 'u1', created_at: '2026-11-24T00:00:00+00:00' },
        ],
        own_domain: 'acme.example',
        own_domain_refusal: null,
      }) as never
    );

    await expect(fetchJoinDomains(SERVER, 't1')).resolves.toEqual({
      kind: 'listed',
      domains: ['acme.example'],
      ownDomain: 'acme.example',
      ownDomainRefusal: null,
    });
    expect((fetchMock.mock.calls[0] as unknown as [string])[0]).toBe(
      'https://switch.example.com/gateway/tenants/t1/join-domains'
    );
  });

  it('adds and removes a domain', async () => {
    fetchMock.mockResolvedValue(jsonResponse({}) as never);

    await addJoinDomain(SERVER, 't1', 'acme.example');
    await removeJoinDomain(SERVER, 't1', 'acme.example');

    const calls = fetchMock.mock.calls as unknown as [string, { method: string; body?: string }][];
    expect(calls[0]![0]).toBe('https://switch.example.com/gateway/tenants/t1/join-domains');
    expect(calls[0]![1].method).toBe('POST');
    expect(JSON.parse(calls[0]![1].body!)).toEqual({ domain: 'acme.example' });
    expect(calls[1]![0]).toBe(
      'https://switch.example.com/gateway/tenants/t1/join-domains/acme.example'
    );
    expect(calls[1]![1].method).toBe('DELETE');
  });

  it("surfaces the server's refusal of another domain", async () => {
    fetchMock.mockResolvedValue(
      errorResponse(
        400,
        JSON.stringify({
          detail: 'You can only open the workspace to the domain of your own address, acme.example',
        })
      ) as never
    );

    await expect(addJoinDomain(SERVER, 't1', 'other.example')).rejects.toMatchObject({
      status: 400,
    });
  });
});

describe('workspace invitations', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(24 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  function jsonResponse(body: unknown): Response {
    return {
      status: 200,
      ok: true,
      json: async () => body,
      headers: { get: () => null, getSetCookie: () => [] },
      text: async () => '',
    } as unknown as Response;
  }

  const ROW = {
    id: 'inv-1',
    role: 'admin',
    email: 'ada@example.com',
    expires_at: '2026-10-05 12:00:00.123456+00:00',
    uses_remaining: 1,
    revoked_at: null,
    created_by: 'u1',
    created_at: '2026-09-28 12:00:00+00:00',
  };

  it("reads the server's timestamps as ISO, whatever separator it writes", async () => {
    fetchMock.mockResolvedValue(jsonResponse([ROW]) as never);

    const [invitation] = await fetchInvitations(SERVER, 'tenant 1');

    expect((fetchMock.mock.calls[0] as unknown as [string])[0]).toBe(
      'https://switch.example.com/gateway/tenants/tenant%201/invitations'
    );
    expect(invitation).toEqual({
      id: 'inv-1',
      role: 'admin',
      email: 'ada@example.com',
      expiresAt: '2026-10-05T12:00:00.123Z',
      usesRemaining: 1,
      revokedAt: null,
      createdAt: '2026-09-28T12:00:00.000Z',
    });
  });

  it('raises on a timestamp it cannot read rather than showing an invalid date', async () => {
    fetchMock.mockResolvedValue(jsonResponse([{ ...ROW, expires_at: 'soon' }]) as never);

    await expect(fetchInvitations(SERVER, 't1')).rejects.toThrow(/unreadable timestamp/);
  });

  it('posts the invitation and returns the token and what became of the e-mail', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ ...ROW, token: 'tok-1', email_delivery: 'not_configured' }) as never
    );

    const created = await createInvitation(SERVER, 't1', {
      role: 'admin',
      email: 'ada@example.com',
      expiresInHours: 48,
      usesRemaining: 1,
    });

    const [, init] = fetchMock.mock.calls[0] as unknown as [
      string,
      { method: string; body: string },
    ];
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body)).toEqual({
      role: 'admin',
      email: 'ada@example.com',
      expires_in_hours: 48,
      uses_remaining: 1,
    });
    expect(created.token).toBe('tok-1');
    expect(created.emailDelivery).toBe('not_configured');
  });

  it('reads a server older than e-mailed invitations as not sending them', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ state: 'ready' }) as never);
    await expect(fetchInviteEmailEnabled(SERVER)).resolves.toBeNull();

    fetchMock.mockResolvedValue(errorResponse(404, '{"detail":"Not Found"}') as never);
    await expect(fetchInviteEmailEnabled(SERVER)).resolves.toBeNull();
  });

  it('reads whether the Free Beta notice has been shown', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ free_beta_seen: false }) as never);
    await expect(fetchFreeBetaSeen(SERVER)).resolves.toBe(false);

    fetchMock.mockResolvedValue(jsonResponse({ free_beta_seen: true }) as never);
    await expect(fetchFreeBetaSeen(SERVER)).resolves.toBe(true);
    const [url] = fetchMock.mock.calls.at(-1) as unknown as [string];
    expect(String(url)).toMatch(/\/auth\/session$/);
  });

  it('reads a server older than the Free Beta marker as keeping no record', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ state: 'ready' }) as never);
    await expect(fetchFreeBetaSeen(SERVER)).resolves.toBeNull();

    fetchMock.mockResolvedValue(errorResponse(404, '{"detail":"Not Found"}') as never);
    await expect(fetchFreeBetaSeen(SERVER)).resolves.toBeNull();
  });

  it('refuses a Free Beta marker it cannot read', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ free_beta_seen: 'yes' }) as never);
    await expect(fetchFreeBetaSeen(SERVER)).rejects.toThrow('unreadable free_beta_seen');
  });

  it('records the Free Beta notice as shown', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ free_beta_seen: true }) as never);
    await markFreeBetaSeen(SERVER);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, { method: string }];
    expect(String(url)).toMatch(/\/auth\/me\/free-beta-seen$/);
    expect(init.method).toBe('PUT');
  });

  it('reads what the server lets the account create', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ can_create_workspace: false, can_add_workspace: true }) as never
    );
    await expect(fetchWorkspaceCreation(SERVER)).resolves.toEqual({
      canCreate: false,
      canAddWorkspace: true,
      oneWorkspacePerOrganization: false,
      organizations: true,
      organizationsUnreadable: false,
      inUnfollowedOrganization: false,
      organizationsInDirectory: false,
    });
    fetchMock.mockResolvedValue(
      jsonResponse({
        can_create_workspace: false,
        can_add_workspace: false,
        one_workspace_per_organization: true,
      }) as never
    );
    await expect(fetchWorkspaceCreation(SERVER)).resolves.toEqual({
      canCreate: false,
      canAddWorkspace: false,
      oneWorkspacePerOrganization: true,
      organizations: true,
      organizationsUnreadable: false,
      inUnfollowedOrganization: false,
      organizationsInDirectory: false,
    });

    // Older servers refused nothing up front, so nothing is hidden on them, and
    // have no organizations to add to.
    fetchMock.mockResolvedValue(jsonResponse({ can_create_workspace: true }) as never);
    await expect(fetchWorkspaceCreation(SERVER)).resolves.toEqual({
      canCreate: true,
      canAddWorkspace: false,
      oneWorkspacePerOrganization: false,
      organizations: false,
      organizationsUnreadable: false,
      inUnfollowedOrganization: false,
      organizationsInDirectory: false,
    });
    fetchMock.mockResolvedValue(jsonResponse({ state: 'ready' }) as never);
    await expect(fetchWorkspaceCreation(SERVER)).resolves.toEqual({
      canCreate: true,
      canAddWorkspace: false,
      oneWorkspacePerOrganization: false,
      organizations: false,
      organizationsUnreadable: false,
      inUnfollowedOrganization: false,
      organizationsInDirectory: false,
    });
    fetchMock.mockResolvedValue(errorResponse(404, '{"detail":"Not Found"}') as never);
    await expect(fetchWorkspaceCreation(SERVER)).resolves.toEqual({
      canCreate: true,
      canAddWorkspace: false,
      oneWorkspacePerOrganization: false,
      organizations: false,
      organizationsUnreadable: false,
      inUnfollowedOrganization: false,
      organizationsInDirectory: false,
    });
  });

  it('says when the shared directory could not be read, or follows another organization', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        can_create_workspace: false,
        can_add_workspace: false,
        organizations_unreadable: true,
        in_unfollowed_organization: false,
      }) as never
    );
    await expect(fetchWorkspaceCreation(SERVER)).resolves.toMatchObject({
      canCreate: false,
      organizationsUnreadable: true,
      inUnfollowedOrganization: false,
      organizationsInDirectory: false,
    });
    fetchMock.mockResolvedValue(
      jsonResponse({
        can_create_workspace: false,
        can_add_workspace: false,
        organizations_unreadable: false,
        in_unfollowed_organization: true,
      }) as never
    );
    await expect(fetchWorkspaceCreation(SERVER)).resolves.toMatchObject({
      organizationsUnreadable: false,
      inUnfollowedOrganization: true,
    });
  });

  it('says where organizations live in the shared directory, joined by its own invitations', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        can_create_workspace: true,
        can_add_workspace: false,
        organizations_in_directory: true,
      }) as never
    );
    await expect(fetchWorkspaceCreation(SERVER)).resolves.toMatchObject({
      canCreate: true,
      organizationsInDirectory: true,
    });
  });

  it('refuses an unreadable answer about adding a workspace', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ can_add_workspace: 'yes' }) as never);
    await expect(fetchWorkspaceCreation(SERVER)).rejects.toThrow(/can_add_workspace/);
  });

  it('reads who sets up connector apps, and null where the server does not say', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ can_manage_connector_apps: true, connector_apps_in_dashboard: true }) as never
    );
    await expect(fetchConnectorAppManagement(SERVER)).resolves.toEqual({
      canManage: true,
      inDashboard: true,
    });
    fetchMock.mockResolvedValue(
      jsonResponse({
        can_manage_connector_apps: false,
        connector_apps_in_dashboard: false,
      }) as never
    );
    await expect(fetchConnectorAppManagement(SERVER)).resolves.toEqual({
      canManage: false,
      inDashboard: false,
    });

    // A server from before it said whether the apps are set up in the dashboard.
    fetchMock.mockResolvedValue(jsonResponse({ can_manage_connector_apps: false }) as never);
    await expect(fetchConnectorAppManagement(SERVER)).resolves.toEqual({
      canManage: false,
      inDashboard: null,
    });
    fetchMock.mockResolvedValue(jsonResponse({ state: 'ready' }) as never);
    await expect(fetchConnectorAppManagement(SERVER)).resolves.toEqual({
      canManage: null,
      inDashboard: null,
    });
    fetchMock.mockResolvedValue(errorResponse(404, '{"detail":"Not Found"}') as never);
    await expect(fetchConnectorAppManagement(SERVER)).resolves.toEqual({
      canManage: null,
      inDashboard: null,
    });
  });

  it('refuses an unreadable answer about setting up connector apps, and a failed read', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ can_manage_connector_apps: 'yes' }) as never);
    await expect(fetchConnectorAppManagement(SERVER)).rejects.toThrow(/can_manage_connector_apps/);
    fetchMock.mockResolvedValue(
      jsonResponse({ can_manage_connector_apps: false, connector_apps_in_dashboard: 1 }) as never
    );
    await expect(fetchConnectorAppManagement(SERVER)).rejects.toThrow(
      /connector_apps_in_dashboard/
    );
    fetchMock.mockResolvedValue(errorResponse(500, '{"detail":"boom"}') as never);
    await expect(fetchConnectorAppManagement(SERVER)).rejects.toThrow();
  });

  it('keeps the link when an older server says nothing about the e-mail', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ ...ROW, token: 'tok-1' }) as never);

    const created = await createInvitation(SERVER, 't1', {
      role: 'member',
      email: 'ada@example.com',
      expiresInHours: 48,
      usesRemaining: 1,
    });

    expect(created.token).toBe('tok-1');
    expect(created.emailDelivery).toBe('unsupported');
  });
});

describe('agent management calls', () => {
  function respond(status: number, body: unknown): Response {
    const text = typeof body === 'string' ? body : JSON.stringify(body);
    return {
      status,
      ok: status >= 200 && status < 300,
      json: async () => JSON.parse(text),
      headers: { get: () => null, getSetCookie: () => [] },
      text: async () => text,
    } as unknown as Response;
  }

  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(2 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('enrolls this Console as a controller of kind console', async () => {
    fetchMock.mockImplementation(async () =>
      respond(201, { controller_id: 'controller-1', credential: 'swcc_placeholder' })
    );
    const enrolled = await enrollConsoleController(SERVER, {
      name: 'build-box',
      platform: { os: 'linux', arch: 'x64', os_version: '6.1.0' },
      version: '0.1.0',
      deviceId: null,
    });
    expect(enrolled).toEqual({
      controllerId: 'controller-1',
      credential: 'swcc_placeholder',
      adopted: false,
    });
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/management/controllers');
    expect(init.method).toBe('POST');
    expect(JSON.parse(String(init.body))).toEqual({
      name: 'build-box',
      kind: 'console',
      platform: { os: 'linux', arch: 'x64', os_version: '6.1.0' },
      version: '0.1.0',
    });
  });

  it('names this computer by its device id, and reads a takeover of the device it already was', async () => {
    fetchMock.mockImplementation(async () =>
      respond(201, { controller_id: 'controller-0', credential: 'swcc_placeholder', adopted: true })
    );
    const enrolled = await enrollConsoleController(SERVER, {
      name: 'build-box',
      platform: { os: 'linux', arch: 'x64', os_version: '6.1.0' },
      version: '0.1.0',
      deviceId: 'd'.repeat(64),
    });
    expect(enrolled).toEqual({
      controllerId: 'controller-0',
      credential: 'swcc_placeholder',
      adopted: true,
    });
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(JSON.parse(String(init.body))).toMatchObject({ device_id: 'd'.repeat(64) });
  });

  it('reads a bare 404 as a server without agent management, and an enveloped one as a refusal', async () => {
    fetchMock.mockImplementation(async () => respond(404, { detail: 'Not Found' }));
    await expect(fetchManagedAgents(SERVER)).rejects.toBeInstanceOf(
      AgentManagementUnavailableError
    );

    fetchMock.mockImplementation(async () =>
      respond(404, {
        error: { code: 'not_found', message: 'Controller not found', retryable: false },
      })
    );
    const refusal = await revokeManagementController(SERVER, 'controller-1').catch(
      (error: unknown) => error
    );
    expect(refusal).not.toBeInstanceOf(AgentManagementUnavailableError);
    expect(managementErrorCode(refusal)).toBe('not_found');
    expect(managementErrorMessage(refusal)).toBe('Controller not found');
    const [url, init] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/management/controllers/controller-1');
    expect(init.method).toBe('DELETE');
  });

  it('reads the release for the standard install, and a server without the route as naming none', async () => {
    const release = { version: '0.33.4', url: 'https://example.com/c.tgz', sha256: 'a'.repeat(64) };
    fetchMock.mockImplementation(async () => respond(200, { controller_release: release }));
    expect(await fetchControllerRelease(SERVER)).toEqual(release);
    const [url] = fetchMock.mock.calls.at(-1) as unknown as [string];
    expect(url).toBe('https://switch.example.com/gateway/management/controller-release');
    fetchMock.mockImplementation(async () => respond(200, { controller_release: null }));
    expect(await fetchControllerRelease(SERVER)).toBeNull();
    fetchMock.mockImplementation(async () => respond(404, { detail: 'Not Found' }));
    expect(await fetchControllerRelease(SERVER)).toBeNull();
  });

  it('reads machine descriptions and renames or describes a machine', async () => {
    fetchMock.mockImplementation(async () =>
      respond(200, [
        {
          id: 'controller-1',
          name: 'box',
          description: 'The office box',
          kind: 'console',
          state: 'online',
          last_seen_at: null,
          revoked_at: null,
          workspaces_dir: '/data/workspaces',
        },
      ])
    );
    const [machine] = await fetchManagementControllers(SERVER);
    expect(machine?.description).toBe('The office box');
    expect(machine?.workspacesDir).toBe('/data/workspaces');

    fetchMock.mockImplementation(async () => respond(200, {}));
    await updateManagementController(SERVER, 'controller-1', { name: 'laptop', description: null });
    const [url, init] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/management/controllers/controller-1');
    expect(init.method).toBe('PATCH');
    expect(JSON.parse(String(init.body))).toEqual({ name: 'laptop', description: null });
  });

  it('reads what a machine last reported, and tolerates a report missing parts', async () => {
    fetchMock.mockImplementation(async () =>
      respond(200, [
        {
          id: 'controller-1',
          name: 'box',
          description: null,
          kind: 'daemon',
          state: 'offline',
          last_seen_at: '2026-10-01T10:30:00Z',
          revoked_at: null,
          platform: { os: 'linux', arch: 'x64', os_version: '6.8' },
          version: '1.0.0',
          release: { wanted: '1.1.0', running: '1.0.0', current: false },
          connection: {
            connected_at: '2026-10-01T10:00:00Z',
            disconnected_at: '2026-10-01T11:00:00Z',
            disconnect_reason: 'socket_closed',
          },
          created_at: '2026-09-01T00:00:00Z',
          status: {
            observed_at: '2026-10-01T10:30:00Z',
            controller: { version: '1.0.0', updated_by: 'self' },
            machine: { disk_free_bytes: 10, disk_total_bytes: 100, sessions_running: 1 },
            update: { target: '1.1.0', state: 'waiting_idle' },
            providers: [
              {
                provider: 'claude',
                installed: true,
                auth: 'ok',
                auth_source: 'sealed',
                version: '2.1.0',
                checked_at: '2026-10-01T10:29:00Z',
              },
            ],
            agents: [
              { agent_id: 'a1', process: 'running', attached: true, sessions: { active: 2 } },
              { process: 'running' },
            ],
          },
        },
        {
          id: 'controller-2',
          name: 'new',
          description: null,
          kind: 'daemon',
          state: 'unknown',
          last_seen_at: null,
          revoked_at: null,
        },
      ])
    );
    const [reported, fresh] = await fetchManagementControllers(SERVER);
    expect(reported?.platform).toEqual({ os: 'linux', arch: 'x64', osVersion: '6.8' });
    expect(reported?.connection?.disconnectReason).toBe('socket_closed');
    expect(reported?.release?.current).toBe(false);
    expect(reported?.report).toEqual({
      observedAt: '2026-10-01T10:30:00Z',
      updatedBy: 'self',
      update: { target: '1.1.0', state: 'waiting_idle', problem: null },
      resources: {
        diskFreeBytes: 10,
        diskTotalBytes: 100,
        memFreeBytes: 0,
        memTotalBytes: 0,
        sessionsRunning: 1,
        sessionsMax: 0,
      },
      providerChecks: [
        {
          provider: 'claude',
          version: '2.1.0',
          authSource: 'sealed',
          checkedAt: '2026-10-01T10:29:00Z',
        },
      ],
      agents: [
        {
          agentId: 'a1',
          process: 'running',
          attached: true,
          activeSessions: 2,
          restarts10m: 0,
          since: null,
          reason: null,
          detail: null,
        },
      ],
    });
    expect(fresh?.report).toBeNull();
    expect(fresh?.connection).toBeNull();
    expect(fresh?.version).toBeNull();
  });

  it('reads the key a machine takes logins sealed to, and gives it one', async () => {
    fetchMock.mockImplementation(async () =>
      respond(200, [
        {
          id: 'controller-1',
          name: 'box',
          description: null,
          kind: 'daemon',
          state: 'online',
          last_seen_at: null,
          revoked_at: null,
          public_key: { alg: 'X25519', key: 'a2V5', key_id: '0123456789abcdef' },
        },
        {
          id: 'controller-2',
          name: 'old',
          description: null,
          kind: 'daemon',
          state: 'online',
          last_seen_at: null,
          revoked_at: null,
        },
      ])
    );
    const [keyed, keyless] = await fetchManagementControllers(SERVER);
    expect(keyed?.sealingKey).toEqual({ key: 'a2V5', keyId: '0123456789abcdef' });
    expect(keyless?.sealingKey).toBeNull();

    const sealed = {
      alg: 'X25519-HKDF-SHA256-A256GCM' as const,
      key_id: '0123456789abcdef',
      ephemeral_key: 'ZQ==',
      nonce: 'bg==',
      ciphertext: 'Yw==',
    };
    fetchMock.mockImplementation(async () =>
      respond(200, { login: { provider: 'claude', revision: 2 }, operation: { id: 'op-1' } })
    );
    expect(await giveMachineLogin(SERVER, 'controller-1', 'claude', sealed)).toEqual({
      operationId: 'op-1',
      revision: 2,
    });
    const [url, init] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(url).toBe(
      'https://switch.example.com/gateway/management/controllers/controller-1/provider-logins/claude'
    );
    expect(init.method).toBe('PUT');
    expect(JSON.parse(String(init.body))).toEqual({ sealed });
    await expect(
      giveMachineLogin(
        { ...(SERVER as object), url: 'http://switch.example.com' } as never,
        'c',
        'claude',
        sealed
      )
    ).rejects.toThrow(/HTTPS/);

    fetchMock.mockImplementation(async () =>
      respond(200, [
        {
          id: 'op-1',
          state: 'failed',
          result: {
            outcome: 'failed',
            error: { code: 'provider_login_expired', message: 'No.' },
          },
        },
        { id: 'op-2', state: 'succeeded', result: { outcome: 'succeeded' } },
      ])
    );
    expect(await fetchMachineOperation(SERVER, 'controller-1', 'op-1')).toEqual({
      state: 'failed',
      error: { code: 'provider_login_expired', message: 'No.' },
    });
    expect(await fetchMachineOperation(SERVER, 'controller-1', 'op-2')).toEqual({
      state: 'succeeded',
      error: null,
    });
    expect(await fetchMachineOperation(SERVER, 'controller-1', 'op-9')).toBeNull();
    fetchMock.mockImplementation(async () => respond(200, { operations: [] }));
    await expect(fetchMachineOperation(SERVER, 'controller-1', 'op-1')).rejects.toThrow(
      /not a list/
    );
  });

  it('asks a machine to recheck one provider as a provider.recheck operation', async () => {
    fetchMock.mockImplementation(async () =>
      respond(201, { id: 'op-3', kind: 'provider.recheck', state: 'pending' })
    );
    expect(await recheckMachineProvider(SERVER, 'controller-1', 'codex')).toEqual({
      operationId: 'op-3',
    });
    const [url, init] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/management/operations');
    expect(init.method).toBe('POST');
    expect(JSON.parse(String(init.body))).toEqual({
      controller_id: 'controller-1',
      kind: 'provider.recheck',
      params: { provider: 'codex' },
    });
  });

  it('reads whether a machine signs in through a browser, and not knowing from a server that does not say', async () => {
    const base = {
      description: null,
      kind: 'ec2',
      state: 'online',
      last_seen_at: null,
      revoked_at: null,
    };
    fetchMock.mockImplementation(async () =>
      respond(200, [
        { ...base, id: 'new', name: 'new', browser_sign_in: true },
        { ...base, id: 'old-box', name: 'old-box', browser_sign_in: false },
        { ...base, id: 'old-server', name: 'old-server' },
      ])
    );
    const machines = await fetchManagementControllers(SERVER);
    expect(machines.map((machine) => [machine.id, machine.browserSignIn])).toEqual([
      ['new', true],
      ['old-box', false],
      ['old-server', null],
    ]);
  });

  it("changes a secret's expiry and answers how many grants that revoked", async () => {
    fetchMock.mockImplementation(async () =>
      respond(200, { secret: {}, revoked_grants: 2, message: '2 grants were revoked.' })
    );
    expect(await setAgentSecretExpiry(SERVER, 'secret-1', null)).toEqual({
      revoked_grants: 2,
      message: '2 grants were revoked.',
    });
    const [url, init] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/agent-secrets/secret-1/expiry');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(String(init.body))).toEqual({ expires_at: null });
  });

  it('reads whether a machine delivers secrets from the features its controller last reported', async () => {
    const base = {
      description: null,
      kind: 'daemon',
      state: 'online',
      last_seen_at: null,
      revoked_at: null,
    };
    const features = (list: unknown) => ({ controller: { features: list } });
    fetchMock.mockImplementation(async () =>
      respond(200, [
        {
          ...base,
          id: 'in-process',
          name: 'a',
          status: features(['provider.login.browser', 'agent.secrets']),
        },
        { ...base, id: 'separate-users', name: 'b', status: features(['provider.login.browser']) },
        { ...base, id: 'never-reported', name: 'c', status: null },
      ])
    );
    const machines = await fetchManagementControllers(SERVER);
    expect(machines.map((machine) => [machine.id, machine.deliversSecrets])).toEqual([
      ['in-process', true],
      ['separate-users', false],
      ['never-reported', false],
    ]);
  });

  it('reads whether a box takes model logins, and not knowing from a server that does not say', async () => {
    const base = {
      description: null,
      kind: 'ec2',
      state: 'online',
      last_seen_at: null,
      revoked_at: null,
    };
    fetchMock.mockImplementation(async () =>
      respond(200, [
        { ...base, id: 'new', name: 'new', model_logins: true },
        { ...base, id: 'old-box', name: 'old-box', model_logins: false },
        { ...base, id: 'old-server', name: 'old-server' },
      ])
    );
    const machines = await fetchManagementControllers(SERVER);
    expect(machines.map((machine) => [machine.id, machine.modelLogins])).toEqual([
      ['new', true],
      ['old-box', false],
      ['old-server', null],
    ]);
  });

  it('reads whether a box runs Antigravity on Vertex AI, and not knowing from a server that does not say', async () => {
    const base = {
      description: null,
      kind: 'ec2',
      state: 'online',
      last_seen_at: null,
      revoked_at: null,
    };
    fetchMock.mockImplementation(async () =>
      respond(200, [
        { ...base, id: 'new', name: 'new', antigravity_vertex: true },
        { ...base, id: 'old-box', name: 'old-box', antigravity_vertex: false },
        { ...base, id: 'old-server', name: 'old-server' },
      ])
    );
    const machines = await fetchManagementControllers(SERVER);
    expect(machines.map((machine) => [machine.id, machine.antigravityVertex])).toEqual([
      ['new', true],
      ['old-box', false],
      ['old-server', null],
    ]);
  });

  it('lists the logins Switch holds for a machine, box model logins with them', async () => {
    fetchMock.mockImplementation(async () =>
      respond(200, [
        { provider: 'claude', revision: 2, key_id: 'k1', updated_at: '2026-12-01T10:00:00Z' },
        { provider: 'model:anthropic', revision: 1, key_id: 'k1' },
      ])
    );
    expect(await fetchMachineListedLogins(SERVER, 'box-1')).toEqual([
      { provider: 'claude', revision: 2, updatedAt: '2026-12-01T10:00:00Z' },
      { provider: 'model:anthropic', revision: 1, updatedAt: null },
    ]);
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringContaining('/controllers/box-1/provider-logins'),
      expect.anything()
    );
  });

  it('starts a browser sign-in on a machine, follows it, and sends it the code', async () => {
    const PAGE = 'https://claude.ai/oauth/authorize?code=true';
    fetchMock.mockImplementation(async () =>
      respond(200, {
        operation: {
          id: 'op-b',
          kind: 'provider.login',
          params: { provider: 'claude', method: 'browser' },
          state: 'pending',
          progress: null,
          result: null,
        },
      })
    );
    expect(await startMachineBrowserSignIn(SERVER, 'controller-1', 'claude')).toEqual({
      operationId: 'op-b',
    });
    let [url, init] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(url).toBe(
      'https://switch.example.com/gateway/management/controllers/controller-1/provider-logins/claude/browser'
    );
    expect(init.method).toBe('POST');
    expect(init.body).toBeUndefined();
    // Kiro's account choice goes as the body.
    await startMachineBrowserSignIn(SERVER, 'controller-1', 'kiro', {
      kiro: {
        via: 'identity-center',
        start_url: 'https://my-org.awsapps.com/start',
        region: 'eu-west-1',
      },
    });
    [url, init] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(url).toBe(
      'https://switch.example.com/gateway/management/controllers/controller-1/provider-logins/kiro/browser'
    );
    expect(JSON.parse(String(init.body))).toEqual({
      kiro: {
        via: 'identity-center',
        start_url: 'https://my-org.awsapps.com/start',
        region: 'eu-west-1',
      },
    });

    fetchMock.mockImplementation(async () =>
      respond(200, [
        { id: 'op-a', state: 'succeeded', progress: null, result: { outcome: 'succeeded' } },
        {
          id: 'op-b',
          state: 'claimed',
          progress: { sign_in: { url: PAGE, needs_code: true } },
          result: null,
        },
        {
          id: 'op-c',
          state: 'claimed',
          progress: {
            sign_in: {
              url: 'https://auth.example.com/device',
              user_code: 'AB-12',
              needs_code: false,
            },
          },
          result: null,
        },
      ])
    );
    expect(await fetchMachineBrowserSignIn(SERVER, 'controller-1', 'op-b')).toEqual({
      state: 'claimed',
      progress: { sign_in: { url: PAGE, needs_code: true } },
      result: null,
    });
    expect(
      (await fetchMachineBrowserSignIn(SERVER, 'controller-1', 'op-c'))?.progress?.sign_in
    ).toEqual({ url: 'https://auth.example.com/device', user_code: 'AB-12', needs_code: false });
    expect(await fetchMachineBrowserSignIn(SERVER, 'controller-1', 'op-z')).toBeNull();
    [url] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(url).toBe(
      'https://switch.example.com/gateway/management/operations?controller_id=controller-1'
    );

    fetchMock.mockImplementation(async () => respond(200, { ok: true }));
    await sendMachineSignInCode(SERVER, 'op-b', 'abc#def');
    [url, init] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/management/operations/op-b/sign-in-code');
    expect(init.method).toBe('POST');
    expect(JSON.parse(String(init.body))).toEqual({ code: 'abc#def' });
  });

  it("reads each machine's providers from its last status report, and invents none", async () => {
    const controller = {
      name: 'box',
      description: null,
      kind: 'daemon',
      state: 'online',
      last_seen_at: null,
      revoked_at: null,
    };
    fetchMock.mockImplementation(async () =>
      respond(200, [
        {
          ...controller,
          id: 'reported',
          status: {
            providers: [
              {
                provider: 'claude',
                installed: true,
                version: '2.1.0',
                auth: 'ok',
                auth_source: 'local',
                checked_at: '2026-01-01T00:00:00Z',
              },
              { provider: 'codex', installed: true, auth: 'something-new' },
              { provider: 'opencode', installed: false, auth: 'unknown' },
              {
                provider: 'cursor',
                installed: true,
                auth: 'missing',
                auth_problem: 'Signing in again will not help.',
                login_helps: false,
              },
              { installed: true, auth: 'ok' },
              'garbage',
            ],
          },
        },
        { ...controller, id: 'silent', status: null },
        { ...controller, id: 'odd', status: { providers: 'none' } },
        { ...controller, id: 'old' },
      ])
    );
    const machines = await fetchManagementControllers(SERVER);
    expect(machines.map((machine) => machine.workspacesDir)).toEqual([null, null, null, null]);
    expect(machines.map((machine) => [machine.id, machine.providers])).toEqual([
      [
        'reported',
        [
          { provider: 'claude', installed: true, auth: 'ok', problem: null, loginHelps: true },
          { provider: 'codex', installed: true, auth: 'unknown', problem: null, loginHelps: true },
          {
            provider: 'opencode',
            installed: false,
            auth: 'unknown',
            problem: null,
            loginHelps: true,
          },
          {
            provider: 'cursor',
            installed: true,
            auth: 'missing',
            problem: 'Signing in again will not help.',
            loginHelps: false,
          },
        ],
      ],
      ['silent', []],
      ['odd', []],
      ['old', []],
    ]);
  });

  it("reads an agent's 'can manage agents', and whether management runs at all", async () => {
    // The agent's detail, then the management probe.
    fetchMock
      .mockImplementationOnce(async () => respond(200, { id: 'agent-1', can_manage_agents: true }))
      .mockImplementationOnce(async () => respond(404, { detail: 'Not Found' }));
    expect(await fetchAgentManagementAccess(SERVER, 'agent-1')).toEqual({
      available: false,
      canManageAgents: true,
    });
    fetchMock
      .mockImplementationOnce(async () => respond(200, { id: 'agent-1', can_manage_agents: false }))
      .mockImplementationOnce(async () => respond(200, []));
    expect(await fetchAgentManagementAccess(SERVER, 'agent-1')).toEqual({
      available: true,
      canManageAgents: false,
    });

    fetchMock.mockImplementation(async () => respond(200, {}));
    await updateCanManageAgents(SERVER, 'agent-1', true);
    const [url, init] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/agents/agent-1/can-manage-agents');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(String(init.body))).toEqual({ enabled: true });
  });

  it('changes a managed agent’s settings over the server’s copy, keeping fields it does not know', async () => {
    fetchMock
      .mockImplementationOnce(async () =>
        respond(200, {
          agent_id: 'agent-1',
          definition: { provider: 'claude', model: 'opus', future_field: 7 },
        })
      )
      .mockImplementationOnce(async () => respond(200, {}));
    await updateManagedAgent(SERVER, 'agent-1', {
      definition: { advanced_config: { effort: 'high', tools: ['Read'] } },
      controllerId: 'controller-2',
    });
    const [url, init] = fetchMock.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/management/agents/agent-1');
    expect(init.method).toBe('PATCH');
    expect(JSON.parse(String(init.body))).toEqual({
      definition: {
        provider: 'claude',
        model: 'opus',
        future_field: 7,
        advanced_config: { effort: 'high', tools: ['Read'] },
      },
      controller_id: 'controller-2',
    });
  });

  it('maps managed agents, definition and last report included', async () => {
    fetchMock.mockImplementation(async () =>
      respond(200, [
        {
          agent_id: 'agent-1',
          name: 'scout',
          display_name: 'Scout',
          icon_url: 'https://icons.example.test/scout.png',
          description: 'Finds things',
          controller_name: 'build-box',
          controller_kind: 'console',
          controller_state: 'online',
          controller_id: 'controller-1',
          desired_state: 'running',
          revision: 3,
          definition: {
            provider: 'claude',
            model: 'opus',
            advanced_config: { effort: 'high', maxTurns: 4, background: true, tools: ['Read'] },
            instructions: 'Be brief.',
            auto_mode: true,
            auto_approve: true,
            directory: '/work/scout',
            isolation: 'isolated',
          },
          status: {
            process: 'failed',
            attached: false,
            reason: 'crash_loop',
            detail: 'x',
            directory: '/work/scout',
          },
        },
        {
          agent_id: 'agent-3',
          name: 'older',
          display_name: null,
          controller_id: 'controller-1',
          desired_state: 'running',
          definition: { provider: 'codex', directory: null },
          status: { process: 'running', attached: true },
        },
        {
          agent_id: 'agent-2',
          name: 'idle',
          display_name: null,
          controller_id: null,
          desired_state: 'stopped',
          definition: {},
          status: null,
        },
      ])
    );
    expect(await fetchManagedAgents(SERVER)).toEqual([
      {
        agentId: 'agent-1',
        name: 'scout',
        displayName: 'Scout',
        iconUrl: 'https://icons.example.test/scout.png',
        description: 'Finds things',
        controllerId: 'controller-1',
        machine: { id: 'controller-1', name: 'build-box', kind: 'console', state: 'online' },
        desiredState: 'running',
        revision: 3,
        provider: 'claude',
        model: 'opus',
        advancedConfig: { effort: 'high', maxTurns: 4, background: true, tools: ['Read'] },
        instructions: 'Be brief.',
        isolation: 'isolated',
        directory: '/work/scout',
        autoMode: true,
        autoApprove: true,
        status: {
          process: 'failed',
          attached: false,
          reason: 'crash_loop',
          detail: 'x',
          directory: '/work/scout',
        },
      },
      {
        agentId: 'agent-3',
        name: 'older',
        displayName: null,
        iconUrl: null,
        description: '',
        controllerId: 'controller-1',
        desiredState: 'running',
        revision: 0,
        provider: 'codex',
        model: null,
        advancedConfig: {},
        instructions: '',
        isolation: 'shared',
        directory: null,
        autoMode: false,
        autoApprove: false,
        status: { process: 'running', attached: true, reason: null, detail: null, directory: null },
      },
      {
        agentId: 'agent-2',
        name: 'idle',
        displayName: null,
        iconUrl: null,
        description: '',
        controllerId: null,
        machine: null,
        desiredState: 'stopped',
        revision: 0,
        provider: 'unknown',
        model: null,
        advancedConfig: {},
        instructions: '',
        isolation: 'shared',
        directory: null,
        autoMode: false,
        autoApprove: false,
        status: null,
      },
    ]);
    const [, older] = await fetchManagedAgents(SERVER);
    expect(older!.machine).toBeUndefined();
  });

  it('refuses an advanced configuration of a shape no field takes rather than dropping it', async () => {
    fetchMock.mockImplementation(async () =>
      respond(200, {
        agent_id: 'agent-1',
        name: 'scout',
        display_name: null,
        controller_id: null,
        desired_state: 'running',
        definition: { provider: 'claude', advanced_config: { tools: [1, 2] } },
        status: null,
      })
    );
    await expect(fetchManagedAgent(SERVER, 'agent-1')).rejects.toThrow(
      /advanced configuration for managed agent agent-1/
    );
  });

  it('reads each provider’s advanced configuration fields in Console’s field shape', async () => {
    fetchMock.mockImplementation(async () =>
      respond(200, {
        providers: {
          opencode: {
            fields: [
              {
                key: 'variant',
                label: 'Reasoning variant',
                type: 'text',
                help: 'Follows the model.',
                placeholder: null,
                options: null,
                catalogue: { kind: 'model-variant', model_field: 'model' },
              },
              {
                key: 'smallModel',
                label: 'Utility model',
                type: 'text',
                help: null,
                placeholder: 'e.g. local/model',
                options: null,
                catalogue: { kind: 'model' },
              },
              {
                key: 'webSearch',
                label: 'Web search',
                type: 'select',
                help: null,
                placeholder: null,
                options: [
                  { value: '', label: 'Default' },
                  { value: 'true', label: 'On' },
                ],
                catalogue: null,
              },
            ],
          },
          cursor: { fields: [] },
        },
      })
    );
    expect(await fetchAdvancedConfigSchema(SERVER)).toEqual({
      opencode: [
        {
          key: 'variant',
          label: 'Reasoning variant',
          type: 'text',
          help: 'Follows the model.',
          catalogue: { kind: 'model-variant', modelField: 'model' },
        },
        {
          key: 'smallModel',
          label: 'Utility model',
          type: 'text',
          placeholder: 'e.g. local/model',
          catalogue: { kind: 'model' },
        },
        {
          key: 'webSearch',
          label: 'Web search',
          type: 'select',
          options: [
            { value: '', label: 'Default' },
            { value: 'true', label: 'On' },
          ],
        },
      ],
      cursor: [],
    });
    const [url] = fetchMock.mock.calls.at(-1) as unknown as [string];
    expect(url).toBe('https://switch.example.com/gateway/management/advanced-config');
  });

  it('refuses an advanced configuration schema it cannot read', async () => {
    fetchMock.mockImplementation(async () =>
      respond(200, { providers: { claude: { fields: [{ key: 'tools', type: 'grid' }] } } })
    );
    await expect(fetchAdvancedConfigSchema(SERVER)).rejects.toThrow();
  });

  it('says a server that does not serve the fields is older than them', async () => {
    fetchMock.mockImplementation(async () => respond(404, { detail: 'Not Found' }));
    const refusal = await fetchAdvancedConfigSchema(SERVER).catch((error: unknown) => error);
    expect(refusal).not.toBeInstanceOf(AgentManagementUnavailableError);
    expect((refusal as Error).message).toMatch(
      /does not serve the advanced configuration fields.*Update the server/
    );
  });
});

describe('fetchAvatarSettings', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(2 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('reports the server’s own answer', async () => {
    fetchMock.mockImplementation(async () => jsonResponse({ third_party_avatars_enabled: false }));
    const server = serverWithId('avatar-enabled-false');
    await expect(fetchAvatarSettings(server)).resolves.toEqual({
      thirdPartyAvatarsEnabled: false,
    });
  });

  it('reads a 404 as a server predating the setting, which always sent these URLs', async () => {
    fetchMock.mockImplementation(async () => errorResponse(404, '{"detail":"Not Found"}'));
    const server = serverWithId('avatar-404');
    await expect(fetchAvatarSettings(server)).resolves.toEqual({
      thirdPartyAvatarsEnabled: true,
    });
  });

  it('propagates any other failure rather than guessing an answer', async () => {
    fetchMock.mockImplementation(async () => errorResponse(500, '{"detail":"boom"}'));
    const server = serverWithId('avatar-500');
    await expect(fetchAvatarSettings(server)).rejects.toThrow();
  });

  it('answers a burst of callers with one request', async () => {
    fetchMock.mockImplementation(async () => jsonResponse({ third_party_avatars_enabled: true }));
    const server = serverWithId('avatar-cached');
    await fetchAvatarSettings(server);
    await fetchAvatarSettings(server);
    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it('asks again after a minute, so a server restarted with it off is heard', async () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    try {
      const server = serverWithId('avatar-expiry');
      fetchMock.mockImplementation(async () => jsonResponse({ third_party_avatars_enabled: true }));
      await expect(fetchAvatarSettings(server)).resolves.toEqual({
        thirdPartyAvatarsEnabled: true,
      });

      fetchMock.mockImplementation(async () =>
        jsonResponse({ third_party_avatars_enabled: false })
      );
      vi.setSystemTime(Date.now() + 61_000);
      await expect(fetchAvatarSettings(server)).resolves.toEqual({
        thirdPartyAvatarsEnabled: false,
      });
      expect(fetchMock).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('asks again after a failure, rather than caching it', async () => {
    const server = serverWithId('avatar-retry');
    fetchMock.mockImplementationOnce(async () => errorResponse(500, '{"detail":"boom"}'));
    await expect(fetchAvatarSettings(server)).rejects.toThrow();

    fetchMock.mockImplementation(async () => jsonResponse({ third_party_avatars_enabled: true }));
    await expect(fetchAvatarSettings(server)).resolves.toEqual({
      thirdPartyAvatarsEnabled: true,
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

describe('fetchAgentIconChoices', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(2 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('carries the server’s flag with the choices', async () => {
    fetchMock.mockImplementation(async () =>
      jsonResponse({ choices: [], third_party_avatars_enabled: false })
    );
    await expect(fetchAgentIconChoices(serverWithId('choices-off'), 'worker', 0)).resolves.toEqual({
      choices: [],
      thirdPartyAvatarsEnabled: false,
    });
  });

  it('reads a missing flag as a server predating the setting, which always generated them', async () => {
    fetchMock.mockImplementation(async () =>
      jsonResponse({ choices: ['https://example.com/a.png'] })
    );
    await expect(fetchAgentIconChoices(serverWithId('choices-old'), 'worker', 0)).resolves.toEqual({
      choices: ['https://example.com/a.png'],
      thirdPartyAvatarsEnabled: true,
    });
  });
});

describe('fetchTenants', () => {
  beforeEach(() => {
    getSessionCookie.mockResolvedValue('switch_session=fresh');
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('reads a workspace owner on a server from before the merge as an admin', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        jsonResponse([
          { id: 't1', slug: 'acme', name: 'Acme', role: 'owner' },
          { id: 't2', slug: 'beta', name: 'Beta', role: 'member' },
        ])
      )
    );

    const tenants = await fetchTenants(SERVER);

    expect(tenants.map((t) => t.role)).toEqual(['admin', 'member']);
  });
});

describe('updateCloudMachine', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(makeJwt(2 * 60 * 60));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  const version = {
    current: '0.3.0',
    target: '0.4.0',
    update_available: true,
    can_update: true,
    busy_agents: 0,
    update: {
      mode: 'now',
      state: 'waiting',
      started_at: '2026-12-15T10:00:00Z',
      wait_until: null,
      error: null,
    },
  };

  it('posts the choice and answers the version as it now stands', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ version, downgraded: true }));

    await expect(
      updateCloudMachine(SERVER, 'm 1', { mode: 'now', seen_busy: true })
    ).resolves.toEqual({ kind: 'started', version, downgraded: true });
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('https://switch.example.com/gateway/hosted-machines/m%201/update');
    expect(init.method).toBe('POST');
    expect(bodyOf(fetchMock.mock.calls[0])).toEqual({ mode: 'now', seen_busy: true });
  });

  it.each([
    [403, '{"detail":"Not yours.","code":"not_owner"}', 'not_owner'],
    [409, '{"detail":"Nothing to install.","code":"not_available"}', 'not_available'],
    [409, '{"detail":"Already updating.","code":"in_progress"}', 'in_progress'],
    [429, '{"detail":"Five today.","code":"limit"}', 'limit'],
    [429, '{"detail":"Twenty at once.","code":"busy"}', 'busy'],
    [409, '{"detail":"Something new."}', 'unknown'],
  ])('names a %i refusal rather than throwing it (%s)', async (status, body, refusal) => {
    fetchMock.mockResolvedValueOnce(errorResponse(status, body));

    await expect(
      updateCloudMachine(SERVER, 'm-1', { mode: 'when_idle', seen_busy: false })
    ).resolves.toEqual({ kind: 'refused', refusal });
  });

  it('throws any other failure', async () => {
    fetchMock.mockResolvedValueOnce(errorResponse(500, '{"detail":"boom"}'));

    await expect(
      updateCloudMachine(SERVER, 'm-1', { mode: 'now', seen_busy: false })
    ).rejects.toMatchObject({ status: 500 });
  });
});

describe('a cloud version from a newer server', () => {
  it('reads an update state it does not know as no update, and keeps the list', () => {
    const parsed = cloudVersionSchema.parse({
      current: '0.3.0',
      target: '0.4.0',
      update_available: true,
      can_update: true,
      busy_agents: 0,
      update: {
        mode: 'now',
        state: 'some_new_state',
        started_at: '2026-12-15T10:00:00Z',
        wait_until: null,
        error: null,
      },
    });
    expect(parsed.update).toBeNull();
    expect(parsed.current).toBe('0.3.0');
  });
});
