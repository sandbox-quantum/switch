import type { SealedLogin, SecretScope } from '@switch-console/agent-providers';
import {
  decisionSettingsBody,
  decisionSettingsFromJson,
  type DecisionSettingsJson,
  type DecisionTestJson,
  decisionTestOutcomeFromJson,
  defaultRoutingFromJson,
  type DefaultRoutingJson,
} from '@switch-console/chat-ui/client/decision-routing-wire';
import {
  deviceLinkBody,
  deviceLinkFromJson,
  deviceLinkRefusal,
  deviceLinkStartedFromJson,
  signalDaemonCheckedFromJson,
} from '@switch-console/chat-ui/client/device-links-wire';
import {
  zulipAccountBody,
  zulipAccountCheckedFromJson,
  zulipAgentBotsBody,
  zulipBotBody,
  zulipBotCheckedFromJson,
  zulipServerBody,
  zulipServerInfoFromJson,
} from '@switch-console/chat-ui/client/zulip-setup-wire';
import type {
  AgentSecret,
  AgentSecretDelivery,
  AgentSecretGrant,
  AgentSecretRequest,
  SecretDelivery,
  SecretExpiryChange,
} from '@switch-console/chat-ui/contracts/agent-secrets';
import type {
  DecisionSettings,
  DecisionSettingsInput,
  DecisionTestInput,
  DecisionTestOutcome,
  DefaultRouting,
} from '@switch-console/chat-ui/contracts/decision-routing';
import type { BrowserSignInOptions } from '@switch-console/chat-ui/contracts/machine-logins';
import type {
  DeviceLink,
  DeviceLinkStart,
  DeviceLinkTarget,
  OwnDaemon,
  SignalDaemonChecked,
  ZulipAccount,
  ZulipAccountChecked,
  ZulipAccountToCheck,
  ZulipBot,
  ZulipBotChecked,
  ZulipServerInfo,
} from '@switch-console/chat-ui/contracts/switch-servers';
import type { SignInOperation } from '@switch-console/chat-ui/model/browser-sign-in';
import {
  type CloudUpdateOutcome,
  type CloudUpdateRequest,
  refusalCode,
  updateRefusal,
} from '@switch-console/chat-ui/model/cloud-update';
import {
  type BridgeConfigSchema,
  bridgeConfigFields,
} from '@switch-console/chat-ui/model/connect-messaging-app';
import type {
  CustomConnectorAuth,
  CustomConnectorEdit,
  CustomInspection,
  CustomTestResult,
  CustomTool,
  NewCustomConnector,
} from '@switch-console/chat-ui/model/custom-connectors';
import { policyNamesOwner } from '@switch-console/chat-ui/model/owner-policy';
import { roomAccessForChannel } from '@switch-console/chat-ui/model/room-access';
import type { AdvancedConfigValue } from '@switch-console/plugins/agents';
import {
  roomRouting,
  type RoomAutoRouteJson,
  type RoomRoutingJson,
  roomRoutingState,
  roomTriageState,
} from '@switch-console/switch-client/client/room-settings-client';
import type {
  DefaultRoutingMode,
  RoomRoutingChange,
  RoomRoutingState,
  RoomTriageState,
} from '@switch-console/switch-client/contracts/room-settings';
import type {
  RoomAgentSettings,
  RoomSettingField,
} from '@switch-console/switch-client/contracts/room-settings';
import { z } from 'zod';
import type { KnownAgentType } from '@main/core/agents/known-agent-type';
import {
  managedServerHostBlocked,
  managedServerStoppedPhase,
  noteManagedServerUnanswered,
} from '@main/core/managed-switch-server/managed-server-status';
import {
  type ControllerProviderReport,
  providerReport,
} from '@main/core/switch-servers/controller-provider-report';
import { rememberBridgePlatforms } from '@main/core/telemetry/bridge-platform';
import { assertedTenant } from '@main/core/workspaces/asserted-tenant';
import {
  type CloudMachine,
  cloudMachineSchema,
  cloudVersionSchema,
} from '@shared/core/cloud-agents/cloud-agents';
import type { RemoteFeatureFlag } from '@shared/core/feature-flags/feature-flags';
import type { RemoteDevices } from '@shared/core/managed-agents/machine-enrollment';
import type {
  AdvancedConfigField,
  ManagedAgentTemplate,
  ManagedMachine,
} from '@shared/core/managed-agents/managed-agents';
import { ManagedServerStoppedError } from '@shared/core/managed-switch-server/managed-switch-server';
import { HostUnreachableError } from '@shared/core/remote-hosts/reachability';
import {
  type ConnectionAgent,
  type ConnectionCatalogEntry,
  type WorkspaceService,
  type WorkspaceServiceChange,
  connectionAgentsSchema,
  connectionCatalogSchema,
  knownPasteMethods,
  knownUnavailableCode,
  type ServiceConnectionWire,
  customInspectionSchema,
  customTestResultSchema,
  customToolSchema,
  serviceConnectionWireSchema,
  serviceConnectionsSchema,
  workspaceServiceChangeSchema,
  workspaceServicesSchema,
} from '@shared/core/switch-servers/connection-catalog';
import {
  type ConnectorApp,
  type ConnectorAppCheck,
  type ConnectorAppCheckResult,
  type CreatedGitHubApp,
  type GitHubAppManifestForm,
  type ConnectorAppImpact,
  type ConnectorAppManagement,
  type ConnectorApps,
  type SaveConnectorAppInput,
  type SaveConnectorAppResult,
  connectorAppCheckResultSchema,
  connectorAppImpactSchema,
  connectorAppRefusalSchema,
  connectorAppSchema,
  savedConnectorAppSchema,
  connectorAppsSchema,
  convertedGitHubAppSchema,
  gitHubAppManifestFormSchema,
} from '@shared/core/switch-servers/connector-apps';
import {
  gitHubConnectionSchema,
  gitHubFlowSchema,
} from '@shared/core/switch-servers/github-connection';
import { isHttpsOrLoopback } from '@shared/core/switch-servers/loopback';
import type {
  LeaveOrganizationPreviewResult,
  LeftOrganization,
  MyOrganizations,
  OnboardingLicense,
  OrganizationsWithoutWorkspace,
  OrganizationWithoutWorkspace,
  TeamSurveyAnswers,
  TeamSurveyChoices,
} from '@shared/core/switch-servers/onboarding';
import type {
  SlackOwnAppSetup,
  SlackTokensChecked,
} from '@shared/core/switch-servers/own-app-setup';
import {
  type ConnectLevel,
  SERVICE_CALLBACK_PATH,
  type ServiceFlowStart,
  type ServiceKeyConnected,
  type ServicePaste,
  type ServicePasteConnected,
  serviceFlowSchema,
  serviceFlowStartSchema,
  serviceKeyConnectedSchema,
  servicePasteConnectedSchema,
} from '@shared/core/switch-servers/service-connection';
import {
  type ServiceGrant,
  type ServiceGrants,
  serviceGrantSchema,
  serviceGrantWarningSchema,
  serviceGrantsSchema,
} from '@shared/core/switch-servers/service-grants';
import {
  type AddressingPolicy,
  type AddTeamsTeamResult,
  type AgentAddressing,
  type AgentRenameOutcome,
  type BridgeDirectoryUser,
  type BridgePerson,
  type ChannelRetirement,
  type ChatClaim,
  type ConnectedChat,
  type DeleteBridgeResult,
  type LinkCode,
  type LinkedIdentity,
  type MessagingAppInstall,
  type MessagingApps,
  type PendingIdentity,
  type RemoteAgentRoom,
  type RemoteAgentSummary,
  type RemoteBridge,
  type RemoteBridgeType,
  type RemoteExternalUser,
  type RemoteRoomAdmin,
  type RemoteRoomDetail,
  type RemoteRoomGroup,
  type RemoteRoomRole,
  type RemoteRoomSchedule,
  type RemoteRoomSummary,
  type RemoveTeamsTeamResult,
  type RoomRoleInput,
  type RoomVisibility,
  type RetireOutcome,
  type SwitchApiKey,
  type ApiKeyLifetime,
  type CreatedRegistrationKey,
  type RoomScheduleDraft,
  type SwitchAuthConfig,
  type SwitchServer,
  type SwitchServerDeclaration,
  type SwitchUser,
  type TeamsTeam,
  type TeamsTeamsResult,
  type TrustSettings,
  type WorkspaceGuardrails,
  type UnconfirmedLink,
  type UpdateTrustSettingsParams,
  type LinkedRoom,
  type RoomDocumentContent,
  type RoomResource,
  type RoomResourceKind,
  type NewRoomChannel,
  type RoomAccess,
  DEFAULT_DIRECTORY_SEARCH_HINT,
  type TestAccountResetProgress,
} from '@shared/core/switch-servers/switch-servers';
import type {
  EmailConfirmationRequested,
  Invitation,
  InvitationEmailDelivery,
  InvitingOrganization,
  JoinableWorkspaces,
  OrganizationInvitation,
  PendingInvitations,
  WorkspaceJoinDomains,
} from '@shared/core/workspaces/invitations';
import type { OrganizationRole, WorkspaceRole } from '@shared/core/workspaces/workspaces';
import { extractAuthCookie, reauthenticateManagedServer, refreshSession } from './auth';
import { CLIENT_HEADERS } from './client-header';
import { consoleIdentityHeaders } from './console-identity';
import { asDeploymentKind } from './deployment-kinds';
import { unverifiedJwtPayload } from './jwt-payload';
import { describeNetworkFailure } from './network-failure';
import { NoManagementApiError, RedirectedAddressError } from './server-address';
import { getSessionCookie, setSessionCookie } from './servers-store';
import { noteSessionEnded } from './session-ended';

/** The gateway management API is mounted under `/gateway` on the server. */
function gatewayUrl(server: SwitchServer, path: string): string {
  return `${server.url}/gateway${path}`;
}

/** Renew the session once the stored JWT is within this window of its `exp`, so
 * an active client refreshes before the token dies rather than after a 401. */
const SESSION_REFRESH_LEEWAY_MS = 60 * 60 * 1000;

/**
 * Read the `exp` (as ms since epoch) out of a JWT without verifying it — we only
 * need the expiry to decide when to renew; the gateway still verifies the
 * signature on every call. Returns null if the token is malformed or carries no
 * numeric `exp`, in which case we skip proactive renewal and let the call fall
 * through to the normal 401 path.
 */
function decodeJwtExpMs(jwt: string): number | null {
  const exp = unverifiedJwtPayload(jwt)?.exp;
  return typeof exp === 'number' ? exp * 1000 : null;
}

/**
 * Read the `tenant_id` claim out of a JWT without verifying it. Returns null
 * for a malformed token, and for a session that has selected no tenant — the
 * gateway mints the claim as null until `/tenants/{id}/switch` is called.
 *
 * Unverified is the right level here: the claim only ever *selects* which
 * workspace a call is scoped to, and the gateway re-checks membership against
 * a live row on every request, so nothing this reads can grant access. It is
 * read to know whether the selection already matches the workspace being
 * addressed, or whether a switch has to happen first.
 */
export function decodeJwtTenantId(jwt: string): string | null {
  const tenantId = unverifiedJwtPayload(jwt)?.tenant_id;
  return typeof tenantId === 'string' ? tenantId : null;
}

/** Dedupe concurrent renewals per server so a burst of authenticated calls
 * triggers at most one refresh round-trip (and one cookie write). */
const inflightRefresh = new Map<string, Promise<string | null>>();

/**
 * Given the stored JWT, return the token to attach: the same JWT if it is not
 * near expiry, otherwise a freshly renewed one (falling back to the current
 * token if renewal did not succeed — the call then 401s and the caller prompts
 * a sign-in).
 */
async function renewIfExpiring(server: SwitchServer, jwt: string): Promise<string> {
  const expMs = decodeJwtExpMs(jwt);
  if (expMs === null || expMs - Date.now() > SESSION_REFRESH_LEEWAY_MS) {
    return jwt;
  }
  const renewed = await renewSession(server, jwt);
  return renewed ?? jwt;
}

/**
 * Exchange the session for a fresh one now (`refreshSession`), sharing a
 * renewal already under way for the server. The new cookie is stored; null
 * when the renewal did not happen.
 */
export function renewSession(server: SwitchServer, jwt: string): Promise<string | null> {
  let pending = inflightRefresh.get(server.id);
  if (!pending) {
    pending = refreshSession(server, jwt).finally(() => inflightRefresh.delete(server.id));
    inflightRefresh.set(server.id, pending);
  }
  return pending;
}

export type GatewayErrorKind = 'unauthorized' | 'http' | 'network';

/** Raised for any failed gateway call. `kind === 'unauthorized'` means the
 * stored session is missing or rejected (401) — the caller should prompt a
 * re-login rather than retrying. */
export class GatewayError extends Error {
  constructor(
    readonly kind: GatewayErrorKind,
    message: string,
    readonly status?: number,
    /** The gateway's own explanation, unwrapped from the FastAPI `{"detail":…}`
     * envelope. Present only when the body carried one. Prefer this over
     * `message` when showing a failure to the user: `message` is prefixed with
     * the raw status line, which reads as noise in a form. */
    readonly detail?: string,
    /** The refusal's machine-readable name, from a body such as
     * `{"detail": …, "code": "machine_stopped"}`. Present only when the body
     * carried one. */
    readonly code?: string,
    /** The response body as it came, for a caller that reads an envelope other
     * than FastAPI's (agent management answers `{"error": {...}}`). */
    readonly body?: string,
    /** Whether the refusal says a retry can succeed, from a body such as
     * `{"detail": …, "code": …, "retryable": true}`. Absent when it does not say. */
    readonly retryable?: boolean
  ) {
    super(message);
    this.name = 'GatewayError';
  }
}

/**
 * The server's refusal to go on until the person signs in again
 * (`directory_sign_in_required`, 403): where organizations are kept in the
 * account every Switch product shares, creating one needs a sign-in there
 * fresh enough to act with. Signing in again through the server's own sign-in
 * (`oidcLogin`) and retrying gets past it. The message is the server's
 * sentence, and the refusal reaches the renderer as an `RpcError` whose
 * `code` is `DirectorySignInRequiredError`.
 */
export class DirectorySignInRequiredError extends GatewayError {
  constructor(
    cause: GatewayError,
    /** The organization in that account the sign-in is to, when the server
     * names one: `organization_id` on `/auth/oidc/login`. Creating an
     * organization names none. */
    readonly organizationId: string | null
  ) {
    super(
      cause.kind,
      cause.detail ?? cause.message,
      cause.status,
      cause.detail,
      cause.code,
      cause.body,
      cause.retryable
    );
    this.name = 'DirectorySignInRequiredError';
  }
}

/** `cause` as a {@link DirectorySignInRequiredError} when it is that refusal; null otherwise. */
function directorySignInRequired(cause: unknown): DirectorySignInRequiredError | null {
  if (!(cause instanceof GatewayError) || cause.code !== 'directory_sign_in_required') return null;
  // The code was read out of this body, so it is JSON.
  const parsed = (cause.body === undefined ? {} : JSON.parse(cause.body)) as {
    detail?: { organization_id?: unknown };
  };
  const named = parsed.detail?.organization_id;
  return new DirectorySignInRequiredError(cause, typeof named === 'string' ? named : null);
}

/**
 * Unwrap FastAPI's `{"detail": "…"}` error envelope, or the `message` of a
 * structured one, `{"detail": {"error": …, "message": "…"}}`. Returns undefined
 * for any other body shape (an HTML error page, a 422 validation array, empty),
 * leaving the caller with the full status-prefixed message rather than a
 * misleading fragment.
 */
function parseErrorDetail(body: string): string | undefined {
  if (!body) return undefined;
  try {
    const parsed = JSON.parse(body) as { detail?: unknown };
    if (typeof parsed.detail === 'string') return parsed.detail;
    if (Array.isArray(parsed.detail) && parsed.detail.length > 0) {
      const first = parsed.detail[0] as { msg?: unknown } | null | undefined;
      if (typeof first?.msg === 'string' && first.msg.trim()) {
        return first.msg.trim().replace(/^Value error,\s*/i, '');
      }
    }
    const structured = parsed.detail as { message?: unknown } | null | undefined;
    return typeof structured?.message === 'string' ? structured.message : undefined;
  } catch {
    return undefined;
  }
}

/** The `code` beside `detail` in a coded refusal, or the `error` / `error_code` inside a
 * structured `detail`; undefined without one. */
function parseErrorCode(body: string): string | undefined {
  if (!body) return undefined;
  try {
    const parsed = JSON.parse(body) as { code?: unknown; detail?: unknown };
    if (typeof parsed.code === 'string') return parsed.code;
    const structured = parsed.detail as
      | { error?: unknown; error_code?: unknown }
      | null
      | undefined;
    if (typeof structured?.error === 'string') return structured.error;
    return typeof structured?.error_code === 'string' ? structured.error_code : undefined;
  } catch {
    return undefined;
  }
}

type FetchOptions = {
  /** Attach the stored `switch_auth` cookie. Off for unauthenticated calls
   * such as `/auth/config`. */
  authenticated: boolean;
  method?: string;
  body?: unknown;
  /** A multipart body, sent as is; `fetch` sets its boundary. Excludes `body`. */
  formData?: FormData;
  /** The route answers with a file someone uploaded, of any type, so a page
   * that comes back successfully is that file, not another server answering. */
  servesFiles?: true;
};

/**
 * Resolve the `switch_auth` cookie to attach to an authenticated call, renewing
 * proactively when near expiry. When no session is stored, the managed local
 * server mints one silently (Switch Console holds its admin creds); any other server
 * has no way to authenticate silently, so this raises `unauthorized`.
 */
async function resolveAuthCookie(server: SwitchServer): Promise<string> {
  const stored = await getSessionCookie(server.id);
  if (stored) {
    return renewIfExpiring(server, stored);
  }
  if (server.managed) {
    const minted = await silentLogin(server);
    if (minted) return minted;
  }
  throw new GatewayError('unauthorized', 'Not signed in to this Switch server.');
}

/**
 * Servers whose silent re-login is putting a tenant back, so the switch it makes
 * does not try to re-login its way out of its own 401.
 */
const restoringTenant = new Set<string>();

/**
 * Log a managed server back in silently, and re-select the workspace the calls
 * in flight on it were addressing.
 *
 * A login cookie names no tenant. Handed back on its own it would answer the
 * rest of a workspace-scoped call with the account's default workspace —
 * succeeding, and looking exactly like the answer that was asked for.
 */
async function silentLogin(server: SwitchServer): Promise<string | null> {
  const minted = await reauthenticateManagedServer(server);
  if (!minted) return null;
  const tenantId = assertedTenant(server.id);
  if (tenantId === null || restoringTenant.has(server.id)) return minted;
  restoringTenant.add(server.id);
  try {
    await switchTenant(server, tenantId);
  } finally {
    restoringTenant.delete(server.id);
  }
  // `switchTenant` stores the scoped cookie; the minted one it replaced would
  // send this very call to the wrong workspace.
  return (await getSessionCookie(server.id)) ?? minted;
}

/** Where to open an authenticated gateway WebSocket, and the headers to open it with. */
export type GatewaySocketTarget = { url: string; headers: Record<string, string> };

/**
 * The URL and headers for an authenticated WebSocket to the gateway: the
 * session cookie (renewed if it is near expiry) and Console's identity, as
 * every gateway call sends them. Node's WebSocket takes request headers,
 * unlike a browser's. Refuses a server that is known to be unreachable or
 * stopped, as `gatewayRequest` does.
 */
export async function gatewaySocketTarget(
  server: SwitchServer,
  path: string
): Promise<GatewaySocketTarget> {
  const blocked = managedServerHostBlocked(server);
  if (blocked) throw new HostUnreachableError(blocked);
  const stopped = managedServerStoppedPhase(server);
  if (stopped) throw new ManagedServerStoppedError(server, stopped);
  const identity = await consoleIdentityHeaders(server);
  const cookie = await resolveAuthCookie(server);
  return {
    url: gatewayUrl(server, path).replace(/^http/, 'ws'),
    headers: { ...CLIENT_HEADERS, ...identity, Cookie: `switch_auth=${cookie}` },
  };
}

/**
 * One authenticated call to the gateway, answered with whatever it returned:
 * a refusal is the caller's to read, and a streaming body is left open. Only
 * a rejected session is raised, as for every gateway call.
 */
export async function gatewayRequest(
  server: SwitchServer,
  path: string,
  options: FetchOptions & { signal: AbortSignal }
): Promise<Response> {
  // A remote-managed server's gateway is only reachable through the SSH forward.
  // Once the host is known unreachable the forward is dead, so a fetch can only
  // hang for its timeout and then report `Could not reach http://localhost:<port>`
  // — a local address that was never the problem. Fail with the modeled host
  // state instead, at the one point every gateway call passes through.
  const blocked = managedServerHostBlocked(server);
  if (blocked) throw new HostUnreachableError(blocked);

  // Same argument one level down: a managed stack that is stopped has no
  // gateway listening, so every call to it can only time out and report a port
  // that was never the problem — and the session renewal on the way there
  // warns about the same absence a second time. Report the lifecycle state the
  // user is already looking at instead.
  const stopped = managedServerStoppedPhase(server);
  if (stopped) throw new ManagedServerStoppedError(server, stopped);

  const identity = await consoleIdentityHeaders(server);
  const sendOnce = async (cookie: string | null): Promise<Response> => {
    const headers: Record<string, string> = {
      Accept: 'application/json',
      ...CLIENT_HEADERS,
      ...identity,
    };
    if (options.body !== undefined) {
      headers['Content-Type'] = 'application/json';
    }
    if (cookie) {
      headers.Cookie = `switch_auth=${cookie}`;
    }
    try {
      return await fetch(gatewayUrl(server, path), {
        method: options.method ?? 'GET',
        headers,
        body:
          options.formData ??
          (options.body !== undefined ? JSON.stringify(options.body) : undefined),
        // We attach the cookie explicitly; don't let the runtime manage a jar.
        redirect: 'manual',
        signal: options.signal,
      });
    } catch (cause) {
      noteManagedServerUnanswered(server);
      throw new GatewayError('network', describeNetworkFailure(server.url, cause));
    }
  };

  const cookie = options.authenticated ? await resolveAuthCookie(server) : null;
  let response = await sendOnce(cookie);

  // Reactive silent re-auth for the managed local server: a 401 means the token
  // is dead (e.g. the app reopened after the stack outlived it past the TTL).
  // We hold its admin creds, so re-login and retry the call once rather than
  // bouncing the user to a sign-in screen for a password they never saw.
  if (response.status === 401 && options.authenticated && server.managed) {
    const renewed = await silentLogin(server);
    if (renewed) {
      response = await sendOnce(renewed);
    }
  }

  if (response.status === 401) {
    // Only a call that sent a session can say the session is gone; a 401 to an
    // unauthenticated call is about something else.
    if (options.authenticated) noteSessionEnded(server.id);
    throw new GatewayError('unauthorized', 'Switch session expired — please sign in again.', 401);
  }
  if (answeredWithPage(response, options.servesFiles === true)) {
    throw new NoManagementApiError(server.name, server.url, response.status);
  }
  // Only a call made without a session can blame the address: a signed-in
  // call redirected is more likely a sign-in proxy in front of the server
  // whose own login has lapsed, and is left to the caller as a refusal.
  const location = response.headers.get('location');
  if (!options.authenticated && response.status >= 300 && response.status < 400 && location) {
    await response.body?.cancel();
    throw new RedirectedAddressError(server.url, location);
  }
  return response;
}

function isHtmlResponse(response: Response): boolean {
  return (response.headers.get('content-type') ?? '').toLowerCase().startsWith('text/html');
}

/**
 * Whether something other than switch-core answered a `/gateway` call: every
 * answer the management API gives is JSON, its 404 included, so a page that
 * comes back successfully (a catch-all serving a web app) or as a 404 (a proxy
 * with no route for the path) is not from it. A proxy's 502 page means the
 * server is down, which the caller reports as it is. A route that serves
 * uploaded files answers a page that someone uploaded with 200.
 */
function answeredWithPage(response: Response, servesFiles: boolean): boolean {
  return isHtmlResponse(response) && ((response.ok && !servesFiles) || response.status === 404);
}

/** The `retryable` beside `detail` in a coded refusal, or undefined without one. */
function parseErrorRetryable(body: string): boolean | undefined {
  if (!body) return undefined;
  try {
    const parsed = JSON.parse(body) as { retryable?: unknown };
    return typeof parsed.retryable === 'boolean' ? parsed.retryable : undefined;
  } catch {
    return undefined;
  }
}

/** How long a gateway call waits for its answer. */
const REQUEST_TIMEOUT_MS = 30_000;
/** How long a call known to take longer waits, as the dashboard waits for one
 * (`LONG_REQUEST_TIMEOUT_MS` in `gateway/src/data/gatewayFetch.ts`). */
const LONG_REQUEST_TIMEOUT_MS = 120_000;

export async function gatewayFetch(
  server: SwitchServer,
  path: string,
  options: FetchOptions & { long?: true }
): Promise<Response> {
  const { long, ...request } = options;
  const response = await gatewayRequest(server, path, {
    ...request,
    signal: AbortSignal.timeout(long ? LONG_REQUEST_TIMEOUT_MS : REQUEST_TIMEOUT_MS),
  });
  if (!response.ok) {
    const body = await response.text().catch(() => '');
    // A page of markup says nothing a person can read in a sentence; the body
    // is still kept whole on the error for whoever reads it.
    const shown = isHtmlResponse(response) ? '' : body;
    throw new GatewayError(
      'http',
      `Switch gateway returned ${response.status}${shown ? `: ${shown}` : ''}`,
      response.status,
      parseErrorDetail(body),
      parseErrorCode(body),
      body,
      parseErrorRetryable(body)
    );
  }
  return response;
}

export async function fetchAuthConfig(server: SwitchServer): Promise<SwitchAuthConfig> {
  const res = await gatewayFetch(server, '/auth/config', { authenticated: false });
  const json = (await res.json()) as {
    password_login_enabled: boolean;
    oidc_enabled: boolean;
    oidc_provider_label: string | null;
    signup_enabled?: boolean;
    account_deletion_enabled?: boolean;
    test_account_reset_enabled?: boolean;
    oidc_login_options?: { id: string; label: string }[];
    oidc_browser_handoff?: boolean;
    sign_in_provider?: unknown;
    deployment_kind?: unknown;
  };
  return {
    passwordLoginEnabled: json.password_login_enabled,
    oidcEnabled: json.oidc_enabled,
    oidcProviderLabel: json.oidc_provider_label,
    signupEnabled: json.signup_enabled === true,
    accountDeletionEnabled: json.account_deletion_enabled === true,
    testAccountResetEnabled: json.test_account_reset_enabled === true,
    // Absent on servers predating them: one button, in the app's own window.
    oidcLoginOptions: (json.oidc_login_options ?? []).map(({ id, label }) => ({ id, label })),
    oidcBrowserHandoff: json.oidc_browser_handoff === true,
    signInProvider:
      json.sign_in_provider === 'workos' || json.sign_in_provider === 'oidc'
        ? json.sign_in_provider
        : null,
    // Absent on a server predating it, whose kind is then worked out as before.
    deploymentKind: asDeploymentKind(json.deployment_kind),
  };
}

type TrustSettingsJson = {
  endpoint: string;
  policy_id: string | null;
  has_api_key: boolean;
  api_key_last4: string | null;
  enabled: boolean;
};

function mapTrustSettings(json: TrustSettingsJson): TrustSettings {
  return {
    endpoint: json.endpoint,
    policyId: json.policy_id,
    hasApiKey: json.has_api_key,
    apiKeyLast4: json.api_key_last4,
    enabled: json.enabled,
  };
}

/** Switch Trust's one server-global settings row, admin-only
 * (`GET /trust-settings`). */
export async function fetchTrustSettings(server: SwitchServer): Promise<TrustSettings> {
  const res = await gatewayFetch(server, '/trust-settings', { authenticated: true });
  return mapTrustSettings((await res.json()) as TrustSettingsJson);
}

type WorkspaceGuardrailsJson = {
  checking: boolean;
  policy_id: string | null;
  policy_name: string | null;
  policy_url: string | null;
};

/** The policy that checks the selected workspace's messages, for anyone in it
 * (`GET /workspace/guardrails`). */
export async function fetchWorkspaceGuardrails(server: SwitchServer): Promise<WorkspaceGuardrails> {
  const res = await gatewayFetch(server, '/workspace/guardrails', { authenticated: true });
  const json = (await res.json()) as WorkspaceGuardrailsJson;
  return {
    checking: json.checking,
    policyId: json.policy_id,
    policyName: json.policy_name,
    policyUrl: json.policy_url,
  };
}

/** Save Switch Trust's settings, admin-only (`PUT /trust-settings`).
 * `params.apiKey` left unset leaves whatever key is already stored
 * untouched — see {@link UpdateTrustSettingsParams}. */
export async function updateTrustSettings(
  server: SwitchServer,
  params: Omit<UpdateTrustSettingsParams, 'serverId'>
): Promise<TrustSettings> {
  const res = await gatewayFetch(server, '/trust-settings', {
    authenticated: true,
    method: 'PUT',
    body: {
      endpoint: params.endpoint,
      policy_id: params.policyId,
      ...(params.apiKey !== undefined ? { api_key: params.apiKey } : {}),
    },
  });
  return mapTrustSettings((await res.json()) as TrustSettingsJson);
}

/** Turn Switch Trust off, admin-only (`DELETE /trust-settings`). */
export async function clearTrustSettings(server: SwitchServer): Promise<TrustSettings> {
  const res = await gatewayFetch(server, '/trust-settings', {
    authenticated: true,
    method: 'DELETE',
  });
  return mapTrustSettings((await res.json()) as TrustSettingsJson);
}

/** The decision settings of the workspace the session selects, its admins
 * only (`GET /decision-settings`). */
export async function fetchDecisionSettings(server: SwitchServer): Promise<DecisionSettings> {
  const res = await gatewayFetch(server, '/decision-settings', { authenticated: true });
  return decisionSettingsFromJson((await res.json()) as DecisionSettingsJson);
}

/** Save the selected workspace's decision settings (`PUT /decision-settings`):
 * the server's model, or the workspace's own endpoint where the server takes one. */
export async function updateDecisionSettings(
  server: SwitchServer,
  input: DecisionSettingsInput
): Promise<DecisionSettings> {
  const res = await gatewayFetch(server, '/decision-settings', {
    authenticated: true,
    method: 'PUT',
    body: decisionSettingsBody(input),
  });
  return decisionSettingsFromJson((await res.json()) as DecisionSettingsJson);
}

/** Run one sample decision against the endpoint as entered, or the server's
 * model (`POST /decision-settings/test`). A failed decision is an answer, not
 * an error: it comes back with `ok` false. */
export async function testDecisionSettings(
  server: SwitchServer,
  input: DecisionTestInput
): Promise<DecisionTestOutcome> {
  const res = await gatewayFetch(server, '/decision-settings/test', {
    authenticated: true,
    method: 'POST',
    body: decisionSettingsBody(input),
  });
  return decisionTestOutcomeFromJson((await res.json()) as DecisionTestJson);
}

/** The routing every room of the selected workspace follows until it chooses
 * its own (`GET /decision-settings/default-routing`), its admins only. */
export async function fetchDefaultRouting(server: SwitchServer): Promise<DefaultRouting> {
  const res = await gatewayFetch(server, '/decision-settings/default-routing', {
    authenticated: true,
  });
  return defaultRoutingFromJson((await res.json()) as DefaultRoutingJson);
}

/** Set the selected workspace's default routing, or null to follow the
 * server's (`PUT /decision-settings/default-routing`). */
export async function updateDefaultRouting(
  server: SwitchServer,
  mode: DefaultRoutingMode | null
): Promise<DefaultRouting> {
  const res = await gatewayFetch(server, '/decision-settings/default-routing', {
    authenticated: true,
    method: 'PUT',
    body: { mode },
  });
  return defaultRoutingFromJson((await res.json()) as DefaultRoutingJson);
}

type ServerDeclarationJson = {
  version: string | null;
  contracts: Record<string, { speaks: number; accepts: number }>;
};

type UserResponseJson = {
  id: string;
  name: string;
  email: string;
  role: string;
  server?: ServerDeclarationJson | null;
  has_password?: boolean;
  telemetry_user_id?: unknown;
};

/**
 * A server declaration, or null when this server did not make one.
 *
 * Validated rather than trusted: a malformed block reads as *unknown* instead
 * of a half-populated declaration, because a version we invented is worse than
 * one we admit we do not have (CHOO-1865).
 */
function mapServerDeclaration(raw: unknown): SwitchServerDeclaration | null {
  if (raw === null || typeof raw !== 'object') return null;
  const candidate = raw as Partial<ServerDeclarationJson>;
  if (typeof candidate.contracts !== 'object' || candidate.contracts === null) return null;
  const version = typeof candidate.version === 'string' ? candidate.version : null;
  return { version, contracts: candidate.contracts };
}

function mapUser(json: UserResponseJson): SwitchUser {
  return {
    id: json.id,
    name: json.name,
    email: json.email,
    role: json.role,
    server: mapServerDeclaration(json.server ?? null),
    ...(json.has_password !== undefined ? { hasPassword: json.has_password } : {}),
    telemetryUserId: typeof json.telemetry_user_id === 'string' ? json.telemetry_user_id : null,
  };
}

const featureFlagsResponseSchema = z.object({
  flags: z.array(z.object({ key: z.string(), enabled: z.boolean() })),
});

