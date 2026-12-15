import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type * as WorkspaceSession from '@main/core/workspaces/workspace-session';
import { HostUnreachableError } from '@shared/core/remote-hosts/reachability';
import { signInMovedToBrowserChannel } from '@shared/events/switchServerEvents';
import type * as ServerAddress from './server-address';

const fetchMe = vi.hoisted(() => vi.fn());
const probeGateway = vi.hoisted(() => vi.fn());
const resetMyTestAccount = vi.hoisted(() => vi.fn());
const deleteMyAccount = vi.hoisted(() => vi.fn());
const leaveOrganization = vi.hoisted(() => vi.fn());
const fetchLeavePreview = vi.hoisted(() => vi.fn());
const fetchMyOrganizations = vi.hoisted(() => vi.fn());
const MockGatewayError = vi.hoisted(
  () =>
    class GatewayError extends Error {
      constructor(
        readonly kind: string = 'http',
        message = '',
        readonly status?: number
      ) {
        super(message);
      }
    }
);
const getServer = vi.hoisted(() => vi.fn());
const isManagedServerRunning = vi.hoisted(() => vi.fn());
const managedServerHostBlocked = vi.hoisted(() => vi.fn((): unknown => null));
const managedServerStoppedPhase = vi.hoisted(() => vi.fn((): unknown => null));
const getSessionCookie = vi.hoisted(() => vi.fn());
const deleteSessionCookie = vi.hoisted(() => vi.fn());
const fetchAuthConfig = vi.hoisted(() => vi.fn());
const trackEvent = vi.hoisted(() => vi.fn());
const trackEventAt = vi.hoisted(() => vi.fn());
const addServer = vi.hoisted(() => vi.fn());
const findServerByUrl = vi.hoisted(() => vi.fn());
const findServerByWebAddress = vi.hoisted(() => vi.fn());
const assertServerAddress = vi.hoisted(() => vi.fn());
const openDashboardPage = vi.hoisted(() => vi.fn());
const stopForDeletedAccount = vi.hoisted(() => vi.fn());
const OWNED = { agents: new Set(['sw-scout']), unconfirmed: [], machine: 'yes' as const };
const ownedBySignedInAccount = vi.hoisted(() => vi.fn(async (_server: unknown) => OWNED));
const passwordLogin = vi.hoisted(() => vi.fn());
const oidcLogin = vi.hoisted(() => vi.fn());
const signup = vi.hoisted(() => vi.fn());
const reconcileServerWorkspaces = vi.hoisted(() => vi.fn());
const listWorkspacesForServer = vi.hoisted(() => vi.fn());
const createOrganization = vi.hoisted(() => vi.fn());
const createOrganizationWorkspace = vi.hoisted(() => vi.fn());
const fetchWorkspaceCreation = vi.hoisted(() => vi.fn());
const fetchConnectorAppManagement = vi.hoisted(() => vi.fn());
const requireWorkspaceForServer = vi.hoisted(() => vi.fn());
const getActiveWorkspaceId = vi.hoisted(() => vi.fn());
const fetchOnboardingSteps = vi.hoisted(() => vi.fn());
const fetchLicenseStep = vi.hoisted(() => vi.fn());
const fetchTeamSurveyStep = vi.hoisted(() => vi.fn());
const answerTeamSurvey = vi.hoisted(() => vi.fn());
const sessionScopes = vi.hoisted(() => [] as string[]);
const acceptInvitation = vi.hoisted(() => vi.fn());
// Stubbed rather than reimplemented: what the tests below assert is that the
// kind reaches the event, not how a row is read as one.
const serverKindOf = vi.hoisted(() => vi.fn(() => 'remote_managed'));
const updateServer = vi.hoisted(() => vi.fn());
const propagateServerApiUrl = vi.hoisted(() => vi.fn());
const followServerApiUrl = vi.hoisted(() => vi.fn());
const listCloudMachines = vi.hoisted(() => vi.fn());
const ensureCloudMachine = vi.hoisted(() => vi.fn());
const serverFlags = vi.hoisted(() => ({ hosted_agents: true }));
const { DuplicateServerUrlError, NotTheServerAddressError } = vi.hoisted(() => ({
  DuplicateServerUrlError: class extends Error {},
  NotTheServerAddressError: class extends Error {},
}));

// Stub the modules the controller imports that would otherwise pull electron /
// ssh / agent side effects at load.
vi.mock('@main/core/agents/agent-defaults', () => ({ suggestAgentDefaults: vi.fn() }));
vi.mock('@main/core/agents/propagate-server-api-url', () => ({ propagateServerApiUrl }));
vi.mock('@main/core/agents/write-remote-switch-settings', () => ({
  writeRemoteSwitchSettings: vi.fn(),
}));
vi.mock('@main/core/agents/write-switch-settings', () => ({ writeSwitchSettings: vi.fn() }));
vi.mock('@main/core/app/service', () => ({ appService: { openExternal: vi.fn() } }));
// Holds the embedded agent controllers, and through them electron and the secrets store.
vi.mock('@main/core/embedded-controller/embedded-controllers', () => ({
  embeddedControllerService: { forgetServer: vi.fn(), followServerApiUrl },
}));
vi.mock('@main/core/fs/impl/ssh-fs', () => ({ SshFileSystem: vi.fn() }));
vi.mock('@main/core/locations/location-transport', () => ({ sshConnectionIdForHost: vi.fn() }));
vi.mock('@main/core/ssh/connect/connect-agent-ssh', () => ({ ensureSshConnected: vi.fn() }));
vi.mock('@main/core/telemetry/telemetry-service', () => ({ trackEvent, trackEventAt }));
vi.mock('@main/core/telemetry/server-user-ids', () => ({
  keepServerUserId: vi.fn(async () => {}),
}));
vi.mock('./server-kind', () => ({ serverKindById: vi.fn(async () => 'external') }));
vi.mock('./server-deployment-kind', () => ({
  deploymentKindOf: vi.fn(() => null),
  recordServerDeploymentKind: vi.fn(),
}));
vi.mock('@main/core/managed-switch-server/managed-server-status', () => ({
  isManagedServerRunning,
  managedServerHostBlocked,
  managedServerStoppedPhase,
}));
vi.mock('./console-identity', () => ({ consoleIdentityHeaders: async () => ({}) }));
// Reads this install's own workspace rows, and through them the database client.
const serversWithoutMembership = vi.hoisted(() => new Set<string>());
vi.mock('@main/core/workspaces/reconcile-workspaces', () => ({
  reconcileServerWorkspaces,
  listServersWithoutMembership: () => [...serversWithoutMembership],
}));
const moveOffWorkspaceLeft = vi.hoisted(() => vi.fn());
vi.mock('@main/core/workspaces/workspaces-store', () => ({
  getActiveWorkspaceId,
  listWorkspacesForServer,
  moveOffWorkspaceLeft,
  requireWorkspaceForServer,
}));
// Writes to the app's log file, which a test has no business creating.
vi.mock('@main/lib/logger', () => ({
  log: { debug: vi.fn(), info: vi.fn(), warn: vi.fn(), error: vi.fn() },
}));
vi.mock('./auth', () => ({ oidcLogin, passwordLogin, signup }));
vi.mock('./authkit-view', () => ({ moveAuthKitView: vi.fn() }));
const recentAuthConfig = vi.hoisted(() => vi.fn());
vi.mock('./recent-auth-config', () => ({ rememberAuthConfig: vi.fn(), recentAuthConfig }));
const emitEvent = vi.hoisted(() => vi.fn());
vi.mock('@main/lib/events', () => ({ events: { emit: emitEvent } }));
// Reads this install's own agent rows, and through them the database client.
vi.mock('./backfill-agent-icons', () => ({ backfillAgentIcons: vi.fn() }));
// Reaches the encrypted secrets store, and through it the database client.
vi.mock('./managed-claude-credential', () => ({ deleteManagedClaudeCredential: vi.fn() }));
vi.mock('./dashboard-page', () => ({ openDashboardPage }));
vi.mock('./deleted-account-agents', () => ({
  ownedBySignedInAccount,
  stopForDeletedAccount,
}));
vi.mock('@main/core/feature-flags/feature-flags', () => ({
  featureFlagsService: { current: vi.fn(async () => ({ flags: serverFlags })) },
}));
vi.mock('@main/core/workspaces/workspace-session', async (importOriginal) => ({
  ...(await importOriginal<typeof WorkspaceSession>()),
  withServerWorkspaceSession: async (serverId: string, fn: (s: unknown) => unknown) =>
    fn({ id: serverId, name: 'S' }),
  withReachableServerWorkspaceSession: async (serverId: string, fn: (s: unknown) => unknown) =>
    fn({ id: serverId, name: 'S' }),
  withWorkspaceSession: async (workspaceId: string, fn: (s: unknown) => unknown) => {
    sessionScopes.push(workspaceId);
    return fn({ id: 'srv', name: 'S' });
  },
  withReachableWorkspaceSession: async (workspaceId: string, fn: (s: unknown) => unknown) => {
    sessionScopes.push(workspaceId);
    return fn({ id: 'srv', name: 'S' });
  },
  workspaceServer: async () => ({ id: 'srv', name: 'S' }),
}));
vi.mock('./gateway-client', () => ({
  fetchMe,
  listCloudMachines,
  ensureCloudMachine,
  agentExistsOnServer: vi.fn(),
  fetchAgentDetail: vi.fn(),
  fetchAgentRooms: vi.fn(),
  fetchAgents: vi.fn(),
  fetchAuthConfig,
  createOrganization,
  createOrganizationWorkspace,
  fetchWorkspaceCreation,
  fetchConnectorAppManagement,
  acceptInvitation,
  fetchRoomRoles: vi.fn(),
  fetchRooms: vi.fn(),
  registerKnownAgent: vi.fn(),
  probeGateway,
  resetMyTestAccount,
  deleteMyAccount,
  leaveOrganization,
  fetchLeavePreview,
  fetchMyOrganizations,
  fetchOnboardingSteps,
  fetchLicenseStep,
  fetchTeamSurveyStep,
  answerTeamSurvey,
  GatewayError: MockGatewayError,
}));
vi.mock('./server-address', async (importOriginal) => ({
  assertEncryptedOrConfirmed: (await importOriginal<typeof ServerAddress>())
    .assertEncryptedOrConfirmed,
  assertServerAddress,
  NotTheServerAddressError,
}));
vi.mock('./servers-store', () => ({
  getServer,
  addServer,
  DuplicateServerUrlError,
  findServerByUrl,
  findServerByWebAddress,
  deleteSessionCookie,
  getSessionCookie,
  listServers: vi.fn(),
  removeServer: vi.fn(),
  renameServer: vi.fn(),
  serverKindOf,
  setActiveServerId: vi.fn(),
  updateServer,
}));

