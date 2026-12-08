import { createHash, randomBytes, randomUUID } from 'node:crypto';
import { createServer, type ServerResponse } from 'node:http';
import { signInErrorMessage } from '@switch-console/chat-ui/model/sign-in-options';
import { err, ok, type Result } from '@switch-console/shared';
import { BrowserWindow, session as electronSession, shell } from 'electron';
import { getDomain } from 'tldts';
import { z } from 'zod';
import { appReturnUrl, bringToFront } from '@main/app/deeplinks';
import { DEVTOOLS_ENABLED } from '@main/app/devtools';
import { LOCAL_SERVER_ADMIN_EMAIL } from '@main/core/managed-switch-server/constants';
import { managedServerSecretsKey } from '@main/core/managed-switch-server/host/host-for-server';
import { readSecrets } from '@main/core/managed-switch-server/secrets';
import { forgetServerUserId, keepServerUserIdFrom } from '@main/core/telemetry/server-user-ids';
import { log } from '@main/lib/logger';
import { registerServerPageLinkHandlers } from '@main/utils/externalLinks';
import {
  dashboardOrigin,
  type SignInViewBounds,
  type SignupResult,
  type SwitchServer,
  type SwitchUser,
} from '@shared/core/switch-servers/switch-servers';
import type { BrowserHandOff } from './authkit-navigation';
import { authKitViewPage, type SignInPage } from './authkit-view';
import { CLIENT_HEADERS } from './client-header';
import { consoleIdentityHeaders } from './console-identity';
import { describeNetworkFailure } from './network-failure';
import { keepSeparateDashboard } from './server-address';
import { getSessionCookie, setSessionCookie } from './servers-store';

const SWITCH_AUTH_COOKIE = 'switch_auth';
/** Where switch-core's identity provider returns a browser sign-in. */
const OIDC_CALLBACK_PATH = '/auth/oidc/callback';
const GATEWAY_OIDC_CALLBACK_PATH = `/gateway${OIDC_CALLBACK_PATH}`;
const OIDC_LOGIN_TIMEOUT_MS = 300_000;
/**
 * How long a sign-in in the system browser is waited for: long enough for a
 * new account's sign-up, with its emailed code and questions, while the page
 * that waits offers Cancel. The server honours a Console sign-in's hand-back
 * for as long.
 */
export const OIDC_BROWSER_LOGIN_TIMEOUT_MS = 60 * 60_000;
/**
 * How long the listener stays after Console stops waiting, to tell a browser
 * that comes back late to start again from the app rather than leave it on a
 * page that cannot connect.
 */
export const OIDC_BROWSER_LINGER_MS = 15 * 60_000;
/** A reason the server hands a sign-in that did not finish back with. */
const SIGN_IN_ERROR_CODE = /^[a-z_]{1,64}$/;

export type LoginError =
  | { kind: 'invalid_credentials'; message: string }
  // The server paused password sign-in for this email or network.
  | { kind: 'paused'; message: string }
  // The server never answered: the request did not reach it.
  | { kind: 'unreachable'; message: string }
  | { kind: 'cancelled'; message: string }
  | { kind: 'failed'; message: string };

function gatewayUrl(server: SwitchServer, path: string): string {
  return `${server.url}/gateway${path}`;
}

/**
 * The same path on the origin the server's web pages are served from. Browser
 * sign-in starts there: the server keeps the OIDC state in a cookie on the host
 * the flow starts on, and an older server's identity provider returns to its
 * dashboard's host, so starting anywhere else loses the state. Where Console
 * has no dashboard address for such a server, the sign-in window follows the
 * server to that host itself (see {@link callbackHostHop}).
 */
function webGatewayUrl(server: SwitchServer, path: string): string {
  return `${dashboardOrigin(server)}/gateway${path}`;
}

/**
 * Where to restart a browser sign-in that the server is sending to an identity
 * provider which will return it to another host, or null to let it go on.
 *
 * Asked of the first redirect that leaves the host the sign-in started on: the
 * server's own, on its way to the provider, carrying the `redirect_uri` the
 * provider will return to. The flow's state is in a cookie on the starting
 * host, so a return to a different one would find none. A current server makes
 * that hop itself before this point; an older one, whose dashboard is on a host
 * of its own, does not. Hostnames only, as cookies do. Nothing later is asked,
 * so a page on the provider's side cannot steer it, and only a return to a
 * Switch sign-in callback counts: a proxy with a sign-in of its own in front of
 * the dashboard returns somewhere else, and is left to run.
 */
function registrableDomain(hostname: string): string | null {
  return getDomain(hostname, { allowPrivateDomains: true });
}

function onTheSameDomain(a: string, b: string): boolean {
  const [hostA, hostB] = [new URL(a).hostname, new URL(b).hostname];
  if (hostA === hostB) return true;
  const domain = registrableDomain(hostA);
  return domain !== null && domain === registrableDomain(hostB);
}

