import { beforeEach, describe, expect, it, vi } from 'vitest';
import { HostUnreachableError } from '@shared/core/remote-hosts/reachability';

const managedServerHostBlocked = vi.hoisted(() => vi.fn((): unknown => null));
const addRoomAgents = vi.hoisted(() => vi.fn());
const trackEvent = vi.hoisted(() => vi.fn());
const createRoomOnServer = vi.hoisted(() => vi.fn());
const disconnectBridgeOnServer = vi.hoisted(() => vi.fn());
const bridgeInstallState = vi.hoisted(() => vi.fn());
const deleteRoom = vi.hoisted(() => vi.fn());
const fetchBridges = vi.hoisted(() => vi.fn());
const beginMessagingAppInstall = vi.hoisted(() => vi.fn());
const beginMessagingAppLink = vi.hoisted(() => vi.fn());
const fetchMessagingAppLink = vi.hoisted(() => vi.fn());
const cancelMessagingAppLink = vi.hoisted(() => vi.fn());
const checkSignalDaemon = vi.hoisted(() => vi.fn());
const fetchBridgeTeams = vi.hoisted(() => vi.fn());
const addBridgeTeam = vi.hoisted(() => vi.fn());
const removeBridgeTeam = vi.hoisted(() => vi.fn());
const updateBridgeOnServer = vi.hoisted(() => vi.fn());
const saveTeamsPackage = vi.hoisted(() => vi.fn());
const createRoomFromTemplate = vi.hoisted(() => vi.fn());
const runTemplateWithAgents = vi.hoisted(() => vi.fn());
const runTemplateDocument = vi.hoisted(() => vi.fn());
const recordTemplateRun = vi.hoisted(() => vi.fn());
const fetchRoomDetail = vi.hoisted(() => vi.fn());
const fetchManagedAgent = vi.hoisted(() => vi.fn());
const claimIdentityOnServer = vi.hoisted(() => vi.fn());
const cancelLinkRequestOnServer = vi.hoisted(() => vi.fn());
const fetchMyIdentities = vi.hoisted(() => vi.fn());
const fetchUnconfirmedLinks = vi.hoisted(() => vi.fn());
const requireLinkConfirmationOnServer = vi.hoisted(() => vi.fn());
const managedAgentLocator = vi.hoisted(() =>
  vi.fn(async () => (controllerId: string) => (controllerId === 'c1' ? 'local' : 'remote'))
);
const trackEventAt = vi.hoisted(() =>
  vi.fn((name: string, properties: unknown, _at: number, about?: unknown) =>
    about === undefined ? trackEvent(name, properties) : trackEvent(name, properties, about)
  )
);
const canSend = vi.hoisted(() => vi.fn(async () => true));
const getServer = vi.hoisted(() => vi.fn());
const getSessionCookie = vi.hoisted(() => vi.fn());
const requireWorkspace = vi.hoisted(() => vi.fn());
const listWorkspacesForServer = vi.hoisted(() => vi.fn(async () => [{ id: 'ws' }]));
const switchTenant = vi.hoisted(() => vi.fn());
const fetchConnectionAgents = vi.hoisted(() => vi.fn());
const fetchWorkspaceServices = vi.hoisted(() => vi.fn());
const setWorkspaceService = vi.hoisted(() => vi.fn());
const connectServiceWithKey = vi.hoisted(() => vi.fn());
const disconnectService = vi.hoisted(() => vi.fn());
const disconnectGitHub = vi.hoisted(() => vi.fn());
const serviceBrowserFlow = vi.hoisted(() => ({
  startServiceBrowserFlow: vi.fn(),
  getServiceBrowserFlow: vi.fn(),
  cancelServiceBrowserFlow: vi.fn(),
}));
const openExternal = vi.hoisted(() => vi.fn());
// Stubbed rather than reimplemented: what the tests below assert is that the
// kind reaches the event, not how a row is read as one.
const serverKindOf = vi.hoisted(() => vi.fn(() => 'remote_managed'));