const { switchServersController } = await import('./controller');
const { log } = await import('@main/lib/logger');

const USER = { id: 'u1', name: 'Dev', email: 'dev@example.com', role: 'admin' };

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

describe('getConnectionStatus', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('short-circuits to disconnected for a managed server that is not running, without probing', async () => {
    getServer.mockResolvedValue(server({ managed: true, managementKind: 'local' }));
    isManagedServerRunning.mockReturnValue(false);

    const status = await switchServersController.getConnectionStatus('srv');

    expect(status).toEqual({ serverId: 'srv', connected: false, user: null });
    expect(fetchMe).not.toHaveBeenCalled();
  });

  it('probes a managed server that is running', async () => {
    getServer.mockResolvedValue(server({ managed: true, managementKind: 'local' }));
    isManagedServerRunning.mockReturnValue(true);
    fetchMe.mockResolvedValue(USER);

    const status = await switchServersController.getConnectionStatus('srv');

    expect(status).toEqual({ serverId: 'srv', connected: true, user: USER });
    expect(fetchMe).toHaveBeenCalledOnce();
  });

  it('probes an external (non-managed) server regardless of the running check', async () => {
    getServer.mockResolvedValue(server({ managed: false }));
    fetchMe.mockResolvedValue(USER);

    const status = await switchServersController.getConnectionStatus('srv');

    expect(status).toEqual({ serverId: 'srv', connected: true, user: USER });
    expect(isManagedServerRunning).not.toHaveBeenCalled();
    expect(fetchMe).toHaveBeenCalledOnce();
  });

  it('reads a server the session was refused by as signed out, without asking again', async () => {
    getServer.mockResolvedValue(server({ managed: false }));
    fetchMe.mockRejectedValue(new MockGatewayError('unauthorized', 'expired', 401));

    const status = await switchServersController.getConnectionStatus('srv');

    expect(status).toEqual({ serverId: 'srv', connected: false, user: null });
    expect(probeGateway).not.toHaveBeenCalled();
  });

  it('asks a never-signed-in server whether it answers before calling it signed out', async () => {
    getServer.mockResolvedValue(server({ managed: false }));
    fetchMe.mockRejectedValue(new MockGatewayError('unauthorized', 'Not signed in'));
    probeGateway.mockResolvedValue(undefined);

    const status = await switchServersController.getConnectionStatus('srv');

    expect(status).toEqual({ serverId: 'srv', connected: false, user: null });
    expect(probeGateway).toHaveBeenCalledOnce();
  });

  it('fails the status read of a never-signed-in server that does not answer', async () => {
    getServer.mockResolvedValue(server({ managed: false }));
    fetchMe.mockRejectedValue(new MockGatewayError('unauthorized', 'Not signed in'));
    const unreachable = new MockGatewayError(
      'network',
      "Can't reach x: the address doesn't resolve."
    );
    probeGateway.mockRejectedValue(unreachable);

    await expect(switchServersController.getConnectionStatus('srv')).rejects.toBe(unreachable);
  });
});

describe('gateway calls on an unreachable host', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    managedServerHostBlocked.mockReturnValue(null);
  });

  it('refuses getAuthConfig instead of fetching a gateway that cannot answer', async () => {
    getServer.mockResolvedValue(server({ managed: true, managementKind: 'remote', sshHost: 'h' }));
    managedServerHostBlocked.mockReturnValue({ sshHost: 'h', status: 'unreachable' });

    await expect(switchServersController.getAuthConfig('srv')).rejects.toThrow();
    expect(fetchAuthConfig).not.toHaveBeenCalled();
  });

  it('fetches the auth config normally while the host is reachable', async () => {
    getServer.mockResolvedValue(server({ managed: true, managementKind: 'remote', sshHost: 'h' }));
    fetchAuthConfig.mockResolvedValue({ password: true });

    await expect(switchServersController.getAuthConfig('srv')).resolves.toEqual({ password: true });
    expect(fetchAuthConfig).toHaveBeenCalledOnce();
  });
});

describe('where a browser sign-in is done', () => {
  const CANCELLED = { success: false, error: { kind: 'cancelled', message: 'Cancelled.' } };
  const config = (fields: Record<string, unknown>) => ({
    deploymentKind: null,
    oidcBrowserHandoff: true,
    signInProvider: 'workos',
    ...fields,
  });

  beforeEach(() => {
    vi.clearAllMocks();
    getServer.mockResolvedValue(server({}));
    managedServerHostBlocked.mockReturnValue(null);
    oidcLogin.mockResolvedValue(CANCELLED);
    recentAuthConfig.mockReturnValue(null);
  });

  const VIEW = { x: 10, y: 20, width: 400, height: 580 };

  it.each([
    ['the browser, when the browser was asked for', config({}), null, 'browser'],
    [
      'the browser on a server signing in through another provider',
      config({ signInProvider: 'oidc' }),
      VIEW,
      'browser',
    ],
    [
      'the browser on a server predating the field',
      config({ signInProvider: null }),
      VIEW,
      'browser',
    ],
    [
      'the cookie-reading window on a server that cannot hand back',
      config({ oidcBrowserHandoff: false }),
      VIEW,
      'window',
    ],
  ])('signs in in %s', async (_case, authConfig, view, place) => {
    fetchAuthConfig.mockResolvedValue(authConfig);

    await expect(switchServersController.oidcLogin('srv', null, view)).resolves.toEqual(CANCELLED);

    expect(oidcLogin).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({ id: 'srv' }),
      null,
      place
    );
  });

  it('goes by the sign-in settings read a moment ago rather than reading them again', async () => {
    recentAuthConfig.mockReturnValueOnce(config({ oidcBrowserHandoff: false }));

    await switchServersController.oidcLogin('srv', null, VIEW);

    expect(recentAuthConfig).toHaveBeenCalledWith(server({}).url);
    expect(fetchAuthConfig).not.toHaveBeenCalled();
    expect(oidcLogin).toHaveBeenCalledExactlyOnceWith(expect.anything(), null, 'window');
  });

  it('shows AuthKit’s page where the app’s page asked, and says when it goes on in the browser', async () => {
    fetchAuthConfig.mockResolvedValue(config({}));

    await expect(switchServersController.oidcLogin('srv', null, VIEW)).resolves.toEqual(CANCELLED);

    const place = oidcLogin.mock.calls[0]![2];
    expect(place).toMatchObject({ authKitView: VIEW });
    place.movedToBrowser();
    expect(emitEvent).toHaveBeenCalledExactlyOnceWith(signInMovedToBrowserChannel, {
      serverId: 'srv',
    });
  });
});

