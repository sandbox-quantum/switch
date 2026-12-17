import type { CloudUpdateRequest } from '@switch-console/chat-ui/model/cloud-update';
import type { Result } from '@switch-console/shared';
import { z } from 'zod';
import { propagateServerApiUrl } from '@main/core/agents/propagate-server-api-url';
import { appService } from '@main/core/app/service';
import { resetChatStream } from '@main/core/chats/chat-streams';
import { embeddedControllerService } from '@main/core/embedded-controller/embedded-controllers';
import { featureFlagsService } from '@main/core/feature-flags/feature-flags';
import { isManagedServerRunning } from '@main/core/managed-switch-server/managed-server-status';
import type {
  TelemetryAuthMethod,
  TelemetryCloudMachineAction,
  TelemetryCloudMachineFailure,
  TelemetryEventMap,
  TelemetryServerAddFailure,
  TelemetrySignInFailure,
  TelemetryWorkspaceFailure,
} from '@main/core/telemetry/events';
import { keepServerUserId } from '@main/core/telemetry/server-user-ids';
import { trackEvent, trackEventAt } from '@main/core/telemetry/telemetry-service';
import {
  listServersWithoutMembership,
  reconcileServerWorkspaces,
} from '@main/core/workspaces/reconcile-workspaces';
import {
  withReachableServerWorkspaceSession,
  withReachableWorkspaceSession,
  withServerWorkspaceSession,
  withWorkspaceSession,
  workspaceServer,
} from '@main/core/workspaces/workspace-session';
import {
  getActiveWorkspaceId,
  listWorkspacesForServer,
  moveOffWorkspaceLeft,
  requireWorkspaceForServer,
} from '@main/core/workspaces/workspaces-store';
import { events } from '@main/lib/events';
import { log } from '@main/lib/logger';
import { cloudUpdateRequestSchema } from '@shared/core/cloud-agents/cloud-agents';
import { HostUnreachableError } from '@shared/core/remote-hosts/reachability';
import type {
  ConnectorAppManagement,
  SaveConnectorAppInput,
  SaveConnectorAppResult,
} from '@shared/core/switch-servers/connector-apps';
import type {
  LeaveOrganizationPreviewResult,
  LeftOrganization,
  MyOrganizations,
  OnboardingState,
  OrganizationsWithoutWorkspace,
  TeamSurveyAnswers,
} from '@shared/core/switch-servers/onboarding';
import type { ConnectLevel, ServicePaste } from '@shared/core/switch-servers/service-connection';
import {
  type InviteServer,
  SWITCH_CLOUD_NAME,
  type SwitchCloudEndpoint,
} from '@shared/core/switch-servers/switch-cloud';
import {
  normaliseServerUrl,
  type AddServerParams,
  type ApiKeyLifetime,
  type ClearTrustSettingsResult,
  type CreatedRegistrationKey,
  type FetchDecisionSettingsResult,
  type FetchDefaultRoutingResult,
  type FetchWorkspaceGuardrailsResult,
  type FetchTrustSettingsResult,
  type PasswordLoginParams,
  type RenameServerParams,
  type ServerConnectionStatus,
  type SignupParams,
  type SignupResult,
  type DeleteAccountProgress,
  type SwitchApiKey,
  type SignInViewBounds,
  type SwitchAuthConfig,
  type SwitchServer,
  type SwitchUser,
  type UpdateServerParams,
  type UpdateServerResult,
  type TestDecisionSettingsParams,
  type TestDecisionSettingsResult,
  type UpdateDecisionSettingsParams,
  type UpdateDecisionSettingsResult,
  type UpdateDefaultRoutingParams,
  type UpdateDefaultRoutingResult,
  type UpdateTrustSettingsParams,
  type UpdateTrustSettingsResult,
  type TestAccountResetProgress,
} from '@shared/core/switch-servers/switch-servers';
import type {
  EmailConfirmationRequested,
  JoinableWorkspaces,
  PendingInvitations,
} from '@shared/core/workspaces/invitations';
import { isWithdrawnWorkspace, type Workspace } from '@shared/core/workspaces/workspaces';
import { signInMovedToBrowserChannel } from '@shared/events/switchServerEvents';
import { createRPCController } from '@shared/lib/ipc/rpc';
import {
  cancelOidcLogin,
  type LoginError,
  oidcLogin,
  type OidcSignInPlace,
  passwordLogin,
  type SignupError,
  signup,
} from './auth';
import { moveAuthKitView } from './authkit-view';
import { openDashboardPage } from './dashboard-page';
import {
  fetchDecisionSettingsFromServer,
  fetchDefaultRoutingFromServer,
  testDecisionSettingsOnServer,
  updateDecisionSettingsOnServer,
  updateDefaultRoutingOnServer,
} from './decision-settings';
import { ownedBySignedInAccount, stopForDeletedAccount } from './deleted-account-agents';
import {
  getConnectionCatalog,
  getGitHubConnection,
  fetchAgentIconChoices,
  fetchAvatarSettings,
  cloudMachineLifecycle,
  updateCloudMachine,
  ensureCloudMachine,
  listCloudMachines,
  wakeCloudMachine,
  disconnectGitHub,
  connectServiceWithKey,
  connectServiceWithPaste,
  disconnectService,
  acceptInvitation,
  acceptPendingInvitation,
  joinWorkspaceByDomain,
  createOrganization,
  createOrganizationWorkspace,
  fetchAuthConfig,
  changeMyPassword,
  createRegistrationKey,
  deleteApiKey,
  deleteMyAccount,
  resetMyTestAccount,
  fetchMyApiKeys,
  revealApiKey,
  updateMyName,
  fetchMe,
  probeGateway,
  fetchJoinableWorkspaces,
  requestEmailConfirmation,
  fetchPendingInvitations,
  GatewayError,
  type RemoteTenant,
  checkConnectorApp,
  fetchConnectorAppManagement,
  fetchConnectorAppImpact,
  fetchConnectorApps,
  importConnectorApp,
  removeConnectorApp,
  saveConnectorApp,
  startGitHubAppManifest,
  convertGitHubAppManifest,
  fetchWorkspaceCreation,
  type WorkspaceCreation,
  acceptLicense,
  answerTeamSurvey,
  fetchFreeBetaSeen,
  markFreeBetaSeen,
  fetchLicenseStep,
  fetchOnboardingSteps,
  fetchTeamSurveyStep,
  fetchLeavePreview,
  fetchMyOrganizations,
  fetchOrganizationsWithoutWorkspace,
  leaveOrganization,
} from './gateway-client';
import { runManifestFlow } from './github-app-manifest-flow';
import {
  startGitHubBrowserFlow,
  getGitHubBrowserFlow,
  cancelGitHubBrowserFlow,
} from './github-browser-flow';
import { deleteManagedClaudeCredential } from './managed-claude-credential';
import { recentAuthConfig, rememberAuthConfig } from './recent-auth-config';
import { hostUnreachable, requireReachableServer, requireServer } from './require-server';
import {
  assertEncryptedOrConfirmed,
  assertServerAddress,
  NotTheServerAddressError,
} from './server-address';
import { recordServerDeploymentKind } from './server-deployment-kind';
import { serverKindById } from './server-kind';
import { signOutOnServer } from './server-sign-out';
import {
  addServer,
  DuplicateServerUrlError,
  deleteSessionCookie,
  findServerByUrl,
  findServerByWebAddress,
  getServer,
  listServers,
  removeServer,
  renameServer,
  serverKindOf,
  setActiveServerId,
  updateServer,
} from './servers-store';
import {
  cancelServiceBrowserFlow,
  getServiceBrowserFlow,
  startServiceBrowserFlow,
} from './service-browser-flow';
import { requireSwitchCloudEndpoint, switchCloudEndpoint } from './switch-cloud';
import {
  clearTrustSettingsOnServer,
  fetchTrustSettingsFromServer,
  fetchWorkspaceGuardrailsFromServer,
  updateTrustSettingsOnServer,
} from './trust-settings';