export function callbackHostHop(startUrl: string, redirectUrl: string): string | null {
  let start: URL;
  let callback: URL;
  try {
    start = new URL(startUrl);
    const redirectUri = new URL(redirectUrl).searchParams.get('redirect_uri');
    if (redirectUri === null) return null;
    callback = new URL(redirectUri);
  } catch {
    return null;
  }
  if (callback.protocol !== 'https:' && callback.protocol !== 'http:') return null;
  if (
    callback.pathname !== GATEWAY_OIDC_CALLBACK_PATH &&
    callback.pathname !== OIDC_CALLBACK_PATH
  )
    return null;
  if (callback.hostname === start.hostname || !onTheSameDomain(start.origin, callback.origin))
    return null;
  return callback.origin;
}

/** Pull the `switch_auth` value out of the response's Set-Cookie headers. */
export function extractAuthCookie(setCookies: string[]): string | null {
  for (const raw of setCookies) {
    const [pair] = raw.split(';');
    const eq = pair.indexOf('=');
    if (eq === -1) continue;
    if (pair.slice(0, eq).trim() === SWITCH_AUTH_COOKIE) {
      return pair.slice(eq + 1).trim();
    }
  }
  return null;
}

export type SignupError =
  | { kind: 'disabled'; message: string }
  | { kind: 'email_taken'; message: string }
  | { kind: 'invalid'; message: string }
  | { kind: 'rate_limited'; message: string }
  | { kind: 'failed'; message: string };

type TransportError = { kind: 'failed'; message: string };

async function postCredentials(
  server: SwitchServer,
  path: string,
  body: Record<string, string>
): Promise<Result<Response, TransportError>> {
  const identity = await consoleIdentityHeaders(server);
  try {
    return ok(
      await fetch(gatewayUrl(server, path), {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Accept: 'application/json',
          ...CLIENT_HEADERS,
          ...identity,
        },
        body: JSON.stringify(body),
        redirect: 'manual',
        signal: AbortSignal.timeout(30_000),
      })
    );
  } catch (cause) {
    return err({
      kind: 'failed',
      message: describeNetworkFailure(server.url, cause),
    });
  }
}

/** A failing gateway may answer with an HTML error page rather than a
 * sentence; unbounded, that lands in the form as a wall of markup. */
function boundedBody(text: string): string {
  return text.replace(/\s+/g, ' ').trim().slice(0, 200);
}

/**
 * Keep a session the server has just handed over. The server has accepted the
 * sign-in by now, so a failure here is Console's own — the operating system's
 * secure storage refused or is missing — and it is said as much rather than
 * left to look like a sign-in that never finished.
 */
async function saveSession(
  server: SwitchServer,
  jwt: string,
  action: string
): Promise<Result<true, TransportError>> {
  try {
    await setSessionCookie(server.id, jwt);
  } catch (cause) {
    log.error('Switch session could not be saved after the server accepted it', {
      server: server.id,
      action,
      cause: cause instanceof Error ? cause.message : String(cause),
    });
    const detail = cause instanceof Error ? `: ${cause.message}` : '';
    return err({
      kind: 'failed',
      message: `${action} succeeded, but Switch Console could not save the session securely${detail}${detail ? '' : '.'} Check that the operating system keychain is available, then sign in again.`,
    });
  }
  return ok(true);
}

/** Read the `switch_auth` cookie off a successful auth response and persist it. */
async function persistSessionCookie(
  server: SwitchServer,
  response: Response,
  action: string
): Promise<Result<true, TransportError>> {
  const jwt = extractAuthCookie(response.headers.getSetCookie());
  if (!jwt) {
    return err({
      kind: 'failed',
      message: `${action} succeeded but the gateway did not return a session cookie.`,
    });
  }
  return saveSession(server, jwt, action);
}

/**
 * Password login: POST credentials to the gateway, read the `switch_auth`
 * cookie off the response, and persist it encrypted. The gateway is a real
 * HTTP server, so doing this from the main process avoids the renderer's
 * cross-origin cookie restrictions entirely.
 */
export async function passwordLogin(
  server: SwitchServer,
  email: string,
  password: string
): Promise<Result<SwitchUser, LoginError>> {
  const posted = await postCredentials(server, '/auth/login', { email, password });
  if (!posted.success) return err({ kind: 'unreachable', message: posted.error.message });
  const response = posted.data;

  if (response.status === 401) {
    return err({ kind: 'invalid_credentials', message: 'Invalid email or password.' });
  }
  if (response.status === 429) {
    // Password sign-in is paused for this email or network: the server's
    // own sentence says for how long and what still works.
    const refusal = signupRefusal(await response.text().catch(() => ''));
    return err({
      kind: 'paused',
      message: refusal ?? 'Too many sign-in attempts. Wait a few minutes, then try again.',
    });
  }
  if (!response.ok) {
    const detail = await response.text().catch(() => '');
    return err({
      kind: 'failed',
      message: `${server.url} rejected the sign-in with HTTP ${response.status}. That is a problem on the server, not with your credentials.${
        detail ? ` (${boundedBody(detail)})` : ''
      }`,
    });
  }

  const stored = await persistSessionCookie(server, response, 'Login');
  if (!stored.success) return stored;
  const user = (await response.json()) as SwitchUser;
  await keepServerUserIdFrom(server.id, user);
  return ok(user);
}