// Stub the modules the controller imports that would otherwise pull electron /
// ssh / agent side effects at load.
vi.mock('@main/core/agents/agent-credentials-slot', () => ({ foreignCredentialsOwner: vi.fn() }));
vi.mock('@main/core/agents/agent-workdir-fs', () => ({ resolveWorkdirFsFor: vi.fn() }));
vi.mock('@main/core/agents/known-agent-type', () => ({ knownAgentTypeForProvider: vi.fn() }));
vi.mock('@main/core/agents/register-agent-identity', () => ({ registerAgentIdentity: vi.fn() }));
vi.mock('@main/core/agents/write-remote-switch-settings', () => ({
  writeRemoteSwitchSettings: vi.fn(),
}));
vi.mock('@main/core/agents/write-switch-settings', () => ({
  writeNeutralAgentSettingsFs: vi.fn(),
  writeSwitchSettings: vi.fn(),
}));
vi.mock('@main/core/fs/impl/ssh-fs', () => ({ SshFileSystem: vi.fn() }));
vi.mock('@main/core/locations/location-transport', () => ({ sshConnectionIdForHost: vi.fn() }));
vi.mock('@main/core/ssh/connect/connect-agent-ssh', () => ({ ensureSshConnected: vi.fn() }));
vi.mock('@main/core/telemetry/telemetry-service', () => ({
  trackEvent,
  trackEventAt,
  telemetryService: { canSend },
}));
// The provider registry is built at app startup, which a test does not run.
vi.mock('@main/core/telemetry/agent-type', () => ({ agentTypeOf: (id: string) => id }));
vi.mock('@main/core/agent-migration/managed-agent-location', () => ({ managedAgentLocator }));
vi.mock('@main/core/managed-switch-server/managed-server-status', () => ({
  isManagedServerRunning: vi.fn(() => true),
  managedServerHostBlocked,
}));
// Writes to the app's log file, which a test has no business creating.
vi.mock('@main/lib/logger', () => ({
  log: { debug: vi.fn(), info: vi.fn(), warn: vi.fn(), error: vi.fn() },
}));
// Reads this install's own agent rows, and through them the database client.
vi.mock('@main/core/app/service', () => ({ appService: { openExternal } }));
vi.mock('@main/core/switch-servers/service-browser-flow', () => serviceBrowserFlow);
vi.mock('@main/core/switch-servers/backfill-agent-icons', () => ({ backfillAgentIcons: vi.fn() }));
vi.mock('@main/core/switch-servers/bridge-home-url', () => ({ withResolvedHomeUrls: vi.fn() }));
vi.mock('@main/core/switch-servers/create-bridge', () => ({ createBridgeOnServer: vi.fn() }));
vi.mock('@main/core/switch-servers/create-room', () => ({ createRoomOnServer }));
vi.mock('@main/core/switch-servers/disconnect-bridge', () => ({
  disconnectBridgeOnServer,
  bridgeInstallState,
}));
vi.mock('@main/core/switch-servers/identities', () => ({
  cancelLinkRequestOnServer,
  claimIdentityOnServer,
  issueLinkCodeOnServer: vi.fn(),
  requireLinkConfirmationOnServer,
  searchDirectoryOnServer: vi.fn(),
}));
vi.mock('@main/core/switch-servers/teams-package', () => ({ saveTeamsPackage }));
vi.mock('@main/core/switch-servers/update-bridge', () => ({ updateBridgeOnServer }));
vi.mock('@main/core/switch-servers/gateway-client', () => ({
  addBridgeTeam,
  addRoomAgents,
  agentExistsOnServer: vi.fn(),
  beginMessagingAppInstall,
  beginMessagingAppLink,
  cancelMessagingAppLink,
  checkSignalDaemon,
  fetchMessagingAppLink,
  connectServiceWithKey,
  disconnectGitHub,
  disconnectService,
  createRoomFromTemplate,
  decodeJwtTenantId: vi.fn(() => null),
  deleteRoom,
  fetchAddressingPolicy: vi.fn(),
  fetchAgentDetail: vi.fn(),
  fetchAgentRooms: vi.fn(),
  fetchAgents: vi.fn(),
  fetchAllExternalUsers: vi.fn(),
  fetchBridges,
  fetchBridgeTeams,
  fetchBridgeTypes: vi.fn(),
  fetchConnectionAgents,
  fetchWorkspaceServices,
  fetchMyIdentities,
  fetchMyPendingIdentities: vi.fn(),
  fetchUnconfirmedLinks,
  fetchRoomAgentIds: vi.fn(),
  fetchManagedAgent,
  fetchRoomDetail,
  fetchRoomGroups: vi.fn(),
  fetchRoomRoles: vi.fn(),
  fetchRooms: vi.fn(),
  fetchTemplateSchema: vi.fn(),
  GatewayError: class GatewayError extends Error {},
  ownsOwnerAddressedAgent: vi.fn(),
  recordTemplateRun,
  releaseBridgeIdentity: vi.fn(),
  removeBridgeTeam,
  removeRoomAgent: vi.fn(),
  runTemplateDocument,
  runTemplateWithAgents,
  setWorkspaceService,
  switchTenant,
  updateAddressingPolicy: vi.fn(),
  updateAgentIcon: vi.fn(),
  updateRoom: vi.fn(),
}));
vi.mock('@main/core/switch-servers/servers-store', () => ({
  getServer,
  getSessionCookie,
  serverKindOf,
}));
vi.mock('./workspaces-store', () => ({
  getActiveWorkspaceId: vi.fn(),
  listWorkspaces: vi.fn(),
  listWorkspacesForServer,
  requireWorkspace,
  setActiveWorkspaceId: vi.fn(),
}));

const { workspacesController } = await import('./controller');
const { createBridgeOnServer } = await import('@main/core/switch-servers/create-bridge');
const { GatewayError } = await import('@main/core/switch-servers/gateway-client');
const { log } = await import('@main/lib/logger');

function server(overrides: Record<string, unknown>) {
  return {
    id: 'srv',
    name: 'S',
    url: 'http://localhost:8000',
    dashboardUrl: 'http://localhost:3300',
    managed: false,
    managementKind: null,
    sshHost: null,
    createdAt: '',
    updatedAt: '',
    ...overrides,
  };
}

/** The workspace every call below names, on the server the test set up. */
function workspace(tenantId: string | null = null) {
  return { id: 'ws', serverId: 'srv', name: 'S', tenantId, createdAt: '', updatedAt: '' };
}

describe('disconnecting a bridge', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    managedServerHostBlocked.mockReturnValue(null);
    getServer.mockResolvedValue(server({}));
    requireWorkspace.mockResolvedValue(workspace());
    fetchBridges.mockResolvedValue([{ id: 'b1', type: 'slack' }]);
  });

  it('reports a disconnection the gateway carried out', async () => {
    disconnectBridgeOnServer.mockResolvedValue({ kind: 'deleted', leftBehind: null });

    await workspacesController.deleteBridge({ workspaceId: 'ws', bridgeId: 'b1' });

    await vi.waitFor(() =>
      expect(trackEvent).toHaveBeenCalledWith(
        'bridge_disconnected',
        { bridge_platform: 'slack', outcome: 'success', server_kind: 'remote_managed' },
        { serverId: 'srv' }
      )
    );
  });

  it('reports a refusal as a failure rather than as a disconnection', async () => {
    // Admin-only, and the gateway hands back the refusal instead of throwing
    // it — so the await returns exactly as it does for a bridge that went.
    disconnectBridgeOnServer.mockResolvedValue({ kind: 'forbidden' });

    await workspacesController.deleteBridge({ workspaceId: 'ws', bridgeId: 'b1' });

    await vi.waitFor(() =>
      expect(trackEvent).toHaveBeenCalledWith(
        'bridge_disconnected',
        { bridge_platform: 'slack', outcome: 'failure', server_kind: 'remote_managed' },
        { serverId: 'srv' }
      )
    );
  });
});