describe('an action a server whose host has gone down cannot take', () => {
  const blocked = {
    sshHost: 'h',
    status: 'unreachable',
    lastError: 'no route to host',
    lastCheckedAt: null,
  };

  beforeEach(() => {
    vi.clearAllMocks();
    getServer.mockResolvedValue(server({ managed: true, managementKind: 'remote', sshHost: 'h' }));
    managedServerHostBlocked.mockReturnValue(blocked);
  });

  it('reports the sign-in that never left this machine', async () => {
    await expect(
      switchServersController.passwordLogin({
        serverId: 'srv',
        email: 'dev@example.com',
        password: 'hunter2',
      })
    ).rejects.toBeInstanceOf(HostUnreachableError);

    expect(passwordLogin).not.toHaveBeenCalled();
    expect(trackEvent).toHaveBeenCalledWith(
      'server_sign_in',
      {
        auth_method: 'password',
        server_kind: 'remote_managed',
        outcome: 'failure',
        failure_reason: 'unreachable',
      },
      {
        serverId: expect.any(String),
      }
    );
  });

  it('still reports a sign-in by its own reason while the host is up', async () => {
    managedServerHostBlocked.mockReturnValue(null);
    passwordLogin.mockResolvedValue({ success: false, error: { kind: 'invalid_credentials' } });

    await switchServersController.passwordLogin({
      serverId: 'srv',
      email: 'dev@example.com',
      password: 'hunter2',
    });

    expect(trackEvent).toHaveBeenCalledWith(
      'server_sign_in',
      {
        auth_method: 'password',
        server_kind: 'remote_managed',
        outcome: 'failure',
        failure_reason: 'invalid_credentials',
      },
      {
        serverId: expect.any(String),
      }
    );
  });

  it('reports a single sign-on whose sign-in settings could not be read', async () => {
    managedServerHostBlocked.mockReturnValue(null);
    fetchAuthConfig.mockRejectedValue(new Error('502 from the server'));

    await expect(switchServersController.oidcLogin('srv', null, null)).rejects.toThrow('502');

    expect(trackEvent).toHaveBeenCalledWith(
      'server_sign_in',
      {
        auth_method: 'oidc',
        server_kind: 'remote_managed',
        outcome: 'failure',
        failure_reason: 'failed',
      },
      {
        serverId: expect.any(String),
      }
    );
  });

  it('reports the sign-up that never left this machine', async () => {
    await expect(
      switchServersController.signup({
        serverId: 'srv',
        email: 'dev@example.com',
        password: 'hunter2',
      })
    ).rejects.toBeInstanceOf(HostUnreachableError);

    expect(signup).not.toHaveBeenCalled();
    expect(trackEvent).toHaveBeenCalledWith(
      'server_sign_in',
      {
        auth_method: 'signup',
        server_kind: 'remote_managed',
        outcome: 'failure',
        failure_reason: 'unreachable',
      },
      {
        serverId: expect.any(String),
      }
    );
  });

  it('reports a sign-up by its own reason while the host is up', async () => {
    managedServerHostBlocked.mockReturnValue(null);
    signup.mockResolvedValue({
      success: false,
      error: { kind: 'email_taken', message: 'That email is already registered.' },
    });

    await switchServersController.signup({
      serverId: 'srv',
      email: 'dev@example.com',
      password: 'hunter2',
    });

    expect(trackEvent).toHaveBeenCalledWith(
      'server_sign_in',
      {
        auth_method: 'signup',
        server_kind: 'remote_managed',
        outcome: 'failure',
        failure_reason: 'email_taken',
      },
      {
        serverId: expect.any(String),
      }
    );
  });

  it('reports a sign-up refused by the server’s hourly cap as rate limited', async () => {
    managedServerHostBlocked.mockReturnValue(null);
    signup.mockResolvedValue({
      success: false,
      error: {
        kind: 'rate_limited',
        message: 'Too many sign-ups on this server in the last hour. Try again later.',
      },
    });

    await switchServersController.signup({
      serverId: 'srv',
      email: 'dev@example.com',
      password: 'hunter2',
    });

    expect(trackEvent).toHaveBeenCalledWith(
      'server_sign_in',
      {
        auth_method: 'signup',
        server_kind: 'remote_managed',
        outcome: 'failure',
        failure_reason: 'rate_limited',
      },
      {
        serverId: expect.any(String),
      }
    );
  });

  it('reports a sign-up that worked', async () => {
    managedServerHostBlocked.mockReturnValue(null);
    signup.mockResolvedValue({
      success: true,
      data: { user: {}, machine: { status: 'starting', reason: null } },
    });

    await switchServersController.signup({
      serverId: 'srv',
      email: 'dev@example.com',
      password: 'hunter2',
    });

    expect(trackEvent).toHaveBeenCalledWith(
      'server_sign_in',
      {
        auth_method: 'signup',
        server_kind: 'remote_managed',
        outcome: 'success',
        failure_reason: 'none',
      },
      {
        serverId: expect.any(String),
      }
    );
  });
});

/**
 * Signing in is the first moment the gateway will say which workspaces the
 * account belongs to — before it, the server's only workspace is the
 * placeholder its registration created.
 */
describe('reading the account’s workspaces once it is signed in', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    getServer.mockResolvedValue(server({}));
    managedServerHostBlocked.mockReturnValue(null);
  });

  it('matches the workspaces after a sign-in that succeeded', async () => {
    passwordLogin.mockResolvedValue({ success: true, value: { id: 'u1' } });

    await switchServersController.passwordLogin({
      serverId: 'srv',
      email: 'dev@example.com',
      password: 'hunter2',
    });

    expect(reconcileServerWorkspaces).toHaveBeenCalledWith('srv');
  });

  it('does not after one that failed', async () => {
    passwordLogin.mockResolvedValue({ success: false, error: { kind: 'invalid_credentials' } });

    await switchServersController.passwordLogin({
      serverId: 'srv',
      email: 'dev@example.com',
      password: 'hunter2',
    });

    expect(reconcileServerWorkspaces).not.toHaveBeenCalled();
  });

  it('matches the workspaces after a sign-up, which leaves the account signed in', async () => {
    signup.mockResolvedValue({
      success: true,
      data: { user: { id: 'u1' }, machine: { status: 'starting', reason: null } },
    });

    await switchServersController.signup({
      serverId: 'srv',
      email: 'dev@example.com',
      password: 'hunter2',
    });

    expect(reconcileServerWorkspaces).toHaveBeenCalledWith('srv');
  });

  // The sign-in itself worked; reporting it as a failure would send the user
  // back to a form with nothing left to do.
  it('still reports the sign-in when the workspaces cannot be read', async () => {
    passwordLogin.mockResolvedValue({ success: true, value: { id: 'u1' } });
    reconcileServerWorkspaces.mockRejectedValue(new Error('gateway too old'));

    const result = await switchServersController.passwordLogin({
      serverId: 'srv',
      email: 'dev@example.com',
      password: 'hunter2',
    });

    expect(result.success).toBe(true);
  });
});