/** The server's feature flags, which its deployment sets and nothing can change. */
export async function fetchFeatureFlags(server: SwitchServer): Promise<RemoteFeatureFlag[]> {
  const res = await gatewayFetch(server, '/feature-flags', { authenticated: true });
  return featureFlagsResponseSchema.parse(await res.json()).flags;
}

/**
 * Delete the signed-in account on this server, confirmed by its email. A
 * refusal (the only admin of a shared workspace, the server's own admin, …) is
 * raised with the server's own reason, which says what to do first. While its
 * cloud box is still being removed the server answers with what it waits on,
 * having deleted nothing else yet, and asking again carries on, as the
 * dashboard's deletion does; a server older than that answer finished whenever
 * it answered at all.
 */
export async function deleteMyAccount(
  server: SwitchServer,
  email: string
): Promise<TestAccountResetProgress> {
  return askWithProgress(server, '/auth/me?progress=1', 'DELETE', email);
}

/**
 * Wipe the signed-in account and everything it owns on a server that allows
 * test-account resets, confirmed by its email. A server that does not, or
 * refuses, is raised with its own reason. While a cloud machine is still being
 * torn down the server answers with what it waits on; a server older than that
 * answer finished whenever it answered at all.
 */
export async function resetMyTestAccount(
  server: SwitchServer,
  email: string
): Promise<TestAccountResetProgress> {
  return askWithProgress(server, '/auth/me/reset-test-account', 'POST', email);
}

/** Ask for a deletion or reset confirmed by email, and read how far it got. */
async function askWithProgress(
  server: SwitchServer,
  path: string,
  method: 'DELETE' | 'POST',
  email: string
): Promise<TestAccountResetProgress> {
  let response: Response;
  try {
    response = await gatewayFetch(server, path, { authenticated: true, method, body: { email } });
  } catch (error) {
    if (error instanceof GatewayError && error.detail) throw new Error(error.detail);
    throw error;
  }
  const body = (await response.json().catch(() => ({}))) as {
    finished?: unknown;
    waiting?: unknown;
  };
  if (body.finished === false) {
    return {
      finished: false,
      waiting: typeof body.waiting === 'string' && body.waiting ? body.waiting : null,
    };
  }
  return { finished: true, waiting: null };
}

/**
 * Change the signed-in person's display name (`PATCH /auth/me`), resolving to
 * the user as the server now has it. A refusal surfaces in the server's words.
 */
export async function updateMyName(server: SwitchServer, name: string): Promise<SwitchUser> {
  try {
    const res = await gatewayFetch(server, '/auth/me', {
      authenticated: true,
      method: 'PATCH',
      body: { name },
    });
    return mapUser((await res.json()) as UserResponseJson);
  } catch (error) {
    if (error instanceof GatewayError && error.detail) throw new Error(error.detail);
    throw error;
  }
}

/**
 * Change the signed-in person's password (`PUT /auth/me/password`). Refused
 * with the server's reason, such as a wrong current password. An account made
 * through single sign-on has no password to change; the server says so on the
 * user (`hasPassword`), and Settings offers no change for one.
 *
 * The server ends every session on a password change, the one that made it
 * included, and answers with a new session cookie for this caller. Keeping it
 * is what leaves Console signed in: the stored cookie is now refused. A server
 * that sends none leaves the old one, and the next call finds it signed out.
 *
 * Failing to keep the new cookie is not a failed change: the password has
 * changed by then, so it is reported as what it is, with what to do next.
 */
export async function changeMyPassword(
  server: SwitchServer,
  currentPassword: string,
  newPassword: string
): Promise<void> {
  let res: Response;
  try {
    res = await gatewayFetch(server, '/auth/me/password', {
      authenticated: true,
      method: 'PUT',
      body: { current_password: currentPassword, new_password: newPassword },
    });
  } catch (error) {
    if (error instanceof GatewayError && error.detail) throw new Error(error.detail);
    throw error;
  }
  const cookie = extractAuthCookie(res.headers.getSetCookie());
  if (!cookie) return;
  try {
    await setSessionCookie(server.id, cookie);
  } catch (cause) {
    throw new PasswordChangedSessionNotSavedError(cause);
  }
}

/**
 * The password changed, but Console could not keep the session the server
 * answered with. Named, so the window says it as it is rather than leading
 * with "Could not change your password", which would leave the person
 * believing the old password still works.
 */
export class PasswordChangedSessionNotSavedError extends Error {
  constructor(cause: unknown) {
    super(
      'Your password was changed, but Console couldn’t save its new session. Sign in again with your new password.',
      { cause }
    );
    this.name = 'PasswordChangedSessionNotSavedError';
  }
}

/** Short, because it stands in front of a status read that would otherwise answer at once. */
const PROBE_TIMEOUT_MS = 5_000;

/**
 * Whether the server answers at all, asked without a session. Any answer
 * counts, a refusal included; only a request that never got one is raised, as
 * the `network` {@link GatewayError} that says why.
 */
export async function probeGateway(server: SwitchServer): Promise<void> {
  try {
    const res = await gatewayRequest(server, '/auth/config', {
      authenticated: false,
      signal: AbortSignal.timeout(PROBE_TIMEOUT_MS),
    });
    await res.body?.cancel();
  } catch (cause) {
    if (cause instanceof GatewayError && cause.kind !== 'network') return;
    throw cause;
  }
}

export async function fetchMe(server: SwitchServer): Promise<SwitchUser> {
  const res = await gatewayFetch(server, '/auth/me', { authenticated: true });
  return mapUser((await res.json()) as UserResponseJson);
}

const browserHandoffSchema = z.object({ path: z.string(), expires_at: z.string() });

/**
 * A one-time link that opens `next` (a dashboard path, with its query and
 * fragment) in a browser signed in as this session's account
 * (`POST /auth/handoff`). Console's own session never leaves Console: the
 * browser redeems the link for a session of its own. `path` carries the code
 * in its fragment, so never log it.
 */
export async function mintBrowserHandoff(
  server: SwitchServer,
  next: string
): Promise<{ path: string; expiresAt: string }> {
  const res = await gatewayFetch(server, '/auth/handoff', {
    authenticated: true,
    method: 'POST',
    body: { next },
  });
  const minted = browserHandoffSchema.parse(await res.json());
  return { path: minted.path, expiresAt: minted.expires_at };
}

/** A tenant the signed-in user belongs to, as `GET /tenants` reports it. */
export type RemoteTenant = {
  id: string;
  slug: string;
  name: string;
  role: WorkspaceRole;
  /** Null on a server from before organizations, which reports none. */
  organizationId: string | null;
  organizationRole: OrganizationRole | null;
};

type TenantJson = {
  id: string;
  slug: string;
  name: string;
  role: string;
  organization_id?: string | null;
  organization_role?: string | null;
};

function mapRole(raw: unknown): WorkspaceRole {
  // A server from before `owner` merged into `admin` still reports it.
  if (raw === 'owner') return 'admin';
  if (raw === 'admin' || raw === 'member') return raw;
  throw new GatewayError('http', `Switch server reported an unknown workspace role: ${raw}`);
}

function mapOrganizationRole(raw: unknown): OrganizationRole | null {
  if (raw === undefined || raw === null) return null;
  if (raw === 'org_admin' || raw === 'member') return raw;
  throw new GatewayError('http', `Switch server reported an unknown organization role: ${raw}`);
}

function mapTenant(json: TenantJson): RemoteTenant {
  return {
    id: json.id,
    slug: json.slug,
    name: json.name,
    role: mapRole(json.role),
    organizationId: json.organization_id ?? null,
    organizationRole: mapOrganizationRole(json.organization_role),
  };
}

/**
 * The tenants the signed-in user belongs to. Answered without a tenant being
 * selected on the session, which is what makes it the entry point: a user with
 * several memberships has none selected until they pick one.
 */
export async function fetchTenants(server: SwitchServer): Promise<RemoteTenant[]> {
  const res = await gatewayFetch(server, '/tenants', { authenticated: true });
  return ((await res.json()) as TenantJson[]).map(mapTenant);
}

/**
 * The names of the organizations the signed-in user belongs to, by id. Like
 * `GET /tenants` it needs no tenant selected.
 */
export async function fetchOrganizationNames(server: SwitchServer): Promise<Map<string, string>> {
  const res = await gatewayFetch(server, '/organizations', { authenticated: true });
  const json = (await res.json()) as Array<{ id: string; name: string }>;
  return new Map(json.map((o) => [o.id, o.name]));
}

/**
 * Create an organization on this server, with a first workspace of the same
 * name, owned by the signed-in user. Answers with that workspace.
 *
 * A server from before organizations has no `POST /organizations`, and is
 * asked for a workspace through `POST /tenants` instead, as it always was.
 *
 * The gateway derives the slug from the name and refuses a name whose slug is
 * already taken, so the caller shows that refusal rather than retrying under a
 * name the user did not choose.
 *
 * Creating it in the account every Switch product shares can take the server
 * up to 90 seconds, so this waits as long as the dashboard does: giving up
 * sooner reports a failure for an organization still being made, and trying
 * again is then refused for the name it already has. There it may also need
 * the person to sign in again first, raised as
 * {@link DirectorySignInRequiredError}.
 */
export async function createOrganization(
  server: SwitchServer,
  name: string
): Promise<RemoteTenant> {
  let res: Response;
  try {
    res = await gatewayFetch(server, '/organizations', {
      authenticated: true,
      method: 'POST',
      body: { name },
      long: true,
    });
  } catch (cause) {
    const signInAgain = directorySignInRequired(cause);
    if (signInAgain !== null) throw signInAgain;
    if (!(cause instanceof GatewayError && cause.status === 404)) throw cause;
    const legacy = await gatewayFetch(server, '/tenants', {
      authenticated: true,
      method: 'POST',
      body: { name },
    });
    return mapTenant((await legacy.json()) as TenantJson);
  }
  const json = (await res.json()) as { workspace: TenantJson };
  return mapTenant(json.workspace);
}

/**
 * The organizations the signed-in account may leave, being in none of their
 * workspaces (see {@link OrganizationsWithoutWorkspace}). Like
 * `GET /organizations` it needs no workspace selected. A server older than the
 * route answers `unsupported`; every other refusal is raised.
 */
export async function fetchOrganizationsWithoutWorkspace(
  server: SwitchServer
): Promise<OrganizationsWithoutWorkspace> {
  let res: Response;
  try {
    res = await gatewayFetch(server, '/organizations/without-workspace', { authenticated: true });
  } catch (cause) {
    if (isNotFound(cause)) return { kind: 'unsupported' };
    throw cause;
  }
  const json = (await res.json()) as unknown;
  if (
    !Array.isArray(json) ||
    !json.every(
      (each: { id?: unknown; name?: unknown }) =>
        typeof each?.id === 'string' && typeof each.name === 'string'
    )
  ) {
    throw new GatewayError(
      'http',
      `${server.name} sent a list of organizations Switch Console can't read.`
    );
  }
  return {
    kind: 'listed',
    organizations: (json as OrganizationWithoutWorkspace[]).map(({ id, name }) => ({ id, name })),
  };
}

const organizationListSchema = z.array(z.object({ id: z.string(), name: z.string() }));

/**
 * The organizations the signed-in account belongs to on `server`, as Settings
 * → Account lists them: those of the workspaces it may enter, then those it is
 * in none of the workspaces of, each once. Like `GET /organizations` it needs
 * no workspace selected. A server older than organizations answers
 * `unsupported`; one older than the second list contributes only the first.
 */
export async function fetchMyOrganizations(server: SwitchServer): Promise<MyOrganizations> {
  let res: Response;
  try {
    res = await gatewayFetch(server, '/organizations', { authenticated: true });
  } catch (cause) {
    if (isNotFound(cause)) return { kind: 'unsupported' };
    throw cause;
  }
  const entered = organizationListSchema.safeParse(await res.json());
  if (!entered.success) {
    throw new GatewayError(
      'http',
      `${server.name} sent a list of organizations Switch Console can't read.`
    );
  }
  const withoutWorkspace = await fetchOrganizationsWithoutWorkspace(server);
  const organizations = entered.data.map(({ id, name }) => ({ id, name, inWorkspace: true }));
  const listed = new Set(organizations.map((organization) => organization.id));
  if (withoutWorkspace.kind === 'listed') {
    for (const { id, name } of withoutWorkspace.organizations) {
      if (listed.has(id)) continue;
      listed.add(id);
      organizations.push({ id, name, inWorkspace: false });
    }
  }
  return { kind: 'listed', organizations };
}

const leavePreviewSchema = z.object({
  organization: z.object({ id: z.string(), name: z.string() }),
  linked: z.boolean(),
  workspaces: z.array(
    z.object({
      id: z.string(),
      name: z.string(),
      handed_over_to: z.object({ id: z.string(), name: z.string(), email: z.string() }).nullable(),
    })
  ),
  belongings: z.object({
    agents: z.array(z.string()),
    machines: z.number(),
    cloud_boxes: z.number(),
    service_connections: z.number(),
    rooms_kept: z.number(),
    handed_over: z.record(z.string(), z.number()),
  }),
  refusal: z.string().nullable(),
});

/**
 * What leaving `organizationId` would do, before anything changes
 * (`GET /organizations/{id}/leave`): the workspaces left and who receives what
 * the account owns in each, what would be deleted, whether it is left in
 * Switch Trust too, and the refusal that would stop it now.
 *
 * A server older than the preview has only the `POST` on that path and
 * answers 405, read as `unsupported`. A 404 is the server saying the account
 * is not a member, and is raised like every other refusal.
 */
export async function fetchLeavePreview(
  server: SwitchServer,
  organizationId: string
): Promise<LeaveOrganizationPreviewResult> {
  let res: Response;
  try {
    res = await gatewayFetch(server, `/organizations/${encodeURIComponent(organizationId)}/leave`, {
      authenticated: true,
    });
  } catch (cause) {
    if (cause instanceof GatewayError && cause.status === 405) return { kind: 'unsupported' };
    throw cause;
  }
  const parsed = leavePreviewSchema.safeParse(await res.json());
  if (!parsed.success) {
    throw new GatewayError(
      'http',
      `${server.name} sent an answer about leaving the organization that Switch Console can't read.`
    );
  }
  const json = parsed.data;
  return {
    kind: 'preview',
    preview: {
      organization: json.organization,
      linked: json.linked,
      workspaces: json.workspaces.map((workspace) => ({
        id: workspace.id,
        name: workspace.name,
        handedOverTo: workspace.handed_over_to,
      })),
      belongings: {
        agents: json.belongings.agents,
        machines: json.belongings.machines,
        cloudBoxes: json.belongings.cloud_boxes,
        serviceConnections: json.belongings.service_connections,
        roomsKept: json.belongings.rooms_kept,
        handedOver: json.belongings.handed_over,
      },
      refusal: json.refusal,
    },
  };
}

/**
 * Leave an organization. `deleteOwned` confirms deleting the agents, devices
 * and Cloud machine the account has in its workspaces, as the preview listed
 * them; without it the server refuses, 409 `owns_agents`, while there are any.
 * It also refuses, 409, with its reason (the last Org Admin, the last admin of
 * a workspace with other people); 503 when it couldn't reach the account
 * every Switch product shares, nothing changed; and 404 when the account is
 * not a member. Leaving can tear down a Cloud machine, so it waits as long as
 * the dashboard does.
 *
 * When the session's workspace was one of the organization's, the server
 * re-mints the session onto another workspace or none, which is kept here so
 * the next call is not made for a workspace the account has left.
 */
export async function leaveOrganization(
  server: SwitchServer,
  organizationId: string,
  deleteOwned: boolean
): Promise<LeftOrganization> {
  const res = await gatewayFetch(
    server,
    `/organizations/${encodeURIComponent(organizationId)}/leave?delete_owned=${deleteOwned}`,
    { authenticated: true, method: 'POST', long: true }
  );
  const cookie = extractAuthCookie(res.headers.getSetCookie());
  if (cookie) await setSessionCookie(server.id, cookie);
  const json = (await res.json().catch(() => null)) as { warning?: unknown } | null;
  return { warning: typeof json?.warning === 'string' ? json.warning : null };
}

/**
 * Add a workspace to the organization of the workspace the session selects,
 * owned by the signed-in user. The gateway allows it to an `org_admin` only,
 * and leaves the session's selection where it was.
 *
 * Call it through the session seam scoped to a workspace of that organization:
 * the organization is read from the selection, not named in the call.
 */
export async function createOrganizationWorkspace(
  server: SwitchServer,
  name: string
): Promise<RemoteTenant> {
  const res = await gatewayFetch(server, '/organizations/current/workspaces', {
    authenticated: true,
    method: 'POST',
    body: { name },
  });
  return mapTenant((await res.json()) as TenantJson);
}

/**
 * Select a tenant for this server's session, persisting the re-minted cookie.
 *
 * One session holds one selected tenant, so this is what makes a call scoped to
 * a particular workspace rather than to whichever one was picked last. The
 * gateway verifies membership before it mints, so a refusal here is a real
 * answer — it is raised rather than swallowed, because the alternative is
 * issuing the caller's next request against somebody else's workspace.
 */
export async function switchTenant(server: SwitchServer, tenantId: string): Promise<void> {
  const res = await gatewayFetch(server, `/tenants/${encodeURIComponent(tenantId)}/switch`, {
    authenticated: true,
    method: 'POST',
  });
  const cookie = extractAuthCookie(res.headers.getSetCookie());
  if (!cookie) {
    throw new GatewayError(
      'http',
      `${server.name} accepted the workspace selection but returned no session cookie.`
    );
  }
  await setSessionCookie(server.id, cookie);
}

/**
 * Accept an invitation to a workspace, joining it.
 *
 * The token goes in the body, never the path: it is a bearer credential. The
 * gateway answers with a session cookie scoped to the workspace joined, which
 * is kept for the same reason `switchTenant` keeps its own — the next call made
 * for that workspace has to reach it, not whichever one was selected before.
 *
 * Accepting an invitation to a workspace the account is already in is not an
 * error: the gateway returns the existing membership and spends nothing.
 */
export async function acceptInvitation(server: SwitchServer, token: string): Promise<RemoteTenant> {
  const res = await gatewayFetch(server, '/invitations/accept', {
    authenticated: true,
    method: 'POST',
    body: { token },
  });
  return joinedTenant(server, res);
}

/**
 * Accept an invitation addressed to the signed-in account, by id.
 *
 * Answers exactly as {@link acceptInvitation} does, session cookie included:
 * the server switches the session into the workspace it joined.
 */
export async function acceptPendingInvitation(
  server: SwitchServer,
  tenantId: string,
  invitationId: string
): Promise<RemoteTenant> {
  const res = await gatewayFetch(server, '/invitations/mine/accept', {
    authenticated: true,
    method: 'POST',
    body: { tenant_id: tenantId, invitation_id: invitationId },
  });
  return joinedTenant(server, res);
}

type PendingInvitationJson = {
  id: string;
  tenant_id: string;
  tenant_slug: string;
  tenant_name: string;
  role: string;
  expires_at: string;
  invited_by: string;
  created_at: string;
};

/**
 * The invitations addressed to the signed-in account, in workspaces it is not in.
 *
 * A 404 is a server from before the route existed, and is answered as
 * `unsupported` rather than raised: the account is signed in and the rest of
 * the server works, so it is a feature the server lacks, not a failure. Every
 * other refusal is raised.
 */
export async function fetchPendingInvitations(server: SwitchServer): Promise<PendingInvitations> {
  let res: Response;
  try {
    res = await gatewayFetch(server, '/invitations/mine', { authenticated: true });
  } catch (cause) {
    if (cause instanceof GatewayError && cause.status === 404) return { kind: 'unsupported' };
    const unconfirmed = emailUnconfirmed(cause);
    if (unconfirmed !== null) return unconfirmed;
    throw cause;
  }
  const json = (await res.json()) as PendingInvitationJson[];
  return {
    kind: 'listed',
    invitations: json.map((i) => ({
      id: i.id,
      tenantId: i.tenant_id,
      workspaceName: i.tenant_name,
      role: mapRole(i.role),
      expiresAt: isoTimestamp(i.expires_at),
      invitedBy: i.invited_by,
    })),
  };
}

/**
 * The server's refusal to say, while the account hasn't confirmed its e-mail
 * address, which invitations or workspaces that address would open: a state
 * of the account the views explain, not a failure. Null for anything else.
 */
function emailUnconfirmed(cause: unknown): { kind: 'email_unverified'; message: string } | null {
  if (!(cause instanceof GatewayError) || cause.code !== 'email_unverified') return null;
  return {
    kind: 'email_unverified',
    message: cause.detail ?? 'Confirm your e-mail address first.',
  };
}

/**
 * Mail the signed-in account a link confirming its e-mail address, or learn
 * that one went out moments ago. The link opens the server's dashboard. A
 * limit on links refuses with 429, its `code` `daily_limit`,
 * `too_many_unanswered` or `server_limit` and its `detail` saying what to do.
 */
export async function requestEmailConfirmation(
  server: SwitchServer
): Promise<EmailConfirmationRequested> {
  const res = await gatewayFetch(server, '/auth/email/confirmation', {
    authenticated: true,
    method: 'POST',
  });
  const json = (await res.json()) as {
    status: 'sent' | 'already_sent';
    email: string;
    retry_after_seconds: number;
  };
  return { status: json.status, email: json.email, retryAfterSeconds: json.retry_after_seconds };
}

async function joinedTenant(server: SwitchServer, res: Response): Promise<RemoteTenant> {
  const json = (await res.json()) as TenantJson;
  const cookie = extractAuthCookie(res.headers.getSetCookie());
  if (!cookie) {
    throw new GatewayError(
      'http',
      `${server.name} accepted the invitation but returned no session cookie.`
    );
  }
  await setSessionCookie(server.id, cookie);
  return mapTenant(json);
}

type InvitationJson = {
  id: string;
  role: string;
  email: string | null;
  expires_at: string;
  uses_remaining: number;
  revoked_at: string | null;
  created_at: string;
};

/**
 * A gateway timestamp as ISO 8601.
 *
 * The invitation routes write Python's `str(datetime)`, with a space where ISO
 * has a `T`. Normalised here so every reader downstream can hand it to `Date`;
 * one that still does not parse is raised, since showing an expiry of "Invalid
 * Date" would leave an admin unable to tell a live invitation from a dead one.
 */
function isoTimestamp(raw: string): string {
  const parsed = new Date(raw.replace(' ', 'T'));
  if (Number.isNaN(parsed.getTime())) {
    throw new GatewayError('http', `Switch server reported an unreadable timestamp: ${raw}`);
  }
  return parsed.toISOString();
}

/** `raw` as `isoTimestamp` writes it, or as it came when it does not parse:
 * a room with an odd date still belongs in the list. */
function isoTimestampOr(raw: string): string {
  const parsed = new Date(raw.replace(' ', 'T'));
  return Number.isNaN(parsed.getTime()) ? raw : parsed.toISOString();
}

function mapInvitation(json: InvitationJson): Invitation {
  return {
    id: json.id,
    role: mapRole(json.role),
    email: json.email,
    expiresAt: isoTimestamp(json.expires_at),
    usesRemaining: json.uses_remaining,
    revokedAt: json.revoked_at === null ? null : isoTimestamp(json.revoked_at),
    createdAt: isoTimestamp(json.created_at),
  };
}

function mapDelivery(raw: unknown): InvitationEmailDelivery {
  // A server older than e-mailed invitations leaves the field out. Refusing it
  // would lose the link of an invitation the server has already made.
  if (raw === undefined) return 'unsupported';
  if (raw === 'sent' || raw === 'not_configured' || raw === 'failed' || raw === 'not_requested') {
    return raw;
  }
  throw new GatewayError('http', `Switch server reported an unknown e-mail delivery: ${raw}`);
}

/**
 * The workspaces open to the domain of the signed-in account's address.
 *
 * A server without the route answers 404, which is read as unable to say
 * rather than as none.
 */
export async function fetchJoinableWorkspaces(server: SwitchServer): Promise<JoinableWorkspaces> {
  let res: Response;
  try {
    res = await gatewayFetch(server, '/joinable-tenants', { authenticated: true });
  } catch (cause) {
    if (cause instanceof GatewayError && cause.status === 404) return { kind: 'unsupported' };
    const unconfirmed = emailUnconfirmed(cause);
    if (unconfirmed !== null) return unconfirmed;
    throw cause;
  }
  const json = (await res.json()) as {
    tenant_id: string;
    tenant_name: string;
    organization_name?: string | null;
    domain: string;
  }[];
  return {
    kind: 'listed',
    workspaces: json.map((w) => ({
      tenantId: w.tenant_id,
      workspaceName: w.tenant_name,
      organizationName: w.organization_name ?? null,
      domain: w.domain,
    })),
  };
}

/**
 * Join a workspace open to the account's domain, and switch the session into
 * it — the same scoped cookie accepting an invitation stores.
 */
export async function joinWorkspaceByDomain(
  server: SwitchServer,
  tenantId: string
): Promise<RemoteTenant> {
  const res = await gatewayFetch(server, `/joinable-tenants/${encodeURIComponent(tenantId)}/join`, {
    authenticated: true,
    method: 'POST',
  });
  return joinedTenant(server, res);
}

function joinDomainsPath(tenantId: string): string {
  return `/tenants/${encodeURIComponent(tenantId)}/join-domains`;
}

/** The domains a workspace is open to. Admins only. */
export async function fetchJoinDomains(
  server: SwitchServer,
  tenantId: string
): Promise<WorkspaceJoinDomains> {
  let res: Response;
  try {
    res = await gatewayFetch(server, joinDomainsPath(tenantId), { authenticated: true });
  } catch (cause) {
    if (cause instanceof GatewayError && cause.status === 404) return { kind: 'unsupported' };
    throw cause;
  }
  const json = (await res.json()) as {
    domains: { domain: string }[];
    own_domain: string;
    own_domain_refusal: string | null;
  };
  return {
    kind: 'listed',
    domains: json.domains.map((d) => d.domain),
    ownDomain: json.own_domain,
    ownDomainRefusal: json.own_domain_refusal,
  };
}

export async function addJoinDomain(
  server: SwitchServer,
  tenantId: string,
  domain: string
): Promise<void> {
  await gatewayFetch(server, joinDomainsPath(tenantId), {
    authenticated: true,
    method: 'POST',
    body: { domain },
  });
}

export async function removeJoinDomain(
  server: SwitchServer,
  tenantId: string,
  domain: string
): Promise<void> {
  await gatewayFetch(server, `${joinDomainsPath(tenantId)}/${encodeURIComponent(domain)}`, {
    authenticated: true,
    method: 'DELETE',
  });
}

function invitationsPath(tenantId: string): string {
  return `/tenants/${encodeURIComponent(tenantId)}/invitations`;
}

/** Every invitation to a workspace, revoked and spent ones included. Admins only. */
export async function fetchInvitations(
  server: SwitchServer,
  tenantId: string
): Promise<Invitation[]> {
  const res = await gatewayFetch(server, invitationsPath(tenantId), { authenticated: true });
  return ((await res.json()) as InvitationJson[]).map(mapInvitation);
}

/**
 * Mint an invitation to a workspace, and e-mail it when it names an address
 * and the server has mail set up.
 *
 * The token comes back once, here, and never again: the server stores a hash.
 */
export async function createInvitation(
  server: SwitchServer,
  tenantId: string,
  params: {
    role: WorkspaceRole;
    email: string | null;
    expiresInHours: number;
    usesRemaining: number;
  }
): Promise<{ invitation: Invitation; token: string; emailDelivery: InvitationEmailDelivery }> {
  const res = await gatewayFetch(server, invitationsPath(tenantId), {
    authenticated: true,
    method: 'POST',
    body: {
      role: params.role,
      email: params.email,
      expires_in_hours: params.expiresInHours,
      uses_remaining: params.usesRemaining,
    },
  });
  const json = (await res.json()) as InvitationJson & { token: string; email_delivery?: string };
  return {
    invitation: mapInvitation(json),
    token: json.token,
    emailDelivery: mapDelivery(json.email_delivery),
  };
}

export async function revokeInvitation(
  server: SwitchServer,
  tenantId: string,
  invitationId: string
): Promise<Invitation> {
  const res = await gatewayFetch(
    server,
    `${invitationsPath(tenantId)}/${encodeURIComponent(invitationId)}`,
    { authenticated: true, method: 'DELETE' }
  );
  return mapInvitation((await res.json()) as InvitationJson);
}

/**
 * The organization of the workspace the session is bound to, where its
 * members come from the account every Switch product shares; null where they
 * do not, where the workspace is in no organization, and on a server older
 * than the route. Each of those invites with the workspace's own links.
 */
export async function fetchDirectoryOrganization(
  server: SwitchServer
): Promise<InvitingOrganization | null> {
  let res: Response;
  try {
    res = await gatewayFetch(server, '/organizations/current', { authenticated: true });
  } catch (cause) {
    if (isNotFound(cause)) return null;
    throw cause;
  }
  const json = (await res.json()) as Record<string, unknown>;
  const flag = (key: string): boolean => {
    const value = json[key];
    if (typeof value !== 'boolean') {
      throw new GatewayError(
        'http',
        `${server.name} reported an unreadable ${key}: ${String(value)}`
      );
    }
    return value;
  };
  if (!flag('members_from_directory')) return null;
  if (typeof json.id !== 'string' || typeof json.name !== 'string') {
    throw new GatewayError(
      'http',
      `${server.name} reported an organization without an id or a name`
    );
  }
  return {
    id: json.id,
    name: json.name,
    administers: flag('administers'),
    directoryTakesChanges: flag('directory_takes_changes'),
  };
}

/**
 * Invite `email` to the bound workspace's organization through the account
 * every Switch product shares, which sends the invitation e-mail: the
 * dashboard's Invite users there. Org Admins only. Where the admin's sign-in
 * there has to be done again first, raises {@link DirectorySignInRequiredError}.
 */
export async function inviteToOrganization(
  server: SwitchServer,
  email: string,
  role: OrganizationRole
): Promise<OrganizationInvitation> {
  let res: Response;
  try {
    res = await gatewayFetch(server, '/organizations/current/invitations', {
      authenticated: true,
      method: 'POST',
      body: { email, role },
    });
  } catch (cause) {
    throw directorySignInRequired(cause) ?? cause;
  }
  const json = (await res.json()) as {
    id: string;
    email: string;
    role: string;
    state: string;
    created_at: string;
    expires_at: string;
  };
  return {
    id: json.id,
    email: json.email,
    role: json.role === 'org_admin' ? 'org_admin' : 'member',
    state: json.state,
    createdAt: json.created_at,
    expiresAt: json.expires_at,
  };
}

/**
 * Whether this server e-mails an invitation that names an address, or only
 * mints the link for the admin to send.
 *
 * Null on a server older than e-mailed invitations: one without the session
 * route answers 404, and one with it but without the field predates the
 * feature. Neither sends an e-mail.
 */
export async function fetchInviteEmailEnabled(server: SwitchServer): Promise<boolean | null> {
  let res: Response;
  try {
    res = await gatewayFetch(server, '/auth/session', { authenticated: true });
  } catch (cause) {
    if (cause instanceof GatewayError && cause.status === 404) return null;
    throw cause;
  }
  const json = (await res.json()) as { invite_email_enabled?: unknown };
  if (json.invite_email_enabled === undefined) return null;
  if (typeof json.invite_email_enabled !== 'boolean') {
    throw new GatewayError(
      'http',
      `${server.name} reported an unreadable invite_email_enabled: ${String(json.invite_email_enabled)}`
    );
  }
  return json.invite_email_enabled;
}

/**
 * Whether the signed-in person has been shown Switch Cloud's Free Beta notice,
 * here or in the dashboard: one marker on the server for both.
 *
 * Null on a server older than the marker (no session route, or no field),
 * which keeps no record of it: the window then remembers on this computer
 * that it showed the notice, per person, as the dashboard did before the
 * marker.
 */
export async function fetchFreeBetaSeen(server: SwitchServer): Promise<boolean | null> {
  let res: Response;
  try {
    res = await gatewayFetch(server, '/auth/session', { authenticated: true });
  } catch (cause) {
    if (isNotFound(cause)) return null;
    throw cause;
  }
  const json = (await res.json()) as Record<string, unknown>;
  return optionalFlag(server, json, 'free_beta_seen', null);
}

/** Record that the signed-in person has been shown the Free Beta notice. Safe to send again. */
export async function markFreeBetaSeen(server: SwitchServer): Promise<void> {
  await gatewayFetch(server, '/auth/me/free-beta-seen', { authenticated: true, method: 'PUT' });
}

/**
 * What the signed-in account may create on this server, as the server answers
 * it for the workspace the session selects.
 *
 * - `canCreate`: a new organization with its first workspace — or, on a server
 *   from before organizations, a workspace. The answer covers the server's
 *   sign-up mode, the per-person cap, and a deployment that keeps to one
 *   workspace because it is not isolating them.
 * - `canAddWorkspace`: another workspace in the selected workspace's
 *   organization, which only its `org_admin` may do.
 * - `oneWorkspacePerOrganization`: whether the server refuses the account
 *   another workspace in any organization, each having its one; false on a
 *   server older than the answer, which refused none up front.
 * - `organizations`: whether the server has organizations at all, which is
 *   what `canCreate` creates.
 * - `organizationsUnreadable`: where organizations live in the account every
 *   Switch product shares, the server could not ask it which ones the account
 *   is in, so a `canCreate` of false is a failure to retry, not an answer.
 * - `inUnfollowedOrganization`: there, the account is in an organization this
 *   server does not follow, so it may create none and has nothing to open.
 * - `organizationsInDirectory`: organizations live in that shared account,
 *   where people join one through its own invitation email, not an invite link.
 *
 * The last three are false on a server older than them, which said none.
 */