describe('connecting a messaging app', () => {
  const createParams = {
    workspaceId: 'ws',
    bridgeType: 'slack',
    displayName: 'Slack',
    connectionConfig: {},
    setAsDefault: false,
    channelCreationEnabled: true,
  };

  beforeEach(() => {
    vi.clearAllMocks();
    managedServerHostBlocked.mockReturnValue(null);
    getServer.mockResolvedValue(server({}));
    requireWorkspace.mockResolvedValue(workspace());
    fetchBridges.mockResolvedValue([{ id: 'b-new', type: 'slack' }]);
  });

  it('reports tokens pasted in, by how it was connected', async () => {
    vi.mocked(createBridgeOnServer).mockResolvedValue({ kind: 'created' } as never);

    await workspacesController.createBridge(createParams as never);

    expect(trackEvent).toHaveBeenCalledWith(
      'bridge_connected',
      {
        bridge_platform: 'slack',
        method: 'credentials',
        outcome: 'success',
        failure_reason: 'none',
        server_kind: 'remote_managed',
      },
      { serverId: 'srv' }
    );
  });

  it('reports a connect its host was known to be down for', async () => {
    getServer.mockResolvedValue(server({ managed: true, managementKind: 'remote', sshHost: 'h' }));
    managedServerHostBlocked.mockReturnValue({
      sshHost: 'h',
      status: 'unreachable',
      lastError: 'no route to host',
      lastCheckedAt: null,
    });

    await expect(workspacesController.createBridge(createParams as never)).rejects.toBeInstanceOf(
      HostUnreachableError
    );

    expect(createBridgeOnServer).not.toHaveBeenCalled();
    expect(trackEvent).toHaveBeenCalledTimes(1);
    expect(trackEvent).toHaveBeenCalledWith(
      'bridge_connected',
      {
        bridge_platform: 'slack',
        method: 'credentials',
        outcome: 'failure',
        failure_reason: 'unreachable',
        server_kind: 'remote_managed',
      },
      { serverId: 'srv' }
    );
  });

  it('reports a connect the server failed once, not twice', async () => {
    vi.mocked(createBridgeOnServer).mockRejectedValue(new Error('boom'));

    await expect(workspacesController.createBridge(createParams as never)).rejects.toThrow('boom');

    expect(trackEvent).toHaveBeenCalledTimes(1);
    expect(trackEvent).toHaveBeenCalledWith(
      'bridge_connected',
      expect.objectContaining({ outcome: 'failure', failure_reason: 'error' }),
      { serverId: 'srv' }
    );
  });

  it('reports an app install that could not start', async () => {
    beginMessagingAppInstall.mockRejectedValue(new Error('refused'));

    await expect(
      workspacesController.beginMessagingAppInstall({ workspaceId: 'ws', platform: 'slack' })
    ).rejects.toThrow('refused');

    expect(trackEvent).toHaveBeenCalledWith(
      'bridge_connected',
      {
        bridge_platform: 'slack',
        method: 'app_install',
        outcome: 'failure',
        failure_reason: 'error',
        server_kind: 'remote_managed',
      },
      { serverId: 'srv' }
    );
  });

  it('reports nothing for an install that has only started', async () => {
    beginMessagingAppInstall.mockResolvedValue('https://slack.example/oauth');

    await workspacesController.beginMessagingAppInstall({ workspaceId: 'ws', platform: 'slack' });

    expect(trackEvent).not.toHaveBeenCalled();
  });

  it('reports an install once its connection shows up, once', async () => {
    await workspacesController.messagingAppInstalled({ workspaceId: 'ws', bridgeId: 'b-new' });
    await workspacesController.messagingAppInstalled({ workspaceId: 'ws', bridgeId: 'b-new' });

    expect(trackEvent).toHaveBeenCalledTimes(1);
    expect(trackEvent).toHaveBeenCalledWith(
      'bridge_connected',
      {
        bridge_platform: 'slack',
        method: 'app_install',
        outcome: 'success',
        failure_reason: 'none',
        server_kind: 'remote_managed',
      },
      { serverId: 'srv' }
    );
  });

  it('reports an install once when two calls for it overlap', async () => {
    let answer: (bridges: unknown[]) => void = () => {};
    fetchBridges.mockImplementationOnce(
      () =>
        new Promise((settle) => {
          answer = settle;
        })
    );

    const first = workspacesController.messagingAppInstalled({
      workspaceId: 'ws',
      bridgeId: 'b-overlap',
    });
    const second = workspacesController.messagingAppInstalled({
      workspaceId: 'ws',
      bridgeId: 'b-overlap',
    });
    await vi.waitFor(() => expect(fetchBridges).toHaveBeenCalled());
    answer([{ id: 'b-overlap', type: 'slack' }]);
    await Promise.all([first, second]);

    expect(fetchBridges).toHaveBeenCalledTimes(1);
    expect(trackEvent).toHaveBeenCalledTimes(1);
  });

  it('reports no install for a connection the server does not list', async () => {
    await workspacesController.messagingAppInstalled({ workspaceId: 'ws', bridgeId: 'b-made-up' });

    expect(trackEvent).not.toHaveBeenCalled();
  });
});

describe('linking a phone as a messaging app', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    managedServerHostBlocked.mockReturnValue(null);
    getServer.mockResolvedValue(server({}));
    requireWorkspace.mockResolvedValue(workspace());
  });

  const OWN = { daemonUrl: 'https://signal.example.com', daemonSecret: 'not-a-real-secret' };
  const OWN_TARGET = { kind: 'own-daemon', daemon: OWN } as const;

  it('starts a link on the workspace’s server, against its own daemon or the server’s', async () => {
    const started = { kind: 'started', link: { id: 'l-1', qrSvg: '<svg/>', secondsLeft: 90 } };
    beginMessagingAppLink.mockResolvedValue(started);

    await expect(
      workspacesController.beginMessagingAppLink({
        workspaceId: 'ws',
        platform: 'signal',
        target: { kind: 'official' },
      })
    ).resolves.toEqual(started);
    await workspacesController.beginMessagingAppLink({
      workspaceId: 'ws',
      platform: 'signal',
      target: OWN_TARGET,
    });

    expect(beginMessagingAppLink).toHaveBeenNthCalledWith(
      1,
      expect.objectContaining({ id: 'srv' }),
      'signal',
      { kind: 'official' }
    );
    expect(beginMessagingAppLink).toHaveBeenNthCalledWith(
      2,
      expect.objectContaining({ id: 'srv' }),
      'signal',
      OWN_TARGET
    );
    // Starting a link is not a connection yet: the phone has neither scanned nor confirmed.
    expect(trackEvent).not.toHaveBeenCalled();
  });

  it('reads and cancels a link by its id', async () => {
    fetchMessagingAppLink.mockResolvedValue({ id: 'l-1', status: 'waiting_for_scan' });

    await expect(
      workspacesController.readMessagingAppLink({
        workspaceId: 'ws',
        platform: 'signal',
        linkId: 'l-1',
      })
    ).resolves.toMatchObject({ status: 'waiting_for_scan' });
    await workspacesController.cancelMessagingAppLink({
      workspaceId: 'ws',
      platform: 'signal',
      linkId: 'l-1',
    });

    expect(fetchMessagingAppLink).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'srv' }),
      'signal',
      'l-1'
    );
    expect(cancelMessagingAppLink).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'srv' }),
      'signal',
      'l-1'
    );
  });

  it('checks a workspace’s own daemon without logging its secret', async () => {
    checkSignalDaemon.mockResolvedValue({ version: '0.14.11', accounts: [] });

    await expect(
      workspacesController.checkSignalDaemon({ workspaceId: 'ws', ...OWN })
    ).resolves.toEqual({ version: '0.14.11', accounts: [] });

    expect(checkSignalDaemon).toHaveBeenCalledWith(expect.objectContaining({ id: 'srv' }), OWN);
    const logged = JSON.stringify([
      vi.mocked(log.debug).mock.calls,
      vi.mocked(log.info).mock.calls,
      vi.mocked(log.warn).mock.calls,
      vi.mocked(log.error).mock.calls,
    ]);
    expect(logged).not.toContain(OWN.daemonSecret);
  });
});