const validationIssueSchema = z.object({
  loc: z.array(z.union([z.string(), z.number()])),
  msg: z.string(),
});

/**
 * The gateway's refusal as a sentence: its string `detail` as written, or a
 * FastAPI 422 validation array rendered one issue per field. Null when the
 * body carries neither.
 */
function signupRefusal(body: string): string | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(body);
  } catch {
    return null;
  }
  const detail = (parsed as { detail?: unknown } | null)?.detail;
  if (typeof detail === 'string') return detail;
  const issues = z.array(validationIssueSchema).safeParse(detail);
  if (!issues.success || issues.data.length === 0) return null;
  return issues.data
    .map(({ loc, msg }) => {
      const field = String(loc[loc.length - 1] ?? '').replace(/_/g, ' ');
      const stripped = msg.replace(/^Value error, /, '');
      const text = /[.!?]$/.test(stripped) ? stripped : `${stripped}.`;
      return field ? `${field[0].toUpperCase()}${field.slice(1)}: ${text}` : text;
    })
    .join(' ');
}

const SIGNUP_REFUSAL_KIND: Partial<Record<number, SignupError['kind']>> = {
  400: 'invalid',
  403: 'disabled',
  409: 'email_taken',
  422: 'invalid',
  429: 'rate_limited',
};

const signupMachineSchema = z.object({
  status: z.enum(['starting', 'unavailable']),
  reason: z.string().nullable(),
});

/**
 * Self sign-up: create an account and come away signed in, its cookie stored
 * exactly as a password login stores one. The response also says whether the
 * server began warming the new account's cloud machine.
 */
export async function signup(
  server: SwitchServer,
  params: { email: string; password: string; displayName?: string }
): Promise<Result<SignupResult, SignupError>> {
  const posted = await postCredentials(server, '/auth/signup', {
    email: params.email,
    password: params.password,
    ...(params.displayName ? { display_name: params.displayName } : {}),
  });
  if (!posted.success) return posted;
  const response = posted.data;

  if (!response.ok) {
    const body = await response.text().catch(() => '');
    const refusal = signupRefusal(body);
    const kind = SIGNUP_REFUSAL_KIND[response.status];
    if (kind && refusal) return err({ kind, message: refusal });
    return err({
      kind: 'failed',
      message: `${server.url} rejected the sign-up with HTTP ${response.status}.${
        body ? ` (${refusal ?? boundedBody(body)})` : ''
      }`,
    });
  }

  const stored = await persistSessionCookie(server, response, 'Sign-up');
  if (!stored.success) return stored;
  const { machine, ...user } = (await response.json()) as SwitchUser & { machine: unknown };
  await keepServerUserIdFrom(server.id, user);
  const parsedMachine = signupMachineSchema.safeParse(machine);
  if (!parsedMachine.success) {
    log.warn('Switch sign-up response carried no readable machine status', {
      server: server.id,
      error: parsedMachine.error.message,
    });
    return ok({
      user,
      machine: {
        status: 'unavailable',
        reason: 'The server did not say whether your cloud machine is starting.',
      },
    });
  }
  return ok({ user, machine: parsedMachine.data });
}

/**
 * Silent session renewal: exchange a still-valid `switch_auth` cookie for a
 * fresh one via `POST /auth/refresh`, persisting the new cookie with the same
 * encrypted per-server storage login uses. Provider-agnostic — the gateway
 * re-mints from the session, so it renews password and OIDC sessions alike
 * without replaying either login flow.
 *
 * Returns the new JWT, or `null` when renewal did not happen: a network failure
 * (transient — keep using the current token, retry next call) or a rejection
 * (the session is already expired/revoked, so the triggering call will 401 and
 * the caller falls back to interactive sign-in). Best-effort by design: it
 * never throws, so proactive renewal cannot break the call that triggered it.
 */