export type WorkspaceCreation = {
  canCreate: boolean;
  canAddWorkspace: boolean;
  oneWorkspacePerOrganization: boolean;
  organizations: boolean;
  organizationsUnreadable: boolean;
  inUnfollowedOrganization: boolean;
  organizationsInDirectory: boolean;
};

/**
 * {@link WorkspaceCreation} for the session's workspace.
 *
 * On a server older than either answer (no session route, or no field) creating
 * is allowed, since it refused nothing up front either, and adding to an
 * organization is not, since there are none.
 */
export async function fetchWorkspaceCreation(server: SwitchServer): Promise<WorkspaceCreation> {
  let res: Response;
  try {
    res = await gatewayFetch(server, '/auth/session', { authenticated: true });
  } catch (cause) {
    if (cause instanceof GatewayError && cause.status === 404) {
      return {
        canCreate: true,
        canAddWorkspace: false,
        oneWorkspacePerOrganization: false,
        organizations: false,
        organizationsUnreadable: false,
        inUnfollowedOrganization: false,
        organizationsInDirectory: false,
      };
    }
    throw cause;
  }
  const json = (await res.json()) as {
    can_create_workspace?: unknown;
    can_add_workspace?: unknown;
    one_workspace_per_organization?: unknown;
    organizations_unreadable?: unknown;
    in_unfollowed_organization?: unknown;
    organizations_in_directory?: unknown;
  };
  return {
    canCreate: optionalFlag(server, json, 'can_create_workspace', true),
    canAddWorkspace: optionalFlag(server, json, 'can_add_workspace', false),
    oneWorkspacePerOrganization: optionalFlag(
      server,
      json,
      'one_workspace_per_organization',
      false
    ),
    // Answered by the same release that added organizations.
    organizations: json.can_add_workspace !== undefined,
    organizationsUnreadable: optionalFlag(server, json, 'organizations_unreadable', false),
    inUnfollowedOrganization: optionalFlag(server, json, 'in_unfollowed_organization', false),
    organizationsInDirectory: optionalFlag(server, json, 'organizations_in_directory', false),
  };
}

/**
 * Who sets up the deployment's connector apps, from the session: whether the
 * signed-in account may (its operator, or an `org_admin` of its organization
 * when it has exactly one), and whether they are set up in the dashboard at
 * all (exactly one organization) or with the server's command.
 *
 * Each is null on a server from before it said (no session route, or no
 * field), where only the operator may.
 */
export async function fetchConnectorAppManagement(
  server: SwitchServer
): Promise<ConnectorAppManagement> {
  let res: Response;
  try {
    res = await gatewayFetch(server, '/auth/session', { authenticated: true });
  } catch (cause) {
    if (cause instanceof GatewayError && cause.status === 404)
      return { canManage: null, inDashboard: null };
    throw cause;
  }
  const json = (await res.json()) as {
    can_manage_connector_apps?: unknown;
    connector_apps_in_dashboard?: unknown;
  };
  return {
    canManage: optionalFlag(server, json, 'can_manage_connector_apps', null),
    inDashboard: optionalFlag(server, json, 'connector_apps_in_dashboard', null),
  };
}

/**
 * Record that the signed-in account accepted the license it was shown, named
 * by its version. The server refuses a version that is no longer current with
 * 409, and the license has to be read again.
 */
export async function acceptLicense(server: SwitchServer, version: string): Promise<void> {
  await gatewayFetch(server, '/auth/me/license', {
    authenticated: true,
    method: 'PUT',
    body: { version },
  });
}

/** Whether `cause` is a 404: a server older than the route that was asked. */
function isNotFound(cause: unknown): boolean {
  return cause instanceof GatewayError && cause.status === 404;
}

/**
 * Which first-run steps this server asks of people, as its dashboard decides
 * them (`SetupGate`): the license where it onboards people
 * (`gateway_onboarding`) or keeps organizations in the account every Switch
 * product shares (`organizations_in_directory`), and the team survey where it
 * onboards people.
 *
 * A server older than the flags route onboards nobody, and one older than the
 * session route or its field keeps no organizations in that account.
 */
export async function fetchOnboardingSteps(
  server: SwitchServer
): Promise<{ license: boolean; teamSurvey: boolean }> {
  const [flags, session] = await Promise.all([
    fetchFeatureFlags(server).catch((cause: unknown) => {
      if (isNotFound(cause)) return [];
      throw cause;
    }),
    gatewayFetch(server, '/auth/session', { authenticated: true }).then(
      async (res) => (await res.json()) as Record<string, unknown>,
      (cause: unknown) => {
        if (isNotFound(cause)) return {};
        throw cause;
      }
    ),
  ]);
  const onboarding = flags.some((flag) => flag.key === 'gateway_onboarding' && flag.enabled);
  const inDirectory = optionalFlag(server, session, 'organizations_in_directory', false);
  return { license: onboarding || inDirectory, teamSurvey: onboarding };
}

/**
 * The license the signed-in person has still to accept, with the text to
 * show: null once they accepted the current version, and on a server older
 * than the acceptance route, which asks for none.
 *
 * The text is read after the acceptance and carries its own version, which is
 * what an accept names: a license that changed in between is the one shown.
 */
export async function fetchLicenseStep(server: SwitchServer): Promise<OnboardingLicense | null> {
  let res: Response;
  try {
    res = await gatewayFetch(server, '/auth/me/license', { authenticated: true });
  } catch (cause) {
    if (isNotFound(cause)) return null;
    throw cause;
  }
  const acceptance = (await res.json()) as { version?: unknown; accepted_version?: unknown };
  if (typeof acceptance.version !== 'string') {
    throw new GatewayError(
      'http',
      `${server.name} reported an unreadable license version: ${String(acceptance.version)}`
    );
  }
  if (acceptance.accepted_version === acceptance.version) return null;
  const accepted = acceptance.accepted_version ?? null;
  if (accepted !== null && typeof accepted !== 'string') {
    throw new GatewayError(
      'http',
      `${server.name} reported an unreadable accepted license version: ${String(accepted)}`
    );
  }
  const license = (await (
    await gatewayFetch(server, '/license', { authenticated: false })
  ).json()) as { version?: unknown; text?: unknown };
  if (typeof license.version !== 'string' || typeof license.text !== 'string') {
    throw new GatewayError('http', `${server.name} sent a license Switch Console can't read.`);
  }
  return {
    version: license.version,
    text: license.text,
    reason: accepted === null ? 'first' : 'changed',
  };
}

/** A list of choices the server sent for a question, or null when it sent none. */
function surveyChoices(value: unknown): string[] | null {
  if (!Array.isArray(value) || !value.every((choice) => typeof choice === 'string')) return null;
  return value;
}

/**
 * The "Tell us about your team" questions, when the signed-in person is still
 * to answer them; null once they have, where they are not asked (they joined
 * an organization rather than created one), and on a server older than the
 * route.
 *
 * The route reads the person through the workspace the session selects, so
 * call it through the workspace session seam: with none selected the server
 * refuses it.
 */
export async function fetchTeamSurveyStep(
  server: SwitchServer
): Promise<{ choices: TeamSurveyChoices } | null> {
  let res: Response;
  try {
    res = await gatewayFetch(server, '/auth/me/team-survey', { authenticated: true });
  } catch (cause) {
    if (isNotFound(cause)) return null;
    throw cause;
  }
  const survey = (await res.json()) as {
    choices?: Record<string, unknown>;
    answers?: unknown;
    asked?: unknown;
  };
  // A server from before `asked` asked everyone it showed the survey to.
  if (survey.answers !== null || survey.asked === false) return null;
  const choices = survey.choices ?? {};
  const companySize = surveyChoices(choices.company_size);
  const role = surveyChoices(choices.role);
  const useCases = surveyChoices(choices.use_cases);
  // Absent from a server older than the question.
  const heardFrom = choices.heard_from === undefined ? [] : surveyChoices(choices.heard_from);
  if (companySize === null || role === null || useCases === null || heardFrom === null) {
    throw new GatewayError('http', `${server.name} sent team questions Switch Console can't read.`);
  }
  return { choices: { companySize, role, useCases, heardFrom } };
}

/**
 * Keep the signed-in person's answers to the team questions, replacing any
 * given before. The server refuses, 422, an answer that is not one of its
 * choices. Like reading them, it goes through the workspace session seam.
 */
export async function answerTeamSurvey(
  server: SwitchServer,
  answers: TeamSurveyAnswers
): Promise<void> {
  await gatewayFetch(server, '/auth/me/team-survey', {
    authenticated: true,
    method: 'PUT',
    body: {
      company_size: answers.companySize,
      role: answers.role,
      use_cases: answers.useCases,
      heard_from: answers.heardFrom,
    },
  });
}

function optionalFlag<Absent extends boolean | null>(
  server: SwitchServer,
  json: Record<string, unknown>,
  field: string,
  absent: Absent
): boolean | Absent {
  const value = json[field];
  if (value === undefined) return absent;
  if (typeof value !== 'boolean') {
    throw new GatewayError(
      'http',
      `${server.name} reported an unreadable ${field}: ${String(value)}`
    );
  }
  return value;
}

/** Options for `registerKnownAgent`, matching the gateway's
 * `RegisterKnownAgentRequest.options`. The gateway validates these against the
 * options schema of the `agent_type` being registered and ignores keys that type
 * does not declare (Codex has no channel, so it drops `channels_enabled`). */
export type RegisterKnownAgentOptions = {
  channels_enabled: boolean;
  repo_dir?: string;
  /** When true, the agent registers with the `auto_session` connection model:
   * Switch Console watches its rooms and auto-spawns a session on notification. */
  auto_session?: boolean;
};

/** The new agent's id and freshly-minted API key (the `agent` token the
 * connector authenticates with). The key is a secret — keep it in the main
 * process; never pass it to the renderer. */
export type RegisteredAgent = {
  id: string;
  apiKey: string;
};

/**
 * Register a new known agent of `agentType` on `server`, owned by the signed-in
 * user (session-authed `POST /gateway/agents/register`). Returns the new agent id
 * and its API key. A 409 (name already taken) and 400 (invalid name) surface
 * as `GatewayError` with the matching `status` so the caller can react.
 */
export async function registerKnownAgent(
  server: SwitchServer,
  params: {
    name: string;
    description: string;
    options: RegisterKnownAgentOptions;
    /** Gateway known-agent type. Required — derive it from the provider via
     * `knownAgentTypeForProvider` rather than letting a call site fall back to
     * Claude Code's shape by omission (CHOO-1436). */
    agentType: KnownAgentType;
    /** The agent's icon, or null to leave it unset and let the fallback draw
     * one. Required rather than optional so a create flow states which it
     * means instead of dropping the user's choice by forgetting the field. */
    iconUrl: string | null;
    /** The label chat platforms render the agent under, or null to leave it
     * unset and be shown under `name`. Required rather than optional for the
     * same reason as `iconUrl`: the create form holds a label the user typed,
     * and an omitted field would drop it without saying so. */
    displayName: string | null;
  }
): Promise<RegisteredAgent> {
  const res = await gatewayFetch(server, '/agents/register', {
    authenticated: true,
    method: 'POST',
    body: {
      agent_type: params.agentType,
      name: params.name,
      description: params.description,
      options: params.options,
      icon_url: params.iconUrl,
      display_name: params.displayName,
      overwrite: false,
    },
  });
  const json = (await res.json()) as { id: string; api_key: string };
  return { id: json.id, apiKey: json.api_key };
}

/** The gateway's wire shape for an agent, as `AgentSummary` and the `AgentDetail`
 * superset both send it. Fields the gateway added later are optional here so an
 * older server still parses. */
type AgentSummaryJson = {
  id: string;
  name: string;
  display_name?: string | null;
  description: string;
  connector_type: string;
  owner_id?: string | null;
  owner_name: string | null;
  known_agent_type: string | null;
  known_agent_options?: Record<string, unknown> | null;
  addressing_policy?: AddressingPolicy | null;
  mid_turn_delivery?: 'steer' | 'queue';
  steers_mid_turn?: boolean | null;
  icon_url?: string | null;
  created_at: string;
};

/** Single place the agent wire shape becomes a `RemoteAgentSummary`. Every
 * endpoint returning an agent goes through here, so a new field cannot reach
 * one caller and silently miss another. */
function toRemoteAgentSummary(json: AgentSummaryJson): RemoteAgentSummary {
  return {
    id: json.id,
    name: json.name,
    displayName: json.display_name ?? null,
    description: json.description,
    connectorType: json.connector_type,
    ownerId: json.owner_id ?? null,
    ownerName: json.owner_name,
    knownAgentType: json.known_agent_type,
    knownAgentOptions: json.known_agent_options ?? null,
    addressingPolicy: json.addressing_policy ?? null,
    midTurnDelivery: json.mid_turn_delivery,
    steersMidTurn: json.steers_mid_turn ?? null,
    iconUrl: json.icon_url ?? null,
    createdAt: json.created_at,
  };
}

export async function fetchAgents(server: SwitchServer): Promise<RemoteAgentSummary[]> {
  const res = await gatewayFetch(server, '/agents', { authenticated: true });
  const json = (await res.json()) as AgentSummaryJson[];
  return json.map(toRemoteAgentSummary);
}

/**
 * Fetch one agent's registered detail by id (`GET /agents/{id}`, which returns
 * the gateway `AgentDetail` — a superset of `AgentSummary`). Used to resolve an
 * agent's registered Switch name for display. A 404 surfaces as a `GatewayError`
 * so callers can distinguish "not on this server" from other failures.
 */
export async function fetchAgentDetail(
  server: SwitchServer,
  agentId: string
): Promise<RemoteAgentSummary> {
  const res = await gatewayFetch(server, `/agents/${encodeURIComponent(agentId)}`, {
    authenticated: true,
  });
  return toRemoteAgentSummary((await res.json()) as AgentSummaryJson);
}

/**
 * Whether `agentId` is a registered agent on `server`. Used to verify the user's
 * chosen server actually owns the agent before linking it. A 404 from the
 * gateway means "not this server" (returned as false); an unauthorized error
 * propagates so the caller can prompt a sign-in.
 */
export async function agentExistsOnServer(server: SwitchServer, agentId: string): Promise<boolean> {
  try {
    await gatewayFetch(server, `/agents/${encodeURIComponent(agentId)}`, { authenticated: true });
    return true;
  } catch (cause) {
    if (cause instanceof GatewayError && cause.kind === 'http' && cause.status === 404) {
      return false;
    }
    throw cause;
  }
}

type AgentRoomJson = {
  room_id: string;
  room_name: string;
  archived: boolean;
  status: string;
  room_role: string | null;
  answered_here?: boolean;
};

function toRemoteAgentRoom(r: AgentRoomJson): RemoteAgentRoom {
  return {
    roomId: r.room_id,
    roomName: r.room_name,
    archived: r.archived,
    status: r.status,
    roomRole: r.room_role,
    answeredHere: r.answered_here ?? false,
  };
}

export async function fetchAgentRooms(
  server: SwitchServer,
  agentId: string
): Promise<RemoteAgentRoom[]> {
  const res = await gatewayFetch(server, `/agents/${encodeURIComponent(agentId)}`, {
    authenticated: true,
  });
  const json = (await res.json()) as { rooms?: AgentRoomJson[] };
  return (json.rooms ?? []).map(toRemoteAgentRoom);
}

/** The most agents one `GET /agents/rooms` answers for; the server refuses more. */
export const AGENT_ROOMS_PER_REQUEST = 100;

/**
 * Many agents' rooms, keyed by agent id, each as {@link fetchAgentRooms} reads
 * one, asked {@link AGENT_ROOMS_PER_REQUEST} agents to a request
 * (`GET /agents/rooms`). An agent the server does not have is left out.
 *
 * Null is a server from before the route, which answers for one agent at a
 * time: on it a 404 says the route is missing, not that an agent is. Every
 * other refusal is raised.
 */
export async function fetchRoomsOfAgents(
  server: SwitchServer,
  agentIds: readonly string[]
): Promise<Record<string, RemoteAgentRoom[]> | null> {
  const rooms: Record<string, RemoteAgentRoom[]> = {};
  for (let start = 0; start < agentIds.length; start += AGENT_ROOMS_PER_REQUEST) {
    const query = new URLSearchParams(
      agentIds.slice(start, start + AGENT_ROOMS_PER_REQUEST).map((id) => ['agent_id', id])
    );
    let res: Response;
    try {
      res = await gatewayFetch(server, `/agents/rooms?${query}`, { authenticated: true });
    } catch (cause) {
      if (cause instanceof GatewayError && cause.status === 404) return null;
      throw cause;
    }
    const json = (await res.json()) as { agent_id: string; rooms: AgentRoomJson[] }[];
    for (const entry of json) rooms[entry.agent_id] = entry.rooms.map(toRemoteAgentRoom);
  }
  return rooms;
}

/**
 * Fetch an agent's scoped addressing policy (CHOO-1585) from `GET /agents/{id}`,
 * with whether the signed-in user may let more in.
 */
export async function fetchAddressingPolicy(
  server: SwitchServer,
  agentId: string
): Promise<AgentAddressing> {
  const res = await gatewayFetch(server, `/agents/${encodeURIComponent(agentId)}`, {
    authenticated: true,
  });
  const json = (await res.json()) as {
    addressing_policy?: AddressingPolicy | null;
    can_widen_addressing?: boolean;
  };
  return {
    policy: json.addressing_policy ?? null,
    // A server too old to say lets whoever may change the policy set any, which is what true says.
    canWiden: json.can_widen_addressing ?? true,
  };
}

/**
 * Whether the signed-in user owns an agent here whose addressing policy admits
 * its owner — the only case in which having claimed no messaging account costs
 * them anything (CHOO-2137).
 *
 * Both halves of the answer are on the agent list — `GET /agents` carries each
 * agent's `owner_id` and its policy — so this costs that list and `/auth/me`,
 * however many agents the user owns.
 *
 * A server too old to report the policy on the list leaves every agent reading
 * as open, so the warning stays quiet. That is the same answer as owning no
 * restricted agent, and the safe direction for a warning to be wrong in.
 */
export async function ownsOwnerAddressedAgent(server: SwitchServer): Promise<boolean> {
  const [me, agents] = await Promise.all([fetchMe(server), fetchAgents(server)]);
  return agents.some(
    (agent) => agent.ownerId === me.id && policyNamesOwner(agent.addressingPolicy)
  );
}

/**
 * Set (or clear, with `policy = null`) an agent's addressing policy
 * (`PUT /agents/{id}/addressing-policy`). Only the agent's owner (or the platform operator)
 * may change it; a non-owner request surfaces as a `GatewayError`.
 */
export async function updateAddressingPolicy(
  server: SwitchServer,
  agentId: string,
  policy: AddressingPolicy | null
): Promise<void> {
  await gatewayFetch(server, `/agents/${encodeURIComponent(agentId)}/addressing-policy`, {
    authenticated: true,
    method: 'PUT',
    body: { policy },
  });
}

/**
 * An agent's "can manage agents" capability, and whether the server runs agent
 * management at all (with it off the capability does nothing, and is not worth
 * showing). The capability lets the agent list its owner's machines and managed
 * agents and create managed agents on them.
 */
export async function fetchAgentManagementAccess(
  server: SwitchServer,
  agentId: string
): Promise<{ available: boolean; canManageAgents: boolean }> {
  const res = await gatewayFetch(server, `/agents/${encodeURIComponent(agentId)}`, {
    authenticated: true,
  });
  const json = (await res.json()) as { can_manage_agents?: boolean };
  let available = true;
  try {
    await managementFetch(server, '/controllers', { authenticated: true });
  } catch (error) {
    if (!(error instanceof AgentManagementUnavailableError)) throw error;
    available = false;
  }
  return { available, canManageAgents: json.can_manage_agents === true };
}

/**
 * Turn an agent's "can manage agents" capability on or off
 * (`PUT /agents/{id}/can-manage-agents`). Only the agent's owner may; anyone
 * else's request surfaces as a `GatewayError`.
 */
export async function updateCanManageAgents(
  server: SwitchServer,
  agentId: string,
  enabled: boolean
): Promise<void> {
  await gatewayFetch(server, `/agents/${encodeURIComponent(agentId)}/can-manage-agents`, {
    authenticated: true,
    method: 'PUT',
    body: { enabled },
  });
}

/** Whether a server generates and forwards third-party avatar URLs — DiceBear
 * for an agent with no icon, `ui-avatars.com` for a relayed platform user — or
 * has turned that off (`THIRD_PARTY_AVATARS_ENABLED` on the server). */
export type AvatarSettings = { thirdPartyAvatarsEnabled: boolean };

/** How long a server's answer to `GET /agents/avatar-settings` is reused. The
 * avatars, the picker, the new-agent default and the icon backfill all ask
 * within a few seconds of a workspace loading, and this answers them with one
 * request. It is not kept for the session: the setting changes when the
 * server restarts, which a running Console outlives, and an operator who
 * turns it off should not wait for every Console to restart. */
const AVATAR_SETTINGS_TTL_MS = 60_000;

/** Evicted on failure, so a transient network error is asked again rather
 * than answered from the cache. */
const avatarSettingsCache = new Map<string, { at: number; request: Promise<AvatarSettings> }>();

/**
 * Whether `server` allows a third-party avatar URL to be generated or sent
 * anywhere (`GET /agents/avatar-settings`).
 *
 * A 404 is a server predating the setting: every such server always generated
 * and forwarded these URLs, so absence reads as enabled — the same behavior as
 * before the setting existed, and the same pattern as every other
 * predates-the-capability field in this file. Any other failure propagates.
 */
export function fetchAvatarSettings(server: SwitchServer): Promise<AvatarSettings> {
  const cached = avatarSettingsCache.get(server.id);
  if (cached && Date.now() - cached.at < AVATAR_SETTINGS_TTL_MS) return cached.request;
  const request: Promise<AvatarSettings> = requestAvatarSettings(server).catch((cause) => {
    if (avatarSettingsCache.get(server.id)?.request === request) {
      avatarSettingsCache.delete(server.id);
    }
    throw cause;
  });
  avatarSettingsCache.set(server.id, { at: Date.now(), request });
  return request;
}

async function requestAvatarSettings(server: SwitchServer): Promise<AvatarSettings> {
  let res: Response;
  try {
    res = await gatewayFetch(server, '/agents/avatar-settings', { authenticated: true });
  } catch (cause) {
    if (cause instanceof GatewayError && cause.status === 404) {
      return { thirdPartyAvatarsEnabled: true };
    }
    throw cause;
  }
  const json = (await res.json()) as { third_party_avatars_enabled: boolean };
  return { thirdPartyAvatarsEnabled: json.third_party_avatars_enabled };
}

/**
 * One page of the icons the server generates for an agent called `name`
 * (`GET /agents/icon-choices`): page 0 leads with the one an agent of that
 * name gets when nobody picks an icon. `choices` is empty on a server that
 * disables third-party avatars — callers that already know that from
 * {@link fetchAvatarSettings} should not call this at all, but the server
 * answers consistently either way.
 */
export async function fetchAgentIconChoices(
  server: SwitchServer,
  name: string,
  page: number
): Promise<{ choices: string[]; thirdPartyAvatarsEnabled: boolean }> {
  const query = new URLSearchParams({ name, page: String(page) });
  const res = await gatewayFetch(server, `/agents/icon-choices?${query.toString()}`, {
    authenticated: true,
  });
  const json = (await res.json()) as { choices: string[]; third_party_avatars_enabled?: boolean };
  // Absent on a server predating the setting, which always generated them.
  return {
    choices: json.choices,
    thirdPartyAvatarsEnabled: json.third_party_avatars_enabled ?? true,
  };
}

/**
 * Set (or clear, with `iconUrl = null`) an agent's icon (`PUT /agents/{id}/icon`).
 * Only the agent's owner (or the platform operator) may change it; a non-owner request
 * surfaces as a `GatewayError`, as does a URL the gateway rejects — it accepts
 * public `https` only, so a link to a private address comes back as a 400.
 *
 * Returns the agent as the gateway now holds it, so a caller can refresh from
 * the server's answer rather than assuming the value it sent was stored.
 */
export async function updateAgentIcon(
  server: SwitchServer,
  agentId: string,
  iconUrl: string | null
): Promise<RemoteAgentSummary> {
  const res = await gatewayFetch(server, `/agents/${encodeURIComponent(agentId)}/icon`, {
    authenticated: true,
    method: 'PUT',
    body: { icon_url: iconUrl },
  });
  return toRemoteAgentSummary((await res.json()) as AgentSummaryJson);
}

export async function updateMidTurnDelivery(
  server: SwitchServer,
  agentId: string,
  mode: 'steer' | 'queue'
): Promise<RemoteAgentSummary> {
  const res = await gatewayFetch(
    server,
    `/agents/${encodeURIComponent(agentId)}/mid-turn-delivery`,
    {
      authenticated: true,
      method: 'PUT',
      body: { mid_turn_delivery: mode },
    }
  );
  return toRemoteAgentSummary((await res.json()) as AgentSummaryJson);
}

/** Change an agent's description (`PUT /gateway/agents/{id}/description`). Returns the agent as the server now holds it. */
export async function updateAgentDescription(
  server: SwitchServer,
  agentId: string,
  description: string
): Promise<RemoteAgentSummary> {
  const res = await gatewayFetch(server, `/agents/${encodeURIComponent(agentId)}/description`, {
    authenticated: true,
    method: 'PUT',
    body: { description },
  });
  return toRemoteAgentSummary((await res.json()) as AgentSummaryJson);
}

/**
 * Set (or clear, with `displayName = null`) an agent's display name
 * (`PUT /agents/{id}/display-name`). Only the agent's owner (or the platform operator) may
 * change it; a refusal surfaces as a `GatewayError`.
 */
export async function updateAgentDisplayName(
  server: SwitchServer,
  agentId: string,
  displayName: string | null
): Promise<RemoteAgentSummary> {
  const res = await gatewayFetch(server, `/agents/${encodeURIComponent(agentId)}/display-name`, {
    authenticated: true,
    method: 'PUT',
    body: { display_name: displayName },
  });
  return toRemoteAgentSummary((await res.json()) as AgentSummaryJson);
}

/**
 * Rename an agent and set its display name in one step
 * (`PUT /agents/{id}/name`). The display name is always sent: the current one
 * keeps it, null clears it. Only the agent's owner (or the platform operator) may; a
 * refusal (a name in use, a clash in a room or on a chat platform) surfaces as
 * a `GatewayError` carrying the server's reason.
 */
export async function renameAgent(
  server: SwitchServer,
  agentId: string,
  name: string,
  displayName: string | null
): Promise<AgentRenameOutcome> {
  const res = await gatewayFetch(server, `/agents/${encodeURIComponent(agentId)}/name`, {
    authenticated: true,
    method: 'PUT',
    body: { name, display_name: displayName },
  });
  const json = (await res.json()) as {
    agent: AgentSummaryJson;
    old_name: string;
    bridge_failures: string[];
    templates_mentioning_old_name: string[];
  };
  return {
    agent: toRemoteAgentSummary(json.agent),
    oldName: json.old_name,
    bridgeFailures: json.bridge_failures,
    templatesMentioningOldName: json.templates_mentioning_old_name,
  };
}

/** List a server's room groups (`GET /room-groups`), for the addressing-rule
 * room-group selector. */
export async function fetchRoomGroups(server: SwitchServer): Promise<RemoteRoomGroup[]> {
  const res = await gatewayFetch(server, '/room-groups', { authenticated: true });
  const json = (await res.json()) as Array<{ id: string; name: string }>;
  return json.map((g) => ({ id: g.id, name: g.name }));
}

/** The gateway `BridgeDetail` wire shape, as returned by list, create, and
 * update. One shape and one mapper for all three, so a field cannot reach one
 * endpoint's response and miss another. */
type BridgeJson = {
  bridge_id: string;
  bridge_type: string;
  display_name: string;
  status: string;
  is_default?: boolean;
  // Absent on a server predating the flag.
  preconfigured?: boolean;
  home_url?: string | null;
  // Both absent on a server predating the capability — defaulting each to
  // true reproduces how every bridge behaved before it existed: any platform
  // could be asked to create a channel, and none had it withheld.
  channel_creation_supported?: boolean;
  channel_creation_enabled?: boolean;
  // Absent on a server predating it, which said nothing about a Teams
  // connection in no team until a room on it was refused.
  channel_creation_blocker?: string | null;
  // Absent on a server predating Telegram, where every bridge had a directory.
  directory_search_supported?: boolean;
  // Absent on a server predating it; see `RemoteBridge.directorySearchHint`.
  directory_search_hint?: string;
  // Both absent on a server predating this pair of fields — read as "nothing
  // to warn about" and "not the distributed Teams app", which is how every
  // bridge behaved before either existed.
  attention?: string | null;
  team_placement_supported?: boolean;
  // Absent on a server predating it, which offered nothing to do about an
  // attention from here.
  attention_action?: 'link_again' | 'link_again_own_daemon' | null;
  // Absent on a server predating it, which never said.
  agent_bots_owner?: string | null;
  channel_ids_refused?: string | null;
  // Both absent on a server predating them, which could make a private
  // channel on every platform but Teams; see `RemoteBridge.privateChannels`.
  private_channels_supported?: boolean;
  private_channel_needs_linked_account?: boolean;
  // Absent on a server predating it, which put nobody in a public channel.
  public_channel_adds_creator?: boolean;
  // Absent on a server predating per-connection webhooks, where none had one.
  receives_webhooks?: boolean;
  webhook_url?: string | null;
  // Absent on a server predating it; Console then spells commands itself.
  commands?: Record<string, string>;
  // Absent on a server predating it, which deleted every bridge's rooms.
  keeps_rooms_on_delete?: boolean;
};

/** The button the server offers for an attention, or none for one this build does not know. */
function attentionAction(value: string | null | undefined): RemoteBridge['attentionAction'] {
  return value === 'link_again' || value === 'link_again_own_daemon' ? value : null;
}

function mapBridge(b: BridgeJson): RemoteBridge {
  const channelCreationSupported = b.channel_creation_supported ?? true;
  const channelCreationEnabled = b.channel_creation_enabled ?? true;
  return {
    id: b.bridge_id,
    type: b.bridge_type,
    displayName: b.display_name,
    status: b.status,
    isDefault: b.is_default ?? false,
    preconfigured: b.preconfigured ?? null,
    homeUrl: b.home_url ?? null,
    channelCreationSupported,
    canCreateChannels: channelCreationSupported && channelCreationEnabled,
    channelCreationBlocker: b.channel_creation_blocker ?? null,
    directorySearchSupported: b.directory_search_supported ?? true,
    directorySearchHint: b.directory_search_hint ?? DEFAULT_DIRECTORY_SEARCH_HINT,
    attention: b.attention ?? null,
    attentionAction: attentionAction(b.attention_action),
    agentBotsOwner: b.agent_bots_owner ?? null,
    teamPlacementSupported: b.team_placement_supported ?? false,
    channelIdsRefused: b.channel_ids_refused ?? null,
    privateChannels: b.private_channels_supported ?? null,
    privateChannelNeedsLinkedAccount: b.private_channel_needs_linked_account ?? false,
    publicChannelAddsCreator: b.public_channel_adds_creator ?? false,
    receivesWebhooks: b.receives_webhooks ?? false,
    webhookUrl: b.webhook_url ?? null,
    commands: b.commands ?? {},
    keepsRoomsOnDelete: b.keeps_rooms_on_delete ?? false,
  };
}

/**
 * List the collaboration bridges configured on a server (`GET /collaborations`).
 * Returns every bridge regardless of status — callers that need a usable one
 * (room creation) filter on `status === 'active'` themselves, so they can tell
 * "no bridges at all" apart from "the bridge is down".
 */
export async function fetchBridges(server: SwitchServer): Promise<RemoteBridge[]> {
  const res = await gatewayFetch(server, '/collaborations', { authenticated: true });
  const json = (await res.json()) as BridgeJson[];
  return json.map(mapBridge);
}

/**
 * What this deployment's own messaging apps offer the signed-in user: the
 * platforms a workspace admin can install with the platform's OAuth consent
 * screen instead of registering an app and pasting its tokens, the ones
 * whose chats are connected one at a time with a link or code, and the ones
 * linked as a device of the team's phone. All empty on a deployment that
 * registered no app.
 *
 * A 404 is a server from before the route existed, and a missing `claimable`
 * or `linkable` one from before that kind of app; either has nothing of that
 * kind to offer, so it answers empty rather than failing the connect dialog.
 */
export async function fetchMessagingApps(server: SwitchServer): Promise<MessagingApps> {
  let res: Response;
  try {
    res = await gatewayFetch(server, '/messaging-apps', { authenticated: true });
  } catch (cause) {
    if (cause instanceof GatewayError && cause.status === 404) {
      return { installable: [], claimable: [], linkable: [] };
    }
    throw cause;
  }
  const json = (await res.json()) as {
    platforms: string[];
    claimable?: { platform: string; connected: boolean; can_add_chat: boolean }[];
    linkable?: string[];
  };
  return {
    installable: json.platforms,
    claimable: (json.claimable ?? []).map((c) => ({
      platform: c.platform,
      connected: c.connected,
      canAddChat: c.can_add_chat,
    })),
    linkable: json.linkable ?? [],
  };
}

function linksPath(platform: string): string {
  return `/messaging-apps/${encodeURIComponent(platform)}/links`;
}

/**
 * Start linking a phone to `platform` (`POST /messaging-apps/{platform}/links`)
 * on the daemon `target` names: the deployment's own, the workspace's own, or
 * the one an own connection already uses. The server waits for the daemon to make a code, so the
 * call is given the long timeout. A refusal the person can act on — another
 * link under way, too many this hour, the daemon refusing or unreachable —
 * comes back as such; any other failure raises.
 */