describe('linking a messaging account', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    managedServerHostBlocked.mockReturnValue(null);
    getServer.mockResolvedValue(server({}));
    requireWorkspace.mockResolvedValue(workspace());
    fetchBridges.mockResolvedValue([{ id: 'b1', type: 'slack' }]);
  });

  const PARAMS = { workspaceId: 'ws', bridgeId: 'b1', externalUserId: 'U1', username: 'ada' };

  it('reports a link waiting for its code apart from one that took effect', async () => {
    // A pending link counts for nothing until the code is posted; filing it
    // under success would hide every link that is never confirmed.
    claimIdentityOnServer.mockResolvedValue({ kind: 'pending', pending: {}, code: null });

    await workspacesController.claimBridgeIdentity(PARAMS);

    await vi.waitFor(() =>
      expect(trackEvent).toHaveBeenCalledWith(
        'bridge_identity_claimed',
        { bridge_platform: 'slack', outcome: 'pending', server_kind: 'remote_managed' },
        { serverId: 'srv' }
      )
    );
  });

  it('reports a link that took effect at once as a success', async () => {
    claimIdentityOnServer.mockResolvedValue({ kind: 'claimed', identity: {} });

    await workspacesController.claimBridgeIdentity(PARAMS);

    await vi.waitFor(() =>
      expect(trackEvent).toHaveBeenCalledWith(
        'bridge_identity_claimed',
        { bridge_platform: 'slack', outcome: 'success', server_kind: 'remote_managed' },
        { serverId: 'srv' }
      )
    );
  });

  it('reports a claim the server refused by throwing as a failure', async () => {
    claimIdentityOnServer.mockRejectedValue(new Error('403 forbidden'));

    await expect(workspacesController.claimBridgeIdentity(PARAMS)).rejects.toThrow('403');

    await vi.waitFor(() =>
      expect(trackEvent).toHaveBeenCalledWith(
        'bridge_identity_claimed',
        { bridge_platform: 'slack', outcome: 'failure', server_kind: 'remote_managed' },
        { serverId: 'srv' }
      )
    );
  });

  it('cancels a waiting confirmation through the request-only route', async () => {
    // The full unlink would also drop a link made before confirming, which
    // works today; Cancel must only ever withdraw the code.
    cancelLinkRequestOnServer.mockResolvedValue({ kind: 'cancelled' });

    await expect(
      workspacesController.cancelIdentityLinkRequest({
        workspaceId: 'ws',
        bridgeId: 'b1',
        identityId: 'eu-1',
      })
    ).resolves.toEqual({ kind: 'cancelled' });

    expect(cancelLinkRequestOnServer).toHaveBeenCalledWith(expect.anything(), 'b1', 'eu-1');
  });

  describe('a confirmation the screen saw', () => {
    const CONFIRMED = { id: 'eu-1', bridgeId: 'b1', bridgeType: 'slack', verified: true };
    const REPORT = { workspaceId: 'ws', bridgeId: 'b1', identityId: 'eu-1', kind: 'pending' };

    it('is reported once the server agrees the link is confirmed', async () => {
      fetchMyIdentities.mockResolvedValue([CONFIRMED]);

      await workspacesController.reportIdentityConfirmed(REPORT);

      expect(trackEvent).toHaveBeenCalledWith(
        'bridge_identity_confirmed',
        { bridge_platform: 'slack', link_kind: 'new', server_kind: 'remote_managed' },
        { serverId: 'srv' }
      );
    });

    it('names a link made before confirming as existing', async () => {
      fetchMyIdentities.mockResolvedValue([CONFIRMED]);

      await workspacesController.reportIdentityConfirmed({ ...REPORT, kind: 'unverified' });

      expect(trackEvent).toHaveBeenCalledWith(
        'bridge_identity_confirmed',
        { bridge_platform: 'slack', link_kind: 'existing', server_kind: 'remote_managed' },
        { serverId: 'srv' }
      );
    });

    it('reports a kind it does not recognise as unknown rather than passing it on', async () => {
      fetchMyIdentities.mockResolvedValue([CONFIRMED]);

      await workspacesController.reportIdentityConfirmed({ ...REPORT, kind: 'whatever' });

      expect(trackEvent).toHaveBeenCalledWith(
        'bridge_identity_confirmed',
        { bridge_platform: 'slack', link_kind: 'unknown', server_kind: 'remote_managed' },
        { serverId: 'srv' }
      );
    });

    it('is not reported when the server does not list the link as confirmed', async () => {
      fetchMyIdentities.mockResolvedValue([{ ...CONFIRMED, verified: false }]);

      await workspacesController.reportIdentityConfirmed(REPORT);

      expect(trackEvent).not.toHaveBeenCalled();
    });

    it('asks the server nothing while sharing is off', async () => {
      canSend.mockResolvedValueOnce(false);

      await workspacesController.reportIdentityConfirmed(REPORT);

      expect(fetchMyIdentities).not.toHaveBeenCalled();
      expect(trackEvent).not.toHaveBeenCalled();
    });

    it('never fails, even when the server cannot be read', async () => {
      fetchMyIdentities.mockRejectedValue(new Error('unreachable'));

      await expect(workspacesController.reportIdentityConfirmed(REPORT)).resolves.toBeUndefined();
      expect(trackEvent).not.toHaveBeenCalled();
    });
  });

  it('lists one app’s older links from its server', async () => {
    const LINKS = [
      { id: 'eu-1', externalUserId: 'U1', externalUsername: 'ada', userId: 'u1', userName: 'Ada' },
    ];
    fetchUnconfirmedLinks.mockResolvedValue(LINKS);

    await expect(
      workspacesController.listUnconfirmedLinks({ workspaceId: 'ws', bridgeId: 'b1' })
    ).resolves.toEqual(LINKS);
    expect(fetchUnconfirmedLinks).toHaveBeenCalledWith(expect.anything(), 'b1');
  });

  it('requires confirming one app’s older links', async () => {
    requireLinkConfirmationOnServer.mockResolvedValue({ kind: 'required', moved: 2 });

    await expect(
      workspacesController.requireLinkConfirmation({
        workspaceId: 'ws',
        bridgeId: 'b1',
        links: [{ id: 'eu-1', userId: 'u-1' }],
      })
    ).resolves.toEqual({ kind: 'required', moved: 2 });
    expect(requireLinkConfirmationOnServer).toHaveBeenCalledWith(expect.anything(), 'b1', [
      { id: 'eu-1', userId: 'u-1' },
    ]);
  });

  it('reports a refused claim as a failure', async () => {
    claimIdentityOnServer.mockResolvedValue({ kind: 'bridge-unavailable', message: 'stopped' });

    await workspacesController.claimBridgeIdentity(PARAMS);

    await vi.waitFor(() =>
      expect(trackEvent).toHaveBeenCalledWith(
        'bridge_identity_claimed',
        { bridge_platform: 'slack', outcome: 'failure', server_kind: 'remote_managed' },
        { serverId: 'srv' }
      )
    );
  });
});