function workspaceRow(overrides: Record<string, unknown>) {
  return {
    id: 'ws',
    serverId: 'srv',
    name: 'W',
    tenantId: 'tenant-1',
    slug: 'w',
    role: 'member',
    createdAt: '',
    updatedAt: '',
    ...overrides,
  };
}

describe('resolveWorkspaces', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    // Reset rather than cleared: an earlier test leaves a rejection standing on
    // it, and `clearAllMocks` forgets the calls but keeps the behaviour.
    reconcileServerWorkspaces.mockReset().mockResolvedValue(undefined);
    getServer.mockResolvedValue(server({}));
    managedServerHostBlocked.mockReturnValue(null);
  });

  it('answers with the memberships the server confirmed', async () => {
    listWorkspacesForServer.mockResolvedValue([
      workspaceRow({ id: 'ws-1', tenantId: 't1' }),
      workspaceRow({ id: 'ws-2', tenantId: 't2' }),
    ]);

    const found = await switchServersController.resolveWorkspaces('srv');

    expect(reconcileServerWorkspaces).toHaveBeenCalledWith('srv');
    expect(found.map((w) => w.id)).toEqual(['ws-1', 'ws-2']);
  });

  // The placeholder a registration creates is not a membership, and offering it
  // would scope the window to a workspace the gateway has never heard of.
  it('leaves out the row that was never matched to a tenant', async () => {
    listWorkspacesForServer.mockResolvedValue([
      workspaceRow({ id: 'ws-1', tenantId: null, slug: null, role: null }),
    ]);

    await expect(switchServersController.resolveWorkspaces('srv')).resolves.toEqual([]);
  });

  /**
   * The row is kept locally so its agents are not silently detached, but every
   * call scoped to it is refused. Offering it puts the refusal after the click;
   * worse, left as the only answer it is the one the caller enters without
   * asking.
   */
  it('leaves out a membership the account has been removed from', async () => {
    listWorkspacesForServer.mockResolvedValue([
      workspaceRow({ id: 'ws-1', tenantId: 't1' }),
      workspaceRow({ id: 'ws-gone', tenantId: 't2', role: null }),
    ]);

    const found = await switchServersController.resolveWorkspaces('srv');

    expect(found.map((w) => w.id)).toEqual(['ws-1']);
  });

  // "You belong to nothing" and "nobody could be asked" are different answers,
  // and a caller that received the empty list for both would offer to create a
  // second workspace to someone who already has one.
  it('raises rather than answering empty when the server cannot be asked', async () => {
    reconcileServerWorkspaces.mockRejectedValue(new Error('gateway unreachable'));

    await expect(switchServersController.resolveWorkspaces('srv')).rejects.toThrow(
      'gateway unreachable'
    );
  });
});

describe('createWorkspace', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    reconcileServerWorkspaces.mockReset().mockResolvedValue(undefined);
    getServer.mockResolvedValue(server({}));
    managedServerHostBlocked.mockReturnValue(null);
  });

  it('returns the local row for the workspace the gateway minted', async () => {
    createOrganization.mockResolvedValue({ id: 't9', slug: 'acme', name: 'Acme', role: 'admin' });
    listWorkspacesForServer.mockResolvedValue([
      workspaceRow({ id: 'ws-1', tenantId: 't1' }),
      workspaceRow({ id: 'ws-9', tenantId: 't9', name: 'Acme', role: 'admin' }),
    ]);

    const created = await switchServersController.createWorkspace({
      serverId: 'srv',
      name: 'Acme',
    });

    expect(createOrganization).toHaveBeenCalledWith(expect.objectContaining({ id: 'srv' }), 'Acme');
    expect(created.id).toBe('ws-9');
  });

  /**
   * The reconcile is what records the workspace, name included — so one that
   * failed has recorded nothing. Answering anyway would hand back whichever row
   * happened to be there, under a name the user did not type, and report a
   * success the install has no trace of.
   */
  it('reports a workspace the server refused to create, with why, never its name', async () => {
    createOrganization.mockRejectedValue(
      new MockGatewayError('http', 'Switch gateway returned 409', 409)
    );

    await expect(
      switchServersController.createWorkspace({ serverId: 'srv', name: 'Acme' })
    ).rejects.toThrow();

    await vi.waitFor(() =>
      expect(trackEventAt).toHaveBeenCalledWith(
        'workspace_created',
        {
          kind: 'new_organization',
          server_kind: 'external',
          outcome: 'failure',
          failure_reason: 'conflict',
        },
        expect.any(Number),
        { serverId: 'srv' }
      )
    );
    expect(JSON.stringify(trackEventAt.mock.calls)).not.toContain('Acme');
  });

  it('raises when the reconcile that records the workspace fails', async () => {
    createOrganization.mockResolvedValue({ id: 't9', slug: 'acme', name: 'Acme', role: 'admin' });
    reconcileServerWorkspaces.mockRejectedValue(new Error('the gateway stopped answering'));

    await expect(
      switchServersController.createWorkspace({ serverId: 'srv', name: 'Acme' })
    ).rejects.toThrow('the gateway stopped answering');
    expect(listWorkspacesForServer).not.toHaveBeenCalled();
  });

  // The workspace exists on the server either way. Returning something else, or
  // nothing, would leave the app scoped to a workspace that is not the one just
  // made — so it says so instead.
  it('raises when the new workspace did not land locally', async () => {
    createOrganization.mockResolvedValue({ id: 't9', slug: 'acme', name: 'Acme', role: 'admin' });
    listWorkspacesForServer.mockResolvedValue([workspaceRow({ id: 'ws-1', tenantId: 't1' })]);

    await expect(
      switchServersController.createWorkspace({ serverId: 'srv', name: 'Acme' })
    ).rejects.toThrow('did not record it');
  });

  it('does not ask a server whose host is down to create anything', async () => {
    getServer.mockResolvedValue(server({ managed: true, managementKind: 'remote', sshHost: 'h' }));
    managedServerHostBlocked.mockReturnValue({ sshHost: 'h', status: 'unreachable' });

    await expect(
      switchServersController.createWorkspace({ serverId: 'srv', name: 'Acme' })
    ).rejects.toThrow();
    expect(createOrganization).not.toHaveBeenCalled();
  });
});