/** A sign-in's own error union, as a reportable code. Never its message. */
const SIGN_IN_FAILURE: Record<LoginError['kind'], TelemetrySignInFailure> = {
  invalid_credentials: 'invalid_credentials',
  paused: 'rate_limited',
  unreachable: 'unreachable',
  cancelled: 'cancelled',
  failed: 'failed',
};

/**
 * Where a browser sign-in to `server` is done: in Console's own window on a
 * server that cannot hand one back to this computer; WorkOS AuthKit's page on
 * the app's own sign-in page, at `view`, when that was asked for and the
 * server signs in through AuthKit; the system browser otherwise. A server that
 * stopped signing in through AuthKit since the screen asked gets the browser,
 * and the log says so.
 */
function oidcSignInPlace(
  server: SwitchServer,
  config: SwitchAuthConfig,
  view: SignInViewBounds | null
): OidcSignInPlace {
  if (!config.oidcBrowserHandoff) return 'window';
  if (view === null) return 'browser';
  if (config.signInProvider === 'workos')
    return {
      authKitView: view,
      movedToBrowser: () => events.emit(signInMovedToBrowserChannel, { serverId: server.id }),
    };
  log.warn('switch-servers: the server no longer signs in through AuthKit; using the browser', {
    server: server.id,
    signInProvider: config.signInProvider,
  });
  return 'browser';
}

function signInFailureReason(result: Result<unknown, LoginError>): TelemetrySignInFailure {
  return result.success ? 'none' : SIGN_IN_FAILURE[result.error.kind];
}

const SIGNUP_FAILURE: Record<SignupError['kind'], TelemetrySignInFailure> = {
  disabled: 'disabled',
  email_taken: 'email_taken',
  invalid: 'invalid',
  rate_limited: 'rate_limited',
  failed: 'failed',
};

function signupFailureReason(result: Result<unknown, SignupError>): TelemetrySignInFailure {
  return result.success ? 'none' : SIGNUP_FAILURE[result.error.kind];
}

/**
 * Match the server's workspaces to the memberships the account turns out to
 * have. Signing in is the first moment the gateway will answer that, and the
 * renderer reloads its workspace list straight afterwards — so it is awaited,
 * to be there when it does.
 *
 * Logged rather than raised: the sign-in itself succeeded, and reporting it as
 * a failure would send the user back to a form that has nothing left to do.
 */
async function adoptWorkspaces(server: SwitchServer): Promise<void> {
  try {
    await reconcileServerWorkspaces(server.id);
  } catch (error) {
    log.warn('workspaces: signed in, but could not read the account’s workspaces', {
      server: server.id,
      error: String(error),
    });
  }
}

/**
 * Match the server's workspaces again after the account left an organization,
 * so the rows it no longer holds read as left and the window moves off them.
 * Logged rather than raised: the leave itself succeeded, and reporting it as a
 * failure would offer to leave again an organization already left. The next
 * reconcile, at sign-in or launch, catches up.
 */
async function followMembershipChange(server: SwitchServer): Promise<void> {
  try {
    await reconcileServerWorkspaces(server.id);
    await moveOffWorkspaceLeft();
  } catch (error) {
    log.warn('workspaces: left an organization, but could not read the account’s workspaces', {
      server: server.id,
      error: String(error),
    });
  }
}

/**
 * The local row for a membership a server has just given the account, by
 * creating a workspace or adding it to one; `recorded` names which, for the
 * error raised when no row turns up.
 *
 * Reconciled rather than inserted here: which local row a membership belongs
 * to is decided in one place.
 */
async function recordMembership(
  server: SwitchServer,
  tenant: RemoteTenant,
  recorded: string
): Promise<Workspace> {
  await reconcileServerWorkspaces(server.id);
  const workspaces = await listWorkspacesForServer(server.id);
  const found = workspaces.find((workspace) => workspace.tenantId === tenant.id);
  if (!found) throw new Error(`${server.name} ${recorded}, but this install did not record it.`);
  return found;
}

/**
 * A workspace of the signed-in account's on `serverId`, to read the person
 * through on a route that binds one: the one the window is scoped to where it
 * is among them, or else the first. Null while the account is in none.
 */
async function memberWorkspace(serverId: string): Promise<Workspace | null> {
  const workspaces = (await listWorkspacesForServer(serverId)).filter(
    (workspace) => workspace.tenantId !== null && !isWithdrawnWorkspace(workspace)
  );
  const activeId = await getActiveWorkspaceId();
  return workspaces.find((workspace) => workspace.id === activeId) ?? workspaces[0] ?? null;
}

async function recordCreated(server: SwitchServer, tenant: RemoteTenant): Promise<Workspace> {
  return recordMembership(server, tenant, `created the workspace ${tenant.name}`);
}

async function recordJoined(server: SwitchServer, tenant: RemoteTenant): Promise<Workspace> {
  return recordMembership(server, tenant, `added you to ${tenant.name}`);
}

/**
 * Reported by reason rather than by outcome: the two are the same fact, and a
 * sign-in that never left this machine — the server's host is down — has a
 * reason of its own but no result to read one from.
 */
function reportSignIn(
  method: TelemetryAuthMethod,
  server: SwitchServer,
  failureReason: TelemetrySignInFailure
): void {
  trackEvent(
    'server_sign_in',
    {
      auth_method: method,
      server_kind: serverKindOf(server),
      outcome: failureReason === 'none' ? 'success' : 'failure',
      failure_reason: failureReason,
    },
    { serverId: server.id }
  );
}

/** Why registering an address failed, as a reportable code. */
function serverAddFailureOf(error: unknown): TelemetryServerAddFailure {
  if (error instanceof DuplicateServerUrlError) return 'already_added';
  if (error instanceof NotTheServerAddressError) return 'not_the_server_address';
  return 'error';
}

/**
 * Register Switch Cloud as a server, or hand back the one already registered.
 *
 * Idempotent because the first-run flow walks back and forth over it: going
 * back from sign-in and choosing the Cloud again must land on the same row,
 * and a server's address is not added twice, so a second insert would fail
 * rather than duplicate. Reported only when a row is actually added.
 */