describe('counting a template run', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    managedServerHostBlocked.mockReturnValue(null);
    getServer.mockResolvedValue(server({}));
    requireWorkspace.mockResolvedValue(workspace());
  });

  const RUN = { workspaceId: 'ws', templateId: 'official:switch-expert' };

  it('reports the run to the server', async () => {
    recordTemplateRun.mockResolvedValue(true);

    await expect(workspacesController.recordTemplateRun(RUN)).resolves.toBeUndefined();
    expect(recordTemplateRun).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'srv' }),
      'official:switch-expert'
    );
    expect(log.warn).not.toHaveBeenCalled();
  });

  it('says so, without failing, when the server does not count runs', async () => {
    recordTemplateRun.mockResolvedValue(false);

    await expect(workspacesController.recordTemplateRun(RUN)).resolves.toBeUndefined();
    expect(log.warn).toHaveBeenCalledWith(
      expect.stringContaining('not counted'),
      expect.objectContaining({ errorCode: 'not_counted', templateId: 'official:switch-expert' })
    );
  });

  it('never fails the run it follows, even when the server cannot be reached', async () => {
    recordTemplateRun.mockRejectedValue(new Error('unreachable'));

    await expect(workspacesController.recordTemplateRun(RUN)).resolves.toBeUndefined();
    expect(log.warn).toHaveBeenCalledWith(
      'A template run was not counted',
      expect.objectContaining({ event: 'template_run_count', error: 'Error: unreachable' })
    );
  });
});

describe('deleting a room', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    managedServerHostBlocked.mockReturnValue(null);
    getServer.mockResolvedValue(server({}));
    requireWorkspace.mockResolvedValue(workspace());
  });

  it('keeps the platform channel unless asked', async () => {
    deleteRoom.mockResolvedValue(null);

    await expect(
      workspacesController.deleteRoom({ workspaceId: 'ws', roomId: 'r1' })
    ).resolves.toBeNull();

    expect(deleteRoom).toHaveBeenCalledWith(expect.objectContaining({ id: 'srv' }), 'r1', {
      retireChannel: false,
    });
  });

  it('passes on a request to retire the channel, and what became of it', async () => {
    deleteRoom.mockResolvedValue({ outcome: 'archived', reason: null });

    await expect(
      workspacesController.deleteRoom({ workspaceId: 'ws', roomId: 'r1', retireChannel: true })
    ).resolves.toEqual({ outcome: 'archived', reason: null });

    expect(deleteRoom).toHaveBeenCalledWith(expect.objectContaining({ id: 'srv' }), 'r1', {
      retireChannel: true,
    });
  });
});

describe('distributed Microsoft Teams team placement', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    managedServerHostBlocked.mockReturnValue(null);
    getServer.mockResolvedValue(server({}));
    requireWorkspace.mockResolvedValue(workspace());
  });

  it('reads whether a bridge is backed by a live install, scoped to the workspace’s server', async () => {
    bridgeInstallState.mockResolvedValue('installed');

    await expect(
      workspacesController.bridgeInstallState({ workspaceId: 'ws', bridgeId: 'b1' })
    ).resolves.toBe('installed');

    expect(bridgeInstallState).toHaveBeenCalledWith(expect.objectContaining({ id: 'srv' }), 'b1');
  });

  it('lists a bridge’s team placement', async () => {
    const result = {
      kind: 'listed' as const,
      teams: [],
      defaultTeamId: null,
      inCatalog: true,
      catalogProblem: null,
    };
    fetchBridgeTeams.mockResolvedValue(result);

    await expect(
      workspacesController.listBridgeTeams({ workspaceId: 'ws', bridgeId: 'b1' })
    ).resolves.toEqual(result);

    expect(fetchBridgeTeams).toHaveBeenCalledWith(expect.objectContaining({ id: 'srv' }), 'b1');
  });

  it('adds Switch to a team', async () => {
    addBridgeTeam.mockResolvedValue({ kind: 'added' });

    await expect(
      workspacesController.addBridgeTeam({ workspaceId: 'ws', bridgeId: 'b1', teamId: 't1' })
    ).resolves.toEqual({ kind: 'added' });

    expect(addBridgeTeam).toHaveBeenCalledWith(expect.objectContaining({ id: 'srv' }), 'b1', 't1');
  });

  it('removes Switch from a team', async () => {
    removeBridgeTeam.mockResolvedValue({ kind: 'removed' });

    await expect(
      workspacesController.removeBridgeTeam({ workspaceId: 'ws', bridgeId: 'b1', teamId: 't1' })
    ).resolves.toEqual({ kind: 'removed' });

    expect(removeBridgeTeam).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'srv' }),
      'b1',
      't1'
    );
  });

  it('chooses a default team by editing the bridge, turning channel creation on with it', async () => {
    const updated = { kind: 'updated' as const, bridge: { id: 'b1' } as never };
    updateBridgeOnServer.mockResolvedValue(updated);

    await expect(
      workspacesController.setDefaultTeamsTeam({ workspaceId: 'ws', bridgeId: 'b1', teamId: 't1' })
    ).resolves.toEqual(updated);

    expect(updateBridgeOnServer).toHaveBeenCalledWith(expect.objectContaining({ id: 'srv' }), {
      bridgeId: 'b1',
      channelCreationEnabled: true,
      connectionConfig: { team_id: 't1' },
    });
  });

  it('saves the Teams app package to disk under the chosen file name', async () => {
    saveTeamsPackage.mockResolvedValue('/tmp/switch-teams.zip');

    await expect(
      workspacesController.downloadTeamsPackage({
        workspaceId: 'ws',
        bridgeId: 'b1',
        defaultFileName: 'switch-teams.zip',
      })
    ).resolves.toBe('/tmp/switch-teams.zip');

    expect(saveTeamsPackage).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'srv' }),
      'b1',
      'switch-teams.zip'
    );
  });

  it('reports a cancelled save as null rather than a path', async () => {
    saveTeamsPackage.mockResolvedValue(null);

    await expect(
      workspacesController.downloadTeamsPackage({
        workspaceId: 'ws',
        bridgeId: 'b1',
        defaultFileName: 'switch-teams.zip',
      })
    ).resolves.toBeNull();
  });
});