describe('onboardingState', () => {
  const LICENSE = { version: 'v2', text: 'Apache License', reason: 'first' };
  const SURVEY = {
    choices: { companySize: ['1-10'], role: ['Other'], useCases: ['Other'], heardFrom: [] },
  };

  beforeEach(() => {
    vi.clearAllMocks();
    sessionScopes.length = 0;
    getServer.mockResolvedValue(server({}));
    managedServerHostBlocked.mockReturnValue(null);
    getActiveWorkspaceId.mockResolvedValue(null);
    fetchLicenseStep.mockResolvedValue(LICENSE);
    fetchTeamSurveyStep.mockResolvedValue(SURVEY);
  });

  it('reads the team survey in the workspace the window is scoped to', async () => {
    fetchOnboardingSteps.mockResolvedValue({ license: true, teamSurvey: true });
    listWorkspacesForServer.mockResolvedValue([
      workspaceRow({ id: 'ws-1', tenantId: 't1' }),
      workspaceRow({ id: 'ws-2', tenantId: 't2' }),
    ]);
    getActiveWorkspaceId.mockResolvedValue('ws-2');

    await expect(switchServersController.onboardingState('srv')).resolves.toEqual({
      license: LICENSE,
      teamSurvey: SURVEY,
    });
    expect(sessionScopes).toEqual(['ws-2']);
  });

  it('reads it in one of the account’s workspaces when the window is scoped elsewhere', async () => {
    fetchOnboardingSteps.mockResolvedValue({ license: false, teamSurvey: true });
    listWorkspacesForServer.mockResolvedValue([
      workspaceRow({ id: 'ws-placeholder', tenantId: null }),
      workspaceRow({ id: 'ws-gone', tenantId: 't0', role: null }),
      workspaceRow({ id: 'ws-1', tenantId: 't1' }),
    ]);
    getActiveWorkspaceId.mockResolvedValue('ws-on-another-server');

    await expect(switchServersController.onboardingState('srv')).resolves.toEqual({
      license: null,
      teamSurvey: SURVEY,
    });
    expect(sessionScopes).toEqual(['ws-1']);
    expect(fetchLicenseStep).not.toHaveBeenCalled();
  });

  // The survey is asked only of someone who created an organization, which
  // puts them in its workspace; with none, the server would refuse the read.
  it('asks no team survey while the account is in no workspace', async () => {
    fetchOnboardingSteps.mockResolvedValue({ license: true, teamSurvey: true });
    listWorkspacesForServer.mockResolvedValue([workspaceRow({ id: 'ws-1', tenantId: null })]);

    await expect(switchServersController.onboardingState('srv')).resolves.toEqual({
      license: LICENSE,
      teamSurvey: null,
    });
    expect(fetchTeamSurveyStep).not.toHaveBeenCalled();
  });

  it('asks nothing a server does not onboard with', async () => {
    fetchOnboardingSteps.mockResolvedValue({ license: false, teamSurvey: false });

    await expect(switchServersController.onboardingState('srv')).resolves.toEqual({
      license: null,
      teamSurvey: null,
    });
    expect(listWorkspacesForServer).not.toHaveBeenCalled();
    expect(fetchLicenseStep).not.toHaveBeenCalled();
  });

  it('raises a step that could not be read rather than skipping it', async () => {
    fetchOnboardingSteps.mockResolvedValue({ license: true, teamSurvey: false });
    fetchLicenseStep.mockRejectedValue(new MockGatewayError('http', 'boom', 503));

    await expect(switchServersController.onboardingState('srv')).rejects.toThrow('boom');
  });

  it('sends the team answers in one of the account’s workspaces', async () => {
    listWorkspacesForServer.mockResolvedValue([workspaceRow({ id: 'ws-1', tenantId: 't1' })]);
    const answers = { companySize: '1-10', role: 'Other', useCases: ['Other'], heardFrom: null };

    await switchServersController.answerTeamSurvey({ serverId: 'srv', answers });

    expect(sessionScopes).toEqual(['ws-1']);
    expect(answerTeamSurvey).toHaveBeenCalledWith(expect.objectContaining({ id: 'srv' }), answers);
  });

  it('refuses to send team answers while the account is in no workspace', async () => {
    listWorkspacesForServer.mockResolvedValue([]);

    await expect(
      switchServersController.answerTeamSurvey({
        serverId: 'srv',
        answers: { companySize: '1-10', role: 'Other', useCases: ['Other'], heardFrom: null },
      })
    ).rejects.toThrow('in none on S yet');
    expect(answerTeamSurvey).not.toHaveBeenCalled();
  });
});

describe('addOrganizationWorkspace', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionScopes.length = 0;
    reconcileServerWorkspaces.mockReset().mockResolvedValue(undefined);
  });

  it('asks through the workspace named, and returns the local row for the new one', async () => {
    createOrganizationWorkspace.mockResolvedValue({
      id: 't9',
      slug: 'labs',
      name: 'Labs',
      role: 'admin',
      organizationId: 'o1',
      organizationRole: 'org_admin',
    });
    listWorkspacesForServer.mockResolvedValue([
      workspaceRow({ id: 'ws-1', tenantId: 't1' }),
      workspaceRow({ id: 'ws-9', tenantId: 't9', name: 'Labs', role: 'admin' }),
    ]);

    const created = await switchServersController.addOrganizationWorkspace({
      workspaceId: 'ws-1',
      name: 'Labs',
    });

    expect(sessionScopes).toEqual(['ws-1']);
    expect(createOrganizationWorkspace).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'srv' }),
      'Labs'
    );
    expect(reconcileServerWorkspaces).toHaveBeenCalledWith('srv');
    expect(created.id).toBe('ws-9');
  });
});

describe('workspaceCreation', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionScopes.length = 0;
  });

  it('answers for the workspace a call about the server is scoped to, and names it', async () => {
    requireWorkspaceForServer.mockResolvedValue(workspaceRow({ id: 'ws-2' }));
    fetchWorkspaceCreation.mockResolvedValue({
      canCreate: true,
      canAddWorkspace: false,
      oneWorkspacePerOrganization: true,
      organizations: true,
    });

    await expect(switchServersController.workspaceCreation('srv')).resolves.toEqual({
      canCreate: true,
      canAddWorkspace: false,
      oneWorkspacePerOrganization: true,
      organizations: true,
      workspaceId: 'ws-2',
    });
    expect(sessionScopes).toEqual(['ws-2']);
  });
});

describe('connectorAppManagement', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionScopes.length = 0;
  });

  it("answers in the session of the workspace named, and passes on the server's nulls", async () => {
    fetchConnectorAppManagement.mockResolvedValue({ canManage: false, inDashboard: true });
    await expect(switchServersController.connectorAppManagement('ws-2')).resolves.toEqual({
      canManage: false,
      inDashboard: true,
    });
    expect(sessionScopes).toEqual(['ws-2']);

    fetchConnectorAppManagement.mockResolvedValue({ canManage: null, inDashboard: null });
    await expect(switchServersController.connectorAppManagement('ws-2')).resolves.toEqual({
      canManage: null,
      inDashboard: null,
    });
  });
});

describe('acceptInvitation', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    reconcileServerWorkspaces.mockReset().mockResolvedValue(undefined);
    getServer.mockResolvedValue(server({}));
    managedServerHostBlocked.mockReturnValue(null);
  });

  it('returns the local row for the workspace the invitation joined', async () => {
    acceptInvitation.mockResolvedValue({ id: 't5', slug: 'cryo', name: 'Cryo', role: 'member' });
    listWorkspacesForServer.mockResolvedValue([
      workspaceRow({ id: 'ws-1', tenantId: 't1' }),
      workspaceRow({ id: 'ws-5', tenantId: 't5', name: 'Cryo', role: 'member' }),
    ]);

    const joined = await switchServersController.acceptInvitation({
      serverId: 'srv',
      token: 'tok',
    });

    expect(acceptInvitation).toHaveBeenCalledWith(expect.objectContaining({ id: 'srv' }), 'tok');
    expect(reconcileServerWorkspaces).toHaveBeenCalledWith('srv');
    expect(joined.id).toBe('ws-5');
  });

  it('raises when the joined workspace did not land locally', async () => {
    acceptInvitation.mockResolvedValue({ id: 't5', slug: 'cryo', name: 'Cryo', role: 'member' });
    listWorkspacesForServer.mockResolvedValue([workspaceRow({ id: 'ws-1', tenantId: 't1' })]);

    await expect(
      switchServersController.acceptInvitation({ serverId: 'srv', token: 'tok' })
    ).rejects.toThrow('did not record it');
  });

  it('passes a refusal through untouched', async () => {
    acceptInvitation.mockRejectedValue(new Error('This invitation has expired'));

    await expect(
      switchServersController.acceptInvitation({ serverId: 'srv', token: 'tok' })
    ).rejects.toThrow('This invitation has expired');
    expect(reconcileServerWorkspaces).not.toHaveBeenCalled();
  });
});