export async function beginMessagingAppLink(
  server: SwitchServer,
  platform: string,
  target: DeviceLinkTarget
): Promise<DeviceLinkStart> {
  let res: Response;
  try {
    res = await gatewayFetch(server, linksPath(platform), {
      authenticated: true,
      method: 'POST',
      body: deviceLinkBody(target),
      long: true,
    });
  } catch (cause) {
    if (cause instanceof GatewayError && cause.kind === 'http' && cause.status !== undefined) {
      const refusal = deviceLinkRefusal(cause.status, parsedBody(cause.body));
      if (refusal !== null) return refusal;
    }
    throw cause;
  }
  return {
    kind: 'started',
    link: deviceLinkStartedFromJson(await res.json(), res.headers.get('date')),
  };
}

/** Where a link has got to (`GET /messaging-apps/{platform}/links/{id}`). */
export async function fetchMessagingAppLink(
  server: SwitchServer,
  platform: string,
  linkId: string
): Promise<DeviceLink> {
  const res = await gatewayFetch(server, `${linksPath(platform)}/${encodeURIComponent(linkId)}`, {
    authenticated: true,
  });
  return deviceLinkFromJson(await res.json());
}

/**
 * Stop a link (`DELETE /messaging-apps/{platform}/links/{id}`): the server no
 * longer waits on its code, though the daemon may still finish a scan already
 * under way for a little while.
 */
export async function cancelMessagingAppLink(
  server: SwitchServer,
  platform: string,
  linkId: string
): Promise<void> {
  await gatewayFetch(server, `${linksPath(platform)}/${encodeURIComponent(linkId)}`, {
    authenticated: true,
    method: 'DELETE',
  });
}

/**
 * Whether a workspace's own signal-cli daemon answers, its version and the
 * accounts it holds; null from a server that predates the check. A refusal
 * (unreachable, a wrong secret, too old, started for one account) raises with
 * the server's sentence. Do not log the secret.
 *
 * Given the long timeout: the server waits a while for a daemon that does not
 * answer before it says so, and the default timeout could give up first and
 * blame the Switch server instead.
 */
export async function checkSignalDaemon(
  server: SwitchServer,
  daemon: OwnDaemon
): Promise<SignalDaemonChecked | null> {
  let res: Response;
  try {
    res = await gatewayFetch(server, '/collaborations/setup/signal/check', {
      authenticated: true,
      method: 'POST',
      body: { daemon_url: daemon.daemonUrl, daemon_secret: daemon.daemonSecret },
      long: true,
    });
  } catch (error) {
    // FastAPI's own answer for a route it does not have. The route's own 404
    // ("This server does not offer Signal.") says more, and is raised.
    if (error instanceof GatewayError && error.status === 404 && error.detail === 'Not Found') {
      return null;
    }
    if (error instanceof GatewayError && error.detail) throw new Error(error.detail);
    throw error;
  }
  return signalDaemonCheckedFromJson(await res.json());
}

/**
 * Start connecting a chat to the deployment's claim-based app for `platform`,
 * in the workspace the session is bound to. Nothing comes back when the chat
 * connects: the claim lands in the chat, and the server creates its room.
 */
export async function beginChatClaim(server: SwitchServer, platform: string): Promise<ChatClaim> {
  const res = await gatewayFetch(server, `/messaging-apps/${encodeURIComponent(platform)}/claim`, {
    authenticated: true,
    method: 'POST',
  });
  const json = (await res.json()) as { url: string; code: string; bot_handle: string };
  return { url: json.url, code: json.code, botHandle: json.bot_handle };
}

/**
 * The chats connected to a claim-based connection, from the server's list of
 * this workspace's installs. Ended ones are left out: they are history, and
 * nothing here can be done to them.
 */
export async function fetchConnectedChats(
  server: SwitchServer,
  bridgeId: string
): Promise<ConnectedChat[]> {
  const res = await gatewayFetch(server, '/messaging-apps/installs', { authenticated: true });
  const json = (await res.json()) as {
    installs: {
      id: string;
      bridge_id: string | null;
      external_workspace_id: string;
      name: string | null;
      status: string;
      installed_at: string;
    }[];
  };
  return json.installs
    .filter((i) => i.bridge_id === bridgeId && i.status === 'active')
    .map((i) => ({
      id: i.id,
      name: i.name,
      externalId: i.external_workspace_id,
      connectedAt: i.installed_at,
    }));
}

/**
 * Disconnect one chat: the bot leaves it and its room stays, bridged to
 * nothing. Raises with the server's reason when it refuses, including when
 * the platform would not let the bot leave, which changes nothing.
 */
export async function disconnectChat(server: SwitchServer, installId: string): Promise<void> {
  await gatewayFetch(server, `/messaging-apps/installs/${encodeURIComponent(installId)}`, {
    authenticated: true,
    method: 'DELETE',
  });
}

/**
 * Start installing the deployment's app for `platform` into the workspace the
 * session is bound to. Returns the platform's consent URL, which must be
 * opened in a real browser: the platform refuses to render it in a frame, and
 * the server finishes the install on its own public callback, so nothing comes
 * back to Switch Console but the new bridge.
 */
export async function beginMessagingAppInstall(
  server: SwitchServer,
  platform: string
): Promise<string> {
  const res = await gatewayFetch(
    server,
    `/messaging-apps/${encodeURIComponent(platform)}/install`,
    { authenticated: true, method: 'POST' }
  );
  const json = (await res.json()) as { authorize_url: string };
  return json.authorize_url;
}

/**
 * The bridge types a server can register, with the credential fields each needs
 * (`GET /collaborations/types`).
 *
 * The field list is the server's to define — switch-core derives it from the
 * adapter's own config model — so the attach form is generated from this rather
 * than hard-coded per platform. A server running a newer switch-core that adds
 * a bridge type, or a field to an existing one, works without an app release.
 *
 * Fields carry their primitive type, because they are no longer all strings:
 * the Slack bridge's agent-user-groups toggle is a boolean, and the server
 * rejects an empty string as one rather than coercing it.
 */
export async function fetchBridgeTypes(server: SwitchServer): Promise<RemoteBridgeType[]> {
  const res = await gatewayFetch(server, '/collaborations/types', { authenticated: true });
  const json = (await res.json()) as Array<{
    key: string;
    display_name?: string;
    docs_slug?: string | null;
    icon_svg?: string | null;
    receives_webhooks?: boolean;
    public_address?: boolean | null;
    config_schema: BridgeConfigSchema;
    channel_creation_supported?: boolean;
    directory_search_supported?: boolean;
  }>;
  rememberBridgePlatforms(json.map((t) => t.key));
  return json.map((t) => ({
    key: t.key,
    // The four below are absent on a server predating platform metadata; the
    // renderer falls back to the names and icons it bundles for that case.
    displayName: t.display_name ?? null,
    docsSlug: t.docs_slug ?? null,
    iconSvg: t.icon_svg ?? null,
    receivesWebhooks: t.receives_webhooks ?? false,
    publicAddress: t.public_address ?? null,
    fields: bridgeConfigFields(t.config_schema ?? {}),
    // Absent on a server predating the capability — every platform could be
    // registered to create channels before it existed, so default true.
    channelCreationSupported: t.channel_creation_supported ?? true,
    directorySearchSupported: t.directory_search_supported ?? true,
  }));
}

/**
 * Register a collaboration bridge on `server` (admin-only
 * `POST /collaborations`), optionally making it the default for new rooms.
 *
 * The server validates the credentials against the adapter's config model,
 * mints the bridge's Matrix client, persists it and **starts the adapter
 * immediately** — there is no stack restart and no config file to write, so
 * live sessions and connected agents are unaffected.
 *
 * `connectionConfig` holds platform credentials. Do not log it, do not return
 * it to the renderer, and do not fold it into an error message: `GatewayError`
 * quotes the *response* body only, never the request.
 */
/** Slack's create-app page, filled in with the app this server needs. */
export async function fetchSlackOwnAppSetup(server: SwitchServer): Promise<SlackOwnAppSetup> {
  const res = await gatewayFetch(server, '/collaborations/setup/slack', { authenticated: true });
  const body = z
    .object({ create_url: z.string(), manifest: z.record(z.string(), z.unknown()).optional() })
    .parse(await res.json());
  return {
    createUrl: body.create_url,
    manifestJson: body.manifest ? JSON.stringify(body.manifest, null, 2) : null,
  };
}

/**
 * Whether a Slack app's two tokens work, and its workspace. A refusal is raised
 * with the server's own sentence, which says which token is wrong. The tokens
 * are not logged nor quoted in errors.
 */
export async function checkSlackTokens(
  server: SwitchServer,
  tokens: { botToken: string; appToken: string }
): Promise<SlackTokensChecked> {
  const res = await ownAppCheck(
    server,
    '/collaborations/setup/slack/check',
    { bot_token: tokens.botToken, app_token: tokens.appToken },
    null
  );
  const body = z
    .object({ workspace_id: z.string(), workspace_name: z.string(), bot_name: z.string() })
    .parse(await res.json());
  return {
    workspaceId: body.workspace_id,
    workspaceName: body.workspace_name,
    botName: body.bot_name,
  };
}

/**
 * What a server older than Zulip's guided setup is told. With its additional
 * platforms on, such a server lists Zulip all the same, though it has none of
 * the routes the guide asks.
 */
const ZULIP_SETUP_UNSUPPORTED =
  'This Switch server is too old to connect Zulip. Ask whoever runs it to update it, then try again.';

/**
 * A Zulip organization as its server describes itself: its own address, its
 * name and version, and whether Switch works with it. A refusal (the address
 * does not answer, or is not a Zulip) is raised with the server's own sentence,
 * and a server without the route says it is too old.
 */
export async function checkZulipServer(
  server: SwitchServer,
  serverUrl: string
): Promise<ZulipServerInfo> {
  const res = await ownAppCheck(
    server,
    '/collaborations/setup/zulip/server',
    zulipServerBody(serverUrl),
    ZULIP_SETUP_UNSUPPORTED
  );
  return zulipServerInfoFromJson(await res.json());
}

/**
 * Whether a person's Zulip account, from their zuliprc, can make the Switch
 * bot, the name Zulip gives the person, and how Switch will show progress in
 * the organization. A refusal is raised with the server's own sentence. The
 * key is not logged nor quoted in errors.
 */
export async function checkZulipAccount(
  server: SwitchServer,
  account: ZulipAccountToCheck
): Promise<ZulipAccountChecked> {
  // Asked only once the server check passed, so the route is there: a 404
  // is the server's own sentence that it no longer offers Zulip.
  const res = await ownAppCheck(
    server,
    '/collaborations/setup/zulip/account',
    zulipAccountBody(account),
    null
  );
  return zulipAccountCheckedFromJson(await res.json());
}

/**
 * Whether a Zulip bot's email and key work, who owns the bot, and how Switch
 * will show progress in its organization; with `bot.owner`, also whether that
 * account can make the agents' bots, and its name. A refusal is raised with
 * the server's own sentence, which says what is wrong with the bot or the
 * account. The keys are not logged nor quoted in errors.
 */
export async function checkZulipBot(server: SwitchServer, bot: ZulipBot): Promise<ZulipBotChecked> {
  // Asked only once the server check passed, so the route is there: a 404
  // is the server's own sentence that it no longer offers Zulip.
  const res = await ownAppCheck(
    server,
    '/collaborations/setup/zulip/check',
    zulipBotBody(bot),
    null
  );
  return zulipBotCheckedFromJson(await res.json());
}

/**
 * A check the server makes with the platform itself, which can take several
 * of the platform's calls, each with a time limit of its own on the server.
 * It waits as long as a long call does, so a platform that does not answer
 * gets the server's sentence rather than a timeout here. A refusal is raised
 * with that sentence; `missing`, where given, is said instead when the server
 * is older than the route. Only a 404 without a sentence of its own (FastAPI's
 * bare "Not Found", or a proxy's page) means the route is missing: a current
 * server answers its own 404s with a sentence, such as that it doesn't offer
 * the platform.
 */
async function ownAppCheck(
  server: SwitchServer,
  path: string,
  body: Record<string, string>,
  missing: string | null
): Promise<Response> {
  try {
    return await gatewayFetch(server, path, {
      authenticated: true,
      method: 'POST',
      body,
      long: true,
    });
  } catch (error) {
    if (missing !== null && isMissingRoute(error)) throw new Error(missing);
    if (error instanceof GatewayError && error.detail) throw new Error(error.detail);
    throw error;
  }
}

/** Whether `cause` is the 404 of a route the server doesn't have. */
function isMissingRoute(cause: unknown): boolean {
  return (
    cause instanceof GatewayError &&
    cause.status === 404 &&
    (cause.detail === undefined || cause.detail === 'Not Found')
  );
}

export async function createBridge(
  server: SwitchServer,
  params: {
    bridgeType: string;
    displayName: string;
    connectionConfig: Record<string, string | boolean>;
    setAsDefault: boolean;
    channelCreationEnabled: boolean;
  }
): Promise<RemoteBridge> {
  const res = await gatewayFetch(server, '/collaborations', {
    authenticated: true,
    method: 'POST',
    body: {
      bridge_type: params.bridgeType,
      display_name: params.displayName,
      connection_config: params.connectionConfig,
      set_as_default: params.setAsDefault,
      channel_creation_enabled: params.channelCreationEnabled,
    },
  });
  return mapBridge((await res.json()) as BridgeJson);
}

/**
 * Edit an existing bridge's operator-controlled switches
 * (admin-only `PATCH /collaborations/{id}`). Only fields present in `params`
 * are sent, so an unset one is left unchanged rather than reset — the gateway
 * treats the request the same way.
 *
 * Posting `channelCreationEnabled: true` for a platform whose adapter cannot
 * create channels at all returns 400 with a message naming the platform;
 * callers map that like any other rejected edit rather than a bridge-specific
 * case.
 *
 * `connectionConfig`, when given, merges into the bridge's stored config —
 * today only the distributed Teams app's `{ team_id }` default-team choice.
 * Left unset, the field is omitted from the request and the gateway leaves the
 * stored config untouched, same as any other field here.
 */
export async function updateBridge(
  server: SwitchServer,
  bridgeId: string,
  params: { channelCreationEnabled?: boolean; connectionConfig?: Record<string, string> }
): Promise<RemoteBridge> {
  const res = await gatewayFetch(server, `/collaborations/${encodeURIComponent(bridgeId)}`, {
    authenticated: true,
    method: 'PATCH',
    body: {
      channel_creation_enabled: params.channelCreationEnabled,
      ...(params.connectionConfig !== undefined
        ? { connection_config: params.connectionConfig }
        : {}),
    },
  });
  return mapBridge((await res.json()) as BridgeJson);
}

/**
 * Name the account that makes a Zulip connection's agent bots, or with null
 * turn agent bots off (admin-only `PATCH /collaborations/{id}`). The server
 * signs in to Zulip as that account before saving, refusing a bot, a guest or
 * a wrong key with a sentence of its own, then restarts the connection; it
 * waits as long as a long call does, like the same check at setup. The key
 * goes in the body alone: do not log it.
 */
export async function setZulipAgentBotsOwner(
  server: SwitchServer,
  bridgeId: string,
  owner: ZulipAccount | null
): Promise<RemoteBridge> {
  const res = await gatewayFetch(server, `/collaborations/${encodeURIComponent(bridgeId)}`, {
    authenticated: true,
    method: 'PATCH',
    body: zulipAgentBotsBody(owner),
    long: true,
  });
  return mapBridge((await res.json()) as BridgeJson);
}

/**
 * Stop and start a collaboration bridge on `server` (admin-only
 * `POST /collaborations/{id}/restart`), in every server process. What the
 * bridge learned about its platform at start is learned again: a Slack
 * workspace that has since allowed user groups gets one per agent.
 */
export async function restartBridge(server: SwitchServer, bridgeId: string): Promise<RemoteBridge> {
  const res = await gatewayFetch(
    server,
    `/collaborations/${encodeURIComponent(bridgeId)}/restart`,
    { authenticated: true, method: 'POST' }
  );
  return mapBridge((await res.json()) as BridgeJson);
}

/**
 * Disconnect a collaboration bridge from `server` (admin-only
 * `DELETE /collaborations/{id}`).
 *
 * **This deletes every Switch room on the bridge before removing it**, along
 * with the conversations in them. It is the most destructive call on the
 * gateway's collaboration router, not a pause that can be undone by attaching
 * the platform again, and the caller is responsible for saying so before it is
 * made.
 *
 * Recoverable failures are mapped so the caller can name them: a non-admin gets
 * `forbidden`, and a bridge that is already gone gets `not-found` rather than a
 * success. Anything else — a rejected adapter shutdown, an unexpected 500 —
 * still throws, so a delete that did not happen can never read as one that did.
 */
export async function deleteBridge(
  server: SwitchServer,
  bridgeId: string
): Promise<DeleteBridgeResult> {
  try {
    await gatewayFetch(server, `/collaborations/${encodeURIComponent(bridgeId)}`, {
      authenticated: true,
      method: 'DELETE',
    });
    return { kind: 'deleted', leftBehind: null };
  } catch (cause) {
    if (cause instanceof GatewayError) {
      if (cause.kind === 'unauthorized') return { kind: 'unauthenticated' };
      if (cause.kind === 'http' && cause.status === 403) return { kind: 'forbidden' };
      if (cause.kind === 'http' && cause.status === 404) return { kind: 'not-found' };
      if (cause.kind === 'network') return { kind: 'error', message: cause.message };
    }
    throw cause;
  }
}

// ── Microsoft Teams team placement ──────────────────────────────────────────

/** The gateway `TeamsTeamSummary` wire shape. */
type TeamsTeamJson = {
  team_id: string;
  name: string;
  has_switch: boolean | null;
  is_default: boolean;
};

function mapTeamsTeam(t: TeamsTeamJson): TeamsTeam {
  return { teamId: t.team_id, name: t.name, hasSwitch: t.has_switch, isDefault: t.is_default };
}

/**
 * Read a distributed Teams bridge's team placement
 * (`GET /collaborations/{id}/teams`, admin-only).
 *
 * Every failure this call can report is recoverable and bridge-specific, so
 * each becomes a typed result instead of a raw throw: 404 means this bridge is
 * not (or is no longer) a running distributed Teams connection, 503 means it
 * exists but is not running right now, and 502 is Microsoft Graph itself
 * refusing the request — its `detail` is already written for a human.
 */
export async function fetchBridgeTeams(
  server: SwitchServer,
  bridgeId: string
): Promise<TeamsTeamsResult> {
  try {
    const res = await gatewayFetch(
      server,
      `/collaborations/${encodeURIComponent(bridgeId)}/teams`,
      { authenticated: true }
    );
    const json = (await res.json()) as {
      teams: TeamsTeamJson[];
      default_team_id: string | null;
      in_catalog: boolean;
      catalog_problem: string | null;
    };
    return {
      kind: 'listed',
      teams: json.teams.map(mapTeamsTeam),
      defaultTeamId: json.default_team_id,
      inCatalog: json.in_catalog,
      catalogProblem: json.catalog_problem,
    };
  } catch (cause) {
    if (cause instanceof GatewayError) {
      if (cause.kind === 'unauthorized') return { kind: 'unauthenticated' };
      if (cause.kind === 'http' && cause.status === 403) return { kind: 'forbidden' };
      if (cause.kind === 'http' && cause.status === 404) return { kind: 'not-distributed-teams' };
      if (cause.kind === 'http' && cause.status === 503) {
        return { kind: 'not-running', message: cause.detail ?? cause.message };
      }
      if (cause.kind === 'http' && cause.status === 502) {
        return { kind: 'microsoft-refused', message: cause.detail ?? cause.message };
      }
      if (cause.kind === 'network') return { kind: 'error', message: cause.message };
    }
    throw cause;
  }
}

/** The connection restarting (503), Microsoft refusing (502), or the
 * connection gone (404): each written for a person in the gateway's `detail`. */
function isTeamsConnectionFailure(status: number | undefined): boolean {
  return status === 404 || status === 502 || status === 503;
}

/**
 * Add Switch's distributed app to a team (`POST /collaborations/{id}/teams/{teamId}`,
 * admin-only). A 409 means the app is not in the organisation's catalogue yet —
 * the one failure here with a next step, so it carries the gateway's own
 * explanation rather than being folded into a generic error. The connection
 * restarting (503), Microsoft refusing (502) and a connection that is gone
 * (404) are errors in the gateway's own words.
 */
export async function addBridgeTeam(
  server: SwitchServer,
  bridgeId: string,
  teamId: string
): Promise<AddTeamsTeamResult> {
  try {
    await gatewayFetch(
      server,
      `/collaborations/${encodeURIComponent(bridgeId)}/teams/${encodeURIComponent(teamId)}`,
      { authenticated: true, method: 'POST' }
    );
    return { kind: 'added' };
  } catch (cause) {
    if (cause instanceof GatewayError) {
      if (cause.kind === 'unauthorized') return { kind: 'unauthenticated' };
      if (cause.kind === 'http' && cause.status === 403) return { kind: 'forbidden' };
      if (cause.kind === 'http' && cause.status === 409) {
        return { kind: 'not-in-catalog', message: cause.detail ?? cause.message };
      }
      if (cause.kind === 'http' && isTeamsConnectionFailure(cause.status)) {
        return { kind: 'error', message: cause.detail ?? cause.message };
      }
      if (cause.kind === 'network') return { kind: 'error', message: cause.message };
    }
    throw cause;
  }
}

/** Remove Switch's distributed app from a team
 * (`DELETE /collaborations/{id}/teams/{teamId}`, admin-only). The connection
 * restarting (503), Microsoft refusing (502) and a connection that is gone
 * (404) are errors in the gateway's own words. */
export async function removeBridgeTeam(
  server: SwitchServer,
  bridgeId: string,
  teamId: string
): Promise<RemoveTeamsTeamResult> {
  try {
    await gatewayFetch(
      server,
      `/collaborations/${encodeURIComponent(bridgeId)}/teams/${encodeURIComponent(teamId)}`,
      { authenticated: true, method: 'DELETE' }
    );
    return { kind: 'removed' };
  } catch (cause) {
    if (cause instanceof GatewayError) {
      if (cause.kind === 'unauthorized') return { kind: 'unauthenticated' };
      if (cause.kind === 'http' && cause.status === 403) return { kind: 'forbidden' };
      if (cause.kind === 'http' && isTeamsConnectionFailure(cause.status)) {
        return { kind: 'error', message: cause.detail ?? cause.message };
      }
      if (cause.kind === 'network') return { kind: 'error', message: cause.message };
    }
    throw cause;
  }
}

/**
 * The distributed Teams app's install package, as raw bytes
 * (`GET /collaborations/{id}/teams-package`, admin-only) — for a Teams admin to
 * upload by hand, in the Teams admin center, when the app is not yet in the
 * organisation's catalogue. Unmapped: a bridge this does not apply to still
 * raises, since there is no form here for a recoverable failure to improve.
 */
export async function fetchTeamsPackage(
  server: SwitchServer,
  bridgeId: string
): Promise<ArrayBuffer> {
  const res = await gatewayFetch(
    server,
    `/collaborations/${encodeURIComponent(bridgeId)}/teams-package`,
    { authenticated: true }
  );
  return res.arrayBuffer();
}

// ── Messaging-app installs ──────────────────────────────────────────────────

/** The gateway `MessagingAppInstallSummary` wire shape. */
type MessagingAppInstallJson = {
  id: string;
  platform: string;
  external_workspace_id: string;
  status: string;
  scopes: string;
  bridge_id: string | null;
  installed_at: string;
  ended_at: string | null;
};

function mapMessagingAppInstall(i: MessagingAppInstallJson): MessagingAppInstall {
  return {
    id: i.id,
    platform: i.platform,
    externalWorkspaceId: i.external_workspace_id,
    status: i.status,
    scopes: i.scopes,
    bridgeId: i.bridge_id,
    installedAt: i.installed_at,
    endedAt: i.ended_at,
  };
}

/**
 * Every messaging-app install recorded for this workspace
 * (`GET /messaging-apps/installs`), active and ended alike.
 *
 * A 404 is a server from before installs were tracked this way; it answers
 * empty rather than failing, since the one caller today
 * ({@link disconnectBridgeOnServer} in `disconnect-bridge.ts`) falls back to
 * deleting the bridge directly when it finds no matching install.
 */
export async function fetchMessagingAppInstalls(
  server: SwitchServer
): Promise<MessagingAppInstall[]> {
  let res: Response;
  try {
    res = await gatewayFetch(server, '/messaging-apps/installs', { authenticated: true });
  } catch (cause) {
    if (cause instanceof GatewayError && cause.status === 404) return [];
    throw cause;
  }
  const json = (await res.json()) as { installs: MessagingAppInstallJson[] };
  return json.installs.map(mapMessagingAppInstall);
}

/**
 * End a messaging-app install (`DELETE /messaging-apps/installs/{id}`).
 *
 * This is what actually removes Switch's standing registration from the
 * platform organisation it was approved into — plain `DELETE
 * /collaborations/{id}` on an install-backed bridge is refused (409) because
 * the server has no way to tell, from a bridge id alone, which install to end.
 */
export async function deleteMessagingAppInstall(
  server: SwitchServer,
  installId: string
): Promise<{ leftBehind: string | null }> {
  const res = await gatewayFetch(
    server,
    `/messaging-apps/installs/${encodeURIComponent(installId)}`,
    { authenticated: true, method: 'DELETE' }
  );
  // Absent on a server predating it.
  const json = (await res.json()) as { left_behind?: string | null };
  return { leftBehind: json.left_behind ?? null };
}

/** The gateway `IdentityClaimant` wire shape. `verified` is absent from a
 * server that predates confirming links, where every link counts the same. */
type IdentityClaimantJson = {
  user_id: string;
  user_name: string;
  verified?: boolean;
};

/** The gateway `LinkCode` wire shape. */
type LinkCodeJson = {
  code: string;
  expires_at: string;
  /** Absent from a server that predates it. */
  expires_in_seconds?: number;
  instructions: string;
  /** Absent from a server that predates it, and null when none was asked for. */
  prompt?: {
    number: number;
    sent: boolean;
    unavailable_reason?: string | null;
    /** Absent from a server that predates it. */
    link?: string | null;
  } | null;
};

/** The gateway `ExternalUserSummary` wire shape. `link_request` is set when a
 * claim is waiting for the account to confirm it, and absent from a server that
 * predates confirming, which links straight away. */
type ExternalUserSummaryJson = {
  id: string;
  bridge_id: string;
  external_user_id: string;
  external_username: string;
  first_seen_at?: string;
  display_name?: string | null;
  has_handle?: boolean;
  claimed_by?: IdentityClaimantJson[];
  link_request?: { user_id: string; code: LinkCodeJson | null } | null;
};

export function mapLinkCode(json: LinkCodeJson): LinkCode {
  const prompt = json.prompt ?? null;
  return {
    code: json.code,
    expiresAt: json.expires_at,
    expiresInSeconds: json.expires_in_seconds ?? null,
    instructions: json.instructions,
    prompt:
      prompt === null
        ? null
        : {
            number: prompt.number,
            sent: prompt.sent,
            unavailableReason: prompt.unavailable_reason ?? null,
            link: prompt.link ?? null,
          },
  };
}

/**
 * Union of external (bridged human) users across every bridge on the server
 * (`GET /collaborations`, then each bridge's `/users`). The addressing policy's
 * `users` dimension keys off these ExternalUser ids.
 */
export async function fetchAllExternalUsers(server: SwitchServer): Promise<RemoteExternalUser[]> {
  const bridges = await fetchBridges(server);
  const byId = new Map<string, RemoteExternalUser>();
  for (const bridge of bridges) {
    const res = await gatewayFetch(
      server,
      `/collaborations/${encodeURIComponent(bridge.id)}/users`,
      { authenticated: true }
    );
    const users = (await res.json()) as ExternalUserSummaryJson[];
    for (const u of users) byId.set(u.id, { id: u.id, username: u.external_username });
  }
  return [...byId.values()];
}

/**
 * Search one bridge's own user directory (`GET /collaborations/{id}/directory`).
 *
 * This asks the messaging platform rather than Switch's record of who has
 * spoken, which is what lets someone claim their account in a workspace they
 * have never posted in. A platform with no searchable directory answers 501 and
 * a stopped bridge 409; both surface as a `GatewayError` the caller maps onto
 * something it can say out loud rather than an empty result list.
 */
export async function searchBridgeDirectory(
  server: SwitchServer,
  bridgeId: string,
  query: string
): Promise<{ users: BridgeDirectoryUser[]; note: string | null }> {
  const res = await gatewayFetch(
    server,
    `/collaborations/${encodeURIComponent(bridgeId)}/directory?query=${encodeURIComponent(query)}`,
    { authenticated: true }
  );
  type DirectoryUserJson = {
    external_user_id: string;
    username: string;
    display_name: string;
    email?: string | null;
    has_handle?: boolean;
    known_external_user_id?: string | null;
    claimed_by?: IdentityClaimantJson[];
  };
  // A switch-core predating the known-accounts fallback returns the bare array
  // and refuses the search outright when the platform has no directory. Both
  // shapes read the same here; the older one simply never carries a note.
  const json = (await res.json()) as
    | DirectoryUserJson[]
    | { source?: string; note?: string | null; users?: DirectoryUserJson[] };
  const rows = Array.isArray(json) ? json : (json.users ?? []);
  return {
    note: Array.isArray(json) ? null : (json.note ?? null),
    users: rows.map((u) => ({
      externalUserId: u.external_user_id,
      username: u.username,
      displayName: u.display_name,
      email: u.email ?? null,
      hasHandle: u.has_handle ?? true,
      knownExternalUserId: u.known_external_user_id ?? null,
      claimedBy: (u.claimed_by ?? []).map((c) => ({
        userId: c.user_id,
        userName: c.user_name,
        verified: c.verified ?? true,
      })),
    })),
  };
}

/**
 * Claim a platform identity for the signed-in user
 * (`POST /collaborations/{id}/identities`). `user_id` is deliberately omitted:
 * Switch Console only ever claims on behalf of whoever is signed in, and
 * claiming for someone else is an admin action that belongs in the operator
 * dashboard. Claims are not exclusive, so an account someone else has already
 * claimed is claimed normally; a 409 means only that the bridge is stopped and
 * an unseen account cannot be provisioned, and surfaces as a `GatewayError`
 * with that status.
 *
 * A current server answers with the link still pending and a code to post from
 * the account (`link_request`); see {@link issueIdentityLinkCode}. A claim that
 * does not say it can show that code (`expects_confirmation`) gets it as the
 * text of a 409 instead, which is all a Console from before then shows.
 * `wants_prompt` asks it also to message the account with a number to tap; a
 * server that predates that ignores it.
 */
export async function claimBridgeIdentity(
  server: SwitchServer,
  bridgeId: string,
  params: { externalUserId: string; username: string }
): Promise<ExternalUserSummaryJson> {
  const res = await gatewayFetch(
    server,
    `/collaborations/${encodeURIComponent(bridgeId)}/identities`,
    {
      authenticated: true,
      method: 'POST',
      body: {
        external_user_id: params.externalUserId,
        username: params.username,
        expects_confirmation: true,
        wants_prompt: true,
      },
    }
  );
  return (await res.json()) as ExternalUserSummaryJson;
}

/**
 * A fresh code confirming the signed-in user's link to a platform account
 * (`POST /collaborations/{id}/identities/{rowId}/code`), for a link still
 * pending or one made before links had to be confirmed. It replaces any code
 * issued before; the server keeps none, so this is also how a lost code is
 * "shown again". It sends the account a new message to tap as well, retiring the
 * last one's buttons. 409 means the link is already confirmed (or the account
 * cannot be linked at all), 404 that there is nothing to confirm.
 */
export async function issueIdentityLinkCode(
  server: SwitchServer,
  bridgeId: string,
  externalUserRowId: string
): Promise<LinkCode> {
  const res = await gatewayFetch(
    server,
    `/collaborations/${encodeURIComponent(bridgeId)}/identities/${encodeURIComponent(externalUserRowId)}/code`,
    { authenticated: true, method: 'POST', body: { wants_prompt: true } }
  );
  return mapLinkCode((await res.json()) as LinkCodeJson);
}

/**
 * Withdraw the signed-in user's confirmation waiting on a code
 * (`DELETE /collaborations/{id}/identities/{rowId}/request`). Only the request
 * goes: a link that already works — one made before links had to be confirmed
 * — stays, which is what makes this the safe Cancel where
 * {@link releaseBridgeIdentity} is not. 404 means nothing is waiting.
 */
export async function cancelIdentityLinkRequest(
  server: SwitchServer,
  bridgeId: string,
  externalUserRowId: string
): Promise<void> {
  await gatewayFetch(
    server,
    `/collaborations/${encodeURIComponent(bridgeId)}/identities/${encodeURIComponent(externalUserRowId)}/request`,
    { authenticated: true, method: 'DELETE' }
  );
}

/**
 * The links on a messaging app made before links had to be confirmed
 * (`GET /collaborations/{id}/identities/unconfirmed`), which still count. Admin
 * only. A server that predates confirming links has no such route and no such
 * links, so its 404 reads as none — as does a bridge removed meanwhile.
 */