describe('reporting what a template made', () => {
  const createdAgent = {
    slot: 'pm',
    agentId: 'a1',
    name: 'pm',
    machine: { id: 'c1', name: 'laptop' },
    listening: true,
  };

  beforeEach(() => {
    vi.clearAllMocks();
    canSend.mockResolvedValue(true);
    managedServerHostBlocked.mockReturnValue(null);
    getServer.mockResolvedValue(server({}));
    requireWorkspace.mockResolvedValue(workspace());
    fetchRoomDetail.mockImplementation(async (_server: unknown, roomId: string) => ({
      id: roomId,
      agentCount: roomId === 'r1' ? 2 : 0,
      bridgeType: roomId === 'r1' ? 'slack' : null,
      instructions: roomId === 'r1' ? 'Triage incoming bugs.' : null,
    }));
  });

  it('reports each room a template made, as the server holds it', async () => {
    createRoomFromTemplate.mockResolvedValue({
      kind: 'group',
      groupId: 'g1',
      groupName: 'G',
      rooms: [
        { roomId: 'r1', roomName: 'A', failedAttachments: [] },
        { roomId: 'r2', roomName: 'B', failedAttachments: [] },
      ],
      errors: [],
    });

    await workspacesController.createRoomFromTemplate('ws', 'version: 1', {}, 'Triage');

    await vi.waitFor(() => expect(trackEvent).toHaveBeenCalledTimes(2));
    expect(trackEvent).toHaveBeenCalledWith(
      'room_created',
      {
        server_kind: 'remote_managed',
        bridge_platform: 'slack',
        agent_count: 2,
        has_instructions: true,
        outcome: 'success',
        failure_reason: 'none',
        source: 'template',
      },
      { serverId: 'srv' }
    );
    expect(trackEvent).toHaveBeenCalledWith(
      'room_created',
      {
        server_kind: 'remote_managed',
        bridge_platform: 'unknown',
        agent_count: 0,
        has_instructions: false,
        outcome: 'success',
        failure_reason: 'none',
        source: 'template',
      },
      { serverId: 'srv' }
    );
  });

  it('reports the agents a run made from what the run declared, reading none back', async () => {
    runTemplateWithAgents.mockResolvedValue({
      kind: 'created',
      createdAgents: [createdAgent],
      room: null,
    });

    await workspacesController.runTemplateWithAgents('ws', {
      agents: [{ slot: 'pm', provider: 'codex' } as never],
      yamlText: null,
      inputs: {},
      templateName: 'T',
      entryPoint: 'template',
    });

    await vi.waitFor(() =>
      expect(trackEvent).toHaveBeenCalledWith(
        'agent_created',
        {
          agent_type: 'codex',
          location: 'local',
          outcome: 'success',
          failure_reason: 'none',
          entry_point: 'template',
          server_kind: 'remote_managed',
        },
        { serverId: 'srv' }
      )
    );
    expect(managedAgentLocator).toHaveBeenCalledWith('srv');
    expect(fetchManagedAgent).not.toHaveBeenCalled();
  });

  it('reads back the provider of an agent a document run chose', async () => {
    runTemplateDocument.mockResolvedValue({
      kind: 'created',
      createdAgents: [createdAgent],
      room: { kind: 'room', roomId: 'r1', roomName: 'A', failedAttachments: [] },
    });
    fetchManagedAgent.mockResolvedValue({ agentId: 'a1', provider: 'claude', controllerId: 'c1' });

    await workspacesController.runTemplateDocument('ws', {
      template: 'version: 2',
      inputs: {},
      filled: {},
      templateName: 'Buddy',
      templateId: null,
      entryPoint: 'onboarding',
    });

    await vi.waitFor(() => expect(trackEvent).toHaveBeenCalledTimes(2));
    expect(trackEvent).toHaveBeenCalledWith(
      'agent_created',
      {
        agent_type: 'claude',
        location: 'local',
        outcome: 'success',
        failure_reason: 'none',
        entry_point: 'onboarding',
        server_kind: 'remote_managed',
      },
      { serverId: 'srv' }
    );
    expect(trackEvent).toHaveBeenCalledWith(
      'room_created',
      expect.objectContaining({ source: 'template', agent_count: 2 }),
      { serverId: 'srv' }
    );
  });

  it('stamps what a run made with when the run finished, not when the reads came back', async () => {
    const now = vi.spyOn(Date, 'now').mockReturnValue(1_000);
    fetchRoomDetail.mockImplementation(async (_server: unknown, roomId: string) => {
      now.mockReturnValue(9_000);
      return { id: roomId, agentCount: 1, bridgeType: null, instructions: null };
    });
    createRoomFromTemplate.mockResolvedValue({
      kind: 'room',
      roomId: 'r1',
      roomName: 'A',
      failedAttachments: [],
    });

    await workspacesController.createRoomFromTemplate('ws', 'version: 1', {}, 'T');

    await vi.waitFor(() =>
      expect(trackEventAt).toHaveBeenCalledWith('room_created', expect.anything(), 1_000, {
        serverId: 'srv',
      })
    );
    now.mockRestore();
  });

  it('does not switch back to the run’s workspace to describe it', async () => {
    requireWorkspace.mockResolvedValue(workspace('tenant-a'));
    // As when the person has already moved on to another workspace.
    getSessionCookie.mockResolvedValue('cookie-for-another-workspace');
    createRoomFromTemplate.mockResolvedValue({
      kind: 'room',
      roomId: 'r1',
      roomName: 'A',
      failedAttachments: [],
    });

    await workspacesController.createRoomFromTemplate('ws', 'version: 1', {}, 'T');

    await vi.waitFor(() => expect(canSend).toHaveBeenCalled());
    await new Promise((resolve) => setTimeout(resolve, 0));
    // Once, for the run itself; never again for the report.
    expect(switchTenant).toHaveBeenCalledTimes(1);
    expect(fetchRoomDetail).not.toHaveBeenCalled();
    expect(trackEvent).not.toHaveBeenCalled();
  });

  it('asks the server nothing when nothing it read could be sent', async () => {
    canSend.mockResolvedValue(false);
    runTemplateDocument.mockResolvedValue({
      kind: 'created',
      createdAgents: [createdAgent],
      room: { kind: 'room', roomId: 'r1', roomName: 'A', failedAttachments: [] },
    });

    await workspacesController.runTemplateDocument('ws', {
      template: 'version: 2',
      inputs: {},
      filled: {},
      templateName: 'T',
      templateId: null,
      entryPoint: 'template',
    });

    await vi.waitFor(() => expect(canSend).toHaveBeenCalled());
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(fetchRoomDetail).not.toHaveBeenCalled();
    expect(fetchManagedAgent).not.toHaveBeenCalled();
    expect(trackEvent).not.toHaveBeenCalled();
  });

  it('keeps the entry point out of what is sent to the server', async () => {
    runTemplateWithAgents.mockResolvedValue({ kind: 'created', createdAgents: [], room: null });

    await workspacesController.runTemplateWithAgents('ws', {
      agents: [],
      yamlText: null,
      inputs: {},
      templateName: 'T',
      entryPoint: 'template',
    });

    expect(runTemplateWithAgents).toHaveBeenCalledWith(expect.anything(), {
      agents: [],
      yamlText: null,
      inputs: {},
      templateName: 'T',
    });
  });

  it('reports nothing for a run the server refused, which made nothing', async () => {
    runTemplateDocument.mockResolvedValue({
      kind: 'refused',
      code: 'agents_not_created',
      message: 'No.',
      problems: [],
      leftBehind: [],
    });

    await workspacesController.runTemplateDocument('ws', {
      template: 'version: 2',
      inputs: {},
      filled: {},
      templateName: 'T',
      templateId: null,
      entryPoint: 'template',
    });

    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(canSend).not.toHaveBeenCalled();
    expect(trackEvent).not.toHaveBeenCalled();
  });

  it('does not report a room it could not read back with its details guessed', async () => {
    createRoomFromTemplate.mockResolvedValue({
      kind: 'room',
      roomId: 'r1',
      roomName: 'A',
      failedAttachments: [],
    });
    fetchRoomDetail.mockRejectedValue(new Error('no route to host'));

    await workspacesController.createRoomFromTemplate('ws', 'version: 1', {}, 'T');

    await vi.waitFor(() => expect(fetchRoomDetail).toHaveBeenCalled());
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(trackEvent).not.toHaveBeenCalled();
  });
});