describe('editing a server', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    propagateServerApiUrl.mockResolvedValue([]);
  });

  it('moves this computer’s controller to a new address, after the agents', async () => {
    const order: string[] = [];
    propagateServerApiUrl.mockImplementation(async () => {
      order.push('agents');
      return [];
    });
    followServerApiUrl.mockImplementation(async () => {
      order.push('controller');
    });
    getServer.mockResolvedValue(server({ url: 'http://localhost:8000' }));
    updateServer.mockResolvedValue(server({ url: 'https://switch.example.com' }));

    const result = await switchServersController.updateServer({
      id: 'srv',
      name: 'S',
      url: 'https://switch.example.com',
      allowUnencrypted: false,
    });

    expect(result.propagation.urlChanged).toBe(true);
    expect(assertServerAddress).toHaveBeenCalledExactlyOnceWith('https://switch.example.com');
    expect(propagateServerApiUrl).toHaveBeenCalledWith('srv', 'https://switch.example.com');
    expect(followServerApiUrl).toHaveBeenCalledExactlyOnceWith('srv');
    expect(order).toEqual(['agents', 'controller']);
  });

  it('leaves the controller alone, and the address unchecked, when it did not change', async () => {
    getServer.mockResolvedValue(server({}));
    updateServer.mockResolvedValue(server({ name: 'Renamed' }));

    const result = await switchServersController.updateServer({
      id: 'srv',
      name: 'Renamed',
      url: 'http://localhost:8000/',
      allowUnencrypted: false,
    });

    expect(result.propagation).toEqual({ urlChanged: false, agents: [] });
    expect(assertServerAddress).not.toHaveBeenCalled();
    expect(followServerApiUrl).not.toHaveBeenCalled();
    expect(propagateServerApiUrl).not.toHaveBeenCalled();
  });

  it('saves nothing when the new address is an older server’s dashboard', async () => {
    getServer.mockResolvedValue(server({}));
    assertServerAddress.mockRejectedValueOnce(new Error('answered with a web page'));

    await expect(
      switchServersController.updateServer({
        id: 'srv',
        name: 'S',
        url: 'https://switch-gateway.example.com',
        allowUnencrypted: false,
      })
    ).rejects.toThrow('answered with a web page');
    expect(updateServer).not.toHaveBeenCalled();
    expect(propagateServerApiUrl).not.toHaveBeenCalled();
  });

  it('saves nothing when the new address is plain http to another machine and not confirmed', async () => {
    getServer.mockResolvedValue(server({ url: 'https://switch.example.com' }));

    await expect(
      switchServersController.updateServer({
        id: 'srv',
        name: 'S',
        url: 'http://switch.example.com',
        allowUnencrypted: false,
      })
    ).rejects.toThrow(/not encrypted/);
    expect(updateServer).not.toHaveBeenCalled();
    expect(assertServerAddress).not.toHaveBeenCalled();
  });
});

describe('adding a server by URL', () => {
  const params = { name: 'S', url: 'http://switch', allowUnencrypted: true };

  beforeEach(() => {
    vi.clearAllMocks();
    serverKindOf.mockReturnValue('external');
  });

  afterEach(() => {
    serverKindOf.mockReturnValue('remote_managed');
  });

  it('reports the add that worked, as the kind the new row is', async () => {
    const added = server({ id: 'new' });
    addServer.mockResolvedValue(added);
    // Switch Cloud's own address pasted in: the same server as its button adds.
    serverKindOf.mockReturnValue('cloud');

    await expect(switchServersController.addServer(params)).resolves.toBe(added);
    expect(serverKindOf).toHaveBeenCalledWith(added);
    expect(trackEvent).toHaveBeenCalledExactlyOnceWith(
      'server_added',
      {
        server_kind: 'cloud',
        outcome: 'success',
        failure_reason: 'none',
      },
      {
        serverId: expect.any(String),
      }
    );
  });

  it('refuses plain http to another machine unless the user confirmed it', async () => {
    await expect(
      switchServersController.addServer({ ...params, allowUnencrypted: false })
    ).rejects.toThrow(/not encrypted/);
    expect(addServer).not.toHaveBeenCalled();
  });

  it('adds plain http to this computer without asking', async () => {
    addServer.mockResolvedValue(server({ id: 'local' }));

    await switchServersController.addServer({
      name: 'S',
      url: 'http://127.0.0.1:8000',
      allowUnencrypted: false,
    });

    expect(addServer).toHaveBeenCalledWith({ name: 'S', url: 'http://127.0.0.1:8000' });
  });

  it('describes an address that failed to register by the address itself', async () => {
    addServer.mockRejectedValue(new Error('constraint failed'));

    await expect(switchServersController.addServer(params)).rejects.toThrow('constraint failed');
    expect(serverKindOf).toHaveBeenCalledWith({
      managed: false,
      managementKind: null,
      url: 'http://switch',
    });
  });

  it('checks the address before writing anything', async () => {
    addServer.mockResolvedValue(server({ id: 'new' }));

    await switchServersController.addServer(params);

    expect(assertServerAddress).toHaveBeenCalledExactlyOnceWith('http://switch');
    expect(assertServerAddress.mock.invocationCallOrder[0]).toBeLessThan(
      addServer.mock.invocationCallOrder[0]!
    );
  });

  it('adds nothing, and reports the failure, when the address is a dashboard’s', async () => {
    assertServerAddress.mockRejectedValueOnce(
      new NotTheServerAddressError('answered with a web page')
    );

    await expect(switchServersController.addServer(params)).rejects.toThrow(
      'answered with a web page'
    );
    expect(addServer).not.toHaveBeenCalled();
    expect(trackEvent).toHaveBeenCalledExactlyOnceWith('server_added', {
      server_kind: 'external',
      outcome: 'failure',
      failure_reason: 'not_the_server_address',
    });
  });

  it('reports an address another server already has as already added', async () => {
    addServer.mockRejectedValue(new DuplicateServerUrlError('already the address of S'));

    await expect(switchServersController.addServer(params)).rejects.toThrow('already');
    expect(trackEvent).toHaveBeenCalledExactlyOnceWith('server_added', {
      server_kind: 'external',
      outcome: 'failure',
      failure_reason: 'already_added',
    });
  });

  it('reports the failure when the row itself cannot be written', async () => {
    addServer.mockRejectedValue(new Error('constraint failed'));

    await expect(switchServersController.addServer(params)).rejects.toThrow('constraint failed');
    expect(trackEvent).toHaveBeenCalledTimes(1);
    expect(trackEvent).toHaveBeenCalledWith('server_added', {
      server_kind: 'external',
      outcome: 'failure',
      failure_reason: 'error',
    });
  });
});

describe('connecting to Switch Cloud', () => {
  const CLOUD = server({
    id: 'cloud',
    name: 'Switch Cloud',
    url: 'https://cloud.example.com',
  });

  beforeEach(() => {
    vi.unstubAllEnvs();
    vi.stubEnv('SWITCH_CLOUD_URL', 'https://cloud.example.com');
    vi.stubEnv('MAIN_VITE_SWITCH_CLOUD_URL', undefined);
    addServer.mockReset();
    findServerByUrl.mockReset();
    trackEvent.mockReset();
  });

  it('registers the Cloud once, on its one origin', async () => {
    findServerByUrl.mockResolvedValue(null);
    addServer.mockResolvedValue(CLOUD);

    await expect(switchServersController.connectToSwitchCloud()).resolves.toBe(CLOUD);

    expect(addServer).toHaveBeenCalledWith({
      name: 'Switch Cloud',
      url: 'https://cloud.example.com',
    });
    expect(assertServerAddress).not.toHaveBeenCalled();
    expect(trackEvent).toHaveBeenCalledWith(
      'server_added',
      {
        server_kind: 'cloud',
        outcome: 'success',
        failure_reason: 'none',
      },
      {
        serverId: expect.any(String),
      }
    );
  });

  it('hands back the row already registered rather than adding another', async () => {
    findServerByUrl.mockResolvedValue(CLOUD);

    await expect(switchServersController.connectToSwitchCloud()).resolves.toBe(CLOUD);

    expect(addServer).not.toHaveBeenCalled();
    expect(trackEvent).not.toHaveBeenCalled();
  });

  it('raises when no Cloud is named', async () => {
    vi.stubEnv('SWITCH_CLOUD_URL', undefined);

    await expect(switchServersController.connectToSwitchCloud()).rejects.toThrow(
      'Switch Cloud is not configured'
    );
    expect(addServer).not.toHaveBeenCalled();
  });
});