async function registerSwitchCloud({ url }: SwitchCloudEndpoint): Promise<SwitchServer> {
  const existing = await findServerByUrl(url);
  if (existing) return existing;
  let server: SwitchServer;
  try {
    server = await addServer({ name: SWITCH_CLOUD_NAME, url });
  } catch (error) {
    trackEvent('server_added', {
      server_kind: 'cloud',
      outcome: 'failure',
      failure_reason: serverAddFailureOf(error),
    });
    throw error;
  }
  trackEvent(
    'server_added',
    { server_kind: 'cloud', outcome: 'success', failure_reason: 'none' },
    { serverId: server.id }
  );
  return server;
}

/** Whether the server turns cloud machines on (its `hosted_agents` flag). */
async function hostedAgentsOn(server: SwitchServer): Promise<boolean> {
  return (await featureFlagsService.current(server)).flags['hosted_agents'];
}

/** What this Console holds of a server session, gone: signing out, or the account deleted. */
async function forgetSession(serverId: string): Promise<void> {
  await deleteManagedClaudeCredential(serverId);
  await deleteSessionCookie(serverId);
  resetChatStream(serverId);
}

/** Why creating or joining a workspace failed, as a reportable code. */
function workspaceFailureOf(error: unknown): TelemetryWorkspaceFailure {
  if (error instanceof HostUnreachableError) return 'unreachable';
  if (error instanceof GatewayError) {
    if (error.kind === 'unauthorized') return 'unauthenticated';
    if (error.kind === 'network') return 'unreachable';
    const status = error.status ?? 0;
    if (status === 409) return 'conflict';
    if (status === 403 || status === 410) return 'refused';
    if (status === 404) return 'not_found';
    return status >= 500 ? 'server_error' : 'refused';
  }
  return 'error';
}

/** Report a workspace being created, or failing to be, on `serverId`. */
function reportWorkspaceCreated(
  serverId: string,
  kind: TelemetryEventMap['workspace_created']['kind']
): (failure_reason: TelemetryWorkspaceFailure) => void {
  return (failure_reason) => {
    const at = Date.now();
    void serverKindById(serverId).then((server_kind) =>
      trackEventAt(
        'workspace_created',
        {
          kind,
          server_kind,
          outcome: failure_reason === 'none' ? 'success' : 'failure',
          failure_reason,
        },
        at,
        { serverId }
      )
    );
  };
}

/** Report a workspace being joined, or failing to be, on `serverId`. */
function reportWorkspaceJoined(
  serverId: string,
  via: TelemetryEventMap['workspace_joined']['via']
): (failure_reason: TelemetryWorkspaceFailure) => void {
  return (failure_reason) => {
    const at = Date.now();
    void serverKindById(serverId).then((server_kind) =>
      trackEventAt(
        'workspace_joined',
        {
          via,
          server_kind,
          outcome: failure_reason === 'none' ? 'success' : 'failure',
          failure_reason,
        },
        at,
        { serverId }
      )
    );
  };
}

/** Run a workspace call and `report` it either way; its result or error is the caller's. */
async function reportingWorkspace<T>(
  report: (failure_reason: TelemetryWorkspaceFailure) => void,
  run: () => Promise<T>
): Promise<T> {
  try {
    const result = await run();
    report('none');
    return result;
  } catch (error) {
    report(workspaceFailureOf(error));
    throw error;
  }
}

/** A server whose deployment does not turn cloud machines on. */
class CloudMachinesOffError extends Error {
  constructor(server: SwitchServer) {
    super(`${server.name} does not have cloud machines turned on.`);
    this.name = 'CloudMachinesOffError';
  }
}

/**
 * A cloud machine is started in a workspace, and the server, asked again just
 * now, says the account is in none. Refused before the claim is sent: the
 * server could only answer that it cannot tell which workspace to start it in.
 */
class CloudMachineNeedsWorkspaceError extends Error {
  constructor(server: SwitchServer) {
    super(
      `A cloud machine is started in a workspace, and this account is in none on ${server.name} yet.`
    );
    this.name = 'CloudMachineNeedsWorkspaceError';
  }
}

/** Why a cloud machine call failed, as a reportable code. */
function cloudMachineFailureOf(error: unknown): TelemetryCloudMachineFailure {
  if (error instanceof CloudMachinesOffError) return 'not_offered';
  if (error instanceof HostUnreachableError) return 'unreachable';
  if (error instanceof GatewayError) {
    if (error.kind === 'unauthorized') return 'unauthenticated';
    if (error.kind === 'network') return 'unreachable';
    return (error.status ?? 0) >= 500 ? 'server_error' : 'refused';
  }
  return 'error';
}

/**
 * The last warm-up reported per server. A form waiting on a cloud machine asks
 * for it every few seconds, so each ask reported would count one wait as many
 * warm-ups: a warm-up is reported again only when its outcome changes, or
 * once `WARM_REPORT_EVERY_MS` has passed.
 */
const lastWarmReport = new Map<
  string,
  { failureReason: TelemetryCloudMachineFailure; at: number }
>();
const WARM_REPORT_EVERY_MS = 10 * 60 * 1000;

function reportCloudMachine(
  serverId: string,
  action: TelemetryCloudMachineAction,
  failureReason: TelemetryCloudMachineFailure
): void {
  const at = Date.now();
  if (action === 'warm') {
    const last = lastWarmReport.get(serverId);
    if (last && last.failureReason === failureReason && at - last.at < WARM_REPORT_EVERY_MS) return;
    lastWarmReport.set(serverId, { failureReason, at });
  }
  void serverKindById(serverId).then((server_kind) =>
    trackEventAt(
      'cloud_machine_action',
      {
        action,
        server_kind,
        outcome: failureReason === 'none' ? 'success' : 'failure',
        failure_reason: failureReason,
      },
      at,
      { serverId }
    )
  );
}

/** Run a cloud machine call and report it either way; its result or error is the caller's. */
async function reportingCloudMachine<T>(
  serverId: string,
  action: TelemetryCloudMachineAction,
  run: () => Promise<T>
): Promise<T> {
  try {
    const result = await run();
    reportCloudMachine(serverId, action, 'none');
    return result;
  } catch (error) {
    reportCloudMachine(serverId, action, cloudMachineFailureOf(error));
    throw error;
  }
}

/**
 * The server's sign-in settings, keeping on the way which kind of server it
 * says it is (`server-deployment-kind.ts`).
 */
async function readAuthConfig(server: SwitchServer): Promise<SwitchAuthConfig> {
  const config = await fetchAuthConfig(server);
  recordServerDeploymentKind(server.url, config.deploymentKind);
  rememberAuthConfig(server.url, config);
  return config;
}

/**
 * The server's sign-in settings as read a moment ago, else read now. A
 * sign-in starts right after the page that offers it read them, and reading
 * them twice makes the person wait for the same answer.
 */