export async function fetchUnconfirmedLinks(
  server: SwitchServer,
  bridgeId: string
): Promise<UnconfirmedLink[]> {
  let res: Response;
  try {
    res = await gatewayFetch(
      server,
      `/collaborations/${encodeURIComponent(bridgeId)}/identities/unconfirmed`,
      { authenticated: true }
    );
  } catch (cause) {
    if (cause instanceof GatewayError && cause.status === 404) return [];
    throw cause;
  }
  const json = (await res.json()) as Array<{
    id: string;
    external_user_id: string;
    external_username: string;
    user_id: string;
    user_name: string;
  }>;
  return json.map((l) => ({
    id: l.id,
    externalUserId: l.external_user_id,
    externalUsername: l.external_username,
    userId: l.user_id,
    userName: l.user_name,
  }));
}

/**
 * Stop trusting these older links on a messaging app until each owner confirms
 * theirs (`POST /collaborations/{id}/identities/require-confirmation`). Admin
 * only. Only the links named move — the ones the admin was shown, not any that
 * appeared since — and each becomes a link waiting for its code, counting for
 * nothing at once. Returns how many moved.
 */
export async function requireLinkConfirmation(
  server: SwitchServer,
  bridgeId: string,
  links: readonly Pick<UnconfirmedLink, 'id' | 'userId'>[]
): Promise<number> {
  const res = await gatewayFetch(
    server,
    `/collaborations/${encodeURIComponent(bridgeId)}/identities/require-confirmation`,
    {
      authenticated: true,
      method: 'POST',
      body: { links: links.map((link) => ({ id: link.id, user_id: link.userId })) },
    }
  );
  return ((await res.json()) as { moved: number }).moved;
}

/**
 * Drop one claim on a platform account, along with any confirmation waiting on
 * it (`DELETE /collaborations/{id}/identities/{rowId}`). `externalUserRowId` is
 * the `ExternalUser` row id, not the platform's id.
 *
 * Several users can hold a claim on the same account, so `userId` says whose
 * to drop; anyone else's is left standing. Null falls back to the server's
 * default — the caller — which is what the app wants when the signed-in user's
 * id has not been read from the server yet. Releasing someone else's claim is
 * admin-only server-side.
 */
export async function releaseBridgeIdentity(
  server: SwitchServer,
  bridgeId: string,
  externalUserRowId: string,
  userId: string | null
): Promise<void> {
  const query = userId === null ? '' : `?user_id=${encodeURIComponent(userId)}`;
  await gatewayFetch(
    server,
    `/collaborations/${encodeURIComponent(bridgeId)}/identities/${encodeURIComponent(externalUserRowId)}${query}`,
    { authenticated: true, method: 'DELETE' }
  );
}

/**
 * The messaging accounts linked to the signed-in user
 * (`GET /auth/me/identities`). An agent whose policy names its owner is
 * unreachable by that owner on any bridge missing from this list, so this is
 * what the addressing UI checks before letting a policy seal an agent off.
 * Only links that count are listed: one still waiting for its code is not.
 */
export async function fetchMyIdentities(server: SwitchServer): Promise<LinkedIdentity[]> {
  const res = await gatewayFetch(server, '/auth/me/identities', { authenticated: true });
  const json = (await res.json()) as Array<{
    id: string;
    bridge_id: string;
    bridge_display_name: string;
    bridge_type: string;
    external_user_id: string;
    external_username: string;
    external_display_name?: string;
    has_handle?: boolean;
    verified?: boolean;
  }>;
  return json.map((i) => ({
    id: i.id,
    bridgeId: i.bridge_id,
    bridgeDisplayName: i.bridge_display_name,
    bridgeType: i.bridge_type,
    externalUserId: i.external_user_id,
    externalUsername: i.external_username,
    externalDisplayName: i.external_display_name ?? i.external_username,
    hasHandle: i.has_handle ?? true,
    verified: i.verified ?? true,
  }));
}

/**
 * The messaging accounts waiting to confirm a link to the signed-in user
 * (`GET /auth/me/identities/pending`). A server that predates confirming links
 * has no such route and no such links, so its 404 reads as none.
 */
export async function fetchMyPendingIdentities(server: SwitchServer): Promise<PendingIdentity[]> {
  let res: Response;
  try {
    res = await gatewayFetch(server, '/auth/me/identities/pending', { authenticated: true });
  } catch (cause) {
    if (cause instanceof GatewayError && cause.status === 404) return [];
    throw cause;
  }
  const json = (await res.json()) as Array<{
    id: string;
    bridge_id: string;
    bridge_display_name: string;
    bridge_type: string;
    external_user_id: string;
    external_username: string;
    external_display_name?: string;
    has_handle?: boolean;
    requested_by_name: string | null;
    code_expires_at: string | null;
  }>;
  return json.map((i) => ({
    id: i.id,
    bridgeId: i.bridge_id,
    bridgeDisplayName: i.bridge_display_name,
    bridgeType: i.bridge_type,
    externalUserId: i.external_user_id,
    externalUsername: i.external_username,
    externalDisplayName: i.external_display_name ?? i.external_username,
    hasHandle: i.has_handle ?? true,
    requestedByName: i.requested_by_name,
    codeExpiresAt: i.code_expires_at,
  }));
}

/**
 * Delete an agent on `server` (session-authed `DELETE /agents/{agentId}`). Used
 * to deregister a subagent's child identity when it is removed from Switch Console.
 * The signed-in user must own the agent.
 */
export async function deleteAgent(server: SwitchServer, agentId: string): Promise<void> {
  await gatewayFetch(server, `/agents/${encodeURIComponent(agentId)}`, {
    authenticated: true,
    method: 'DELETE',
  });
}

/**
 * Export a room's configuration as YAML (`GET /rooms/{roomId}/yaml`). Returns
 * the raw YAML text, in the shape `POST /rooms/from-yaml` accepts, so the
 * exported file round-trips through import unchanged.
 *
 * Each section can be dropped via its boolean toggles (default: all included).
 */
export async function exportRoomYaml(
  server: SwitchServer,
  roomId: string,
  sections?: {
    agents?: boolean;
    users?: boolean;
    references?: boolean;
    docs?: boolean;
    roles?: boolean;
  }
): Promise<string> {
  const params = new URLSearchParams();
  if (sections?.agents === false) params.set('agents', 'false');
  if (sections?.users === false) params.set('users', 'false');
  if (sections?.references === false) params.set('references', 'false');
  if (sections?.docs === false) params.set('docs', 'false');
  if (sections?.roles === false) params.set('roles', 'false');
  const query = params.toString();
  const path = `/rooms/${encodeURIComponent(roomId)}/yaml${query ? `?${query}` : ''}`;
  const res = await gatewayFetch(server, path, { authenticated: true });
  return res.text();
}

/** The result of provisioning a room from a YAML template. */
export type TemplateProvisionResult = {
  roomId: string;
  roomName: string;
  failedAttachments: Array<{ kind: string; id: string; error: string }>;
};

/** The result of provisioning a room group from a YAML template. */
export type GroupProvisionResult = {
  groupId: string;
  groupName: string;
  rooms: TemplateProvisionResult[];
  /** Rooms or links that could not be created. The others were. */
  errors: Array<Record<string, unknown> & { error: string }>;
};

export type ProvisionFromTemplateResult =
  | ({ kind: 'room' } & TemplateProvisionResult)
  | ({ kind: 'group' } & GroupProvisionResult);

type RoomJson = {
  room_id: string;
  room_name: string;
  failed_attachments?: Array<{ kind: string; id: string; error: string }>;
};

function toRoomResult(json: RoomJson): TemplateProvisionResult {
  return {
    roomId: json.room_id,
    roomName: json.room_name,
    failedAttachments: json.failed_attachments ?? [],
  };
}

/**
 * Create a room, or a group of rooms, from a YAML template
 * (`POST /rooms/from-yaml`). Sends the template as a JSON body with the YAML
 * text and any user-supplied inputs. The server parses the template,
 * interpolates inputs, and provisions everything in one call; the document's
 * shape decides which result comes back.
 *
 * A 400 carries a `detail` naming the bad input; the caller maps it back to
 * the form field.
 */
export async function createRoomFromTemplate(
  server: SwitchServer,
  yamlText: string,
  inputs: Record<string, string | number | boolean>,
  /** The template's display name, so the run it starts says where it came from. */
  templateName?: string
): Promise<ProvisionFromTemplateResult> {
  const res = await gatewayFetch(server, '/rooms/from-yaml', {
    authenticated: true,
    method: 'POST',
    body: { yaml: yamlText, inputs, ...(templateName ? { template_name: templateName } : {}) },
  });
  return toProvisionResult((await res.json()) as ProvisionJson);
}

type ProvisionJson =
  | RoomJson
  | {
      group_id: string;
      group_name: string;
      rooms?: RoomJson[];
      errors?: Array<Record<string, unknown> & { error: string }>;
    };

function toProvisionResult(json: ProvisionJson): ProvisionFromTemplateResult {
  if ('group_id' in json) {
    return {
      kind: 'group',
      groupId: json.group_id,
      groupName: json.group_name,
      rooms: (json.rooms ?? []).map(toRoomResult),
      errors: json.errors ?? [],
    };
  }
  return { kind: 'room', ...toRoomResult(json) };
}

/** One agent a template run creates, resolved by the Use page, as the server takes it. */
export type TemplateRunAgent = {
  /** How the template names it, for matching a refusal to its card. */
  slot: string;
  name: string;
  description: string;
  displayName: string | null;
  instructions: string;
  provider: string;
  /** One of the owner's machines on the server, by id or exact name. */
  machine: string;
  model: string | null;
  advancedConfig: Record<string, unknown>;
  isolation: 'shared' | 'isolated';
  autoMode: boolean;
  autoApprove: boolean;
  /** May start with `{$agents_dir}`, the machine's own folder for agents; null for the agent's own workspace there. */
  directory: string | null;
  addressing: 'owner' | 'owner-agents' | 'anyone';
  connections: { service: string; access: 'read' | 'write' | null; repos: string[] }[];
};

/** Why one agent of a run could not be created, with the server's reason code. */
export type TemplateRunProblem = { slot: string; code: string; message: string };

export type TemplateRunResult =
  | {
      kind: 'created';
      createdAgents: {
        slot: string;
        agentId: string;
        name: string;
        machine: { id: string; name: string };
        /** False when it was not taking events before its rooms were made: the kickoff may not have reached it. */
        listening: boolean;
      }[];
      room: ProvisionFromTemplateResult | null;
    }
  | {
      /** Nothing was kept: `agents_not_created` before anything existed, or
       * `run_undone` when created agents were deleted again. */
      kind: 'refused';
      code: string;
      message: string;
      problems: TemplateRunProblem[];
      /** Agents of the run that could not be deleted again. */
      leftBehind: string[];
    };

const templateRunRefusalSchema = z.object({
  detail: z.string(),
  code: z.string(),
  problems: z
    .array(z.object({ slot: z.string(), code: z.string(), message: z.string() }))
    .optional(),
  left_behind: z.array(z.string()).optional(),
});

/**
 * Run a template that creates agents, in one request: the agents as managed
 * agents of the signed-in person on their machines, then the room half
 * (`yamlText`, naming them by name; null for no room). The server checks
 * everything first and keeps nothing when the run fails.
 */
export async function runTemplateWithAgents(
  server: SwitchServer,
  body: {
    agents: TemplateRunAgent[];
    yamlText: string | null;
    inputs: Record<string, string | number | boolean>;
    templateName: string;
  }
): Promise<TemplateRunResult> {
  return postTemplateRun(server, '/rooms/from-template', {
    agents: body.agents.map((a) => ({
      slot: a.slot,
      name: a.name,
      description: a.description,
      display_name: a.displayName,
      instructions: a.instructions,
      provider: a.provider,
      machine: a.machine,
      model: a.model,
      advanced_config: a.advancedConfig,
      isolation: a.isolation,
      auto_mode: a.autoMode,
      auto_approve: a.autoApprove,
      directory: a.directory,
      addressing: a.addressing,
      connections: a.connections,
    })),
    yaml: body.yamlText,
    inputs: body.inputs,
    template_name: body.templateName,
  });
}

/**
 * Run a template from its document, in one request: the server works the
 * agents and rooms out of the document and the inputs (a version 2
 * document's conditions and references are the server's to resolve), checks
 * everything, and keeps nothing when the run fails.
 */
export async function runTemplateDocument(
  server: SwitchServer,
  body: {
    template: string;
    inputs: Record<string, string | number | boolean>;
    /** Existing agents standing in for slots that allow it, by resource key. */
    filled: Record<string, string>;
    templateName: string;
    /**
     * The template the document is, when it is one: the server records the run
     * as that template's, to update its agents from, only when the document is
     * exactly the template's.
     */
    templateId: string | null;
  }
): Promise<TemplateRunResult> {
  return postTemplateRun(server, '/rooms/from-template-document', {
    template: body.template,
    inputs: body.inputs,
    filled: body.filled,
    template_name: body.templateName,
    ...(body.templateId !== null ? { template_id: body.templateId } : {}),
  });
}

async function postTemplateRun(
  server: SwitchServer,
  path: string,
  body: Record<string, unknown>
): Promise<TemplateRunResult> {
  let res: Response;
  try {
    res = await gatewayFetch(server, path, { authenticated: true, method: 'POST', body });
  } catch (error) {
    if (error instanceof GatewayError && error.status === 409 && error.body) {
      const parsed = templateRunRefusalSchema.safeParse(JSON.parse(error.body));
      if (parsed.success) {
        return {
          kind: 'refused',
          code: parsed.data.code,
          message: parsed.data.detail,
          problems: parsed.data.problems ?? [],
          leftBehind: parsed.data.left_behind ?? [],
        };
      }
    }
    throw error;
  }
  const json = (await res.json()) as {
    created_agents: {
      slot: string;
      agent_id: string;
      name: string;
      machine: { id: string; name: string };
      listening: boolean;
    }[];
    room: ProvisionJson | null;
  };
  return {
    kind: 'created',
    createdAgents: json.created_agents.map((a) => ({
      slot: a.slot,
      agentId: a.agent_id,
      name: a.name,
      machine: a.machine,
      listening: a.listening,
    })),
    room: json.room === null ? null : toProvisionResult(json.room),
  };
}

// ── Template runs ───────────────────────────────────────────────────────────

/** `paused` waits for its owner to continue it; `stopped` refuses further
 * agent room creation for good. */
export type TemplateRunState = 'running' | 'paused' | 'stopped';

/** One room of a run, the root included. */
export type TemplateRunRoom = {
  id: string;
  name: string;
  /** Null for the root room. */
  parentRoomId: string | null;
  /** Null when a person created the room. */
  createdByAgentId: string | null;
  createdByAgentName: string | null;
  templateName: string | null;
  createdAt: string;
  archived: boolean;
};

/**
 * A chain of rooms that started in one room a person made: every room an
 * agent created from there, and every room those rooms' agents created.
 */
export type TemplateRun = {
  rootRoomId: string;
  rootRoomName: string;
  /** The person who made the root room, or the agent that did. */
  startedByName: string | null;
  /** The first template used in the run. */
  templateName: string | null;
  startedAt: string;
  lastActivityAt: string;
  state: TemplateRunState;
  /** An agent is mid-turn in one of the run's rooms right now. */
  working: boolean;
  /** Why the run is paused or stopped, as a sentence. */
  reason: string | null;
  /** Who stopped or continued it. Null when the server paused it. */
  changedByName: string | null;
  /** The room a paused request would have repeated. */
  pausedRepeatOf: string | null;
  /** Whether the signed-in user may stop or continue it. */
  canControl: boolean;
  /** In creation order, the root first. */
  rooms: TemplateRunRoom[];
};

type TemplateRunRoomJson = {
  id: string;
  name: string;
  parent_room_id: string | null;
  created_by_agent_id: string | null;
  created_by_agent_name: string | null;
  template_name: string | null;
  created_at: string;
  archived: boolean;
};

type TemplateRunJson = {
  root_room_id: string;
  root_room_name: string;
  started_by_name: string | null;
  template_name: string | null;
  started_at: string;
  last_activity_at: string;
  state: TemplateRunState;
  working?: boolean;
  reason: string | null;
  changed_by_name: string | null;
  paused_repeat_of: string | null;
  can_control: boolean;
  rooms: TemplateRunRoomJson[];
};

function toTemplateRun(json: TemplateRunJson): TemplateRun {
  return {
    rootRoomId: json.root_room_id,
    rootRoomName: json.root_room_name,
    startedByName: json.started_by_name ?? null,
    templateName: json.template_name,
    startedAt: json.started_at,
    lastActivityAt: json.last_activity_at,
    state: json.state,
    working: json.working ?? false,
    reason: json.reason,
    changedByName: json.changed_by_name,
    pausedRepeatOf: json.paused_repeat_of,
    canControl: json.can_control,
    rooms: (json.rooms ?? []).map((r) => ({
      id: r.id,
      name: r.name,
      parentRoomId: r.parent_room_id,
      createdByAgentId: r.created_by_agent_id,
      createdByAgentName: r.created_by_agent_name,
      templateName: r.template_name,
      createdAt: r.created_at,
      archived: r.archived,
    })),
  };
}

/**
 * The runs the signed-in user may see, newest activity first
 * (`GET /template-runs`). Null when the server does not support the endpoint
 * (404): a server from before runs were recorded.
 */
export async function fetchTemplateRuns(server: SwitchServer): Promise<TemplateRun[] | null> {
  try {
    const res = await gatewayFetch(server, '/template-runs', { authenticated: true });
    const json = (await res.json()) as TemplateRunJson[];
    return json.map(toTemplateRun);
  } catch (e) {
    if (e instanceof GatewayError && e.status === 404) return null;
    throw e;
  }
}

/**
 * Stop or continue a run (`POST /template-runs/{root}/stop` or `/continue`).
 * The server answers 403 when the user may not control it, 404 for an unknown
 * run and 409 for one already stopped; the `detail` says which.
 */
export async function changeTemplateRun(
  server: SwitchServer,
  rootRoomId: string,
  action: 'stop' | 'continue'
): Promise<TemplateRun> {
  const res = await gatewayFetch(
    server,
    `/template-runs/${encodeURIComponent(rootRoomId)}/${action}`,
    { authenticated: true, method: 'POST' }
  );
  return toTemplateRun((await res.json()) as TemplateRunJson);
}

// ── Stored templates (template registry) ────────────────────────────────────

export type StoredTemplateSummary = {
  id: string;
  name: string;
  description: string;
  kind: string;
  creator: string;
  /** The owner's user id, so the Console can mark the signed-in user's own templates. Null for one that comes with Switch. */
  ownerId: string | null;
  /** False once the owner has left the workspace, when only the platform
   * operator can change it. A server that does not say is read as true. */
  ownerInWorkspace: boolean;
  /** Comes with Switch: served by the server itself, and nobody can change or delete it. */
  official: boolean;
  /** Starts at 1 and goes up by one each time the document is changed. */
  version: number;
  /** `private` is seen by its owner only (or the platform operator). */
  readVisibility: TemplateVisibility;
  /** `public` lets anyone who can read it change it. */
  writeVisibility: TemplateVisibility;
  /** Whether the signed-in user may change the document, as the server judges
   * it. Null when the server does not say. */
  canEdit: boolean | null;
  /** Whether the signed-in user may remove it or change who uses it: the
   * owner, or the platform operator. Null when the server does not say. */
  canManage: boolean | null;
};

export type TemplateVisibility = 'public' | 'private';

export type StoredTemplateDetail = StoredTemplateSummary & {
  definition: string;
};

type RegistryTemplateSummary = {
  id: string;
  owner_id: string | null;
  owner_name: string | null;
  owner_in_workspace?: boolean;
  name: string;
  description: string;
  kind: string;
  version?: number;
  read_visibility?: TemplateVisibility;
  write_visibility?: TemplateVisibility;
  can_edit?: boolean;
  can_manage?: boolean;
  official?: boolean;
};

function toSummary(t: RegistryTemplateSummary): StoredTemplateSummary {
  return {
    id: t.id,
    name: t.name,
    description: t.description,
    kind: t.kind,
    creator: t.owner_name ?? t.owner_id ?? 'Switch',
    ownerId: t.owner_id,
    ownerInWorkspace: t.owner_in_workspace ?? true,
    official: t.official ?? false,
    // A server that does not report versions is read as being on the first.
    version: t.version ?? 1,
    // A server without visibility fields shares every template and lets only
    // its owner change it, which is what these defaults say.
    readVisibility: t.read_visibility ?? 'public',
    writeVisibility: t.write_visibility ?? 'private',
    canEdit: t.can_edit ?? null,
    canManage: t.can_manage ?? null,
  };
}

/** The templates the signed-in user may see, optionally narrowed by kind or
 * by a search over name and description. */
export async function fetchTemplates(
  server: SwitchServer,
  filter: { kind?: string; q?: string } = {}
): Promise<StoredTemplateSummary[]> {
  const params = new URLSearchParams();
  if (filter.kind) params.set('kind', filter.kind);
  if (filter.q) params.set('q', filter.q);
  const qs = params.size > 0 ? `?${params}` : '';
  const res = await gatewayFetch(server, `/templates${qs}`, {
    authenticated: true,
  });
  const json = (await res.json()) as RegistryTemplateSummary[];
  return json.map(toSummary);
}

/** Store a template document on the server's registry (`POST /templates`). */
export async function createTemplate(
  server: SwitchServer,
  params: {
    name: string;
    description: string;
    kind: string;
    content: string;
    readVisibility?: TemplateVisibility;
    writeVisibility?: TemplateVisibility;
  }
): Promise<StoredTemplateDetail> {
  const { readVisibility, writeVisibility, ...rest } = params;
  const res = await gatewayFetch(server, '/templates', {
    authenticated: true,
    method: 'POST',
    body: {
      ...rest,
      // Left out when unset: a server without visibility refuses unknown fields.
      ...(readVisibility ? { read_visibility: readVisibility } : {}),
      ...(writeVisibility ? { write_visibility: writeVisibility } : {}),
    },
  });
  const t = (await res.json()) as RegistryTemplateSummary & { content: string };
  return { ...toSummary(t), definition: t.content };
}

/** Change a stored template (`PATCH /templates/{id}`). The server answers
 * 404 for a template the caller may not read, 403 for one they may not
 * edit, and 409 when the owner already has a template by the new name. */
export async function updateTemplate(
  server: SwitchServer,
  templateId: string,
  changes: {
    name?: string;
    description?: string;
    /** The listing label, sent when an edit changed the document's shape. */
    kind?: string;
    content?: string;
    readVisibility?: TemplateVisibility;
    writeVisibility?: TemplateVisibility;
  }
): Promise<StoredTemplateDetail> {
  const { readVisibility, writeVisibility, ...rest } = changes;
  const res = await gatewayFetch(server, `/templates/${encodeURIComponent(templateId)}`, {
    authenticated: true,
    method: 'PATCH',
    body: {
      ...rest,
      ...(readVisibility ? { read_visibility: readVisibility } : {}),
      ...(writeVisibility ? { write_visibility: writeVisibility } : {}),
    },
  });
  const t = (await res.json()) as RegistryTemplateSummary & { content: string };
  return { ...toSummary(t), definition: t.content };
}

/**
 * Count a run of a stored or official template (`POST /templates/{id}/runs`),
 * once the whole run has succeeded, whichever way it ran. Only a count for the
 * catalogue. The server counts a person's report once per template in a few
 * minutes, and not after a run it counted itself, so reporting every run is
 * safe. False when the server refused it (404): one from before runs were
 * counted, or a template the person can no longer read.
 */
export async function recordTemplateRun(
  server: SwitchServer,
  templateId: string
): Promise<boolean> {
  try {
    await gatewayFetch(server, `/templates/${encodeURIComponent(templateId)}/runs`, {
      authenticated: true,
      method: 'POST',
    });
    return true;
  } catch (e) {
    if (e instanceof GatewayError && e.status === 404) return false;
    throw e;
  }
}

/** Remove a template from the server's registry (`DELETE /templates/{id}`). */
export async function deleteTemplate(server: SwitchServer, templateId: string): Promise<void> {
  await gatewayFetch(server, `/templates/${encodeURIComponent(templateId)}`, {
    authenticated: true,
    method: 'DELETE',
  });
}

export async function fetchTemplateDetail(
  server: SwitchServer,
  templateId: string
): Promise<StoredTemplateDetail> {
  const res = await gatewayFetch(server, `/templates/${encodeURIComponent(templateId)}`, {
    authenticated: true,
  });
  const t = (await res.json()) as RegistryTemplateSummary & { content: string };
  return { ...toSummary(t), definition: t.content };
}

/**
 * Fetch the JSON Schema describing a valid room template. Returns null when
 * the server does not support the endpoint (404): older servers without
 * `params:` support.
 */
export async function fetchTemplateSchema(
  server: SwitchServer
): Promise<Record<string, unknown> | null> {
  try {
    const res = await gatewayFetch(server, '/rooms/template-schema', {
      authenticated: true,
    });
    return (await res.json()) as Record<string, unknown>;
  } catch (e) {
    if (e instanceof GatewayError && e.status === 404) return null;
    throw e;
  }
}

export async function fetchRoomRoles(
  server: SwitchServer,
  roomId: string
): Promise<RemoteRoomRole[]> {
  const res = await gatewayFetch(server, `/rooms/${encodeURIComponent(roomId)}/roles`, {
    authenticated: true,
  });
  return ((await res.json()) as RoomRoleJson[]).map(mapRoomRole);
}

/** The gateway `RoomRoleDetail` wire shape. */
type RoomRoleJson = {
  name: string;
  instructions: string;
  exclusive: boolean;
  held_by?: string[];
};

function mapRoomRole(r: RoomRoleJson): RemoteRoomRole {
  return {
    name: r.name,
    instructions: r.instructions,
    exclusive: r.exclusive,
    heldBy: r.held_by ?? [],
  };
}

/**
 * Define a role in a room (`POST /rooms/{id}/roles`). Requires write access;
 * a name already taken in the room is refused. Resolves to the room's roles as
 * they now stand.
 */
export async function createRoomRole(
  server: SwitchServer,
  roomId: string,
  role: RoomRoleInput
): Promise<RemoteRoomRole[]> {
  const res = await gatewayFetch(server, `/rooms/${encodeURIComponent(roomId)}/roles`, {
    authenticated: true,
    method: 'POST',
    body: role,
  });
  return ((await res.json()) as RoomRoleJson[]).map(mapRoomRole);
}

/**
 * Change a role's instructions or exclusivity (`PATCH /rooms/{id}/roles/{name}`).
 * The name cannot change. An agent already holding the role keeps the
 * instructions it was given until it takes the role again.
 */
export async function updateRoomRole(
  server: SwitchServer,
  roomId: string,
  name: string,
  changes: { instructions?: string; exclusive?: boolean }
): Promise<RemoteRoomRole[]> {
  const res = await gatewayFetch(
    server,
    `/rooms/${encodeURIComponent(roomId)}/roles/${encodeURIComponent(name)}`,
    { authenticated: true, method: 'PATCH', body: changes }
  );
  return ((await res.json()) as RoomRoleJson[]).map(mapRoomRole);
}

/** Remove a role from a room, and any agent's hold on it (`DELETE /rooms/{id}/roles/{name}`). */
export async function deleteRoomRole(
  server: SwitchServer,
  roomId: string,
  name: string
): Promise<RemoteRoomRole[]> {
  const res = await gatewayFetch(
    server,
    `/rooms/${encodeURIComponent(roomId)}/roles/${encodeURIComponent(name)}`,
    { authenticated: true, method: 'DELETE' }
  );
  return ((await res.json()) as RoomRoleJson[]).map(mapRoomRole);
}

/** The gateway `RoomSummary` wire shape. `RoomDetail` (returned by create) is a
 * superset, so the same mapper serves both. */
type RoomSummaryJson = {
  id: string;
  name: string;
  description: string;
  channel_type: string | null;
  agent_count: number;
  bridge_id?: string | null;
  bridge_display_name: string | null;
  bridge_type?: string | null;
  external_channel_url?: string | null;
  owner_id?: string | null;
  viewer_is_member?: boolean;
  viewer_is_room_admin?: boolean;
  is_console_chat?: boolean;
  /** Its people are its Switch members; absent from a server too old to count them. */
  people_are_members?: boolean;
  archived: boolean;
  created_at: string;
  /** Absent from a server too old to say. */
  last_message_at?: string | null;
  write_visibility?: string;
  /** What the caller may do with the room, decided by the routes' own rules; absent from an older server. */
  can_write?: boolean;
  can_change_members?: boolean;
  can_invite_agents?: boolean;
  can_add_people?: boolean;
  can_attach?: boolean;
  can_remove_members?: boolean;
  can_manage?: boolean;
  /** Absent from a server that predates room admins, where archiving took `can_manage`. */
  can_archive?: boolean;
  /** Absent from a server that predates room admins. */
  can_manage_admins?: boolean;
  can_unlink?: boolean;
  group_id?: string | null;
  group_name?: string | null;
  owner_name?: string | null;
  read_visibility?: string;
  connected_user_count?: number;
};

function mapRoomSummary(r: RoomSummaryJson): RemoteRoomSummary {
  return {
    id: r.id,
    name: r.name,
    description: r.description,
    channelType: r.channel_type,
    agentCount: r.agent_count,
    bridgeDisplayName: r.bridge_display_name,
    bridgeType: r.bridge_type ?? null,
    externalChannelUrl: r.external_channel_url ?? null,
    ownerId: r.owner_id ?? null,
    viewerIsMember: r.viewer_is_member ?? false,
    viewerIsRoomAdmin: r.viewer_is_room_admin ?? false,
    isConsoleChat: r.is_console_chat ?? false,
    ...(r.people_are_members !== undefined ? { peopleAreMembers: r.people_are_members } : {}),
    archived: r.archived,
    // In the same form as every other time Console orders rooms by, which
    // the server writes with a space where ISO 8601 has a `T`.
    createdAt: isoTimestampOr(r.created_at),
    lastMessageAt: r.last_message_at ? isoTimestampOr(r.last_message_at) : null,
    // The same reading as a room's detail, so the list and the room page offer the same changes.
    writeVisibility: visibilityOf(r.write_visibility),
    ...(r.read_visibility !== undefined ? { readVisibility: visibilityOf(r.read_visibility) } : {}),
    ...(r.bridge_id !== undefined ? { bridgeId: r.bridge_id } : {}),
    ...(r.group_id !== undefined ? { groupId: r.group_id, groupName: r.group_name ?? null } : {}),
    ...(r.owner_name !== undefined ? { ownerName: r.owner_name } : {}),
    ...(r.connected_user_count !== undefined ? { connectedUserCount: r.connected_user_count } : {}),
    ...(r.can_write !== undefined && r.can_manage !== undefined
      ? {
          serverPermissions: {
            canWrite: r.can_write,
            // Who is in a room took write access until the server said otherwise.
            canChangeMembers: r.can_change_members ?? r.can_write,
            // Bringing agents in took the same as any member change until the server said otherwise.
            canInviteAgents: r.can_invite_agents ?? r.can_change_members ?? r.can_write,
            // Each of these was one write or members flag on an older server.
            canAddPeople: r.can_add_people ?? r.can_change_members ?? r.can_write,
            canAttach: r.can_attach ?? r.can_write,
            canRemoveMembers: r.can_remove_members ?? r.can_change_members ?? r.can_write,
            canManage: r.can_manage,
            // Archiving took managing the room until room admins.
            canArchive: r.can_archive ?? r.can_manage,
            canManageAdmins: r.can_manage_admins ?? false,
            // Detaching took write access until the server said otherwise.
            canUnlink: r.can_unlink ?? r.can_write,
          },
        }
      : {}),
  };
}

export async function fetchRooms(server: SwitchServer): Promise<RemoteRoomSummary[]> {
  const res = await gatewayFetch(server, '/rooms', { authenticated: true });
  const json = (await res.json()) as RoomSummaryJson[];
  return json.map(mapRoomSummary);
}

/** The gateway `RoomDetail` wire shape — `RoomSummary` plus the fields only a
 * single-room read carries. */
type RoomDetailJson = RoomSummaryJson & {
  instructions?: string | null;
  agent_ids?: string[];
  connected_user_names?: string[];
  /** Absent from a server that predates room admins. */
  room_admins?: RoomAdminJson[];
  room_admin_candidates?: { user_id: string; name: string }[];
  /** Absent from a server that predates it; kept absent rather than read as
   * "no channel", so the delete dialog can say it does not know. */
  channel_on_delete?: ChannelRetirement | null;
  linked_channel_name?: string | null;
  read_visibility?: string;
  group_id?: string | null;
  group_name?: string | null;
  owner_name?: string | null;
  bridge_id?: string | null;
  agent_statuses?: Record<string, string>;
  agent_room_settings?: Record<string, RoomAgentSettings>;
  agent_settings_editable?: string[];
  agent_settings_fields?: Record<string, RoomSettingField[]>;
  roles?: RoomRoleJson[];
  join_event_listeners?: string[];
  external_channel_id?: string | null;
  transport_room_id?: string | null;
  archived_at?: string | null;
  /** Absent from a server that predates decision routing, and null on a
   * server with it switched off. Read beside `routing` for whether
   * Auto-route can act. */
  auto_route?: RoomAutoRouteJson | null;
  /** Absent from a server that predates one routing mode per room. */
  routing?: RoomRoutingJson | null;
};

/** The gateway `RoomAdminEntry` wire shape. */
type RoomAdminJson = {
  user_id: string;
  name?: string | null;
  granted_by?: string | null;
  granted_at: string;
};

function mapRoomAdmin(a: RoomAdminJson): RemoteRoomAdmin {
  return {
    userId: a.user_id,
    name: a.name ?? null,
    grantedBy: a.granted_by ?? null,
    grantedAt: a.granted_at,
  };
}

/** The server's visibility words; anything else reads as private, the narrower of the two. */
function visibilityOf(value: string | undefined): RoomVisibility {
  // Absent only from a server that predates the setting, where every room was open.
  if (value === undefined) return 'public';
  return value === 'public' ? 'public' : 'private';
}