describe('finding the server an invite link is for', () => {
  const CLOUD = server({
    id: 'cloud',
    name: 'Switch Cloud',
    url: 'https://cloud.example.com',
  });
  const OWN = server({ id: 'own', url: 'https://switch.example.org' });

  beforeEach(() => {
    vi.unstubAllEnvs();
    vi.stubEnv('SWITCH_CLOUD_URL', 'https://cloud.example.com');
    vi.stubEnv('MAIN_VITE_SWITCH_CLOUD_URL', undefined);
    addServer.mockReset();
    findServerByUrl.mockReset();
    findServerByWebAddress.mockReset();
  });

  it('registers Switch Cloud when the link is for it', async () => {
    findServerByUrl.mockResolvedValue(null);
    addServer.mockResolvedValue(CLOUD);

    await expect(
      switchServersController.serverForInvite('https://cloud.example.com')
    ).resolves.toEqual({ kind: 'known', server: CLOUD, via: 'cloud' });
    expect(addServer).toHaveBeenCalledOnce();
  });

  it('hands back a server already registered here', async () => {
    findServerByWebAddress.mockResolvedValue(OWN);

    await expect(
      switchServersController.serverForInvite('https://switch.example.org')
    ).resolves.toEqual({ kind: 'known', server: OWN, via: 'external' });
    expect(addServer).not.toHaveBeenCalled();
  });

  it('looks the link up by the server’s address or the dashboard address it keeps', async () => {
    const split = server({
      id: 'split',
      url: 'https://switch-api.example.org',
      dashboardUrl: 'https://switch-gateway.example.org',
    });
    findServerByWebAddress.mockResolvedValue(split);

    await expect(
      switchServersController.serverForInvite('https://switch-gateway.example.org')
    ).resolves.toEqual({ kind: 'known', server: split, via: 'external' });
    expect(findServerByWebAddress).toHaveBeenCalledWith('https://switch-gateway.example.org');
  });

  it('says a server it has never heard of is unknown, and registers nothing', async () => {
    findServerByWebAddress.mockResolvedValue(null);

    await expect(
      switchServersController.serverForInvite('https://switch.example.org')
    ).resolves.toEqual({ kind: 'unknown', origin: 'https://switch.example.org' });
    expect(addServer).not.toHaveBeenCalled();
  });

  it('does not treat a link as the Cloud when this build names none', async () => {
    vi.stubEnv('SWITCH_CLOUD_URL', undefined);
    findServerByWebAddress.mockResolvedValue(null);

    await expect(
      switchServersController.serverForInvite('https://cloud.example.com')
    ).resolves.toEqual({ kind: 'unknown', origin: 'https://cloud.example.com' });
  });
});

describe('opening a dashboard page', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    managedServerHostBlocked.mockReturnValue(null);
  });

  it('opens the page in the browser for the server it names', async () => {
    const remote = server({ managed: false });
    getServer.mockResolvedValue(remote);

    await switchServersController.openGatewayPage({
      serverId: 'srv',
      url: 'http://localhost:3300/rooms/1',
    });

    expect(openDashboardPage).toHaveBeenCalledExactlyOnceWith(
      remote,
      'http://localhost:3300/rooms/1'
    );
  });

  it('opens nothing on a managed server whose host cannot be reached', async () => {
    getServer.mockResolvedValue(server({ managed: true, managementKind: 'remote', sshHost: 'h' }));
    managedServerHostBlocked.mockReturnValue({
      sshHost: 'h',
      status: 'unreachable',
      lastError: 'no route to host',
      lastCheckedAt: null,
    });

    await expect(
      switchServersController.openGatewayPage({ serverId: 'srv', url: 'http://localhost:3300/' })
    ).rejects.toBeInstanceOf(HostUnreachableError);
    expect(openDashboardPage).not.toHaveBeenCalled();
  });
});

describe('cloud machines', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    serverFlags['hosted_agents'] = true;
  });

  it('lists and claims them on a server that turns them on', async () => {
    listCloudMachines.mockResolvedValue([]);
    ensureCloudMachine.mockResolvedValue({ machine_id: 'm' });
    expect(await switchServersController.cloudMachines('srv')).toEqual([]);
    expect(await switchServersController.ensureCloudMachine('srv')).toEqual({ machine_id: 'm' });
  });

  it('answers that there are none, without asking, when the server turns them off', async () => {
    serverFlags['hosted_agents'] = false;
    expect(await switchServersController.cloudMachines('srv')).toBeNull();
    expect(listCloudMachines).not.toHaveBeenCalled();
  });

  it('refuses to claim one, without asking, while the account is in no workspace', async () => {
    serversWithoutMembership.add('srv-new');
    reconcileServerWorkspaces.mockResolvedValue(undefined);
    try {
      await expect(switchServersController.ensureCloudMachine('srv-new')).rejects.toMatchObject({
        name: 'CloudMachineNeedsWorkspaceError',
      });
      // Asked again first: the account may have joined one since.
      expect(reconcileServerWorkspaces).toHaveBeenCalledWith('srv-new');
      expect(ensureCloudMachine).not.toHaveBeenCalled();
      expect(trackEventAt).not.toHaveBeenCalled();
    } finally {
      serversWithoutMembership.delete('srv-new');
    }
  });

  it('claims one once asking again finds the workspace joined since the last reconcile', async () => {
    serversWithoutMembership.add('srv');
    reconcileServerWorkspaces.mockImplementation(async () => {
      serversWithoutMembership.delete('srv');
    });
    ensureCloudMachine.mockResolvedValue({ machine_id: 'm' });
    try {
      expect(await switchServersController.ensureCloudMachine('srv')).toEqual({
        machine_id: 'm',
      });
      expect(reconcileServerWorkspaces).toHaveBeenCalledWith('srv');
    } finally {
      serversWithoutMembership.delete('srv');
      reconcileServerWorkspaces.mockReset().mockResolvedValue(undefined);
    }
  });

  it('does not ask for the workspaces again while the account is known to be in one', async () => {
    ensureCloudMachine.mockResolvedValue({ machine_id: 'm' });
    await switchServersController.ensureCloudMachine('srv');
    expect(reconcileServerWorkspaces).not.toHaveBeenCalled();
  });

  it('refuses to claim one when the server turns them off', async () => {
    serverFlags['hosted_agents'] = false;
    await expect(switchServersController.ensureCloudMachine('srv')).rejects.toThrow(
      'does not have cloud machines turned on'
    );
    expect(ensureCloudMachine).not.toHaveBeenCalled();
  });
  it('reports a warm-up the server does not offer, as not offered', async () => {
    serverFlags['hosted_agents'] = false;
    // A server of its own: the warm-up just refused above is already reported.
    await expect(switchServersController.ensureCloudMachine('srv-off')).rejects.toThrow();

    await vi.waitFor(() =>
      expect(trackEventAt).toHaveBeenCalledWith(
        'cloud_machine_action',
        {
          action: 'warm',
          server_kind: 'external',
          outcome: 'failure',
          failure_reason: 'not_offered',
        },
        expect.any(Number),
        { serverId: 'srv-off' }
      )
    );
  });
});

describe('reporting cloud machine warm-ups', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    serverFlags['hosted_agents'] = true;
  });

  it('counts a wait that asks again and again as one warm-up until the outcome changes', async () => {
    ensureCloudMachine.mockResolvedValue({ machine_id: 'm' });
    for (let i = 0; i < 3; i++) await switchServersController.ensureCloudMachine('srv-warm');
    await vi.waitFor(() => expect(trackEventAt).toHaveBeenCalled());
    const warmed = () =>
      trackEventAt.mock.calls.filter(
        ([event, props]) => event === 'cloud_machine_action' && props.action === 'warm'
      );
    expect(warmed()).toHaveLength(1);

    ensureCloudMachine.mockRejectedValue(new Error('boom'));
    await expect(switchServersController.ensureCloudMachine('srv-warm')).rejects.toThrow();
    await vi.waitFor(() => expect(warmed()).toHaveLength(2));
    expect(warmed()[1][1]).toMatchObject({ outcome: 'failure' });
  });
});