async function authConfigForSignIn(server: SwitchServer): Promise<SwitchAuthConfig> {
  return recentAuthConfig(server.url) ?? readAuthConfig(server);
}

/** The servers asked this run, so one predating the answer is not asked on every status check. */
const askedDeploymentKind = new Set<string>();

/**
 * Ask a signed-in server which kind it is, once a run
 * (`server-deployment-kind.ts`): every event about it then reports Switch Cloud
 * as `cloud`. Asked again each run even when it said before, so a server that
 * changed what it is, at the same address, is not described by the old answer
 * for good. Best effort and never awaited — a server that cannot answer keeps
 * the last answer, or is told by its address.
 */
function learnDeploymentKind(server: SwitchServer): void {
  if (server.managed) return;
  if (askedDeploymentKind.has(server.url)) return;
  askedDeploymentKind.add(server.url);
  void readAuthConfig(server).catch((error: unknown) => {
    log.warn('switch-servers: could not ask which kind of server a server is', {
      server: server.id,
      error: String(error),
    });
  });
}

/** The GitHub App being created from a manifest, while one is. */
let manifestFlow: AbortController | null = null;

export const switchServersController = createRPCController({
  /** The icons the server generates for an agent called `name`, one page at a time. */
  agentIconChoices: (params: { serverId: string; name: string; page: number }) =>
    withReachableServerWorkspaceSession(params.serverId, (server) =>
      fetchAgentIconChoices(server, params.name, params.page)
    ),
  /**
   * What the signed-in account may create on the server, answered for the
   * workspace a call about the server is scoped to, which is named alongside:
   * adding a workspace is a question about that workspace's organization.
   */
  workspaceCreation: async (
    serverId: string
  ): Promise<WorkspaceCreation & { workspaceId: string }> => {
    const workspace = await requireWorkspaceForServer(serverId);
    const answer = await withWorkspaceSession(workspace.id, (server) =>
      fetchWorkspaceCreation(server)
    );
    return { ...answer, workspaceId: workspace.id };
  },
  /** Whether this server allows a third-party avatar URL (DiceBear, ui-avatars.com)
   * to be generated or sent anywhere. */
  avatarSettings: (serverId: string) =>
    withReachableServerWorkspaceSession(serverId, (server) => fetchAvatarSettings(server)),
  /** The caller's cloud machines, or null when the server offers none. */
  cloudMachines: (serverId: string) =>
    withServerWorkspaceSession(serverId, async (server) =>
      (await hostedAgentsOn(server)) ? listCloudMachines(server) : null
    ),
  /** Wake the caller's sleeping cloud machine: they came back to the app. */
  wakeCloudMachine: (serverId: string) =>
    withServerWorkspaceSession(serverId, async (server) =>
      (await hostedAgentsOn(server)) ? wakeCloudMachine(server) : null
    ),
  cloudMachineLifecycle: (
    serverId: string,
    machineId: string,
    action: 'stop' | 'start' | 'retry',
    revision: number
  ) => {
    const checked = z.enum(['stop', 'start', 'retry']).parse(action);
    return reportingCloudMachine(serverId, checked, () =>
      withReachableServerWorkspaceSession(serverId, (server) =>
        cloudMachineLifecycle(server, machineId, checked, revision)
      )
    );
  },

  /** Update the caller's cloud device now, or once its agents finish. */
  updateCloudMachine: (serverId: string, machineId: string, request: CloudUpdateRequest) => {
    const checked = cloudUpdateRequestSchema.parse(request);
    return withReachableServerWorkspaceSession(serverId, (server) =>
      updateCloudMachine(server, machineId, checked)
    );
  },

  listServers: (): Promise<SwitchServer[]> => listServers(),

  // Both outcomes are reported here rather than the success at the store's
  // insert, so that one press of Add produces exactly one event whichever way
  // it goes. Reported on the insert, because that is the whole of the action:
  // registering a URL is a row, and everything after it is bookkeeping.
  addServer: async (
    params: AddServerParams & {
      /** The user confirmed a plain http address on another machine. */
      allowUnencrypted: boolean;
    }
  ): Promise<SwitchServer> => {
    let server: SwitchServer;
    try {
      assertEncryptedOrConfirmed(params.url, params.allowUnencrypted);
      await assertServerAddress(params.url);
      server = await addServer({ name: params.name, url: params.url });
    } catch (error) {
      trackEvent('server_added', {
        server_kind: serverKindOf({ managed: false, managementKind: null, url: params.url }),
        outcome: 'failure',
        failure_reason: serverAddFailureOf(error),
      });
      throw error;
    }
    trackEvent(
      'server_added',
      { server_kind: serverKindOf(server), outcome: 'success', failure_reason: 'none' },
      { serverId: server.id }
    );
    return server;
  },

  /** Where Switch Cloud is, or null when this build or run has not been told. */
  switchCloud: async (): Promise<SwitchCloudEndpoint | null> => switchCloudEndpoint(),

  /** Register Switch Cloud as a server, or hand back the one already registered. */
  connectToSwitchCloud: async (): Promise<SwitchServer> =>
    registerSwitchCloud(requireSwitchCloudEndpoint()),

  /**
   * The server an invite link points at, as far as this install can reach it.
   *
   * A server already registered here is handed back as it is, whether the link
   * names its address or the separate dashboard address an older server keeps.
   * Switch Cloud is registered on the spot when the link is for it, since its
   * address is the build's and there is nothing to ask. Any other server is
   * unknown, and the caller offers the link's address to add: on a current
   * server that is the server's own, and adding checks it really is.
   */
  serverForInvite: async (origin: string): Promise<InviteServer> => {
    const cloud = switchCloudEndpoint();
    if (cloud && new URL(cloud.url).origin === new URL(origin).origin) {
      return { kind: 'known', server: await registerSwitchCloud(cloud), via: 'cloud' };
    }
    const existing = await findServerByWebAddress(origin);
    if (existing) return { kind: 'known', server: existing, via: 'external' };
    return { kind: 'unknown', origin };
  },

  updateServer: async (
    params: UpdateServerParams & {
      /** The user confirmed a plain http address on another machine. */
      allowUnencrypted: boolean;
    }
  ): Promise<UpdateServerResult> => {
    const previous = await requireServer(params.id);
    // Compared normalised, so a no-op edit (or one that only respells the
    // address) neither re-checks it nor rewrites any agent's config.
    const urlChanged = normaliseServerUrl(previous.url) !== normaliseServerUrl(params.url);
    if (urlChanged) {
      assertEncryptedOrConfirmed(params.url, params.allowUnencrypted);
      await assertServerAddress(params.url);
    }
    const server = await updateServer({ id: params.id, name: params.name, url: params.url });

    // The address is what an agent's SWITCH_API_ENDPOINT points at. When it
    // changes, cascade it to every member agent's stored config so they don't
    // keep authenticating against the stale endpoint (CHOO-1431).
    const propagatedAgents = urlChanged ? await propagateServerApiUrl(server.id, server.url) : [];
    // The managed agents this computer runs reach the server through its
    // controller, which has to reconnect at the new address too.
    if (urlChanged) await embeddedControllerService.followServerApiUrl(server.id);

    return { server, propagation: { urlChanged, agents: propagatedAgents } };
  },

  renameServer: (params: RenameServerParams): Promise<SwitchServer> => renameServer(params),

  removeServer: async (serverId: string): Promise<void> => {
    // While the session and the workspace rows still exist to revoke it with.
    await embeddedControllerService.forgetServer(serverId);
    await removeServer(serverId);
  },

  getConnectionCatalog: (serverId: string) =>
    withReachableServerWorkspaceSession(serverId, (server) => getConnectionCatalog(server)),
  getGitHubConnection: (serverId: string) =>
    withReachableServerWorkspaceSession(serverId, (server) => getGitHubConnection(server)),
  startGitHubConnection: (serverId: string) =>
    withReachableServerWorkspaceSession(serverId, (server) =>
      startGitHubBrowserFlow(server, (url) => appService.openExternal(url))
    ),
  getGitHubFlow: (serverId: string, id: string) =>
    withReachableServerWorkspaceSession(serverId, (server) => getGitHubBrowserFlow(server, id)),
  cancelGitHubConnection: (serverId: string, id: string) =>
    withReachableServerWorkspaceSession(serverId, (server) => cancelGitHubBrowserFlow(server, id)),
  disconnectGitHub: (serverId: string) =>
    withReachableServerWorkspaceSession(serverId, (server) => disconnectGitHub(server)),
  startServiceConnection: (
    serverId: string,
    service: string,
    choices: Record<string, string>,
    level: ConnectLevel | null
  ) =>
    withReachableServerWorkspaceSession(serverId, (server) =>
      startServiceBrowserFlow(server, service, choices, level, (url) =>
        appService.openExternal(url)
      )
    ),
  getServiceFlow: (serverId: string, service: string, id: string) =>
    withReachableServerWorkspaceSession(serverId, (server) =>
      getServiceBrowserFlow(server, service, id)
    ),
  cancelServiceConnection: (serverId: string, service: string, id: string) =>
    withReachableServerWorkspaceSession(serverId, (server) =>
      cancelServiceBrowserFlow(server, service, id)
    ),
  connectServiceWithKey: (serverId: string, service: string, fields: Record<string, string>) =>
    withReachableServerWorkspaceSession(serverId, (server) =>
      connectServiceWithKey(server, service, fields)
    ),
  connectServiceWithPaste: (serverId: string, service: string, paste: ServicePaste) =>
    withReachableServerWorkspaceSession(serverId, (server) =>
      connectServiceWithPaste(server, service, paste)
    ),
  disconnectService: (serverId: string, service: string) =>
    withReachableServerWorkspaceSession(serverId, (server) => disconnectService(server, service)),
  openGitHubInstallation: async (serverId: string) => {
    const connection = await withReachableServerWorkspaceSession(serverId, (server) =>
      getGitHubConnection(server)
    );
    if (connection.install_url === null)
      throw new Error('The Switch GitHub App is not set up on this server.');
    if (
      !/^https:\/\/github\.com\/apps\/[a-z0-9-]+\/installations\/new$/.test(connection.install_url)
    )
      throw new Error('The server returned an invalid GitHub installation URL.');
    await appService.openExternal(connection.install_url);
  },

  setActiveServer: (serverId: string): Promise<void> => setActiveServerId(serverId),

  /**
   * Ask a server which workspaces this account belongs to, and return the local
   * rows for them.
   *
   * Local rows rather than the gateway's answer directly, because what a caller
   * does next is scope the window to one, and that is addressed by the row's
   * id. Reconciling first is what guarantees there is a row for each.
   *
   * An empty list means the server answered and the account belongs to nothing
   * — a real answer, and the one the first-run flow turns into "create your
   * workspace". A server that cannot be asked raises instead, because the two
   * are not the same and a caller that treated them alike would offer to create
   * a second workspace to someone who already has one.
   */
  resolveWorkspaces: async (serverId: string): Promise<Workspace[]> => {
    await reconcileServerWorkspaces(serverId);
    const workspaces = await listWorkspacesForServer(serverId);
    // A withdrawn membership is a row this install still holds for a workspace
    // the account has been removed from. It is kept so its agents are not
    // silently detached, but it is not somewhere to work: every call scoped to
    // it is refused, and with exactly one of them the caller would take it
    // without asking.
    return workspaces.filter(
      (workspace) => workspace.tenantId !== null && !isWithdrawnWorkspace(workspace)
    );
  },

  /**
   * Record that the signed-in account accepted the license it was shown,
   * named by its version. Only ever on the person's own press: accepting is
   * consent, so nothing calls this on their behalf.
   */
  acceptLicense: async (params: { serverId: string; version: string }): Promise<void> =>
    acceptLicense(await requireReachableServer(params.serverId), params.version),

  /**
   * Whether the signed-in person has been shown Switch Cloud's Free Beta
   * notice, here or in the dashboard; null on a server too old to keep a
   * record of it, where the window remembers it on this computer instead.
   */
  freeBetaSeen: async (serverId: string): Promise<boolean | null> =>
    fetchFreeBetaSeen(await requireReachableServer(serverId)),

  /** Record that the signed-in person has been shown the Free Beta notice. */
  markFreeBetaSeen: async (serverId: string): Promise<void> =>
    markFreeBetaSeen(await requireReachableServer(serverId)),

  /**
   * The first-run steps a server still asks of the signed-in account, as its
   * web dashboard asks them: see {@link OnboardingState}. Ask again after
   * each step, and after creating or joining a workspace, since the team
   * survey is read in one of the account's workspaces and is null while it is
   * in none. A server too old for a step skips it; any other failure to read
   * one is raised, never answered as nothing to ask.
   */
  onboardingState: async (serverId: string): Promise<OnboardingState> => {
    const server = await requireReachableServer(serverId);
    const steps = await fetchOnboardingSteps(server);
    const workspace = steps.teamSurvey ? await memberWorkspace(serverId) : null;
    const [license, teamSurvey] = await Promise.all([
      steps.license ? fetchLicenseStep(server) : null,
      workspace === null ? null : withReachableWorkspaceSession(workspace.id, fetchTeamSurveyStep),
    ]);
    return { license, teamSurvey };
  },

  /**
   * Keep the signed-in account's answers to the team questions
   * (`onboardingState().teamSurvey`), replacing any given before. Sent in one
   * of the account's workspaces on the server, as they were read.
   */
  answerTeamSurvey: async (params: {
    serverId: string;
    answers: TeamSurveyAnswers;
  }): Promise<void> => {
    const workspace = await memberWorkspace(params.serverId);
    if (workspace === null) {
      const server = await requireServer(params.serverId);
      throw new Error(
        `The team questions are answered from a workspace, and this account is in none on ${server.name} yet.`
      );
    }
    await withReachableWorkspaceSession(workspace.id, (server) =>
      answerTeamSurvey(server, params.answers)
    );
  },

  /**
   * Create an organization on a server, with a first workspace of the same
   * name, owned by the signed-in user, and return that workspace. A server
   * from before organizations creates the workspace alone.
   *
   * Addressed by server rather than by workspace — the exception the split
   * allows itself, because the thing being created is the workspace: there is
   * no id to address it by until the gateway has minted one, and on a fresh
   * install there is no other workspace to address it from either.
   *
   * Reconciling afterwards rather than inserting a row here keeps one
   * implementation of "which local row is this membership": the new workspace
   * may claim the tenant-less row a freshly registered server starts with, and
   * deciding that twice is how the two answers come to differ. It is also what
   * carries the typed name onto the row, since a matched workspace takes its
   * name from the gateway — so a reconcile that fails here leaves the name to
   * the next one rather than stranding it on the server forever, which is what
   * a rename issued from this call site would have done.
   */
  createWorkspace: async (params: { serverId: string; name: string }): Promise<Workspace> =>
    reportingWorkspace(reportWorkspaceCreated(params.serverId, 'new_organization'), async () => {
      const server = await requireReachableServer(params.serverId);
      return recordCreated(server, await createOrganization(server, params.name));
    }),

  /**
   * Add a workspace to the organization `workspaceId` belongs to, owned by the
   * signed-in user, and return it. The gateway reads the organization from the
   * workspace the session selects, so the call is scoped to that one.
   */
  addOrganizationWorkspace: async (params: {
    workspaceId: string;
    name: string;
  }): Promise<Workspace> => {
    const server = await workspaceServer(params.workspaceId);
    return reportingWorkspace(
      reportWorkspaceCreated(server.id, 'added_to_organization'),
      async () => {
        const tenant = await withReachableWorkspaceSession(params.workspaceId, (session) =>
          createOrganizationWorkspace(session, params.name)
        );
        return recordCreated(server, tenant);
      }
    );
  },

  /**
   * Accept an invitation on a server, and return the local row for the
   * workspace it joined.
   */
  acceptInvitation: async (params: { serverId: string; token: string }): Promise<Workspace> =>
    reportingWorkspace(reportWorkspaceJoined(params.serverId, 'invite_link'), async () => {
      const server = await requireReachableServer(params.serverId);
      return recordJoined(server, await acceptInvitation(server, params.token));
    }),

  /** The invitations waiting for the signed-in account on a server. */
  listPendingInvitations: async (serverId: string): Promise<PendingInvitations> =>
    fetchPendingInvitations(await requireReachableServer(serverId)),

  /**
   * The organizations the signed-in account is still in on a server though in
   * none of their workspaces, which it may leave: the dashboard lists them on
   * its organization step and Your account, each with Leave.
   */
  listOrganizationsWithoutWorkspace: async (
    serverId: string
  ): Promise<OrganizationsWithoutWorkspace> =>
    fetchOrganizationsWithoutWorkspace(await requireReachableServer(serverId)),

  /**
   * The organizations the signed-in account belongs to on a server, as
   * Settings → Account lists them, each with Leave.
   */
  listMyOrganizations: async (serverId: string): Promise<MyOrganizations> =>
    fetchMyOrganizations(await requireReachableServer(serverId)),

  /**
   * What leaving an organization would do, as the server answers it, for the
   * Leave dialog to show before anything changes.
   */
  leavePreview: async (params: {
    serverId: string;
    organizationId: string;
  }): Promise<LeaveOrganizationPreviewResult> =>
    fetchLeavePreview(await requireReachableServer(params.serverId), params.organizationId),

  /**
   * Leave an organization, from Settings → Account or from the first-run list
   * of organizations without a workspace. Only ever on the person's own press:
   * its admins have to invite them back. `deleteOwned` is the person's
   * confirmation that what the preview listed for deletion goes.
   *
   * The server's workspaces are matched again afterwards, so the rows of the
   * organization's workspaces read as left and the window moves to a
   * workspace still open to the account, as after any membership change.
   */
  leaveOrganization: async (params: {
    serverId: string;
    organizationId: string;
    deleteOwned: boolean;
  }): Promise<LeftOrganization> => {
    const server = await requireReachableServer(params.serverId);
    const left = await leaveOrganization(server, params.organizationId, params.deleteOwned);
    await followMembershipChange(server);
    return left;
  },

  /**
   * Accept an invitation addressed to the signed-in account, and return the
   * local row for the workspace it joined — the same as `acceptInvitation`,
   * with the account's address in place of the link.
   */
  acceptPendingInvitation: async (params: {
    serverId: string;
    tenantId: string;
    invitationId: string;
  }): Promise<Workspace> =>
    reportingWorkspace(reportWorkspaceJoined(params.serverId, 'invitation'), async () => {
      const server = await requireReachableServer(params.serverId);
      return recordJoined(
        server,
        await acceptPendingInvitation(server, params.tenantId, params.invitationId)
      );
    }),

  /** The workspaces open to the signed-in account's domain on a server. */
  listJoinableWorkspaces: async (serverId: string): Promise<JoinableWorkspaces> =>
    fetchJoinableWorkspaces(await requireReachableServer(serverId)),

  /**
   * Mail the signed-in account a link confirming its e-mail address, which
   * invitations to it and joining by its domain need, or learn that one went
   * out moments ago.
   */
  requestEmailConfirmation: async (serverId: string): Promise<EmailConfirmationRequested> =>
    requestEmailConfirmation(await requireReachableServer(serverId)),

  /**
   * Join a workspace open to the signed-in account's domain, and return the
   * local row for it.
   */
  joinWorkspaceByDomain: async (params: {
    serverId: string;
    tenantId: string;
  }): Promise<Workspace> =>
    reportingWorkspace(reportWorkspaceJoined(params.serverId, 'domain'), async () => {
      const server = await requireReachableServer(params.serverId);
      return recordJoined(server, await joinWorkspaceByDomain(server, params.tenantId));
    }),

  getAuthConfig: async (serverId: string): Promise<SwitchAuthConfig> =>
    readAuthConfig(await requireReachableServer(serverId)),

  /** Switch Trust's one server-global guardrails settings row. Admin-only
   * (a deployment operator) — not scoped to a workspace, since one policy
   * covers the whole deployment. */
  getTrustSettings: async (serverId: string): Promise<FetchTrustSettingsResult> =>
    fetchTrustSettingsFromServer(await requireReachableServer(serverId)),

  updateTrustSettings: async (
    params: UpdateTrustSettingsParams
  ): Promise<UpdateTrustSettingsResult> =>
    updateTrustSettingsOnServer(await requireReachableServer(params.serverId), params),

  clearTrustSettings: async (serverId: string): Promise<ClearTrustSettingsResult> =>
    clearTrustSettingsOnServer(await requireReachableServer(serverId)),

  /** The policy that checks a workspace's messages, for anyone in it to read;
   * its organization's admins change it in the dashboard. */
  getWorkspaceGuardrails: (workspaceId: string): Promise<FetchWorkspaceGuardrailsResult> =>
    withReachableWorkspaceSession(workspaceId, fetchWorkspaceGuardrailsFromServer),

  /**
   * Where a workspace's Auto-route decisions come from, its admins only:
   * the server's model, or the workspace's own endpoint where the server
   * takes one. Scoped to the workspace named, not the server, so the call
   * runs with that workspace's tenant selected.
   */
  getDecisionSettings: (workspaceId: string): Promise<FetchDecisionSettingsResult> =>
    withReachableWorkspaceSession(workspaceId, fetchDecisionSettingsFromServer),

  updateDecisionSettings: ({
    workspaceId,
    input,
  }: UpdateDecisionSettingsParams): Promise<UpdateDecisionSettingsResult> =>
    withReachableWorkspaceSession(workspaceId, (server) =>
      updateDecisionSettingsOnServer(server, input)
    ),

  /** Run one sample decision against the endpoint as entered, or the
   * server's model, nothing stored. */
  testDecisionSettings: ({
    workspaceId,
    input,
  }: TestDecisionSettingsParams): Promise<TestDecisionSettingsResult> =>
    withReachableWorkspaceSession(workspaceId, (server) =>
      testDecisionSettingsOnServer(server, input)
    ),

  /** The routing every room of a workspace follows until it chooses its own, its admins only. */
  getDefaultRouting: (workspaceId: string): Promise<FetchDefaultRoutingResult> =>
    withReachableWorkspaceSession(workspaceId, fetchDefaultRoutingFromServer),

  /** Set a workspace's default routing, or null to follow the server's. */
  setDefaultRouting: ({
    workspaceId,
    mode,
  }: UpdateDefaultRoutingParams): Promise<UpdateDefaultRoutingResult> =>
    withReachableWorkspaceSession(workspaceId, (server) =>
      updateDefaultRoutingOnServer(server, mode)
    ),

  /**
   * The apps connectors sign in through, for the server's operator: not
   * scoped to a workspace, since one app serves them all. Null when the
   * server has none to set up.
   */
  getConnectorApps: async (serverId: string) =>
    fetchConnectorApps(await requireReachableServer(serverId)),

  /**
   * Who sets up the server's connector apps, as the server answers it for the
   * session `workspaceId` selects: whether this account may, and whether
   * they are set up in the dashboard or with the server's command. Each is
   * null where the server does not say, and only its operator may.
   */
  connectorAppManagement: (workspaceId: string): Promise<ConnectorAppManagement> =>
    withReachableWorkspaceSession(workspaceId, fetchConnectorAppManagement),

  /** Check a connector's app with its vendor, and save it if the vendor accepts it. */
  saveConnectorApp: async (params: {
    serverId: string;
    service: string;
    input: SaveConnectorAppInput;
  }): Promise<SaveConnectorAppResult> =>
    saveConnectorApp(await requireReachableServer(params.serverId), params.service, params.input),

  /**
   * Create the server's GitHub App on GitHub from Switch's manifest, in the
   * person's browser, and save it once GitHub sends them back. Resolves with
   * the App as GitHub names it; one at a time, and `cancelGitHubAppManifest`
   * gives up on it.
   */
  createGitHubAppFromManifest: async (params: {
    serverId: string;
    service: string;
    organization: string | null;
    /** A private App, which only the account that owns it may install. */
    onlyOwner: boolean;
  }) => {
    const server = await requireReachableServer(params.serverId);
    manifestFlow?.abort();
    const flow = new AbortController();
    manifestFlow = flow;
    try {
      return await runManifestFlow({
        start: (redirectUrl) =>
          startGitHubAppManifest(server, params.service, {
            redirect_url: redirectUrl,
            organization: params.organization,
            only_owner: params.onlyOwner,
          }),
        open: (url) => appService.openExternal(url),
        convert: (code) => convertGitHubAppManifest(server, params.service, code),
        signal: flow.signal,
      });
    } finally {
      if (manifestFlow === flow) manifestFlow = null;
    }
  },

  /** Give up on the GitHub App being created, if one is. */
  cancelGitHubAppManifest: async () => {
    manifestFlow?.abort();
  },

  /** Copy a connector's app from the server's configuration into Switch. */
  importConnectorApp: async (params: { serverId: string; service: string }) =>
    importConnectorApp(await requireReachableServer(params.serverId), params.service),

  /** Ask the vendor about the connector's app in use; nothing is stored. */
  checkConnectorApp: async (params: { serverId: string; service: string }) =>
    checkConnectorApp(await requireReachableServer(params.serverId), params.service),

  /** Who would have to reconnect if the app `clientId` names replaced the one in use. */
  getConnectorAppImpact: async (params: {
    serverId: string;
    service: string;
    clientId: string;
    newPins: boolean;
  }) =>
    fetchConnectorAppImpact(
      await requireReachableServer(params.serverId),
      params.service,
      params.clientId,
      params.newPins
    ),

  /** Remove a connector's saved app; the connections made through it are kept. */
  removeConnectorApp: async (params: { serverId: string; service: string }) =>
    removeConnectorApp(await requireReachableServer(params.serverId), params.service),

  // Reported here rather than in `auth.ts`: the same functions are used to
  // re-authenticate a managed server on its own and to log in while starting a
  // stack, and neither of those is a person signing in.
  passwordLogin: async (params: PasswordLoginParams) => {
    const server = await requireServer(params.serverId);
    const unreachable = hostUnreachable(server);
    if (unreachable) {
      reportSignIn('password', server, 'unreachable');
      throw unreachable;
    }
    const result = await passwordLogin(server, params.email, params.password);
    reportSignIn('password', server, signInFailureReason(result));
    if (result.success) await adoptWorkspaces(server);
    return result;
  },

  /**
   * `provider`: one of the server's sign-in options, or null for its one SSO
   * button. `view`: where on the app's page to show WorkOS AuthKit's page, on
   * a server signing in through AuthKit; null for the system browser.
   */
  oidcLogin: async (
    serverId: string,
    provider: string | null,
    view: SignInViewBounds | null
  ): Promise<Result<true, LoginError>> => {
    const server = await requireServer(serverId);
    const unreachable = hostUnreachable(server);
    if (unreachable) {
      reportSignIn('oidc', server, 'unreachable');
      throw unreachable;
    }
    let result: Result<true, LoginError>;
    try {
      const config = await authConfigForSignIn(server);
      result = await oidcLogin(server, provider, oidcSignInPlace(server, config, view));
    } catch (error) {
      // The server's sign-in settings could not be read, or the sign-in threw.
      reportSignIn('oidc', server, 'failed');
      throw error;
    }
    reportSignIn('oidc', server, signInFailureReason(result));
    if (result.success) await adoptWorkspaces(server);
    return result;
  },

  /** Gives up a sign-in waiting on the system browser or on AuthKit's page. */
  cancelOidcLogin: (serverId: string): void => cancelOidcLogin(serverId),

  /** Moves AuthKit's page, shown for a sign-in under way, to where the app's page now keeps room for it. */
  moveSignInView: (serverId: string, bounds: SignInViewBounds): void =>
    moveAuthKitView(serverId, bounds),

  signup: async (params: SignupParams): Promise<Result<SignupResult, SignupError>> => {
    const server = await requireServer(params.serverId);
    const unreachable = hostUnreachable(server);
    if (unreachable) {
      reportSignIn('signup', server, 'unreachable');
      throw unreachable;
    }
    const result = await signup(server, {
      email: params.email,
      password: params.password,
      displayName: params.displayName,
    });
    reportSignIn('signup', server, signupFailureReason(result));
    if (result.success) {
      // Whether the server began warming the new account's cloud machine: the
      // first step of Switch Cloud that a sign-up starts, and that nothing
      // else reports.
      reportCloudMachine(
        server.id,
        'sign_up',
        result.data.machine.status === 'starting' ? 'none' : 'unavailable'
      );
      await adoptWorkspaces(server);
    }
    return result;
  },

  ensureCloudMachine: async (serverId: string) => {
    // The set is what the last reconcile found, so a membership gained since
    // is asked for before refusing. Not counted as a warm-up either way:
    // nothing is asked of the cloud machines.
    if (listServersWithoutMembership().includes(serverId)) {
      await reconcileServerWorkspaces(serverId);
      if (listServersWithoutMembership().includes(serverId))
        throw new CloudMachineNeedsWorkspaceError(await requireServer(serverId));
    }
    return reportingCloudMachine(serverId, 'warm', () =>
      withReachableServerWorkspaceSession(serverId, async (server) => {
        if (!(await hostedAgentsOn(server))) throw new CloudMachinesOffError(server);
        return ensureCloudMachine(server);
      })
    );
  },

  logout: async (serverId: string): Promise<void> => {
    // Read before the cookie goes, so the kind of server is still knowable — and
    // caught, because nobody should be unable to sign out because of it.
    const server = await getServer(serverId).catch(() => null);
    if (server) await signOutOnServer(server);
    // Reported before the session is forgotten: forgetting it deletes the id
    // this server reported the signed-in person under
    // (`servers-store.ts`'s `deleteSessionCookie`), and a report made after
    // that can no longer be sent under their person.
    if (server) {
      trackEvent('server_sign_out', { server_kind: serverKindOf(server) }, { serverId: server.id });
    }
    await forgetSession(serverId);
  },

  /** Change the signed-in person's display name, answering with the updated user. The caller re-reads the signed-in status (`refreshStatus`) so the new name shows everywhere. */
  updateMyName: async (params: { serverId: string; name: string }): Promise<SwitchUser> => {
    const server = await requireReachableServer(params.serverId);
    const user = await updateMyName(server, params.name);
    await keepServerUserId(server.id, user.telemetryUserId);
    return user;
  },

  /** Change the signed-in person's password. Refusals carry the server's reason. */
  changeMyPassword: async (params: {
    serverId: string;
    currentPassword: string;
    newPassword: string;
  }): Promise<void> => {
    const server = await requireReachableServer(params.serverId);
    await changeMyPassword(server, params.currentPassword, params.newPassword);
  },

  /** The signed-in person's own API keys. */
  listMyApiKeys: async (serverId: string): Promise<SwitchApiKey[]> => {
    const server = await requireReachableServer(serverId);
    return fetchMyApiKeys(server);
  },

  /** Make a registration key; the answer is the only time its value is shown. */
  createRegistrationKey: async (params: {
    serverId: string;
    label: string;
    lifetime: ApiKeyLifetime;
  }): Promise<CreatedRegistrationKey> => {
    const server = await requireReachableServer(params.serverId);
    return createRegistrationKey(server, params.label, params.lifetime);
  },

  /** One of the signed-in person's keys in full, for copying. */
  revealApiKey: async (params: { serverId: string; keyId: string }): Promise<string> => {
    const server = await requireReachableServer(params.serverId);
    return revealApiKey(server, params.keyId);
  },

  /** Delete one of the signed-in person's keys. */
  deleteApiKey: async (params: { serverId: string; keyId: string }): Promise<void> => {
    const server = await requireReachableServer(params.serverId);
    await deleteApiKey(server, params.keyId);
  },

  /**
   * Delete the signed-in account on the server, forget its session here, and
   * stop what this computer ran for it, answering with what was stopped so
   * the person is told. While the server still waits on its cloud box, say
   * what on and keep the session: nothing of the account is gone yet, and
   * asking again carries on.
   */
  deleteAccount: async (params: {
    serverId: string;
    email: string;
  }): Promise<DeleteAccountProgress> => {
    const server = await requireReachableServer(params.serverId);
    // Asked on every try: a deletion still waiting has deleted none of them yet.
    const owned = await ownedBySignedInAccount(server);
    const progress = await deleteMyAccount(server, params.email);
    if (!progress.finished) return { finished: false, waiting: progress.waiting };
    await forgetSession(params.serverId);
    return { finished: true, stopped: await stopForDeletedAccount(params.serverId, owned) };
  },

  /** Wipe the signed-in test account on the server, then forget its session
   * here and stop what this computer ran for it; while the server still waits
   * on a cloud machine, say so and keep it. */
  resetTestAccount: async (params: {
    serverId: string;
    email: string;
  }): Promise<TestAccountResetProgress> => {
    const server = await requireReachableServer(params.serverId);
    // Asked on every try: a reset still waiting has deleted none of them yet.
    const owned = await ownedBySignedInAccount(server);
    const progress = await resetMyTestAccount(server, params.email);
    if (progress.finished) {
      await forgetSession(params.serverId);
      await stopForDeletedAccount(params.serverId, owned);
    }
    return progress;
  },

  /**
   * Open a dashboard page in the default browser, signed in as Console's
   * account where Console is signed in, through a one-time sign-in link
   * rather than Console's own session (`openDashboardPage`). `url` must be on
   * the server's dashboard origin.
   */
  openGatewayPage: async (params: { serverId: string; url: string }): Promise<void> => {
    const server = await requireReachableServer(params.serverId);
    await openDashboardPage(server, params.url);
  },

  getConnectionStatus: async (serverId: string): Promise<ServerConnectionStatus> => {
    const server = await requireServer(serverId);
    // A managed server whose stack isn't running is knowably unreachable — its
    // gateway port isn't listening — so probing it only yields a network error
    // that spams the logs (CHOO-1657). Report it as disconnected without the
    // round-trip; genuine failures for a running stack still surface below.
    if (server.managed && !isManagedServerRunning(server)) {
      return { serverId, connected: false, user: null };
    }
    try {
      const user = await fetchMe(server);
      await keepServerUserId(server.id, user.telemetryUserId);
      learnDeploymentKind(server);
      return { serverId, connected: true, user };
    } catch (cause) {
      if (cause instanceof GatewayError && cause.kind === 'unauthorized') {
        // Without a status, the refusal is this app's own: there was no session
        // to send, so the server was never asked. Ask it now, so a server that
        // cannot be reached reads as that rather than as signed out.
        if (cause.status === undefined) await probeGateway(server);
        return { serverId, connected: false, user: null };
      }
      throw cause;
    }
  },
});