function mapRoomDetail(r: RoomDetailJson): RemoteRoomDetail {
  return {
    ...mapRoomSummary(r),
    instructions: r.instructions ?? null,
    agentIds: r.agent_ids ?? [],
    connectedUserNames: r.connected_user_names ?? [],
    roomAdmins: (r.room_admins ?? []).map(mapRoomAdmin),
    roomAdminCandidates: (r.room_admin_candidates ?? []).map((p) => ({
      userId: p.user_id,
      name: p.name,
    })),
    channelOnDelete: r.channel_on_delete,
    linkedChannelName: r.linked_channel_name ?? null,
    readVisibility: visibilityOf(r.read_visibility),
    writeVisibility: visibilityOf(r.write_visibility),
    groupId: r.group_id ?? null,
    groupName: r.group_name ?? null,
    ownerName: r.owner_name ?? null,
    bridgeId: r.bridge_id ?? null,
    agentStatuses: r.agent_statuses ?? {},
    agentRoomSettings: r.agent_room_settings ?? {},
    agentSettingsEditable: r.agent_settings_editable ?? [],
    agentSettingsFields: r.agent_settings_fields ?? {},
    roles: (r.roles ?? []).map(mapRoomRole),
    joinEventListeners: r.join_event_listeners ?? [],
    externalChannelId: r.external_channel_id ?? null,
    transportRoomId: r.transport_room_id ?? null,
    archivedAt: r.archived_at ?? null,
    ...(r.routing ? { routing: roomRouting(r.routing, r.auto_route) } : {}),
  };
}

/**
 * Name a room after the channel it is linked to (`POST /rooms/{id}/sync-name`),
 * so it follows the channel's renames from then on. The room's owner or an
 * admin only; refused while Switch has not seen the channel's name.
 */
export async function syncRoomName(
  server: SwitchServer,
  roomId: string
): Promise<RemoteRoomDetail> {
  const res = await gatewayFetch(server, `/rooms/${encodeURIComponent(roomId)}/sync-name`, {
    authenticated: true,
    method: 'POST',
  });
  return mapRoomDetail((await res.json()) as RoomDetailJson);
}

/** One room in full (`GET /rooms/{id}`) — what its configuration page reads. */
export async function fetchRoomDetail(
  server: SwitchServer,
  roomId: string
): Promise<RemoteRoomDetail> {
  const res = await gatewayFetch(server, `/rooms/${encodeURIComponent(roomId)}`, {
    authenticated: true,
  });
  return mapRoomDetail((await res.json()) as RoomDetailJson);
}

/**
 * Switch agent ids that are members of a room. One call for the whole room,
 * rather than asking every candidate agent what it belongs to. Connecting to a
 * room is only meaningful for an agent already in it, so this is what scopes the
 * agent picker when starting a session from a room.
 */
export async function fetchRoomAgentIds(server: SwitchServer, roomId: string): Promise<string[]> {
  return (await fetchRoomDetail(server, roomId)).agentIds;
}

/**
 * A room's visibility as a server takes it. A private room also says its
 * write visibility is private: a server with room permission tiers ignores
 * it, and an older one refuses private-read with public-write (the pair a
 * once "read & write" room would otherwise be left with) and would store a
 * new private room writable by everyone.
 */
function roomVisibilityBody(access: RoomVisibility): {
  read_visibility: RoomVisibility;
  write_visibility?: RoomVisibility;
} {
  return access === 'private'
    ? { read_visibility: 'private', write_visibility: 'private' }
    : { read_visibility: 'public' };
}
/**
 * Change a room's own settings (`PATCH /rooms/{id}`). Requires write access to
 * the room; the gateway returns the room as it now stands, so the caller reads
 * back what was actually stored rather than assuming its own input landed.
 *
 * A field left out is left alone. An empty string is a real value and clears the
 * field — that is how a description or a set of instructions is removed.
 */
export async function updateRoom(
  server: SwitchServer,
  roomId: string,
  changes: {
    name?: string;
    description?: string;
    instructions?: string;
    readVisibility?: RoomVisibility;
  }
): Promise<RemoteRoomDetail> {
  const { readVisibility, ...fields } = changes;
  const res = await gatewayFetch(server, `/rooms/${encodeURIComponent(roomId)}`, {
    authenticated: true,
    method: 'PATCH',
    body: {
      ...fields,
      ...(readVisibility !== undefined ? roomVisibilityBody(readVisibility) : {}),
    },
  });
  return mapRoomDetail((await res.json()) as RoomDetailJson);
}

/**
 * File a room under a group, or take it out of one with null
 * (`PUT /rooms/{id}/group`). Requires write access; a group that does not exist
 * is refused.
 */
export async function setRoomGroup(
  server: SwitchServer,
  roomId: string,
  groupId: string | null
): Promise<RemoteRoomDetail> {
  const res = await gatewayFetch(server, `/rooms/${encodeURIComponent(roomId)}/group`, {
    authenticated: true,
    method: 'PUT',
    body: { group_id: groupId },
  });
  return mapRoomDetail((await res.json()) as RoomDetailJson);
}

/**
 * Replace what a managed agent runs with in one room in place of its own
 * settings (`PUT /rooms/{id}/agents/{agentId}/settings`); empty settings have
 * it run there as it does everywhere. The room's owner or a room admin, or the
 * agent's own owner.
 */
export async function setRoomAgentSettings(
  server: SwitchServer,
  roomId: string,
  agentId: string,
  settings: RoomAgentSettings
): Promise<RemoteRoomDetail> {
  const res = await gatewayFetch(
    server,
    `/rooms/${encodeURIComponent(roomId)}/agents/${encodeURIComponent(agentId)}/settings`,
    { authenticated: true, method: 'PUT', body: settings }
  );
  return mapRoomDetail((await res.json()) as RoomDetailJson);
}

/**
 * Whether one member agent is told when someone joins the room
 * (`PATCH /rooms/{id}/agents/{agentId}`). Requires write access; an agent not
 * in the room is refused.
 */
export async function setRoomAgentJoinEvents(
  server: SwitchServer,
  roomId: string,
  agentId: string,
  receivesJoinEvents: boolean
): Promise<RemoteRoomDetail> {
  const res = await gatewayFetch(
    server,
    `/rooms/${encodeURIComponent(roomId)}/agents/${encodeURIComponent(agentId)}`,
    { authenticated: true, method: 'PATCH', body: { receives_join_events: receivesJoinEvents } }
  );
  return mapRoomDetail((await res.json()) as RoomDetailJson);
}

/**
 * Invite people to a bridged room by their messaging-app usernames
 * (`POST /rooms/{id}/users`). Requires write access, and a room whose bridge is
 * running. The server does not say who it could not add, so the caller compares
 * the names it asked for with the room's people afterwards.
 */
export async function addRoomUsers(
  server: SwitchServer,
  roomId: string,
  userNames: string[]
): Promise<RemoteRoomDetail> {
  const res = await gatewayFetch(server, `/rooms/${encodeURIComponent(roomId)}/users`, {
    authenticated: true,
    method: 'POST',
    body: { user_names: userNames },
  });
  return mapRoomDetail((await res.json()) as RoomDetailJson);
}

/**
 * Archive a room, or bring it back (`POST /rooms/{id}/archive|unarchive`).
 * Requires write access. An archived room drops out of room lists and agents
 * can no longer join it; nothing in it is deleted.
 */
export async function setRoomArchived(
  server: SwitchServer,
  roomId: string,
  archived: boolean
): Promise<RemoteRoomDetail> {
  const res = await gatewayFetch(
    server,
    `/rooms/${encodeURIComponent(roomId)}/${archived ? 'archive' : 'unarchive'}`,
    { authenticated: true, method: 'POST' }
  );
  return mapRoomDetail((await res.json()) as RoomDetailJson);
}

/**
 * Make a person in the room one of its room admins, or take them off
 * (`PUT|DELETE /rooms/{id}/admins/{userId}`). Choosing them takes the room's
 * owner or the platform operator; a room admin may take themselves off. The
 * server refuses someone who cannot be one (an agent, or someone not in the
 * room) in its own words.
 */
export async function setRoomAdmin(
  server: SwitchServer,
  roomId: string,
  userId: string,
  admin: boolean
): Promise<RemoteRoomDetail> {
  const res = await gatewayFetch(
    server,
    `/rooms/${encodeURIComponent(roomId)}/admins/${encodeURIComponent(userId)}`,
    { authenticated: true, method: admin ? 'PUT' : 'DELETE' }
  );
  return mapRoomDetail((await res.json()) as RoomDetailJson);
}

/** The archived rooms the signed-in user can see (`GET /rooms?include_archived=true`, archived only). */
export async function fetchArchivedRooms(server: SwitchServer): Promise<RemoteRoomSummary[]> {
  const res = await gatewayFetch(server, '/rooms?include_archived=true', { authenticated: true });
  const json = (await res.json()) as RoomSummaryJson[];
  return json.filter((room) => room.archived).map(mapRoomSummary);
}

/**
 * Set a room's routing mode, or return it to the workspace default
 * (`PUT /rooms/{id}/routing`), the same setting `!routing` writes. Answers
 * with the routing as it now stands.
 */
export async function setRoomRouting(
  server: SwitchServer,
  roomId: string,
  change: RoomRoutingChange
): Promise<RoomRoutingState> {
  const res = await gatewayFetch(server, `/rooms/${encodeURIComponent(roomId)}/routing`, {
    authenticated: true,
    method: 'PUT',
    body: { mode: change.mode, agent: change.agent },
  });
  return roomRoutingState((await res.json()) as RoomRoutingJson);
}

/**
 * Name a room's triage agent for Auto-route, or nobody, through the
 * auto-route route that `!auto-route fallback` shares. Answers with the agent
 * and whether Auto-route can act.
 */
export async function setRoomTriageAgent(
  server: SwitchServer,
  roomId: string,
  agentId: string | null
): Promise<RoomTriageState> {
  const res = await gatewayFetch(server, `/rooms/${encodeURIComponent(roomId)}/auto-route`, {
    authenticated: true,
    method: 'PUT',
    body: { fallback_agent: agentId },
  });
  return roomTriageState((await res.json()) as RoomAutoRouteJson);
}

/**
 * The people Switch knows on one bridge (`GET /collaborations/{id}/users`),
 * with who has linked each account, for the New room dialog to offer them and
 * to match them to the workspace's people. A link counts only once confirmed;
 * a server that predates confirming leaves `verified` out, and its links count.
 */
export async function fetchBridgePeople(
  server: SwitchServer,
  bridgeId: string
): Promise<BridgePerson[]> {
  const res = await gatewayFetch(server, `/collaborations/${encodeURIComponent(bridgeId)}/users`, {
    authenticated: true,
  });
  const users = (await res.json()) as ExternalUserSummaryJson[];
  return users
    .map((user) => {
      const linked = (user.claimed_by ?? []).filter((claim) => claim.verified !== false);
      return {
        username: user.external_username,
        externalUserId: user.external_user_id,
        linkedUserIds: linked.map((claim) => claim.user_id),
        linkedName: linked[0]?.user_name ?? null,
        firstSeenAt: user.first_seen_at ?? null,
        ...(user.display_name ? { displayName: user.display_name } : {}),
        ...(user.has_handle === false ? { hasHandle: false } : {}),
      };
    })
    .sort((a, b) => a.username.localeCompare(b.username));
}

/**
 * Add agents to an existing room (`POST /rooms/{id}/agents`). Requires write
 * access to the room. Agents already in the room are ignored server-side, so
 * this is safe to call with a set that overlaps the current membership.
 */
export async function addRoomAgents(
  server: SwitchServer,
  roomId: string,
  agentIds: string[]
): Promise<void> {
  await gatewayFetch(server, `/rooms/${encodeURIComponent(roomId)}/agents`, {
    authenticated: true,
    method: 'POST',
    body: { agent_ids: agentIds },
  });
}

/**
 * The ids of the agents the signed-in person may bring in
 * (`GET /rooms/agent-candidates`): into `roomId`, less those already in it,
 * or into a new room when it is null. The server's invite rule decides, so a
 * picker built from it never offers an agent the invite would refuse.
 *
 * Null from a server from before the route (it answers 404), where every
 * agent is offered and the invite itself says no.
 */
export async function fetchRoomAgentCandidates(
  server: SwitchServer,
  roomId: string | null
): Promise<string[] | null> {
  const query = roomId === null ? '' : `?room_id=${encodeURIComponent(roomId)}`;
  let res: Response;
  try {
    res = await gatewayFetch(server, `/rooms/agent-candidates${query}`, { authenticated: true });
  } catch (cause) {
    if (cause instanceof GatewayError && cause.status === 404) return null;
    throw cause;
  }
  return ((await res.json()) as { agent_ids: string[] }).agent_ids;
}

/**
 * Remove one agent from a room (`DELETE /rooms/{id}/agents/{agentId}`). Requires
 * write access. This is membership only — the agent itself, its credentials and
 * its sessions are untouched; it simply stops being in this room.
 */
export async function removeRoomAgent(
  server: SwitchServer,
  roomId: string,
  agentId: string
): Promise<void> {
  await gatewayFetch(
    server,
    `/rooms/${encodeURIComponent(roomId)}/agents/${encodeURIComponent(agentId)}`,
    { authenticated: true, method: 'DELETE' }
  );
}

/** The gateway `RoomScheduleDetail` wire shape. */
type RoomScheduleJson = {
  id: string;
  author_id: string;
  author_agent_id?: string | null;
  agent_ids: string[];
  text: string;
  cron: string | null;
  run_at: string | null;
  timezone: string;
  paused: boolean;
  next_run_at: string | null;
  last_run_at: string | null;
};

function mapRoomSchedule(json: RoomScheduleJson): RemoteRoomSchedule {
  return {
    id: json.id,
    authorId: json.author_id,
    authorAgentId: json.author_agent_id ?? null,
    agentIds: json.agent_ids,
    text: json.text,
    cron: json.cron,
    runAt: json.run_at,
    timezone: json.timezone,
    paused: json.paused,
    nextRunAt: json.next_run_at,
    lastRunAt: json.last_run_at,
  };
}

function roomScheduleBody(draft: RoomScheduleDraft) {
  return {
    agent_ids: draft.agentIds,
    text: draft.text,
    cron: draft.cron,
    run_at: draft.runAt,
    timezone: draft.timezone,
  };
}

function roomSchedulesPath(roomId: string): string {
  return `/rooms/${encodeURIComponent(roomId)}/schedules`;
}

function roomSchedulePath(roomId: string, scheduleId: string): string {
  return `${roomSchedulesPath(roomId)}/${encodeURIComponent(scheduleId)}`;
}

/** A room's schedules (`GET /rooms/{id}/schedules`), oldest first. Requires read access. */
export async function fetchRoomSchedules(
  server: SwitchServer,
  roomId: string
): Promise<RemoteRoomSchedule[]> {
  const res = await gatewayFetch(server, roomSchedulesPath(roomId), { authenticated: true });
  return ((await res.json()) as RoomScheduleJson[]).map(mapRoomSchedule);
}

/**
 * Add a schedule to a room (`POST /rooms/{id}/schedules`), with the signed-in
 * user as its author. Requires write access. The server checks the timing and
 * that every agent is in the room, and refuses with the reason otherwise.
 */
export async function createRoomSchedule(
  server: SwitchServer,
  roomId: string,
  draft: RoomScheduleDraft
): Promise<RemoteRoomSchedule> {
  const res = await gatewayFetch(server, roomSchedulesPath(roomId), {
    authenticated: true,
    method: 'POST',
    body: roomScheduleBody(draft),
  });
  return mapRoomSchedule((await res.json()) as RoomScheduleJson);
}

/** Replace what a schedule says, to whom and when; the signed-in user becomes its author. */
export async function updateRoomSchedule(
  server: SwitchServer,
  roomId: string,
  scheduleId: string,
  draft: RoomScheduleDraft
): Promise<RemoteRoomSchedule> {
  const res = await gatewayFetch(server, roomSchedulePath(roomId, scheduleId), {
    authenticated: true,
    method: 'PUT',
    body: roomScheduleBody(draft),
  });
  return mapRoomSchedule((await res.json()) as RoomScheduleJson);
}

/** Pause a schedule, or resume it from now: runs missed while it was paused are not sent. */
export async function setRoomSchedulePaused(
  server: SwitchServer,
  roomId: string,
  scheduleId: string,
  paused: boolean
): Promise<RemoteRoomSchedule> {
  const res = await gatewayFetch(server, `${roomSchedulePath(roomId, scheduleId)}/paused`, {
    authenticated: true,
    method: 'PUT',
    body: { paused },
  });
  return mapRoomSchedule((await res.json()) as RoomScheduleJson);
}

export async function deleteRoomSchedule(
  server: SwitchServer,
  roomId: string,
  scheduleId: string
): Promise<void> {
  await gatewayFetch(server, roomSchedulePath(roomId, scheduleId), {
    authenticated: true,
    method: 'DELETE',
  });
}

/**
 * Delete a room outright (`DELETE /rooms/{id}`), taking its history with it,
 * and resolve to what became of its platform channel.
 *
 * The channel is kept unless `retireChannel` asks otherwise: people often
 * delete a room to take the agents out of a channel they keep using. Asked,
 * the server retires it as far as the platform allows — archived on Slack and
 * Mattermost, deleted on Discord, left by the bot on Telegram, kept on Teams —
 * and reports it (`?retire_channel=true`, sent only when asked, so the request
 * is unchanged for the default). A channel it could not retire comes back
 * `failed` with the reason: the room is deleted regardless, and the channel
 * needs removing by hand. Null when the room had no channel, the channel was
 * kept, or the server predates the report.
 *
 * The gateway decides who may: its owner, or the platform operator. Switch
 * Console hides the action from anyone else, but that is a courtesy — a
 * refusal here is the authoritative answer and is surfaced rather than
 * swallowed.
 */
export async function deleteRoom(
  server: SwitchServer,
  roomId: string,
  options: { retireChannel?: boolean } = {}
): Promise<RetireOutcome | null> {
  const query = options.retireChannel ? '?retire_channel=true' : '';
  const res = await gatewayFetch(server, `/rooms/${encodeURIComponent(roomId)}${query}`, {
    authenticated: true,
    method: 'DELETE',
  });
  const json = (await res.json()) as {
    channel?: { outcome: RetireOutcome['outcome']; reason?: string | null } | null;
  };
  if (!json.channel) return null;
  return { outcome: json.channel.outcome, reason: json.channel.reason ?? null };
}

/**
 * Create a room on `server` (session-authed `POST /gateway/rooms`), owned by the
 * signed-in user. Provisioning stays entirely server-side — this is the same
 * endpoint the operator web app posts to.
 *
 * `bridgeId` is required by Switch Console even though the gateway allows an
 * unbridged room: a room with no messaging app attached is unreachable for the
 * humans it is being created for. `channel_type` is always `channel_public` for
 * now; the gateway demands the field whenever a new channel is provisioned.
 *
 * Failures throw `GatewayError` — see `createRoomOnServer` for the mapping onto
 * a user-facing result.
 */
export async function createRoom(
  server: SwitchServer,
  params: {
    name: string;
    description: string;
    instructions?: string;
    /** Null makes an internal room: no channel, not even on the default app. */
    bridgeId: string | null;
    agentIds: string[];
    /** Usernames on the bridge's app to add to the channel. */
    userNames?: string[];
    /** Null for a new public channel. */
    channel: NewRoomChannel | null;
    groupId: string | null;
    /** Null takes it from the channel, as the server decides. */
    access: RoomAccess | null;
  }
): Promise<RemoteRoomSummary> {
  const channel = params.channel ?? { kind: 'new', private: false };
  // What the dialog shows is what is asked for: a new channel's visibility is
  // sent rather than left to the server, which an older one would not apply.
  // An existing channel's is the platform's, which only the server can read.
  const access = params.access ?? roomAccessForChannel(channel);
  const res = await gatewayFetch(server, '/rooms', {
    authenticated: true,
    method: 'POST',
    body: {
      name: params.name,
      description: params.description,
      instructions: params.instructions?.trim() ? params.instructions : null,
      bridge_id: params.bridgeId,
      ...(params.bridgeId === null ? { internal_only: true } : {}),
      // An existing channel's type is the platform's, read by the server.
      ...(channel.kind === 'existing'
        ? { external_channel_id: channel.externalChannelId }
        : { channel_type: channel.private ? 'channel_private' : 'channel_public' }),
      ...(params.groupId ? { group_id: params.groupId } : {}),
      ...(access ? roomVisibilityBody(access) : {}),
      agent_ids: params.agentIds,
      ...(params.userNames?.length ? { user_names: params.userNames } : {}),
    },
  });
  return mapRoomSummary((await res.json()) as RoomSummaryJson);
}

/**
 * The caller's cloud machines, or null when the server offers none: it says
 * this workspace cannot claim one (`available: false`) and lists none, or,
 * from before it said so, answers the route with 404. A machine it still lists
 * is the person's all the same, so it is answered even where no new one could
 * be claimed, as the dashboard reads it.
 */
export async function listCloudMachines(server: SwitchServer): Promise<CloudMachine[] | null> {
  let response: Response;
  try {
    response = await gatewayFetch(server, '/hosted-machines', { authenticated: true });
  } catch (error) {
    if (error instanceof GatewayError && error.kind === 'http' && error.status === 404) return null;
    throw error;
  }
  const listed = z
    .object({ available: z.boolean().optional(), machines: z.array(cloudMachineSchema) })
    .parse(await response.json());
  return listed.available === false && listed.machines.length === 0 ? null : listed.machines;
}

/**
 * Tell the server its person is back (a window took focus, the app opened):
 * their sleeping cloud machine in the workspace wakes, and an awake one is
 * kept from sleeping. Answers the machine as it now stands, or null when they
 * have none there, or the server is from before it took this: 405 there, where
 * the path reads as a machine's id and only a GET is known, or 404.
 */
export async function wakeCloudMachine(server: SwitchServer): Promise<CloudMachine | null> {
  let response: Response;
  try {
    response = await gatewayFetch(server, '/hosted-machines/wake', {
      authenticated: true,
      method: 'POST',
    });
  } catch (error) {
    if (
      error instanceof GatewayError &&
      error.kind === 'http' &&
      (error.status === 404 || error.status === 405)
    )
      return null;
    throw error;
  }
  return z.object({ machine: cloudMachineSchema.nullable() }).parse(await response.json()).machine;
}

/**
 * How a server from before a slow start could be started over refuses Retry
 * on a box that is not in error. The refusal carries no code, so its words are
 * what tell it apart.
 */
const RETRY_ONLY_IN_ERROR = 'Only a machine in error can be retried.';

/**
 * Stop, start or retry a cloud machine. Retry on a box still starting starts
 * that start over; a server from before that refuses it, and is sent Start
 * instead, which is what Try again sent to it.
 */
export async function cloudMachineLifecycle(
  server: SwitchServer,
  machineId: string,
  action: 'stop' | 'start' | 'retry',
  revision: number
) {
  try {
    return await postMachineLifecycle(server, machineId, action, revision);
  } catch (error) {
    const olderServerRefusedRetry =
      action === 'retry' &&
      error instanceof GatewayError &&
      error.status === 409 &&
      error.detail === RETRY_ONLY_IN_ERROR;
    if (!olderServerRefusedRetry) throw error;
    return postMachineLifecycle(server, machineId, 'start', revision);
  }
}

async function postMachineLifecycle(
  server: SwitchServer,
  machineId: string,
  action: 'stop' | 'start' | 'retry',
  revision: number
) {
  return z.object({ machine: cloudMachineSchema }).parse(
    await (
      await gatewayFetch(server, `/hosted-machines/${encodeURIComponent(machineId)}/lifecycle`, {
        authenticated: true,
        method: 'POST',
        body: { action, revision },
      })
    ).json()
  ).machine;
}

/** The refusals an update route answers with: not the owner (a 404, as the lifecycle route
 * answers), nothing to install, already under way, and too many today or across Switch Cloud
 * at once. */
const UPDATE_REFUSAL_STATUSES = new Set([403, 404, 409, 429]);

/**
 * Ask for a cloud device to be updated now, or once its agents finish. A
 * refusal comes back as one, by name, for the person to be told in a
 * sentence; anything else (the server unreachable, a reply out of shape)
 * is thrown.
 */
export async function updateCloudMachine(
  server: SwitchServer,
  machineId: string,
  request: CloudUpdateRequest
): Promise<CloudUpdateOutcome> {
  let response: Response;
  try {
    response = await gatewayFetch(
      server,
      `/hosted-machines/${encodeURIComponent(machineId)}/update`,
      {
        authenticated: true,
        method: 'POST',
        body: request,
      }
    );
  } catch (error) {
    if (
      error instanceof GatewayError &&
      error.kind === 'http' &&
      error.status !== undefined &&
      UPDATE_REFUSAL_STATUSES.has(error.status)
    )
      return {
        kind: 'refused',
        refusal: updateRefusal(error.status, error.code ?? refusalCode(parsedBody(error.body))),
      };
    throw error;
  }
  const answer = z
    .object({ version: cloudVersionSchema, downgraded: z.boolean() })
    .parse(await response.json());
  return { kind: 'started', version: answer.version, downgraded: answer.downgraded };
}

function parsedBody(body: string | undefined): unknown {
  if (!body) return null;
  try {
    return JSON.parse(body);
  } catch {
    return null;
  }
}

/**
 * The person already has a cloud box in as many workspaces as they may
 * (`person_boxes_full`), so none is made here. `max` is that number, from the
 * server's own setting, or null when it sent none.
 */
export class CloudBoxesFullError extends Error {
  constructor(
    message: string,
    readonly max: number | null
  ) {
    super(message);
    this.name = 'CloudBoxesFullError';
  }
}

/**
 * The server answered a claim with its own explanation (`message`): `status`
 * 503 when it offers this account no cloud machines, 409 when none can be had
 * now (all in use, the previous one still being removed, paused, and so on).
 */
export class CloudMachineRefusedError extends Error {
  constructor(
    message: string,
    readonly status: number | null
  ) {
    super(message);
    this.name = 'CloudMachineRefusedError';
  }
}

/** The `max` beside a `person_boxes_full` refusal, or null without a usable one. */
function boxesMax(body: string | undefined): number | null {
  if (!body) return null;
  try {
    const parsed = JSON.parse(body) as { max?: unknown };
    return typeof parsed.max === 'number' && Number.isInteger(parsed.max) && parsed.max > 0
      ? parsed.max
      : null;
  } catch {
    return null;
  }
}

/**
 * Claim and start the signed-in user's cloud machine so it is warm before an
 * agent needs it. Idempotent on the server. A refusal (409 none free, 503 not
 * offered) is raised with the server's own explanation as
 * {@link CloudMachineRefusedError}; one because the person already has a box in
 * as many workspaces as they may as {@link CloudBoxesFullError}.
 */
export async function ensureCloudMachine(server: SwitchServer) {
  let response: Response;
  try {
    response = await gatewayFetch(server, '/hosted-machines/ensure', {
      authenticated: true,
      method: 'POST',
    });
  } catch (error) {
    if (error instanceof GatewayError && error.code === 'person_boxes_full') {
      throw new CloudBoxesFullError(
        error.detail ?? 'You have reached your cloud box limit.',
        boxesMax(error.body)
      );
    }
    if (error instanceof GatewayError && error.kind === 'http' && error.detail)
      throw new CloudMachineRefusedError(error.detail, error.status ?? null);
    throw error;
  }
  return cloudMachineSchema.parse(await response.json());
}

/**
 * The services the signed-in person can connect, and their connection to
 * each: from `/service-connections`, or the older catalog a server from
 * before service connections answers instead.
 */
export async function getConnectionCatalog(
  server: SwitchServer
): Promise<ConnectionCatalogEntry[]> {
  let response: Response;
  try {
    response = await gatewayFetch(server, '/service-connections', { authenticated: true });
  } catch (error) {
    if (error instanceof GatewayError && error.status === 404) return getOlderCatalog(server);
    throw error;
  }
  return serviceConnectionsSchema.parse(await response.json()).connections.map(catalogEntry);
}

/** One `/service-connections` entry as the screens take it. */
function catalogEntry(entry: ServiceConnectionWire): ConnectionCatalogEntry {
  return {
    slug: entry.slug,
    name: entry.name,
    category: entry.category,
    description: entry.description,
    publisher: entry.publisher,
    links: entry.links,
    enabled: entry.enabled,
    beta: entry.beta,
    auth_type: entry.auth_type,
    connectable: entry.connectable,
    status: !entry.enabled ? 'coming_soon' : entry.status === 'active' ? 'connected' : entry.status,
    unavailable_reason: entry.enabled ? entry.unavailable_reason : null,
    unavailable_code: entry.enabled ? knownUnavailableCode(entry.unavailable_code) : null,
    sign_in_unavailable_reason: entry.enabled ? entry.sign_in_unavailable_reason : null,
    server_setup_needed: entry.enabled && entry.server_setup_needed,
    app_source: entry.app_source,
    github_app_slug: entry.github_app_slug,
    sign_in_app: entry.sign_in_app,
    app_in_review: entry.enabled && entry.app_in_review,
    read_only_reason: entry.enabled ? entry.read_only_reason : null,
    pass_through: entry.pass_through,
    grant_levels: entry.grant_levels,
    levels_from_vendor: entry.levels_from_vendor,
    token_lifetime: entry.token_lifetime,
    agent_access_note: entry.agent_access_note,
    loopback_ports: entry.loopback_ports,
    key: entry.key,
    sign_in_choices: entry.sign_in_choices,
    paste: knownPasteMethods(entry.paste),
    external_identity: entry.external_identity,
    method: entry.method,
    access_note: entry.access_note,
    reconnect_code: entry.reconnect_code,
    reconnect_reason: entry.reconnect_reason,
    choices: entry.choices,
    consent: entry.consent,
    connect_levels: entry.connect_levels,
    replaced_by: entry.replaced_by,
    access_limit: entry.access_limit,
    app: entry.app,
    workspace_enabled: entry.workspace_enabled,
    organization_locked: entry.organization_locked,
    custom: entry.custom,
  };
}

async function getOlderCatalog(server: SwitchServer): Promise<ConnectionCatalogEntry[]> {
  const response = await gatewayFetch(server, '/provider-connections/catalog', {
    authenticated: true,
  });
  return (
    connectionCatalogSchema
      .parse(await response.json())
      // GitHub was the one service such a server could connect.
      .connections.map((entry) => ({
        ...entry,
        publisher: null,
        links: null,
        connectable: entry.enabled && entry.slug === 'github',
        unavailable_reason: null,
        unavailable_code: null,
        sign_in_unavailable_reason: null,
        server_setup_needed: false,
        app_source: null,
        github_app_slug: null,
        sign_in_app: null,
        app_in_review: false,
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
      }))
  );
}

/**
 * The signed-in person's own agents in the workspace, and whether each is
 * granted `service`; null when the server has no such list (a 404: it
 * predates it). Any other failure is thrown for the caller to show.
 */
export async function fetchConnectionAgents(
  server: SwitchServer,
  service: string
): Promise<ConnectionAgent[] | null> {
  let response: Response;
  try {
    response = await gatewayFetch(
      server,
      `/service-connections/${encodeURIComponent(service)}/agents`,
      { authenticated: true }
    );
  } catch (cause) {
    if (cause instanceof GatewayError && cause.status === 404) return null;
    throw cause;
  }
  return connectionAgentsSchema.parse(await response.json());
}

/**
 * Every service the workspace can switch on or off, as the caller may see it; null
 * when the server has no workspace switch (a 404: it predates it, or its
 * `service_connections` flag is off). Any other failure, a refusal included,
 * is thrown for the caller to show.
 */
export async function fetchWorkspaceServices(
  server: SwitchServer
): Promise<WorkspaceService[] | null> {
  let response: Response;
  try {
    response = await gatewayFetch(server, '/workspace/services', { authenticated: true });
  } catch (cause) {
    if (cause instanceof GatewayError && cause.status === 404) return null;
    throw cause;
  }
  return workspaceServicesSchema.parse(await response.json()).services;
}

/** Switch `service` on or off for the whole workspace; workspace admins only. */
export async function setWorkspaceService(
  server: SwitchServer,
  service: string,
  enabled: boolean
): Promise<WorkspaceServiceChange> {
  const response = await gatewayFetch(
    server,
    `/workspace/services/${encodeURIComponent(service)}`,
    { authenticated: true, method: 'PUT', body: { enabled } }
  );
  return workspaceServiceChangeSchema.parse(await response.json());
}

const connectorAppPath = (service: string, rest = '') =>
  `/connector-apps/${encodeURIComponent(service)}${rest}`;

/**
 * The server's connector apps, for its operator; null when the server has
 * none to set up (a 404: it predates them, or its `service_connections` flag
 * is off). Any other failure, a refusal included, is thrown for the caller
 * to show.
 */
export async function fetchConnectorApps(server: SwitchServer): Promise<ConnectorApps | null> {
  let response: Response;
  try {
    response = await gatewayFetch(server, '/connector-apps', { authenticated: true });
  } catch (cause) {
    if (cause instanceof GatewayError && cause.status === 404) return null;
    throw cause;
  }
  return connectorAppsSchema.parse(await response.json());
}

/**
 * Save a connector's app once its vendor accepts it; it takes effect at once.
 * A refusal from the vendor's check is answered, with the value to look at
 * again; any other failure is thrown.
 */