export async function refreshSession(
  server: SwitchServer,
  currentJwt: string
): Promise<string | null> {
  let response: Response;
  try {
    response = await fetch(gatewayUrl(server, '/auth/refresh'), {
      method: 'POST',
      headers: {
        Accept: 'application/json',
        Cookie: `${SWITCH_AUTH_COOKIE}=${currentJwt}`,
        ...CLIENT_HEADERS,
        ...(await consoleIdentityHeaders(server)),
      },
      redirect: 'manual',
      signal: AbortSignal.timeout(30_000),
    });
  } catch (cause) {
    log.warn('Switch session renewal could not reach the gateway; keeping current token', {
      server: server.id,
      cause: cause instanceof Error ? cause.message : String(cause),
    });
    return null;
  }

  if (!response.ok) {
    log.warn('Switch session renewal was rejected; will fall back to sign-in once expired', {
      server: server.id,
      status: response.status,
    });
    return null;
  }

  const jwt = extractAuthCookie(response.headers.getSetCookie());
  if (!jwt) {
    log.warn('Switch session renewal succeeded but returned no cookie', { server: server.id });
    return null;
  }

  // Signed out (or signed in afresh) while the renewal was in flight: keeping
  // its token would sign this server back in behind the person's back.
  if ((await getSessionCookie(server.id)) !== currentJwt) {
    log.warn('Switch session renewal finished after the session it renewed was replaced; dropped', {
      server: server.id,
    });
    return null;
  }
  await setSessionCookie(server.id, jwt);
  return jwt;
}

/**
 * Silent re-login for a managed server. Switch Console holds that server's
 * admin password, so when its session is missing or expired we can sign in
 * again with no user interaction — a managed server is meant to be always
 * signed in. Persists the fresh cookie (via `passwordLogin`) and returns it for
 * immediate reuse, or `null` when re-login failed (the caller then falls back
 * to the normal sign-in path). No-op for non-managed servers, whose
 * credentials Switch Console does not hold.
 *
 * Reads the stored credentials and never makes them: minted ones would match no
 * running stack, and would then be kept as though they were the stack's.
 *
 * Calls made while one is signing in share it, and once the server refuses the
 * stored password it is not tried again for `SILENT_LOGIN_HOLD_MS`: those calls
 * answer null at once.
 */
export function reauthenticateManagedServer(server: SwitchServer): Promise<string | null> {
  if (!server.managed) return Promise.resolve(null);
  const held = silentLoginHeldUntil.get(server.id);
  if (held !== undefined && Date.now() < held) return Promise.resolve(null);
  // Every call that finds the session gone asks at once; one sign-in answers them all.
  let running = silentLogins.get(server.id);
  if (!running) {
    running = signInWithStoredPassword(server).finally(() => silentLogins.delete(server.id));
    silentLogins.set(server.id, running);
  }
  return running;
}

/**
 * How long a managed server's silent re-login waits after the server refuses
 * the stored password, or pauses its password sign-in. Each refusal is a failed
 * password sign-in, and the server pauses an email's
 * password sign-in after a handful of them: retrying on every call that finds
 * the session gone would lock the account within a minute, the server's only
 * admin included. A stored password that is wrong stays wrong, and a pause
 * lasts minutes, so the next try waits this long and the person can still sign
 * in by hand meanwhile.
 */
export const SILENT_LOGIN_HOLD_MS = 5 * 60_000;

const silentLogins = new Map<string, Promise<string | null>>();
const silentLoginHeldUntil = new Map<string, number>();

async function signInWithStoredPassword(server: SwitchServer): Promise<string | null> {
  const secrets = await readSecrets({ secretsKey: managedServerSecretsKey(server) });
  if (secrets === null) {
    log.warn('Managed Switch server has no stored credentials to sign in with', {
      server: server.id,
    });
    return null;
  }
  const result = await passwordLogin(
    server,
    LOCAL_SERVER_ADMIN_EMAIL,
    secrets.gatewayAdminPassword
  );
  if (!result.success) {
    // Only a refusal counts toward the server's pause; a server that did not
    // answer, or failed for its own reasons, is tried again on the next call.
    const refused = result.error.kind === 'invalid_credentials' || result.error.kind === 'paused';
    if (refused) silentLoginHeldUntil.set(server.id, Date.now() + SILENT_LOGIN_HOLD_MS);
    log.warn('Managed Switch server silent re-login failed', {
      server: server.id,
      error: result.error,
      retryInMs: refused ? SILENT_LOGIN_HOLD_MS : 0,
    });
    return null;
  }
  silentLoginHeldUntil.delete(server.id);
  return getSessionCookie(server.id);
}

/**
 * Where a browser sign-in is done:
 * - `browser`: the system browser, handed back to this computer
 *   (`oidcBrowserLogin`), on a server that can hand one back;
 * - `authKitView`: WorkOS AuthKit's hosted page on the app's own sign-in page,
 *   over the place that page keeps for it, handed back the same way; an
 *   identity provider picked there goes on in the system browser
 *   (`authKitViewLogin`), and `movedToBrowser` is told when it does. On a
 *   server signing in through AuthKit;
 * - `window`: a window of Console's own reading the session cookie the server
 *   sets (`oidcWindowLogin`), on a server predating the hand-back.
 */
export type OidcSignInPlace =
  | 'browser'
  | 'window'
  | { authKitView: SignInViewBounds; movedToBrowser: () => void };