describe('adding agents to a room', () => {
  const params = {
    workspaceId: 'ws',
    roomId: 'r1',
    agentIds: ['a1', 'a2'],
    direction: 'agents_to_room' as const,
  };

  beforeEach(() => {
    vi.clearAllMocks();
    getServer.mockResolvedValue(server({}));
    requireWorkspace.mockResolvedValue(workspace());
    managedServerHostBlocked.mockReturnValue(null);
  });

  it('reports the agents it added', async () => {
    addRoomAgents.mockResolvedValue(undefined);

    await workspacesController.addRoomAgents(params);

    expect(trackEvent).toHaveBeenCalledExactlyOnceWith(
      'room_agents_added',
      {
        agent_count: 2,
        direction: 'agents_to_room',
        outcome: 'success',
        failure_reason: 'none',
        server_kind: 'remote_managed',
      },
      { serverId: 'srv' }
    );
  });

  it.each([
    ['a refusal from the server', { kind: 'http', status: 409 }, 'conflict'],
    ['a session the server turned down', { kind: 'unauthorized', status: 401 }, 'unauthenticated'],
    ['a request that never arrived', { kind: 'network' }, 'network'],
    ['a server that broke', { kind: 'http', status: 502 }, 'server_error'],
  ] as const)('reports %s as a failure, and still throws it', async (_label, fields, reason) => {
    // The double's constructor takes none of the real one's fields, so they are set here.
    const refusal = Object.assign(new GatewayError(fields.kind, 'refused'), fields);
    addRoomAgents.mockRejectedValue(refusal);

    await expect(workspacesController.addRoomAgents(params)).rejects.toBe(refusal);

    expect(trackEvent).toHaveBeenCalledExactlyOnceWith(
      'room_agents_added',
      {
        agent_count: 2,
        direction: 'agents_to_room',
        outcome: 'failure',
        failure_reason: reason,
        server_kind: 'remote_managed',
      },
      { serverId: 'srv' }
    );
  });

  it('reports a host known to be down without asking it', async () => {
    getServer.mockResolvedValue(server({ managed: true, managementKind: 'remote', sshHost: 'h' }));
    managedServerHostBlocked.mockReturnValue({
      sshHost: 'h',
      status: 'unreachable',
      lastError: 'no route to host',
      lastCheckedAt: null,
    });

    await expect(workspacesController.addRoomAgents(params)).rejects.toBeInstanceOf(
      HostUnreachableError
    );

    expect(addRoomAgents).not.toHaveBeenCalled();
    expect(trackEvent).toHaveBeenCalledWith(
      'room_agents_added',
      expect.objectContaining({
        outcome: 'failure',
        failure_reason: 'unreachable',
        server_kind: 'remote_managed',
      }),
      { serverId: 'srv' }
    );
  });
});

describe('an action a workspace whose host has gone down cannot take', () => {
  const blocked = {
    sshHost: 'h',
    status: 'unreachable',
    lastError: 'no route to host',
    lastCheckedAt: null,
  };

  beforeEach(() => {
    vi.clearAllMocks();
    getServer.mockResolvedValue(server({ managed: true, managementKind: 'remote', sshHost: 'h' }));
    requireWorkspace.mockResolvedValue(workspace());
    managedServerHostBlocked.mockReturnValue(blocked);
    // What the gateway does on a host that cannot be reached: the platform is
    // then unknowable rather than absent.
    fetchBridges.mockRejectedValue(new Error('no route to host'));
  });

  it('reports the room it refused to create', async () => {
    await expect(
      workspacesController.createRoom({
        workspaceId: 'ws',
        name: 'Room',
        description: '',
        bridgeId: 'b1',
        agentIds: ['a1'],
        channel: null,
        groupId: null,
        access: null,
      })
    ).rejects.toBeInstanceOf(HostUnreachableError);

    expect(createRoomOnServer).not.toHaveBeenCalled();
    await vi.waitFor(() =>
      expect(trackEvent).toHaveBeenCalledWith(
        'room_created',
        {
          server_kind: 'remote_managed',
          bridge_platform: 'unknown',
          agent_count: 1,
          has_instructions: false,
          outcome: 'failure',
          failure_reason: 'unreachable',
          source: 'dialog',
        },
        { serverId: 'srv' }
      )
    );
  });

  it('reports the room it refused to delete', async () => {
    await expect(
      workspacesController.deleteRoom({ workspaceId: 'ws', roomId: 'r1' })
    ).rejects.toBeInstanceOf(HostUnreachableError);

    expect(deleteRoom).not.toHaveBeenCalled();
    expect(trackEvent).toHaveBeenCalledWith(
      'room_deleted',
      { server_kind: 'remote_managed', outcome: 'failure' },
      { serverId: 'srv' }
    );
  });
});