export async function saveConnectorApp(
  server: SwitchServer,
  service: string,
  input: SaveConnectorAppInput
): Promise<SaveConnectorAppResult> {
  let response: Response;
  try {
    response = await gatewayFetch(server, connectorAppPath(service), {
      authenticated: true,
      method: 'PUT',
      body: input,
    });
  } catch (cause) {
    if (cause instanceof GatewayError && cause.status === 422 && cause.body) {
      const refusal = connectorAppRefusalSchema.safeParse(safeJson(cause.body));
      if (refusal.success)
        return {
          kind: 'refused',
          message: refusal.data.detail,
          field: refusal.data.field,
          checks: refusal.data.checks,
        };
    }
    throw cause;
  }
  const saved = savedConnectorAppSchema.parse(await response.json());
  return { kind: 'saved', app: connectorAppSchema.parse(saved), checks: saved.checks };
}

/** The form to post to GitHub for the server's GitHub App, made from Switch's manifest. */
export async function startGitHubAppManifest(
  server: SwitchServer,
  service: string,
  input: { redirect_url: string; organization: string | null; only_owner: boolean }
): Promise<GitHubAppManifestForm> {
  const response = await gatewayFetch(server, connectorAppPath(service, '/manifest'), {
    authenticated: true,
    method: 'POST',
    body: input,
  });
  return gitHubAppManifestFormSchema.parse(await response.json());
}

/** Trade the code GitHub sent back for the App it made, and save it. */
export async function convertGitHubAppManifest(
  server: SwitchServer,
  service: string,
  code: string
): Promise<{ app: ConnectorApp; checks: ConnectorAppCheck[]; created: CreatedGitHubApp }> {
  const response = await gatewayFetch(server, connectorAppPath(service, '/manifest/conversion'), {
    authenticated: true,
    method: 'POST',
    body: { code, replace: false },
  });
  const converted = convertedGitHubAppSchema.parse(await response.json());
  return {
    app: connectorAppSchema.parse(converted),
    checks: converted.checks,
    created: converted.created,
  };
}

function safeJson(body: string): unknown {
  try {
    return JSON.parse(body);
  } catch {
    return null;
  }
}

/** Copy the app configuration sets into a saved one, so the configuration can be removed. */
export async function importConnectorApp(
  server: SwitchServer,
  service: string
): Promise<ConnectorApp> {
  const response = await gatewayFetch(server, connectorAppPath(service, '/import'), {
    authenticated: true,
    method: 'POST',
  });
  return connectorAppSchema.parse(await response.json());
}

/** Ask the vendor about the app in use; nothing is stored. */
export async function checkConnectorApp(
  server: SwitchServer,
  service: string
): Promise<ConnectorAppCheckResult> {
  const response = await gatewayFetch(server, connectorAppPath(service, '/check'), {
    authenticated: true,
    method: 'POST',
  });
  return connectorAppCheckResultSchema.parse(await response.json());
}

/**
 * Who would have to reconnect if the app `clientId` names replaced the one in
 * use, or, with `newPins`, if it pinned another account: everyone connected.
 */
export async function fetchConnectorAppImpact(
  server: SwitchServer,
  service: string,
  clientId: string,
  newPins: boolean
): Promise<ConnectorAppImpact> {
  const query = new URLSearchParams({ client_id: clientId, new_pins: String(newPins) });
  const response = await gatewayFetch(server, connectorAppPath(service, `/impact?${query}`), {
    authenticated: true,
  });
  return connectorAppImpactSchema.parse(await response.json());
}

/** Remove the saved app; answers who was connected through it, and keeps their connections. */
export async function removeConnectorApp(
  server: SwitchServer,
  service: string
): Promise<ConnectorAppImpact> {
  const response = await gatewayFetch(server, connectorAppPath(service), {
    authenticated: true,
    method: 'DELETE',
  });
  return connectorAppImpactSchema.parse(await response.json());
}

/**
 * An agent's service grants, or null when the gateway answers that it is not
 * the signed-in person's agent (a 404): only its owner sees them. Any other
 * failure is thrown, for the caller to show.
 */
export async function fetchServiceGrants(
  server: SwitchServer,
  agentId: string
): Promise<ServiceGrants | null> {
  let response: Response;
  try {
    response = await gatewayFetch(server, `/agents/${encodeURIComponent(agentId)}/service-grants`, {
      authenticated: true,
    });
  } catch (cause) {
    if (cause instanceof GatewayError && cause.status === 404) return null;
    throw cause;
  }
  return serviceGrantsSchema.parse(await response.json());
}

/** Create or replace an agent's grant; the warning names access that stays usable a while. */
export async function setServiceGrant(
  server: SwitchServer,
  agentId: string,
  service: string,
  grant: {
    access: 'read' | 'write' | null;
    resources: Record<string, unknown>;
    destructive_mode?: 'off' | 'allow';
    allowed_destructive_tools?: string[];
  }
): Promise<string | null> {
  // An on/off grant names no level: Switch gives it the connection's.
  const body =
    grant.access === null
      ? { resources: grant.resources }
      : {
          access: grant.access,
          resources: grant.resources,
          ...(grant.destructive_mode !== undefined
            ? { destructive_mode: grant.destructive_mode }
            : {}),
          ...(grant.allowed_destructive_tools !== undefined
            ? { allowed_destructive_tools: grant.allowed_destructive_tools }
            : {}),
        };
  const response = await gatewayFetch(
    server,
    `/agents/${encodeURIComponent(agentId)}/service-grants/${encodeURIComponent(service)}`,
    { authenticated: true, method: 'PUT', body }
  );
  return serviceGrantWarningSchema.parse(await response.json()).warning;
}

const toolLevelsSchema = z.object({
  read: z.array(z.string()),
  write: z.array(z.string()),
  destructive: z.array(z.string()).default([]),
  never: z.array(z.string()),
});

/** What each level of `service` offers, by its vendor's own tool labels. */
export async function getToolLevels(server: SwitchServer, service: string) {
  return toolLevelsSchema.parse(
    await (
      await gatewayFetch(
        server,
        `/service-connections/${encodeURIComponent(service)}/tool-levels`,
        {
          authenticated: true,
        }
      )
    ).json()
  );
}

export async function removeServiceGrant(
  server: SwitchServer,
  agentId: string,
  service: string
): Promise<string | null> {
  const response = await gatewayFetch(
    server,
    `/agents/${encodeURIComponent(agentId)}/service-grants/${encodeURIComponent(service)}`,
    { authenticated: true, method: 'DELETE' }
  );
  return serviceGrantWarningSchema.parse(await response.json()).warning;
}

/**
 * The signed-in person's own secrets, each with its grants, never a value;
 * null when the server keeps no agent secrets (a 404: it predates them).
 */
export async function fetchAgentSecrets(server: SwitchServer): Promise<AgentSecret[] | null> {
  let response: Response;
  try {
    response = await gatewayFetch(server, '/agent-secrets', { authenticated: true });
  } catch (cause) {
    if (cause instanceof GatewayError && cause.status === 404) return null;
    throw cause;
  }
  return ((await response.json()) as { secrets: AgentSecret[] }).secrets;
}

/** The newest deliveries of the signed-in person's secrets into agent sessions, newest first. */
export async function fetchAgentSecretDeliveries(
  server: SwitchServer
): Promise<AgentSecretDelivery[]> {
  const response = await gatewayFetch(server, '/agent-secrets/deliveries?limit=200', {
    authenticated: true,
  });
  return ((await response.json()) as { deliveries: AgentSecretDelivery[] }).deliveries;
}

/**
 * The secrets the signed-in person's agents asked for, waiting for an answer;
 * null when the server takes no such requests (a 404: it predates them).
 */
export async function fetchAgentSecretRequests(
  server: SwitchServer
): Promise<AgentSecretRequest[] | null> {
  let response: Response;
  try {
    response = await gatewayFetch(server, '/agent-secrets/requests', { authenticated: true });
  } catch (cause) {
    if (cause instanceof GatewayError && cause.status === 404) return null;
    throw cause;
  }
  return ((await response.json()) as { requests: AgentSecretRequest[] }).requests;
}

/** Declines a secret one of the signed-in person's agents asked for; Switch tells the agent. */
export async function declineAgentSecretRequest(
  server: SwitchServer,
  requestId: string
): Promise<{ agent_told: boolean }> {
  const response = await gatewayFetch(
    server,
    `/agent-secrets/requests/${encodeURIComponent(requestId)}/decline`,
    { authenticated: true, method: 'POST' }
  );
  return (await response.json()) as { agent_told: boolean };
}

/** Names a new secret; its value goes with each grant, sealed. */
export async function createAgentSecret(
  server: SwitchServer,
  secret: { name: string; note: string; expires_at: string | null }
): Promise<AgentSecret> {
  const response = await gatewayFetch(server, '/agent-secrets', {
    authenticated: true,
    method: 'POST',
    body: secret,
  });
  return ((await response.json()) as { secret: AgentSecret }).secret;
}

/** Gives a secret to an agent, sealed to its machine's key for `scope`; replaces any grant of it the agent has. */
export async function putAgentSecretGrant(
  server: SwitchServer,
  secretId: string,
  agentId: string,
  grant: { delivery: SecretDelivery; scope: SecretScope; sealed: SealedLogin }
): Promise<{
  grant: AgentSecretGrant;
  /** The agent's request this grant answered, and whether Switch told it; absent from older servers. */
  answered_request?: { request_id: string; agent_told: boolean } | null;
}> {
  // The value is sealed, but the key it was sealed to came from this server.
  if (!isHttpsOrLoopback(new URL(server.url)))
    throw new Error('Giving an agent a secret requires HTTPS.');
  const response = await gatewayFetch(
    server,
    `/agent-secrets/${encodeURIComponent(secretId)}/grants/${encodeURIComponent(agentId)}`,
    { authenticated: true, method: 'PUT', body: grant }
  );
  return (await response.json()) as {
    grant: AgentSecretGrant;
    answered_request?: { request_id: string; agent_told: boolean } | null;
  };
}

/** Takes a secret back from an agent. */
export async function deleteAgentSecretGrant(
  server: SwitchServer,
  secretId: string,
  agentId: string
): Promise<void> {
  await gatewayFetch(
    server,
    `/agent-secrets/${encodeURIComponent(secretId)}/grants/${encodeURIComponent(agentId)}`,
    { authenticated: true, method: 'DELETE' }
  );
}

export async function setAgentSecretNote(
  server: SwitchServer,
  secretId: string,
  note: string
): Promise<void> {
  await gatewayFetch(server, `/agent-secrets/${encodeURIComponent(secretId)}/note`, {
    authenticated: true,
    method: 'PUT',
    body: { note },
  });
}

/** Changes when a secret expires, which revokes every grant of it: each sealed the old expiry. */
export async function setAgentSecretExpiry(
  server: SwitchServer,
  secretId: string,
  expiresAt: string | null
): Promise<SecretExpiryChange> {
  const response = await gatewayFetch(
    server,
    `/agent-secrets/${encodeURIComponent(secretId)}/expiry`,
    {
      authenticated: true,
      method: 'PUT',
      body: { expires_at: expiresAt },
    }
  );
  const { revoked_grants, message } = (await response.json()) as SecretExpiryChange;
  return { revoked_grants, message };
}

/** Deletes a secret and every grant of it. */
export async function deleteAgentSecret(server: SwitchServer, secretId: string): Promise<void> {
  await gatewayFetch(server, `/agent-secrets/${encodeURIComponent(secretId)}`, {
    authenticated: true,
    method: 'DELETE',
  });
}

/**
 * Check an agent's GitHub grant with GitHub again: which of the repositories
 * it chose the App reaches now. Switch asks GitHub at most every 30 seconds.
 */
export async function checkServiceGrant(
  server: SwitchServer,
  agentId: string,
  service: string
): Promise<ServiceGrant> {
  const response = await gatewayFetch(
    server,
    `/agents/${encodeURIComponent(agentId)}/service-grants/${encodeURIComponent(service)}/check`,
    { authenticated: true, method: 'POST' }
  );
  return z.object({ grant: serviceGrantSchema }).parse(await response.json()).grant;
}

/** Drop repositories a GitHub grant no longer reaches from it, and answer the grant as it is then. */
export async function dropServiceGrantRepositories(
  server: SwitchServer,
  agentId: string,
  service: string,
  repositoryIds: number[]
): Promise<ServiceGrant> {
  const response = await gatewayFetch(
    server,
    `/agents/${encodeURIComponent(agentId)}/service-grants/${encodeURIComponent(service)}/drop`,
    { authenticated: true, method: 'POST', body: { repository_ids: repositoryIds } }
  );
  return z.object({ grant: serviceGrantSchema }).parse(await response.json()).grant;
}
export async function getGitHubConnection(server: SwitchServer) {
  return gitHubConnectionSchema.parse(
    await (
      await gatewayFetch(server, '/provider-connections/github', { authenticated: true })
    ).json()
  );
}
export async function startGitHubConnection(
  server: SwitchServer,
  input: { port: number; state: string; completion_secret: string }
) {
  if (!isHttpsOrLoopback(new URL(server.url)))
    throw new Error('GitHub connections require HTTPS, unless the server is on this computer.');
  const value = z.object({ id: z.string().regex(/^[A-Za-z0-9_-]{43}$/), url: z.string() }).parse(
    await (
      await gatewayFetch(server, '/provider-connections/github/flows', {
        authenticated: true,
        method: 'POST',
        body: input,
      })
    ).json()
  );
  const url = new URL(value.url);
  // Core names its public address, which on an older server whose dashboard
  // has a host of its own is not where Console opens dashboard pages.
  if (
    !isHttpsOrLoopback(url) ||
    ![server.url, server.dashboardUrl].some(
      (own) => own !== null && new URL(own).origin === url.origin
    ) ||
    url.pathname !== '/gateway/provider-connections/github/authorize' ||
    url.searchParams.get('state') !== value.id ||
    url.username ||
    url.password
  )
    throw new Error('The server returned an invalid GitHub authorization URL.');
  return value;
}
export async function getGitHubFlow(server: SwitchServer, id: string) {
  return gitHubFlowSchema.parse(
    await (
      await gatewayFetch(server, `/provider-connections/github/flows/${encodeURIComponent(id)}`, {
        authenticated: true,
      })
    ).json()
  );
}
/** Hand the code back: the server exchanges it and keeps the connection. */
export async function completeGitHubConnection(
  server: SwitchServer,
  id: string,
  code: string,
  completionSecret: string
) {
  const response = await gatewayFetch(
    server,
    `/provider-connections/github/flows/${encodeURIComponent(id)}/complete`,
    {
      authenticated: true,
      method: 'POST',
      body: { code, completion_secret: completionSecret },
    }
  );
  return z
    .object({ warning: z.string().nullable(), login: z.string() })
    .parse(await response.json());
}
export async function cancelGitHubConnection(server: SwitchServer, id: string) {
  await gatewayFetch(server, `/provider-connections/github/flows/${encodeURIComponent(id)}`, {
    authenticated: true,
    method: 'DELETE',
  });
}
export async function disconnectGitHub(server: SwitchServer) {
  const response = await gatewayFetch(server, '/provider-connections/github', {
    authenticated: true,
    method: 'DELETE',
  });
  if (response.status === 204) return { warning: null };
  return z.object({ warning: z.string().nullable() }).parse(await response.json());
}

const serviceFlows = (service: string) =>
  `/service-connections/${encodeURIComponent(service)}/flows`;

/**
 * Begin signing in to `service` through Switch's generic OAuth flow. The URL
 * the browser is sent to is checked: Core's own authorize step on this server,
 * or the vendor's page returning to this Console's listener with this state.
 *
 * Core's authorize step is at its public address (`GATEWAY_PUBLIC_URL`), the
 * host the vendor returns the browser to and whose cookie ties that return to
 * the browser. That is normally the server's own address; an older server that
 * still keeps its dashboard on a host of its own may name that host instead, so
 * either is accepted, over HTTPS.
 *
 * `choices` are what the person picked before signing in (a vendor's site),
 * sent only where there are some: a server from before choices refuses a start
 * that names them. `level` is the level the person picked, sent only where
 * they picked one, for the same reason; null asks for the highest.
 */
export async function startServiceConnection(
  server: SwitchServer,
  service: string,
  input: {
    port: number;
    state: string;
    completion_secret: string;
    choices: Record<string, string>;
    level: ConnectLevel | null;
  }
): Promise<ServiceFlowStart> {
  if (!isHttpsOrLoopback(new URL(server.url)))
    throw new Error('Service connections require HTTPS, unless the server is on this computer.');
  const { choices, level, ...start } = input;
  const value = serviceFlowStartSchema.parse(
    await (
      await gatewayFetch(server, serviceFlows(service), {
        authenticated: true,
        method: 'POST',
        body: {
          ...start,
          ...(Object.keys(choices).length > 0 ? { choices } : {}),
          ...(level === null ? {} : { level }),
        },
      })
    ).json()
  );
  const url = new URL(value.url);
  const valid =
    value.id === input.state &&
    !url.username &&
    !url.password &&
    (value.mode === 'core'
      ? isHttpsOrLoopback(url) &&
        [server.url, server.dashboardUrl].some(
          (own) => own !== null && new URL(own).origin === url.origin
        ) &&
        url.pathname === `/gateway${serviceFlows(service)}/authorize` &&
        url.searchParams.get('state') === value.id &&
        (value.callback_url === null ||
          isOwnCallback(value.callback_url, url, value.callback_service ?? service))
      : url.protocol === 'https:' &&
        url.searchParams.get('state') === value.id &&
        url.searchParams.get('redirect_uri') ===
          `http://127.0.0.1:${input.port}${SERVICE_CALLBACK_PATH}` &&
        value.callback_url === null);
  if (!valid) throw new Error('The server returned an invalid sign-in URL.');
  return value;
}

/**
 * Whether `callback` is the callback beside Core's authorize step at
 * `authorize`, as an admin would allow-list it at the vendor: same origin, the
 * path of the service whose app it signs in through, nothing else.
 */
function isOwnCallback(callback: string, authorize: URL, service: string): boolean {
  let url: URL;
  try {
    url = new URL(callback);
  } catch {
    return false;
  }
  return url.href === `${authorize.origin}/gateway${serviceFlows(service)}/callback`;
}

export async function getServiceFlow(server: SwitchServer, service: string, id: string) {
  return serviceFlowSchema.parse(
    await (
      await gatewayFetch(server, `${serviceFlows(service)}/${encodeURIComponent(id)}`, {
        authenticated: true,
      })
    ).json()
  );
}
/** Hand the code back: the server exchanges it and keeps the connection. */
export async function completeServiceConnection(
  server: SwitchServer,
  service: string,
  id: string,
  code: string,
  completionSecret: string
) {
  const response = await gatewayFetch(
    server,
    `${serviceFlows(service)}/${encodeURIComponent(id)}/complete`,
    {
      authenticated: true,
      method: 'POST',
      body: { code, completion_secret: completionSecret },
    }
  );
  return z
    .object({
      warning: z.string().nullable(),
      consent: z.enum(['read', 'write']),
      account: z.string(),
    })
    .parse(await response.json());
}
/**
 * Hand on what the vendor sent the listener in place of a code: the server
 * fails the flow with it, so it reads failed with the vendor's reason at once.
 */
export async function failServiceConnection(
  server: SwitchServer,
  service: string,
  id: string,
  error: string,
  description: string | null,
  completionSecret: string
) {
  await gatewayFetch(server, `${serviceFlows(service)}/${encodeURIComponent(id)}/fail`, {
    authenticated: true,
    method: 'POST',
    body: { error, error_description: description, completion_secret: completionSecret },
  });
}
export async function cancelServiceConnection(server: SwitchServer, service: string, id: string) {
  await gatewayFetch(server, `${serviceFlows(service)}/${encodeURIComponent(id)}`, {
    authenticated: true,
    method: 'DELETE',
  });
}
/**
 * Connect `service` with a pasted key: Switch checks it with the vendor before
 * keeping it, and never sends it back. A refusal (the vendor refused the key,
 * a field is malformed, the account is linked to someone else) is thrown, its
 * `detail` written for the person.
 */
export async function connectServiceWithKey(
  server: SwitchServer,
  service: string,
  fields: Record<string, string>
): Promise<ServiceKeyConnected> {
  const response = await gatewayFetch(
    server,
    `/service-connections/${encodeURIComponent(service)}/key`,
    { authenticated: true, method: 'PUT', body: { fields } }
  );
  return serviceKeyConnectedSchema.parse(await response.json());
}
/**
 * Connect `service`, which people sign in to, with a credential pasted in
 * place of the sign-in (a token, or keys, as its `paste` offers) at what was
 * picked for its choices (a site): Switch checks it at the service before
 * keeping it, and never sends it back. A refusal is thrown as a key's is, its
 * `detail` written for the person.
 */
export async function connectServiceWithPaste(
  server: SwitchServer,
  service: string,
  paste: ServicePaste
): Promise<ServicePasteConnected> {
  const response = await gatewayFetch(
    server,
    `/service-connections/${encodeURIComponent(service)}/paste`,
    { authenticated: true, method: 'PUT', body: paste }
  );
  return servicePasteConnectedSchema.parse(await response.json());
}
/** Connect a custom connector that takes no credentials (`auth_type: none`) for the signed-in person. */
export async function connectCustomConnector(server: SwitchServer, service: string) {
  await gatewayFetch(server, `/custom-connectors/${encodeURIComponent(service)}/connect`, {
    authenticated: true,
    method: 'POST',
  });
}
/** What a custom connector's address answers before anything is saved. */
export async function inspectCustomConnector(
  server: SwitchServer,
  url: string
): Promise<CustomInspection> {
  const response = await gatewayFetch(server, '/custom-connectors/inspect', {
    authenticated: true,
    method: 'POST',
    body: { url },
  });
  return customInspectionSchema.parse(await response.json());
}
/** Try a custom connector's server: its tools, or for a sign-in whether it can start. The key is never kept. */
export async function testCustomConnector(
  server: SwitchServer,
  auth: CustomConnectorAuth
): Promise<CustomTestResult> {
  const response = await gatewayFetch(server, '/custom-connectors/test', {
    authenticated: true,
    method: 'POST',
    body: auth,
  });
  return customTestResultSchema.parse(await response.json());
}
/** A server's own icon, fetched by Switch (never a third party), as a `data:` URL; null for none. */
export async function fetchCustomConnectorIcon(
  server: SwitchServer,
  url: string
): Promise<string | null> {
  const response = await gatewayFetch(server, '/custom-connectors/icon', {
    authenticated: true,
    method: 'POST',
    body: { url },
  });
  return z.object({ icon_data_url: z.string().nullable() }).parse(await response.json())
    .icon_data_url;
}
/** Add a custom connector; with a key or no credentials the person adding it is connected. */
export async function createCustomConnector(
  server: SwitchServer,
  connector: NewCustomConnector
): Promise<ConnectionCatalogEntry> {
  const response = await gatewayFetch(server, '/custom-connectors', {
    authenticated: true,
    method: 'POST',
    body: connector,
  });
  return catalogEntry(serviceConnectionWireSchema.parse(await response.json()));
}
/** Change how a custom connector reads, or (a workspace admin) who can use it. */
export async function updateCustomConnector(
  server: SwitchServer,
  service: string,
  edit: CustomConnectorEdit
): Promise<ConnectionCatalogEntry> {
  const response = await gatewayFetch(server, `/custom-connectors/${encodeURIComponent(service)}`, {
    authenticated: true,
    method: 'PATCH',
    body: edit,
  });
  return catalogEntry(serviceConnectionWireSchema.parse(await response.json()));
}
/**
 * Remove a custom connector: everyone's connection and every agent's grant on
 * it go too. Resolves to what Switch could not revoke at the server.
 */
export async function removeCustomConnector(
  server: SwitchServer,
  service: string
): Promise<string[]> {
  const response = await gatewayFetch(server, `/custom-connectors/${encodeURIComponent(service)}`, {
    authenticated: true,
    method: 'DELETE',
  });
  return z.object({ warnings: z.array(z.string()) }).parse(await response.json()).warnings;
}
/** A custom connector's tools, listed live with the signed-in person's own connection. */
export async function fetchCustomConnectorTools(
  server: SwitchServer,
  service: string
): Promise<CustomTool[]> {
  const response = await gatewayFetch(
    server,
    `/custom-connectors/${encodeURIComponent(service)}/tools`,
    { authenticated: true }
  );
  return z.object({ tools: z.array(customToolSchema) }).parse(await response.json()).tools;
}
/** Disconnect `service`: its grants go with it, and what was issued is revoked. */
export async function disconnectService(server: SwitchServer, service: string) {
  const response = await gatewayFetch(
    server,
    `/service-connections/${encodeURIComponent(service)}`,
    { authenticated: true, method: 'DELETE' }
  );
  return z.object({ warning: z.string().nullable() }).parse(await response.json());
}

// ── Agent management: controllers and the agents placed on them ─────────────

/**
 * The server does not run agent management: an older one with its
 * `agent_management` flag off does not mount its `/gateway/management`
 * routes, so they answer a bare 404 rather than one in the management error
 * envelope.
 */
export class AgentManagementUnavailableError extends Error {
  constructor(server: SwitchServer) {
    super(`${server.name} does not have agent management turned on.`);
    this.name = 'AgentManagementUnavailableError';
  }
}

type ManagementErrorEnvelope = { error: { code: string; message: string } };

function managementEnvelope(body: string | undefined): ManagementErrorEnvelope['error'] | null {
  if (!body) return null;
  try {
    const parsed = JSON.parse(body) as Partial<ManagementErrorEnvelope>;
    const error = parsed.error;
    return error && typeof error.code === 'string' && typeof error.message === 'string'
      ? { code: error.code, message: error.message }
      : null;
  } catch {
    return null;
  }
}

/** The management reason code a failed call carried, or null when it carried none. */
export function managementErrorCode(error: unknown): string | null {
  return error instanceof GatewayError ? (managementEnvelope(error.body)?.code ?? null) : null;
}

/** A failed management call, said the way the server explained it where it did. */
export function managementErrorMessage(error: unknown): string {
  if (error instanceof GatewayError) {
    const envelope = managementEnvelope(error.body);
    if (envelope) return envelope.message;
  }
  return error instanceof Error ? error.message : String(error);
}

async function managementFetch(
  server: SwitchServer,
  path: string,
  options: FetchOptions
): Promise<Response> {
  try {
    return await gatewayFetch(server, `/management${path}`, options);
  } catch (error) {
    if (
      error instanceof GatewayError &&
      error.status === 404 &&
      managementEnvelope(error.body) === null
    )
      throw new AgentManagementUnavailableError(server);
    throw error;
  }
}

export type ControllerPlatform = { os: string; arch: string; os_version: string };

/** A controller as the owner's list shows it. */
export type ManagementController = {
  id: string;
  name: string;
  /** What its owner says the machine is for; null when none was given. */
  description: string | null;
  kind: string;
  state: 'online' | 'offline' | 'unknown' | 'revoked';
  lastSeenAt: string | null;
  revokedAt: string | null;
  /** Each provider as the controller last reported it; empty before it has reported. */
  providers: ControllerProviderReport[];
  /**
   * The absolute directory the controller makes agents' workspaces in, as it
   * last reported; null before it has, or when it or the server predates it.
   */
  workspacesDir: string | null;
  /** Its operating system as it enrolled (`macos`, `linux`, `windows`); null when not known. */
  os: string | null;
  /**
   * The key provider logins given to this machine are sealed to; null when
   * its controller has none (it keeps no key, or predates sealed logins).
   */
  sealingKey: { key: string; keyId: string } | null;
  /** Its platform as it last reported; null when not known. */
  platform: { os: string; arch: string; osVersion: string } | null;
  /** The controller version it last reported; null before it has. */
  version: string | null;
  /**
   * Its controller signs a provider in through a browser on the machine (the
   * server's `browser_sign_in`); null from a server too old to say.
   */
  browserSignIn: boolean | null;
  /** Its controller's last report lists `agent.secrets`: it can deliver agent secrets. */
  deliversSecrets: boolean;
  /**
   * It is a Switch Cloud box whose controller takes box model logins (the
   * server's `model_logins`); null, or absent, from a server too old to say.
   */
  modelLogins?: boolean | null;
  /**
   * It is a Switch Cloud box whose controller runs Antigravity on a Vertex AI
   * login (the server's `antigravity_vertex`); null, or absent, from a server
   * too old to say.
   */
  antigravityVertex?: boolean | null;
  /** Its connection as Switch last recorded it: the current one, or the last; null when it never connected. */
  connection: ControllerConnection | null;
  /** The release Switch tells it to run; null when it is told none, as for one Console updates. */
  release: {
    wanted: string;
    running: string | null;
    current: boolean;
    behind?: boolean | null;
  } | null;
  /** The release Switch would name it but doesn't, being on the other line; null otherwise, and from older servers. */
  releaseWithheld: { reason: string; named: string; running: string } | null;
  /** The rest of its last status report; null before it has reported. */
  report: ControllerReport | null;
  /** When it enrolled; null from a server that does not say. */
  createdAt: string | null;
};

export type ControllerConnection = {
  connectedAt: string;
  /** Null while it is connected. */
  disconnectedAt: string | null;
  /** Null while it is connected; else a reason code such as `socket_closed` or `heartbeat_lapsed`. */
  disconnectReason: string | null;
};

/** What a controller's last status report says beyond its providers. */
export type ControllerReport = {
  observedAt: string | null;
  /** Who moves it onto another release; null from a controller that does not say. */
  updatedBy: 'self' | 'console' | null;
  /** Why it does not run the release Switch names yet; null when it does or does not say. */
  update: { target: string; state: string; problem: string | null } | null;
  /** The machine's resources; null when the report carries none. */
  resources: {
    diskFreeBytes: number;
    diskTotalBytes: number;
    memFreeBytes: number;
    memTotalBytes: number;
    sessionsRunning: number;
    sessionsMax: number;
  } | null;
  /** Each provider's version, where its sign-in comes from and when it was last checked, beside `providers`. */
  providerChecks: {
    provider: string;
    version: string | null;
    authSource: 'local' | 'sealed' | null;
    checkedAt: string | null;
  }[];
  /** Each agent it runs, as it last saw it. */
  agents: ControllerAgentReport[];
};

export type ControllerAgentReport = {
  agentId: string;
  process: string;
  attached: boolean;
  activeSessions: number;
  restarts10m: number;
  since: string | null;
  reason: string | null;
  detail: string | null;
};

/** A managed agent as the owner's list shows it. */
export type ManagedAgent = {
  agentId: string;
  name: string;
  displayName: string | null;
  iconUrl: string | null;
  description: string;
  controllerId: string | null;
  /**
   * The machine it is placed on, as the server sent it with the agent: null
   * when placed on none, and undefined from a server that does not send it,
   * whose machines are read from `/controllers` instead.
   */
  machine?: ManagedMachine | null;
  desiredState: 'running' | 'stopped';
  revision: number;
  canEdit?: boolean;
  controllerSupportsSkills?: boolean;
  /**
   * The template that created it, as the server's record of that run has it:
   * null for an agent no template run the server vouches for created, and
   * undefined from a server too old to say.
   */
  template?: ManagedAgentTemplate | null;
  provider: string;
  model: string | null;
  /** The provider's advanced configuration, keyed by its field keys; unset fields are absent. */
  advancedConfig: Record<string, AdvancedConfigValue>;
  instructions: string;
  isolation: 'shared' | 'isolated';
  /**
   * The working directory on its machine. The server fills in the machine's
   * workspace for the agent; null only when the machine has not said where that is.
   */
  directory: string | null;
  /** Off for a definition saved before auto mode existed, as the server reports it. */
  autoMode: boolean;
  autoApprove: boolean;
  status: {
    process: string;
    attached: boolean;
    reason: string | null;
    detail: string | null;
    /** The absolute working directory it runs in; null until the machine resolved one. */
    directory: string | null;
  } | null;
};

type ManagementControllerJson = {
  id: string;
  name: string;
  description: string | null;
  kind: string;
  state: 'online' | 'offline' | 'unknown' | 'revoked';
  last_seen_at: string | null;
  revoked_at: string | null;
  status?: unknown;
  workspaces_dir?: string | null;
  platform?: { os: string; arch?: string; os_version?: string } | null;
  public_key?: { alg: string; key: string; key_id: string } | null;
  version?: string | null;
  browser_sign_in?: boolean;
  model_logins?: boolean;
  antigravity_vertex?: boolean;
  /**
   * Whether its controller restarts itself when asked: true from one listing
   * `controller.restart`, false from one listing `controller.unsupervised`,
   * null from one listing neither (older). Console doesn't ask, so unread.
   */
  can_restart?: boolean | null;
  connection?: {
    connected_at: string;
    disconnected_at: string | null;
    disconnect_reason: string | null;
  } | null;
  release?: {
    wanted: string;
    running: string | null;
    current: boolean;
    behind?: boolean | null;
  } | null;
  release_withheld?: { reason: string; named: string; running: string } | null;
  created_at?: string;
};

type ManagedAgentJson = {
  agent_id: string;
  name: string;
  display_name: string | null;
  icon_url?: string | null;
  controller_id: string | null;
  /** Absent from servers older than the machine being sent with the agent. */
  controller_name?: string | null;
  controller_kind?: string | null;
  controller_state?: 'online' | 'offline' | 'unknown' | 'revoked' | null;
  controller_supports_skills?: boolean;
  desired_state: 'running' | 'stopped';
  description?: string;
  revision?: number;
  can_edit?: boolean;
  /** Absent from servers older than template installs. */
  template?: { id: string; key: string; revision: number } | null;
  definition: {
    provider?: unknown;
    model?: unknown;
    advanced_config?: unknown;
    instructions?: unknown;
    directory?: unknown;
    auto_mode?: unknown;
    auto_approve?: unknown;
    isolation?: unknown;
  } | null;
  status: {
    process: string;
    attached: boolean;
    reason?: string | null;
    detail?: string | null;
    directory?: string | null;
  } | null;
};