/**
 * OIDC login: the gateway is the OIDC client, so we ride its server-mediated
 * flow, in the place `place` names.
 */
export async function oidcLogin(
  server: SwitchServer,
  provider: string | null,
  place: OidcSignInPlace
): Promise<Result<true, LoginError>> {
  // A sign-in may be someone else's: the id kept for the last one must not
  // ride on this one's events. Queued, not awaited: every read of the ids
  // waits for the writes before it, and the id this sign-in brings back is
  // kept after this. The next status check reads it where a sign-in gives none.
  void forgetServerUserId(server.id).catch((error: unknown) => {
    log.warn('telemetry: could not forget the id the last sign-in was reported under', {
      error: String(error),
    });
  });
  if (place === 'window') return oidcWindowLogin(server, provider);
  if (place !== 'browser') return authKitViewLogin(server, place.authKitView, place.movedToBrowser);
  return oidcBrowserLogin(server, provider === null ? {} : { provider }, systemBrowser);
}

/** The system browser, which the sign-in is left to once opened. */
const systemBrowser: SignInPage = {
  open: (startUrl) => shell.openExternal(startUrl),
  close: () => {},
};

/**
 * WorkOS AuthKit's hosted sign-in on the app's own sign-in page
 * (`authKitViewPage`), handed back to this computer as the browser's is.
 *
 * Someone who picks Google, GitHub, Microsoft or their organization's own
 * sign-in there is sent to the system browser instead, where those providers
 * let them sign in: the page's sign-in is given up and a new one starts,
 * straight to the provider when WorkOS has a name for it, or on AuthKit's page
 * from the address they typed when the page passed it on. The page's own
 * half-done sign-in is not carried over, which WorkOS would refuse.
 */
async function authKitViewLogin(
  server: SwitchServer,
  bounds: SignInViewBounds,
  movedToBrowser: () => void
): Promise<Result<true, LoginError>> {
  const handedOff: { to: BrowserHandOff | null } = { to: null };
  const serverOrigins = [originOf(server.url), originOf(dashboardOrigin(server))].filter(
    (origin): origin is string => origin !== null
  );
  const result = await oidcBrowserLogin(
    server,
    {},
    authKitViewPage(server, serverOrigins, bounds, (handOff) => {
      handedOff.to = handOff;
    })
  );
  const handOff = handedOff.to;
  if (handOff === null) return result;
  movedToBrowser();
  const start: Record<string, string> =
    handOff.provider !== null
      ? { authkit_provider: handOff.provider }
      : handOff.loginHint !== null
        ? { login_hint: handOff.loginHint }
        : {};
  return oidcBrowserLogin(server, start, systemBrowser);
}

/** Where the system browser comes back to, on this computer's loopback address. */
const HANDOFF_PATH = '/switch-sign-in';

/** The browser sign-in under way for each server, so a new attempt or a cancel ends it. */
const browserLogins = new Map<string, () => void>();

/** Gives up the browser sign-in under way for `server`, if there is one. */
export function cancelOidcLogin(serverId: string): void {
  browserLogins.get(serverId)?.();
}

const HTML_ESCAPES: Record<string, string> = {
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;',
};