/**
 * The seam's whole point: a call names a workspace, and the session it goes out
 * on must be selecting that workspace's tenant. A read that answered from the
 * previously selected tenant would succeed and look right.
 */
describe('selecting the workspace’s tenant before the call', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    managedServerHostBlocked.mockReturnValue(null);
    getServer.mockResolvedValue(server({}));
    fetchBridges.mockResolvedValue([]);
  });

  it('switches when the session is selecting another tenant', async () => {
    requireWorkspace.mockResolvedValue(workspace('tenant-b'));
    getSessionCookie.mockResolvedValue('cookie-for-tenant-a');

    await workspacesController.listBridges('ws');

    expect(switchTenant).toHaveBeenCalledWith(expect.objectContaining({ id: 'srv' }), 'tenant-b');
  });

  it('does not switch when the session already selects it', async () => {
    const { decodeJwtTenantId } = await import('@main/core/switch-servers/gateway-client');
    vi.mocked(decodeJwtTenantId).mockReturnValue('tenant-b');
    requireWorkspace.mockResolvedValue(workspace('tenant-b'));
    getSessionCookie.mockResolvedValue('cookie-for-tenant-b');

    await workspacesController.listBridges('ws');

    expect(switchTenant).not.toHaveBeenCalled();
  });

  it('asserts nothing for a workspace with no tenant, where its server has only the one', async () => {
    requireWorkspace.mockResolvedValue(workspace(null));

    await workspacesController.listBridges('ws');

    expect(switchTenant).not.toHaveBeenCalled();
    expect(getSessionCookie).not.toHaveBeenCalled();
  });

  it('reads and switches the services of the workspace named, not the active one', async () => {
    const { decodeJwtTenantId } = await import('@main/core/switch-servers/gateway-client');
    vi.mocked(decodeJwtTenantId).mockReturnValue('tenant-a');
    requireWorkspace.mockResolvedValue(workspace('tenant-b'));
    getSessionCookie.mockResolvedValue('cookie-for-tenant-a');
    // Each call is only answered once the session selects the named workspace.
    const selected = () => {
      expect(switchTenant).toHaveBeenCalledWith(expect.objectContaining({ id: 'srv' }), 'tenant-b');
      return Promise.resolve(null);
    };
    fetchConnectionAgents.mockImplementation(selected);
    fetchWorkspaceServices.mockImplementation(selected);
    setWorkspaceService.mockImplementation(selected);

    await workspacesController.getConnectionAgents({ workspaceId: 'ws', service: 'example' });
    await workspacesController.getWorkspaceServices('ws');
    await workspacesController.setWorkspaceService({
      workspaceId: 'ws',
      service: 'example',
      enabled: false,
    });

    expect(fetchConnectionAgents).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'srv' }),
      'example'
    );
    expect(fetchWorkspaceServices).toHaveBeenCalledWith(expect.objectContaining({ id: 'srv' }));
    expect(setWorkspaceService).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'srv' }),
      'example',
      false
    );
  });

  it('connects, signs in and disconnects in the workspace named, not the active one', async () => {
    const { decodeJwtTenantId } = await import('@main/core/switch-servers/gateway-client');
    vi.mocked(decodeJwtTenantId).mockReturnValue('tenant-a');
    requireWorkspace.mockResolvedValue(workspace('tenant-b'));
    getSessionCookie.mockResolvedValue('cookie-for-tenant-a');
    const selected = () => {
      expect(switchTenant).toHaveBeenCalledWith(expect.objectContaining({ id: 'srv' }), 'tenant-b');
      return Promise.resolve(null);
    };
    for (const call of [
      connectServiceWithKey,
      disconnectService,
      disconnectGitHub,
      ...Object.values(serviceBrowserFlow),
    ])
      call.mockImplementation(selected);
    const srv = expect.objectContaining({ id: 'srv' });
    const flow = { workspaceId: 'ws', service: 'example', flowId: 'flow-1' };

    await workspacesController.startServiceConnection({
      workspaceId: 'ws',
      service: 'example',
      choices: { site: 'eu.example.test' },
      level: 'read',
    });
    await workspacesController.getServiceFlow(flow);
    await workspacesController.cancelServiceConnection(flow);
    await workspacesController.connectServiceWithKey({
      workspaceId: 'ws',
      service: 'example',
      fields: { api_key: 'synthetic' },
    });
    await workspacesController.disconnectService({ workspaceId: 'ws', service: 'example' });
    await workspacesController.disconnectGitHub('ws');

    expect(serviceBrowserFlow.startServiceBrowserFlow).toHaveBeenCalledWith(
      srv,
      'example',
      { site: 'eu.example.test' },
      'read',
      expect.any(Function)
    );
    expect(serviceBrowserFlow.getServiceBrowserFlow).toHaveBeenCalledWith(srv, 'example', 'flow-1');
    expect(serviceBrowserFlow.cancelServiceBrowserFlow).toHaveBeenCalledWith(
      srv,
      'example',
      'flow-1'
    );
    expect(connectServiceWithKey).toHaveBeenCalledWith(srv, 'example', { api_key: 'synthetic' });
    expect(disconnectService).toHaveBeenCalledWith(srv, 'example');
    expect(disconnectGitHub).toHaveBeenCalledWith(srv);
  });

  it('refuses a workspace with no tenant where its server has several', async () => {
    requireWorkspace.mockResolvedValue(workspace(null));
    listWorkspacesForServer.mockResolvedValueOnce([{ id: 'ws' }, { id: 'ws-2' }]);

    await expect(workspacesController.listBridges('ws')).rejects.toThrow('has not been matched');
    expect(fetchBridges).not.toHaveBeenCalled();
  });
});

describe('creating a room from the New room dialog', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    canSend.mockResolvedValue(true);
    managedServerHostBlocked.mockReturnValue(null);
    getServer.mockResolvedValue(server({}));
    requireWorkspace.mockResolvedValue(workspace());
    fetchBridges.mockResolvedValue([]);
    createRoomOnServer.mockResolvedValue({ kind: 'created', room: { id: 'r1' } });
  });

  it('passes on the people to add, by their username on the app', async () => {
    await workspacesController.createRoom({
      workspaceId: 'ws',
      name: 'Room',
      description: '',
      bridgeId: 'b1',
      agentIds: [],
      userNames: ['bob'],
      channel: { kind: 'new', private: true },
      groupId: null,
      access: null,
    });

    expect(createRoomOnServer).toHaveBeenCalledWith(
      expect.anything(),
      expect.objectContaining({ userNames: ['bob'], channel: { kind: 'new', private: true } })
    );
  });
});