/**
 * Enroll this Console as a controller of kind `console`, owned by the
 * signed-in user (`POST /gateway/management/controllers`). The credential is a
 * secret: keep it in the main process and in the encrypted secrets store.
 */
export async function enrollConsoleController(
  server: SwitchServer,
  body: { name: string; platform: ControllerPlatform; version: string; deviceId: string | null }
): Promise<{ controllerId: string; credential: string; adopted: boolean }> {
  const res = await managementFetch(server, '/controllers', {
    authenticated: true,
    method: 'POST',
    body: {
      name: body.name,
      kind: 'console',
      platform: body.platform,
      version: body.version,
      ...(body.deviceId === null ? {} : { device_id: body.deviceId }),
    },
  });
  const json = (await res.json()) as {
    controller_id: string;
    credential: string;
    adopted?: boolean;
  };
  return {
    controllerId: json.controller_id,
    credential: json.credential,
    adopted: json.adopted === true,
  };
}

/**
 * A one-time code a headless controller enrolls with
 * (`POST /gateway/management/enrollment-codes`): single use, valid for ten
 * minutes. A secret until it is spent. `serverUrl` is the agent bridge's public
 * origin as the server names it; null when it names none. `remoteDevices` is
 * whether another device could enroll at all; null from a server too old to say.
 */
export async function issueMachineEnrollment(server: SwitchServer): Promise<{
  code: string;
  expiresAt: string;
  serverUrl: string | null;
  remoteDevices: RemoteDevices | null;
}> {
  const res = await managementFetch(server, '/enrollment-codes', {
    authenticated: true,
    method: 'POST',
  });
  const json = (await res.json()) as {
    code: string;
    expires_at: string;
    server_url: string | null;
    remote_devices?: RemoteDevices;
  };
  return {
    code: json.code,
    expiresAt: json.expires_at,
    serverUrl: json.server_url ?? null,
    remoteDevices: json.remote_devices ?? null,
  };
}

/** Just the code of a fresh enrollment, for a controller Console enrolls itself. */
export async function issueEnrollmentCode(server: SwitchServer): Promise<string> {
  return (await issueMachineEnrollment(server)).code;
}

/**
 * The release the server names for the standard install on an SSH host
 * (`GET /gateway/management/controller-release`): null when it names none
 * (no release is configured there), and from a server without the route.
 */
export async function fetchControllerRelease(
  server: SwitchServer
): Promise<{ version: string; url: string; sha256: string } | null> {
  let res: Response;
  try {
    res = await managementFetch(server, '/controller-release', { authenticated: true });
  } catch (error) {
    // An older server has no such route: it names no release for this.
    if (error instanceof AgentManagementUnavailableError) return null;
    if (error instanceof GatewayError && error.status === 404) return null;
    throw error;
  }
  const json = (await res.json()) as {
    controller_release?: { version: string; url: string; sha256: string } | null;
  };
  return json.controller_release ?? null;
}

/** The signed-in user's controllers (`GET /gateway/management/controllers`). */
export async function fetchManagementControllers(
  server: SwitchServer
): Promise<ManagementController[]> {
  const res = await managementFetch(server, '/controllers', { authenticated: true });
  return ((await res.json()) as ManagementControllerJson[]).map((json) => ({
    id: json.id,
    name: json.name,
    description: json.description ?? null,
    kind: json.kind,
    state: json.state,
    lastSeenAt: json.last_seen_at,
    revokedAt: json.revoked_at,
    providers: providerReports(json.status),
    workspacesDir: json.workspaces_dir ?? null,
    os: json.platform?.os ?? null,
    sealingKey:
      json.public_key?.alg === 'X25519'
        ? { key: json.public_key.key, keyId: json.public_key.key_id }
        : null,
    platform: json.platform
      ? {
          os: json.platform.os,
          arch: json.platform.arch ?? '',
          osVersion: json.platform.os_version ?? '',
        }
      : null,
    version: json.version ?? null,
    browserSignIn: typeof json.browser_sign_in === 'boolean' ? json.browser_sign_in : null,
    deliversSecrets: reportsFeature(json.status, 'agent.secrets'),
    modelLogins: typeof json.model_logins === 'boolean' ? json.model_logins : null,
    antigravityVertex:
      typeof json.antigravity_vertex === 'boolean' ? json.antigravity_vertex : null,
    connection: json.connection
      ? {
          connectedAt: json.connection.connected_at,
          disconnectedAt: json.connection.disconnected_at,
          disconnectReason: json.connection.disconnect_reason,
        }
      : null,
    release: json.release ?? null,
    releaseWithheld: json.release_withheld ?? null,
    report: controllerReport(json.status),
    createdAt: json.created_at ?? null,
  }));
}

/**
 * Gives a machine a provider login sealed to its key
 * (`PUT /controllers/{id}/provider-logins/{provider}`): the server keeps only
 * the ciphertext. Answers the `provider.login` operation whose result says
 * whether the provider signs in with it on the machine.
 */
export async function giveMachineLogin(
  server: SwitchServer,
  controllerId: string,
  provider: string,
  sealed: SealedLogin
): Promise<{ operationId: string; revision: number }> {
  // The login is sealed, but the key it was sealed to came from this server:
  // over plain HTTP anyone in between could have handed over their own.
  if (!isHttpsOrLoopback(new URL(server.url)))
    throw new Error('Giving a machine a provider login requires HTTPS.');
  const res = await managementFetch(
    server,
    `/controllers/${encodeURIComponent(controllerId)}/provider-logins/${encodeURIComponent(provider)}`,
    { method: 'PUT', authenticated: true, body: { sealed } }
  );
  const body = (await res.json()) as { login: { revision: number }; operation: { id: string } };
  return { operationId: body.operation.id, revision: body.login.revision };
}

/**
 * The providers a machine holds a login for that Switch gave it
 * (`GET /controllers/{id}/provider-logins`): which ones only, never what the
 * logins hold.
 */
export async function fetchMachineGivenLogins(
  server: SwitchServer,
  controllerId: string
): Promise<string[]> {
  const res = await managementFetch(
    server,
    `/controllers/${encodeURIComponent(controllerId)}/provider-logins`,
    { authenticated: true }
  );
  const body = (await res.json()) as { provider: string }[];
  return body.map((login) => login.provider);
}

/**
 * The logins Switch holds for a machine (`GET /controllers/{id}/provider-logins`):
 * each provider's own and, on a Switch Cloud box, its box model logins
 * (`model:<model provider>`), with each one's revision and when it was last
 * given; never what they hold.
 */
export async function fetchMachineListedLogins(
  server: SwitchServer,
  controllerId: string
): Promise<{ provider: string; revision: number; updatedAt: string | null }[]> {
  const res = await managementFetch(
    server,
    `/controllers/${encodeURIComponent(controllerId)}/provider-logins`,
    { authenticated: true }
  );
  const body = (await res.json()) as {
    provider: string;
    revision: number;
    updated_at?: string | null;
  }[];
  return body.map((login) => ({
    provider: login.provider,
    revision: login.revision,
    updatedAt: login.updated_at ?? null,
  }));
}

/** Takes back the provider login given to a machine. */
export async function withdrawMachineLogin(
  server: SwitchServer,
  controllerId: string,
  provider: string
): Promise<void> {
  await managementFetch(
    server,
    `/controllers/${encodeURIComponent(controllerId)}/provider-logins/${encodeURIComponent(provider)}`,
    { method: 'DELETE', authenticated: true }
  );
}

/**
 * Has a machine check one provider's install and sign-in again
 * (`POST /operations`, kind `provider.recheck`). Answers the operation; the
 * machine's next status report carries what it found.
 */
export async function recheckMachineProvider(
  server: SwitchServer,
  controllerId: string,
  provider: string
): Promise<{ operationId: string }> {
  const res = await managementFetch(server, '/operations', {
    method: 'POST',
    authenticated: true,
    body: { controller_id: controllerId, kind: 'provider.recheck', params: { provider } },
  });
  const body = (await res.json()) as { id: string };
  return { operationId: body.id };
}

/** One of a machine's operations as its owner sees it, by id; null when the server lists none by it. */
export async function fetchMachineOperation(
  server: SwitchServer,
  controllerId: string,
  operationId: string
): Promise<{ state: string; error: { code: string; message: string } | null } | null> {
  const res = await managementFetch(
    server,
    `/operations?controller_id=${encodeURIComponent(controllerId)}`,
    { authenticated: true }
  );
  const listed = (await res.json()) as unknown;
  if (!Array.isArray(listed))
    throw new Error("The server's list of the machine's operations is not a list.");
  const found = (
    listed as {
      id: string;
      state: string;
      result?: { outcome?: string; error?: { code: string; message: string } } | null;
    }[]
  ).find((operation) => operation.id === operationId);
  if (!found) return null;
  return { state: found.state, error: found.result?.error ?? null };
}

/**
 * Has a machine sign `provider` in through a browser
 * (`POST /controllers/{id}/provider-logins/{provider}/browser`). Answers the
 * `provider.login` operation it runs as, whose progress names the page to
 * open; a sign-in already running for the provider there is replaced.
 */
export async function startMachineBrowserSignIn(
  server: SwitchServer,
  controllerId: string,
  provider: string,
  options: BrowserSignInOptions = {}
): Promise<{ operationId: string }> {
  const res = await managementFetch(
    server,
    `/controllers/${encodeURIComponent(controllerId)}/provider-logins/${encodeURIComponent(provider)}/browser`,
    {
      method: 'POST',
      authenticated: true,
      // Kiro's account choice; a body only where there is one, as before it.
      ...(options.kiro ? { body: { kiro: options.kiro } } : {}),
    }
  );
  const body = z.object({ operation: z.object({ id: z.string() }) }).parse(await res.json());
  return { operationId: body.operation.id };
}

const signInOperationSchema = z.object({
  state: z.enum(['pending', 'claimed', 'succeeded', 'failed', 'cancelled', 'expired']),
  progress: z
    .object({
      sign_in: z
        .object({
          url: z.string(),
          user_code: z
            .string()
            .nullish()
            .transform((code) => code ?? undefined),
          needs_code: z.boolean(),
        })
        .optional(),
    })
    .nullish(),
  result: z.record(z.string(), z.unknown()).nullish(),
});

/**
 * A machine's browser sign-in as its owner sees it, by the operation id
 * `startMachineBrowserSignIn` answered; null when the server lists none by it.
 */
export async function fetchMachineBrowserSignIn(
  server: SwitchServer,
  controllerId: string,
  operationId: string
): Promise<SignInOperation | null> {
  const res = await managementFetch(
    server,
    `/operations?controller_id=${encodeURIComponent(controllerId)}`,
    { authenticated: true }
  );
  const listed = (await res.json()) as unknown;
  if (!Array.isArray(listed))
    throw new Error("The server's list of the machine's operations is not a list.");
  const found = (listed as { id?: unknown }[]).find((operation) => operation.id === operationId);
  if (!found) return null;
  const operation = signInOperationSchema.parse(found);
  return {
    state: operation.state,
    progress: operation.progress ?? null,
    result: operation.result ?? null,
  };
}

/**
 * Sends a machine's browser sign-in the code its page showed
 * (`POST /operations/{id}/sign-in-code`). The server takes one code per
 * sign-in, and only while it waits for one.
 */
export async function sendMachineSignInCode(
  server: SwitchServer,
  operationId: string,
  code: string
): Promise<void> {
  await managementFetch(server, `/operations/${encodeURIComponent(operationId)}/sign-in-code`, {
    method: 'POST',
    authenticated: true,
    body: { code },
  });
}

function jsonRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function jsonText(value: unknown): string | null {
  return typeof value === 'string' && value ? value : null;
}

function jsonCount(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : 0;
}

/**
 * The parts of a controller's last status report beyond its providers, read
 * defensively: the report is the controller's own JSON, stored as it sent it,
 * so an older controller can leave any part out. Null before it has reported.
 */
function reportsFeature(status: unknown, feature: string): boolean {
  const features = jsonRecord(jsonRecord(status)?.controller)?.features;
  return Array.isArray(features) && features.includes(feature);
}

function controllerReport(status: unknown): ControllerReport | null {
  const report = jsonRecord(status);
  if (!report) return null;
  const controller = jsonRecord(report.controller);
  const machine = jsonRecord(report.machine);
  const update = jsonRecord(report.update);
  const updatedBy = controller?.updated_by;
  return {
    observedAt: jsonText(report.observed_at),
    updatedBy: updatedBy === 'self' || updatedBy === 'console' ? updatedBy : null,
    update:
      update && typeof update.target === 'string' && typeof update.state === 'string'
        ? { target: update.target, state: update.state, problem: jsonText(update.problem) }
        : null,
    resources: machine
      ? {
          diskFreeBytes: jsonCount(machine.disk_free_bytes),
          diskTotalBytes: jsonCount(machine.disk_total_bytes),
          memFreeBytes: jsonCount(machine.mem_free_bytes),
          memTotalBytes: jsonCount(machine.mem_total_bytes),
          sessionsRunning: jsonCount(machine.sessions_running),
          sessionsMax: jsonCount(machine.sessions_max),
        }
      : null,
    providerChecks: (Array.isArray(report.providers) ? report.providers : []).flatMap(
      (entry: unknown) => {
        const provider = jsonRecord(entry);
        if (!provider || typeof provider.provider !== 'string') return [];
        return [
          {
            provider: provider.provider,
            version: jsonText(provider.version),
            authSource:
              provider.auth_source === 'local' || provider.auth_source === 'sealed'
                ? provider.auth_source
                : null,
            checkedAt: jsonText(provider.checked_at),
          },
        ];
      }
    ),
    agents: (Array.isArray(report.agents) ? report.agents : []).flatMap(
      (entry: unknown): ControllerAgentReport[] => {
        const agent = jsonRecord(entry);
        if (!agent || typeof agent.agent_id !== 'string' || typeof agent.process !== 'string')
          return [];
        return [
          {
            agentId: agent.agent_id,
            process: agent.process,
            attached: agent.attached === true,
            activeSessions: jsonCount(jsonRecord(agent.sessions)?.active),
            restarts10m: jsonCount(agent.restarts_10m),
            since: jsonText(agent.since),
            reason: jsonText(agent.reason),
            detail: jsonText(agent.detail),
          },
        ];
      }
    ),
  };
}

/**
 * The providers in a controller's last status report. An entry that does not
 * say which provider it is, or whether it is installed, is left out; a login
 * state this build does not know reads as `unknown`, never as working.
 */
function providerReports(status: unknown): ControllerProviderReport[] {
  if (!status || typeof status !== 'object') return [];
  const providers = (status as { providers?: unknown }).providers;
  if (!Array.isArray(providers)) return [];
  return providers.flatMap((entry: unknown) => {
    const report = providerReport(entry);
    return report ? [report] : [];
  });
}

export type { AdvancedConfigValue };

const advancedConfigSchema = z.record(
  z.string(),
  z.union([z.string(), z.number(), z.boolean(), z.array(z.string())])
);

/**
 * A definition's advanced configuration as the server holds it. Absent reads
 * as none set; a value of a shape no field takes is refused rather than
 * dropped, since saving the definition back would lose it.
 */
function advancedConfigOf(agentId: string, value: unknown): Record<string, AdvancedConfigValue> {
  if (value === undefined || value === null) return {};
  const parsed = advancedConfigSchema.safeParse(value);
  if (parsed.success) return parsed.data;
  throw new Error(
    `The server sent an advanced configuration for managed agent ${agentId} that Console cannot read: ${parsed.error.message}`
  );
}

function machineOf(json: ManagedAgentJson): ManagedMachine | null | undefined {
  if (json.controller_id === null) return null;
  if (json.controller_name === undefined) return undefined;
  // Placed on a controller the server no longer has a row for: shown as on no machine, as before.
  if (json.controller_name === null || !json.controller_kind || !json.controller_state) return null;
  return {
    id: json.controller_id,
    name: json.controller_name,
    kind: json.controller_kind,
    state: json.controller_state,
  };
}

function toManagedAgent(json: ManagedAgentJson): ManagedAgent {
  return {
    agentId: json.agent_id,
    name: json.name,
    displayName: json.display_name,
    iconUrl: json.icon_url ?? null,
    description: json.description ?? '',
    controllerId: json.controller_id,
    machine: machineOf(json),
    desiredState: json.desired_state,
    revision: json.revision ?? 0,
    ...(json.can_edit !== undefined ? { canEdit: json.can_edit } : {}),
    ...(json.controller_supports_skills !== undefined
      ? { controllerSupportsSkills: json.controller_supports_skills }
      : {}),
    ...(json.template !== undefined ? { template: json.template } : {}),
    provider: typeof json.definition?.provider === 'string' ? json.definition.provider : 'unknown',
    model: typeof json.definition?.model === 'string' ? json.definition.model : null,
    advancedConfig: advancedConfigOf(json.agent_id, json.definition?.advanced_config),
    instructions:
      typeof json.definition?.instructions === 'string' ? json.definition.instructions : '',
    isolation: json.definition?.isolation === 'isolated' ? 'isolated' : 'shared',
    directory: typeof json.definition?.directory === 'string' ? json.definition.directory : null,
    autoMode: json.definition?.auto_mode === true,
    autoApprove: json.definition?.auto_approve === true,
    status: json.status
      ? {
          process: json.status.process,
          attached: json.status.attached,
          reason: json.status.reason ?? null,
          detail: json.status.detail ?? null,
          directory: json.status.directory ?? null,
        }
      : null,
  };
}

/** The signed-in user's managed agents (`GET /gateway/management/agents`). */
export async function fetchManagedAgents(server: SwitchServer): Promise<ManagedAgent[]> {
  const res = await managementFetch(server, '/agents', { authenticated: true });
  return ((await res.json()) as ManagedAgentJson[]).map(toManagedAgent);
}

/** One managed agent (`GET /gateway/management/agents/{id}`), or null when it is not managed. */
export async function fetchManagedAgent(
  server: SwitchServer,
  agentId: string
): Promise<ManagedAgent | null> {
  try {
    const res = await managementFetch(server, `/agents/${encodeURIComponent(agentId)}`, {
      authenticated: true,
    });
    return toManagedAgent((await res.json()) as ManagedAgentJson);
  } catch (error) {
    if (managementErrorCode(error) === 'not_found') return null;
    throw error;
  }
}

/**
 * Change a managed agent's settings (`PATCH /gateway/management/agents/{id}`):
 * the definition fields given replace those on the server, the rest stay as the
 * server holds them, including fields this build does not know. Switch checks
 * the result against its machine and refuses it whole.
 */
export async function updateManagedAgent(
  server: SwitchServer,
  agentId: string,
  changes: {
    definition: Record<string, unknown> | null;
    /** Absent leaves the machine as it is. */
    controllerId?: string;
  }
): Promise<void> {
  const path = `/agents/${encodeURIComponent(agentId)}`;
  const body: Record<string, unknown> = {};
  if (changes.definition !== null) {
    const res = await managementFetch(server, path, { authenticated: true });
    const current = ((await res.json()) as { definition: Record<string, unknown> | null })
      .definition;
    if (!current) throw new Error(`The server holds no definition for managed agent ${agentId}.`);
    body.definition = { ...current, ...changes.definition };
  }
  if (changes.controllerId !== undefined) body.controller_id = changes.controllerId;
  if (Object.keys(body).length === 0) return;
  await managementFetch(server, path, { authenticated: true, method: 'PATCH', body });
}

const advancedConfigFieldSchema = z.object({
  key: z.string().min(1),
  label: z.string(),
  type: z.enum(['text', 'textarea', 'select', 'list', 'number', 'boolean']),
  help: z.string().nullable(),
  placeholder: z.string().nullable(),
  options: z.array(z.object({ value: z.string(), label: z.string() })).nullable(),
  catalogue: z
    .discriminatedUnion('kind', [
      z.object({ kind: z.literal('model') }),
      z.object({ kind: z.literal('model-variant'), model_field: z.string().min(1) }),
    ])
    .nullable(),
});

const advancedConfigSchemaResponse = z.object({
  providers: z.record(z.string(), z.object({ fields: z.array(advancedConfigFieldSchema) })),
});

/**
 * Each provider's advanced configuration fields, keyed by provider
 * (`GET /gateway/management/advanced-config`): what a managed agent's
 * `advanced_config` is checked against, and what every agent's advanced
 * configuration form is built from. A server serves them whether or not it
 * runs agent management, so one that answers 404 is older than the fields.
 */
export async function fetchAdvancedConfigSchema(
  server: SwitchServer
): Promise<Record<string, AdvancedConfigField[]>> {
  let res: Response;
  try {
    res = await managementFetch(server, '/advanced-config', { authenticated: true });
  } catch (error) {
    if (error instanceof AgentManagementUnavailableError)
      throw new Error(
        `${server.name} does not serve the advanced configuration fields Console builds its form from. Update the server to set an agent's advanced configuration.`,
        { cause: error }
      );
    throw error;
  }
  const { providers } = advancedConfigSchemaResponse.parse(await res.json());
  return Object.fromEntries(
    Object.entries(providers).map(([provider, { fields }]) => [
      provider,
      fields.map((field): AdvancedConfigField => ({
        key: field.key,
        label: field.label,
        type: field.type,
        ...(field.help !== null ? { help: field.help } : {}),
        ...(field.placeholder !== null ? { placeholder: field.placeholder } : {}),
        ...(field.options !== null ? { options: field.options } : {}),
        ...(field.catalogue === null
          ? {}
          : field.catalogue.kind === 'model'
            ? { catalogue: { kind: 'model' } }
            : { catalogue: { kind: 'model-variant', modelField: field.catalogue.model_field } }),
      })),
    ])
  );
}

/** The v1 managed agent definition, as `PUT`/`PATCH …/management/agents/{id}` take it. */
export type ManagedAgentDefinitionBody = {
  provider: string;
  model: string | null;
  /** Keyed by the provider's advanced configuration fields; unset fields are absent. */
  advanced_config: Record<string, AdvancedConfigValue>;
  instructions: string;
  auto_mode: boolean;
  auto_approve: boolean;
  directory: string | null;
};

/**
 * Adopt an agent the signed-in user owns onto a controller, or replace its
 * definition and placement (`PUT /gateway/management/agents/{id}`).
 */
export async function putManagedAgent(
  server: SwitchServer,
  agentId: string,
  body: {
    controller_id: string | null;
    desired_state: 'running' | 'stopped';
    definition: ManagedAgentDefinitionBody;
  }
): Promise<void> {
  await managementFetch(server, `/agents/${encodeURIComponent(agentId)}`, {
    authenticated: true,
    method: 'PUT',
    body,
  });
}

/**
 * Register a new agent for the signed-in user and place it on one of their
 * controllers (`POST /gateway/management/agents`). Switch checks the placement
 * before registering anything, so a refusal leaves no agent behind. Returns the
 * new agent's Switch id.
 */
export async function createManagedAgent(
  server: SwitchServer,
  body: {
    name: string;
    description: string;
    display_name: string | null;
    /** Null for the icon the server generates from the name. */
    icon_url: string | null;
    controller_id: string;
    desired_state: 'running' | 'stopped';
    definition: ManagedAgentDefinitionBody & { isolation: 'shared' | 'isolated' };
  }
): Promise<string> {
  const res = await managementFetch(server, '/agents', {
    authenticated: true,
    method: 'POST',
    body,
  });
  return ((await res.json()) as ManagedAgentJson).agent_id;
}

/** Change only a managed agent's desired state (`PATCH /gateway/management/agents/{id}`). */
export async function setManagedAgentDesiredState(
  server: SwitchServer,
  agentId: string,
  desiredState: 'running' | 'stopped'
): Promise<void> {
  await managementFetch(server, `/agents/${encodeURIComponent(agentId)}`, {
    authenticated: true,
    method: 'PATCH',
    body: { desired_state: desiredState },
  });
}

/**
 * Stop managing an agent (`DELETE /gateway/management/agents/{id}`): its
 * controller stops it, and the agent itself stays. `already_gone` when it was
 * not managed.
 */
export async function deleteManagedAgent(
  server: SwitchServer,
  agentId: string
): Promise<'released' | 'already_gone'> {
  try {
    await managementFetch(server, `/agents/${encodeURIComponent(agentId)}`, {
      authenticated: true,
      method: 'DELETE',
    });
    return 'released';
  } catch (error) {
    if (managementErrorCode(error) === 'not_found') return 'already_gone';
    throw error;
  }
}

type ApiKeyJson = { id: string; label: string; type: string };
// `expires_at` is absent on a server older than key expiry, where no key expires.
type ApiKeyDetailJson = ApiKeyJson & {
  key_prefix: string;
  created_at: string;
  expires_at?: string | null;
};

/**
 * The signed-in person's own API keys (`GET /api-keys`): the registration
 * keys they made and their agents' keys. Nobody else's: the deployment's
 * bootstrap key belongs to the agent-registration service account.
 */
export async function fetchMyApiKeys(server: SwitchServer): Promise<SwitchApiKey[]> {
  const res = await gatewayFetch(server, '/api-keys', { authenticated: true });
  return ((await res.json()) as ApiKeyDetailJson[]).map((key) => ({
    id: key.id,
    label: key.label,
    type: key.type,
    keyPrefix: key.key_prefix,
    createdAt: key.created_at,
    expiresAt: key.expires_at ?? null,
  }));
}

/**
 * Make a registration key (`POST /api-keys`) that works for `lifetime`. Its
 * value is in the answer and nowhere else.
 */
export async function createRegistrationKey(
  server: SwitchServer,
  label: string,
  lifetime: ApiKeyLifetime
): Promise<CreatedRegistrationKey> {
  const res = await gatewayFetch(server, '/api-keys', {
    authenticated: true,
    method: 'POST',
    body: { label, expires_in_days: lifetime },
  });
  const json = (await res.json()) as {
    id: string;
    label: string;
    key: string;
    created_at: string;
    expires_at?: string | null;
  };
  return {
    id: json.id,
    label: json.label,
    key: json.key,
    createdAt: json.created_at,
    expiresAt: json.expires_at ?? null,
  };
}

/** One of the signed-in person's keys in full (`GET /api-keys/{id}/reveal`). The server audits it. */
export async function revealApiKey(server: SwitchServer, keyId: string): Promise<string> {
  const res = await gatewayFetch(server, `/api-keys/${encodeURIComponent(keyId)}/reveal`, {
    authenticated: true,
  });
  return ((await res.json()) as { key: string }).key;
}

/** Delete one of the signed-in person's keys (`DELETE /api-keys/{id}`); it stops working at once. */
export async function deleteApiKey(server: SwitchServer, keyId: string): Promise<void> {
  await gatewayFetch(server, `/api-keys/${encodeURIComponent(keyId)}`, {
    authenticated: true,
    method: 'DELETE',
  });
}

/**
 * An agent's own API key, revealed through the owner's session
 * (`GET /gateway/api-keys`, then `…/{id}/reveal`). An agent's key is labelled
 * with the agent's name; exactly one key of type `agent` must carry it, since
 * revealing the wrong one would hand this agent another's identity.
 */
export async function revealAgentApiKey(server: SwitchServer, agentName: string): Promise<string> {
  const res = await gatewayFetch(server, '/api-keys', { authenticated: true });
  const matches = ((await res.json()) as ApiKeyJson[]).filter(
    (key) => key.type === 'agent' && key.label === agentName
  );
  if (matches.length !== 1)
    throw new Error(
      matches.length === 0
        ? `Switch lists no API key for agent ${agentName} that you can reveal.`
        : `Switch lists ${matches.length} API keys labelled ${agentName}, so which one is this agent's cannot be told.`
    );
  const revealed = await gatewayFetch(
    server,
    `/api-keys/${encodeURIComponent(matches[0]!.id)}/reveal`,
    {
      authenticated: true,
    }
  );
  return ((await revealed.json()) as { key: string }).key;
}

/**
 * Rename a controller and/or change its description
 * (`PATCH /gateway/management/controllers/{id}`). A key left out is left as it
 * is; `description: null` clears it.
 */
export async function updateManagementController(
  server: SwitchServer,
  controllerId: string,
  changes: { name?: string; description?: string | null }
): Promise<void> {
  await managementFetch(server, `/controllers/${encodeURIComponent(controllerId)}`, {
    authenticated: true,
    method: 'PATCH',
    body: changes,
  });
}

/**
 * Revoke a controller (`DELETE /gateway/management/controllers/{id}`): the
 * server deletes its credential and tells it so on its stream.
 */
export async function revokeManagementController(
  server: SwitchServer,
  controllerId: string
): Promise<void> {
  await managementFetch(server, `/controllers/${encodeURIComponent(controllerId)}`, {
    authenticated: true,
    method: 'DELETE',
  });
}

// ── Room resources ──────────────────────────────────────────────────────────

type ResourceJson = {
  id: string;
  name: string;
  description: string;
  type?: string;
  type_display_name?: string | null;
  value?: { urls?: unknown };
  packages?: string[];
  scope?: 'global' | 'room';
  created_by_agent_name?: string | null;
  can_remove?: boolean;
  content?: string;
  owner_id?: string | null;
  read_visibility?: string;
  can_read?: boolean;
};

function mapResource(kind: RoomResourceKind, r: ResourceJson): RoomResource {
  const urls = Array.isArray(r.value?.urls)
    ? r.value.urls.filter((url): url is string => typeof url === 'string')
    : [];
  return {
    id: r.id,
    kind,
    name: r.name,
    description: r.description,
    typeLabel: kind === 'references' ? (r.type_display_name ?? r.type ?? null) : null,
    urls,
    roomScoped: r.scope === 'room',
    createdByAgentName: r.created_by_agent_name ?? null,
    packageIds: r.packages ?? [],
    ...(r.can_remove !== undefined ? { canRemove: r.can_remove } : {}),
    ...(kind === 'documents' && typeof r.content === 'string' ? { content: r.content } : {}),
    ownerId: r.owner_id ?? null,
    readVisibility: r.read_visibility === 'public' ? 'public' : 'private',
    ...(r.can_read !== undefined ? { canRead: r.can_read } : {}),
  };
}

/** What is attached to a room, of one kind (`GET /rooms/{id}/{kind}`). */
export async function fetchRoomResources(
  server: SwitchServer,
  roomId: string,
  kind: RoomResourceKind
): Promise<RoomResource[]> {
  const res = await gatewayFetch(server, `/rooms/${encodeURIComponent(roomId)}/${kind}`, {
    authenticated: true,
  });
  return ((await res.json()) as ResourceJson[]).map((r) => mapResource(kind, r));
}

/** The library items of one kind the signed-in person may read, for attaching (`GET /{kind}`). */
export async function fetchLibrary(
  server: SwitchServer,
  kind: RoomResourceKind
): Promise<RoomResource[]> {
  const res = await gatewayFetch(server, `/${kind}`, { authenticated: true });
  return ((await res.json()) as ResourceJson[])
    .map((r) => mapResource(kind, r))
    .filter((r) => !r.roomScoped);
}

/** Attach a library item to a room, or detach it; detaching a room-scoped document deletes it. */
export async function setRoomResourceAttached(
  server: SwitchServer,
  roomId: string,
  kind: RoomResourceKind,
  resourceId: string,
  attached: boolean
): Promise<void> {
  await gatewayFetch(
    server,
    `/rooms/${encodeURIComponent(roomId)}/${kind}/${encodeURIComponent(resourceId)}`,
    { authenticated: true, method: attached ? 'POST' : 'DELETE' }
  );
}

/** A document read in full through the room it is attached to. */
export async function fetchRoomDocument(
  server: SwitchServer,
  roomId: string,
  documentId: string
): Promise<RoomDocumentContent> {
  const res = await gatewayFetch(
    server,
    `/rooms/${encodeURIComponent(roomId)}/documents/${encodeURIComponent(documentId)}`,
    { authenticated: true }
  );
  const json = (await res.json()) as {
    id: string;
    name: string;
    description: string;
    content: string;
  };
  return { id: json.id, name: json.name, description: json.description, content: json.content };
}

type LinkedRoomJson = {
  target_room_id: string;
  target_room_name: string;
  target_room_description: string;
  label: string;
};

function mapLinkedRoom(r: LinkedRoomJson): LinkedRoom {
  return {
    roomId: r.target_room_id,
    name: r.target_room_name,
    description: r.target_room_description,
    label: r.label,
  };
}

/** The rooms this room points at (`GET /rooms/{id}/linked-rooms`). */
export async function fetchLinkedRooms(
  server: SwitchServer,
  roomId: string
): Promise<LinkedRoom[]> {
  const res = await gatewayFetch(server, `/rooms/${encodeURIComponent(roomId)}/linked-rooms`, {
    authenticated: true,
  });
  return ((await res.json()) as LinkedRoomJson[]).map(mapLinkedRoom);
}

/** Point this room at another, saying why. */
export async function addLinkedRoom(
  server: SwitchServer,
  roomId: string,
  targetRoomId: string,
  label: string
): Promise<LinkedRoom> {
  const res = await gatewayFetch(server, `/rooms/${encodeURIComponent(roomId)}/linked-rooms`, {
    authenticated: true,
    method: 'POST',
    body: { target_room_id: targetRoomId, label },
  });
  return mapLinkedRoom((await res.json()) as LinkedRoomJson);
}

/** Stop this room pointing at another. */
export async function removeLinkedRoom(
  server: SwitchServer,
  roomId: string,
  targetRoomId: string
): Promise<void> {
  await gatewayFetch(
    server,
    `/rooms/${encodeURIComponent(roomId)}/linked-rooms/${encodeURIComponent(targetRoomId)}`,
    { authenticated: true, method: 'DELETE' }
  );
}