describe('signing out', () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    managedServerHostBlocked.mockReturnValue(null);
    managedServerStoppedPhase.mockReturnValue(null);
    getServer.mockResolvedValue(server({ url: 'https://switch.example.com' }));
    getSessionCookie.mockResolvedValue('jwt-held');
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('ends the session on the server before forgetting it here', async () => {
    fetchMock.mockResolvedValue(new Response('{"ok":true}', { status: 200 }));

    await switchServersController.logout('srv');

    expect(fetchMock).toHaveBeenCalledWith(
      'https://switch.example.com/gateway/auth/logout',
      expect.objectContaining({
        method: 'POST',
        headers: expect.objectContaining({ Cookie: 'switch_auth=jwt-held' }),
      })
    );
    expect(deleteSessionCookie).toHaveBeenCalledWith('srv');
    expect(fetchMock.mock.invocationCallOrder[0]).toBeLessThan(
      deleteSessionCookie.mock.invocationCallOrder[0]!
    );
  });

  it('still forgets the session here when the server cannot be reached', async () => {
    fetchMock.mockRejectedValue(new TypeError('fetch failed'));

    await switchServersController.logout('srv');

    expect(deleteSessionCookie).toHaveBeenCalledWith('srv');
    expect(log.warn).toHaveBeenCalledWith(
      expect.stringMatching(/Could not reach the server/),
      expect.objectContaining({ serverId: 'srv' })
    );
  });

  it('calls nothing on the server without a session to end', async () => {
    getSessionCookie.mockResolvedValue(null);

    await switchServersController.logout('srv');

    expect(fetchMock).not.toHaveBeenCalled();
    expect(deleteSessionCookie).toHaveBeenCalledWith('srv');
  });

  it('reports the sign-out under the server while its person is still known, before forgetting it', async () => {
    // `deleteSessionCookie` is what forgets the id this server reported the
    // signed-in person under: a report made after it has run can never carry
    // that person again.
    fetchMock.mockResolvedValue(new Response('{"ok":true}', { status: 200 }));

    await switchServersController.logout('srv');

    expect(trackEvent).toHaveBeenCalledWith(
      'server_sign_out',
      { server_kind: 'remote_managed' },
      { serverId: 'srv' }
    );
    expect(trackEvent.mock.invocationCallOrder[0]).toBeLessThan(
      deleteSessionCookie.mock.invocationCallOrder[0]!
    );
  });
});

describe('resetTestAccount', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    managedServerHostBlocked.mockReturnValue(null);
    managedServerStoppedPhase.mockReturnValue(null);
    getServer.mockResolvedValue(server({ url: 'https://switch.example.com' }));
  });

  it('forgets the session here once the reset is finished, and stops its agents here', async () => {
    resetMyTestAccount.mockResolvedValue({ finished: true, waiting: null });
    await expect(
      switchServersController.resetTestAccount({ serverId: 'srv', email: 'ada@example.test' })
    ).resolves.toEqual({ finished: true, waiting: null });
    expect(deleteSessionCookie).toHaveBeenCalledWith('srv');
    expect(stopForDeletedAccount).toHaveBeenCalledWith('srv', OWNED);
    expect(ownedBySignedInAccount.mock.invocationCallOrder[0]).toBeLessThan(
      resetMyTestAccount.mock.invocationCallOrder[0]!
    );
  });

  it('keeps the session while the reset waits on a cloud machine', async () => {
    const waiting = { finished: false, waiting: 'Your cloud machine is being torn down.' };
    resetMyTestAccount.mockResolvedValue(waiting);
    await expect(
      switchServersController.resetTestAccount({ serverId: 'srv', email: 'ada@example.test' })
    ).resolves.toEqual(waiting);
    expect(deleteSessionCookie).not.toHaveBeenCalled();
    expect(stopForDeletedAccount).not.toHaveBeenCalled();
  });
});

describe('deleteAccount', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    managedServerHostBlocked.mockReturnValue(null);
    managedServerStoppedPhase.mockReturnValue(null);
    getServer.mockResolvedValue(server({ url: 'https://switch.example.com' }));
  });

  it('forgets the session, then stops what this computer ran for the account and says what', async () => {
    const stopped = {
      stopped: ['scout'],
      failed: [],
      unconfirmed: [],
      machine: true,
      machineLeftRunning: null,
    };
    stopForDeletedAccount.mockResolvedValue(stopped);
    deleteMyAccount.mockResolvedValue({ finished: true, waiting: null });

    await expect(
      switchServersController.deleteAccount({ serverId: 'srv', email: 'ada@example.test' })
    ).resolves.toEqual({ finished: true, stopped });

    expect(deleteMyAccount).toHaveBeenCalledOnce();
    expect(deleteSessionCookie).toHaveBeenCalledWith('srv');
    // Asked who owns which agent before the account, and its session, are gone.
    expect(ownedBySignedInAccount.mock.invocationCallOrder[0]).toBeLessThan(
      deleteMyAccount.mock.invocationCallOrder[0]!
    );
    expect(stopForDeletedAccount).toHaveBeenCalledWith('srv', OWNED);
  });

  it('stops nothing when the server refuses the deletion', async () => {
    deleteMyAccount.mockRejectedValue(new Error('You are the only admin of Acme.'));

    await expect(
      switchServersController.deleteAccount({ serverId: 'srv', email: 'ada@example.test' })
    ).rejects.toThrow('only admin');

    expect(deleteSessionCookie).not.toHaveBeenCalled();
    expect(stopForDeletedAccount).not.toHaveBeenCalled();
  });

  it('keeps the session and stops nothing while the cloud box is still being removed', async () => {
    deleteMyAccount.mockResolvedValue({ finished: false, waiting: 'Your cloud box is going.' });

    await expect(
      switchServersController.deleteAccount({ serverId: 'srv', email: 'ada@example.test' })
    ).resolves.toEqual({ finished: false, waiting: 'Your cloud box is going.' });

    expect(deleteSessionCookie).not.toHaveBeenCalled();
    expect(stopForDeletedAccount).not.toHaveBeenCalled();
  });
});

describe('leaving an organization', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    reconcileServerWorkspaces.mockReset().mockResolvedValue(undefined);
    getServer.mockResolvedValue(server({}));
    managedServerHostBlocked.mockReturnValue(null);
  });

  it('lists the account’s organizations and previews leaving one on the server asked', async () => {
    fetchMyOrganizations.mockResolvedValue({ kind: 'unsupported' });
    fetchLeavePreview.mockResolvedValue({ kind: 'unsupported' });

    await expect(switchServersController.listMyOrganizations('srv')).resolves.toEqual({
      kind: 'unsupported',
    });
    await expect(
      switchServersController.leavePreview({ serverId: 'srv', organizationId: 'o1' })
    ).resolves.toEqual({ kind: 'unsupported' });

    expect(fetchMyOrganizations).toHaveBeenCalledWith(expect.objectContaining({ id: 'srv' }));
    expect(fetchLeavePreview).toHaveBeenCalledWith(expect.objectContaining({ id: 'srv' }), 'o1');
  });

  it('passes the deletion confirmation on, then matches the server’s workspaces again', async () => {
    leaveOrganization.mockResolvedValue({ warning: null });

    await expect(
      switchServersController.leaveOrganization({
        serverId: 'srv',
        organizationId: 'o1',
        deleteOwned: true,
      })
    ).resolves.toEqual({ warning: null });

    expect(leaveOrganization).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'srv' }),
      'o1',
      true
    );
    expect(reconcileServerWorkspaces).toHaveBeenCalledWith('srv');
    expect(leaveOrganization.mock.invocationCallOrder[0]).toBeLessThan(
      reconcileServerWorkspaces.mock.invocationCallOrder[0]!
    );
    // Then off the workspace just left, once the rows say it was.
    expect(reconcileServerWorkspaces.mock.invocationCallOrder[0]).toBeLessThan(
      moveOffWorkspaceLeft.mock.invocationCallOrder[0]!
    );
  });

  // The leave itself went through; reporting it as failed would offer to
  // leave again an organization already left.
  it('still reports the leave when the workspaces cannot be read afterwards', async () => {
    leaveOrganization.mockResolvedValue({ warning: null });
    reconcileServerWorkspaces.mockRejectedValue(new Error('gateway unreachable'));

    await expect(
      switchServersController.leaveOrganization({
        serverId: 'srv',
        organizationId: 'o1',
        deleteOwned: false,
      })
    ).resolves.toEqual({ warning: null });
    expect(log.warn).toHaveBeenCalled();
  });

  it('changes nothing here when the server refuses', async () => {
    leaveOrganization.mockRejectedValue(new Error('Make someone else an Org Admin first.'));

    await expect(
      switchServersController.leaveOrganization({
        serverId: 'srv',
        organizationId: 'o1',
        deleteOwned: false,
      })
    ).rejects.toThrow('Org Admin');
    expect(reconcileServerWorkspaces).not.toHaveBeenCalled();
    expect(moveOffWorkspaceLeft).not.toHaveBeenCalled();
  });
});