function escapeHtml(text: string): string {
  return text.replace(/[&<>"']/g, (c) => HTML_ESCAPES[c] ?? c);
}

/** What the browser brought back to the listener: a code to trade, or the
 * server's reason the sign-in did not finish. */
type BrowserAnswer = { code: string } | { error: string };

const NO_LONGER_WAITING =
  'Switch Console is no longer waiting for this sign-in. Go back to Switch Console and sign in again.';

/**
 * Ends on the server the session a browser sign-in brought back after Console
 * stopped waiting for it, which is not kept: otherwise it would stay signed in
 * with no copy anywhere. Never throws; a server that does not answer leaves it
 * to expire.
 */
async function endAbandonedSession(server: SwitchServer, response: Response): Promise<void> {
  const jwt = extractAuthCookie(response.headers.getSetCookie());
  if (!jwt) return;
  const fields = { server: server.id };
  try {
    const ended = await fetch(gatewayUrl(server, '/auth/logout'), {
      method: 'POST',
      headers: {
        Accept: 'application/json',
        Cookie: `${SWITCH_AUTH_COOKIE}=${jwt}`,
        ...CLIENT_HEADERS,
        ...(await consoleIdentityHeaders(server)),
      },
      redirect: 'manual',
      signal: AbortSignal.timeout(10_000),
    });
    if (!ended.ok)
      log.warn('switch-servers: the server would not end a sign-in that came back too late', {
        ...fields,
        status: ended.status,
      });
  } catch (cause) {
    log.warn('switch-servers: could not end a sign-in that came back too late', {
      ...fields,
      error: String(cause),
    });
  }
}

/**
 * OIDC login in the system browser: the person signs in where their accounts
 * already are, rather than in a window of this app with nothing remembered.
 *
 * A listener on 127.0.0.1 takes the browser back. The gateway sends it there
 * with a one-time code instead of a cookie this app could not read, and the
 * code is traded for the session with the verifier only this attempt holds
 * (its SHA-256 went out as the challenge), so a code seen by anything else on
 * the way is no use to it. A sign-in that does not finish comes back with the
 * server's reason instead, which ends the wait and is said in plain words.
 *
 * Cancelled, replaced by a new attempt or waited on too long, the listener
 * stays a while to tell a browser that comes back after all to start again
 * from the app; it trades no code then. One that lands while a code is being
 * traded keeps nothing of the session that comes back, and ends it on the
 * server; once that session is being saved, the sign-in finishes instead.
 */
async function oidcBrowserLogin(
  server: SwitchServer,
  start: Record<string, string>,
  signInPage: SignInPage
): Promise<Result<true, LoginError>> {
  cancelOidcLogin(server.id);
  const state = randomBytes(24).toString('base64url');
  const verifier = randomBytes(32).toString('base64url');
  const challenge = createHash('sha256').update(verifier).digest('base64url');
  const callbackOrigin = await browserCallbackHost(server);
  const startOrigin = callbackOrigin ?? dashboardOrigin(server);

  const result = await new Promise<Result<true, LoginError>>((resolve) => {
    let settled = false;
    let answered = false;
    // The browser's code has been traded and its session is being kept: from
    // here a cancel or the timeout is too late, and the sign-in finishes.
    let keeping = false;
    // Said to a browser that comes back once Console has stopped waiting.
    let gaveUp: string | null = null;
    let port = 0;
    const page = (status: number, text: string, res: ServerResponse, returnUrl: string | null) => {
      res.writeHead(status, {
        'Content-Type': 'text/html; charset=utf-8',
        'Cache-Control': 'no-store',
        'Referrer-Policy': 'no-referrer',
        'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'",
      });
      // The scheme link is what reliably puts the person back in the app: the
      // OS brings its handler forward, where the app asking for focus may only
      // flash in the taskbar.
      const back = returnUrl
        ? `<meta http-equiv="refresh" content="0;url=${returnUrl}"><p><a href="${returnUrl}" style="display:inline-block;margin-top:1rem;padding:.6rem 1.2rem;border-radius:.5rem;background:#111;color:#fff;text-decoration:none">Open Switch Console</a></p>`
        : '';
      res.end(
        `<!doctype html><meta charset="utf-8"><title>Switch</title><body style="font-family:system-ui;padding:3rem;text-align:center"><p>${escapeHtml(text)}</p>${back}</body>`
      );
    };
    const answerIn = (method: string | undefined, url: URL): BrowserAnswer | null => {
      if (
        method !== 'GET' ||
        url.pathname !== HANDOFF_PATH ||
        url.searchParams.get('state') !== state
      )
        return null;
      const code = url.searchParams.get('code');
      if (code && code.length <= 4096) return { code };
      const error = url.searchParams.get('error');
      if (error !== null && SIGN_IN_ERROR_CODE.test(error)) return { error };
      return null;
    };
    const listener = createServer((req, res) => {
      let url: URL;
      try {
        url = new URL(req.url ?? '/', `http://127.0.0.1:${port}`);
      } catch {
        page(400, 'Invalid sign-in response.', res, null);
        return;
      }
      const answer = answerIn(req.method, url);
      if (answer === null) {
        page(
          400,
          'This sign-in was not started by this Switch Console. Start it again from the app.',
          res,
          null
        );
        return;
      }
      if (gaveUp !== null) {
        page(410, gaveUp, res, appReturnUrl());
        return;
      }
      if (answered) {
        page(
          409,
          'This sign-in has already come back to Switch Console. Go back to the app.',
          res,
          appReturnUrl()
        );
        return;
      }
      answered = true;
      if ('error' in answer) {
        const message = signInErrorMessage(answer.error);
        page(400, `${message} Go back to Switch Console to try again.`, res, appReturnUrl());
        bringToFront();
        finish(err({ kind: answer.error === 'cancelled' ? 'cancelled' : 'failed', message }));
        return;
      }
      void exchange(answer.code).then((result) => {
        if (settled) {
          page(410, gaveUp ?? NO_LONGER_WAITING, res, appReturnUrl());
          return;
        }
        page(
          result.success ? 200 : 400,
          result.success
            ? 'Signed in. You can close this tab.'
            : 'Sign-in could not be completed. Go back to Switch Console and try again.',
          res,
          appReturnUrl()
        );
        bringToFront();
        finish(result);
      });
    });

    const exchange = async (code: string): Promise<Result<true, LoginError>> => {
      const posted = await postCredentials(server, '/auth/oidc/exchange', { code, verifier });
      if (!posted.success) return posted;
      if (!posted.data.ok)
        return err({
          kind: 'failed',
          message: `${server.url} refused the sign-in with HTTP ${posted.data.status}. Try again.`,
        });
      if (settled) {
        await endAbandonedSession(server, posted.data);
        return err({ kind: 'cancelled', message: 'Sign-in was cancelled.' });
      }
      keeping = true;
      const stored = await persistSessionCookie(server, posted.data, 'Sign-in');
      if (stored.success)
        await keepServerUserIdFrom(server.id, await posted.data.json().catch(() => null));
      return stored;
    };

    const settle = (result: Result<true, LoginError>): boolean => {
      if (settled) return false;
      settled = true;
      clearTimeout(timer);
      signInPage.close();
      // A new attempt may have taken the server's place while this one kept its session.
      if (browserLogins.get(server.id) === cancel) browserLogins.delete(server.id);
      resolve(result);
      return true;
    };
    const finish = (result: Result<true, LoginError>) => {
      if (settle(result)) listener.close();
    };
    /** Stop waiting, and tell a browser that comes back after all `notice`. */
    const giveUp = (result: Result<true, LoginError>, notice: string) => {
      if (keeping || !settle(result)) return;
      gaveUp = notice;
      setTimeout(() => listener.close(), OIDC_BROWSER_LINGER_MS).unref();
    };
    const timer = setTimeout(
      () =>
        giveUp(
          err({
            kind: 'failed',
            message: 'Switch Console stopped waiting for the browser after an hour. Try again.',
          }),
          'Switch Console stopped waiting for this sign-in after an hour. Go back to Switch Console and sign in again.'
        ),
      OIDC_BROWSER_LOGIN_TIMEOUT_MS
    );
    const cancel = () =>
      giveUp(err({ kind: 'cancelled', message: 'Sign-in was cancelled.' }), NO_LONGER_WAITING);
    browserLogins.set(server.id, cancel);

    listener.on('error', (cause) =>
      finish(err({ kind: 'failed', message: `Could not wait for the browser: ${cause.message}` }))
    );
    listener.listen(0, '127.0.0.1', () => {
      // Cancelled before the listener was up: nothing to open, and no window to leave behind.
      if (settled) return;
      const address = listener.address();
      port = typeof address === 'object' && address ? address.port : 0;
      const handoffUrl = `http://127.0.0.1:${port}${HANDOFF_PATH}`;
      const query = new URLSearchParams({ ...start, return_to: handoffUrl, state, challenge });
      // Started where the server's web pages are, for the reason
      // `webGatewayUrl` gives; the code is traded on the server's own address.
      signInPage
        .open(`${startOrigin}/gateway/auth/oidc/login?${query}`, handoffUrl, cancel)
        .catch((cause: unknown) =>
          finish(
            err({
              kind: 'failed',
              message: `Could not open ${signInPage === systemBrowser ? 'your browser' : 'the sign-in page'}: ${cause instanceof Error ? cause.message : String(cause)}`,
            })
          )
        );
    });
  });

  if (result.success && callbackOrigin !== null) await keepCallbackHost(server, callbackOrigin);
  return result;
}

/**
 * The host an older server's identity provider returns a browser sign-in to,
 * when Console has no dashboard address for it and that host is another; null
 * otherwise. The system browser cannot be watched the way the sign-in window is
 * (see {@link callbackHostHop}), so the server's first answer to a sign-in is
 * read here instead. A current server makes that hop itself, and its answer
 * names no identity provider.
 */
async function browserCallbackHost(server: SwitchServer): Promise<string | null> {
  if (server.dashboardUrl !== null) return null;
  const startUrl = gatewayUrl(server, '/auth/oidc/login');
  let location: string | null;
  try {
    const response = await fetch(startUrl, {
      headers: { ...CLIENT_HEADERS },
      redirect: 'manual',
      signal: AbortSignal.timeout(10_000),
    });
    location = response.headers.get('location');
  } catch (cause) {
    log.warn('switch-servers: could not ask where the server’s sign-in returns to', {
      server: server.id,
      error: String(cause),
    });
    return null;
  }
  return location === null ? null : callbackHostHop(startUrl, new URL(location, startUrl).href);
}

/** The origin of `url`, or null for one that cannot be read. */
function originOf(url: string): string | null {
  try {
    return new URL(url).origin;
  } catch {
    return null;
  }
}

function isServerCookie(
  cookie: { domain?: string; hostOnly?: boolean },
  serverUrl: string
): boolean {
  if (!cookie.domain) return true;
  const host = new URL(serverUrl).hostname.toLowerCase();
  const domain = cookie.domain.toLowerCase().replace(/^\./, '');
  if (!domain) return false;
  return cookie.hostOnly ? host === domain : host === domain || host.endsWith(`.${domain}`);
}

/** Keep the host a sign-in was followed to as the server's dashboard address.
 * Signed in either way, so a failure to record it is only noted. */
async function keepCallbackHost(server: SwitchServer, callbackOrigin: string): Promise<void> {
  await keepSeparateDashboard(server, callbackOrigin).catch((error: unknown) => {
    log.warn('switch-servers: could not keep the host the sign-in returned to', {
      server: server.id,
      callbackOrigin,
      error: String(error),
    });
  });
}

async function oidcWindowLogin(
  server: SwitchServer,
  provider: string | null
): Promise<Result<true, LoginError>> {
  // A per-attempt partition keeps one server's IdP cookies from leaking into
  // another's and starts every login from a clean slate.
  const partition = `switch-oidc:${server.id}:${randomUUID()}`;
  const ses = electronSession.fromPartition(partition, { cache: false });

  const win = new BrowserWindow({
    width: 520,
    height: 720,
    title: `Sign in to ${server.name}`,
    autoHideMenuBar: true,
    webPreferences: {
      partition,
      nodeIntegration: false,
      contextIsolation: true,
      devTools: DEVTOOLS_ENABLED,
    },
  });
  registerServerPageLinkHandlers(win.webContents);

  const login =
    provider === null
      ? '/auth/oidc/login'
      : `/auth/oidc/login?${new URLSearchParams({ provider })}`;
  const startUrl = webGatewayUrl(server, login);
  // Set when the window follows the server to the host its identity provider
  // returns to; see `callbackHostHop`.
  let callbackOrigin: string | null = null;
  // The window's requests to the server say they are Console's, as every
  // other request this app makes to it does; requests to the identity
  // provider are left exactly as the browser makes them.
  const serverOrigins = new Set([originOf(gatewayUrl(server, '/')), originOf(startUrl)]);
  ses.webRequest.onBeforeSendHeaders((details, callback) => {
    const origin = originOf(details.url);
    const toServer = origin !== null && (serverOrigins.has(origin) || origin === callbackOrigin);
    callback({
      requestHeaders: toServer
        ? { ...details.requestHeaders, ...CLIENT_HEADERS }
        : details.requestHeaders,
    });
  });

  const result = await new Promise<Result<true, LoginError>>((resolve) => {
    let settled = false;
    const finish = (result: Result<true, LoginError>) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (!win.isDestroyed()) win.destroy();
      resolve(result);
    };

    const timer = setTimeout(() => {
      finish(err({ kind: 'failed', message: 'OIDC sign-in timed out.' }));
    }, OIDC_LOGIN_TIMEOUT_MS);

    // Run from navigation events nobody awaits, so it settles the sign-in
    // itself, failure included, rather than leaving the window to time out.
    const tryCapture = async () => {
      if (settled) return;
      const url = callbackOrigin ?? startUrl;
      let jwt: string | undefined;
      try {
        const cookies = await ses.cookies.get({ url, name: SWITCH_AUTH_COOKIE });
        jwt = cookies.find((cookie) => isServerCookie(cookie, url))?.value;
      } catch (cause) {
        finish(
          err({
            kind: 'failed',
            message: `Could not read the session from the sign-in window: ${cause instanceof Error ? cause.message : String(cause)}`,
          })
        );
        return;
      }
      if (!jwt || settled) return;
      finish(await saveSession(server, jwt, 'Sign-in'));
    };

    // The cookie is set right before the gateway's final redirect to the SPA,
    // so check after each navigation rather than guessing a landing URL.
    win.webContents.on('did-navigate', () => void tryCapture());
    win.webContents.on('did-redirect-navigation', () => void tryCapture());
    win.webContents.on('did-frame-finish-load', () => void tryCapture());

    let leftStartHost = false;
    win.webContents.on('will-redirect', (details) => {
      if (leftStartHost || !details.isMainFrame) return;
      if (new URL(details.url).hostname === new URL(startUrl).hostname) return;
      leftStartHost = true;
      const hop = callbackHostHop(startUrl, details.url);
      if (hop === null) return;
      details.preventDefault();
      callbackOrigin = hop;
      void win.loadURL(`${hop}/gateway${login}`).catch((cause) => {
        finish(err({ kind: 'failed', message: `Could not open sign-in page: ${cause.message}` }));
      });
    });

    win.on('closed', () => {
      if (!settled) {
        settled = true;
        clearTimeout(timer);
        resolve(err({ kind: 'cancelled', message: 'Sign-in window was closed.' }));
      }
    });

    void win.loadURL(startUrl).catch((cause) => {
      // Cancelled by the hop above, which has loaded the sign-in elsewhere.
      if (callbackOrigin !== null) return;
      finish(err({ kind: 'failed', message: `Could not open sign-in page: ${cause.message}` }));
    });
  });

  // Where the server's sign-in returns is where an older server keeps its dashboard.
  if (result.success && callbackOrigin !== null) await keepCallbackHost(server, callbackOrigin);
  return result;
}
