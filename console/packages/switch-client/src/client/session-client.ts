import {
  type AuthConfig,
  authConfigSchema,
  type SessionState,
  sessionStateSchema,
} from '../contracts/session';
import type { ChatsClientDeps } from './chats-client';

/** What the session client needs: how to call the gateway as the browser or app signs in. */
export type SessionClientDeps = Pick<ChatsClientDeps, 'call'> & {
  /** Whether a failure means nobody is signed in. */
  isUnauthorized: (error: unknown) => boolean;
};

/**
 * Signing in and out, and who is signed in. A signed-out caller is answered
 * with null by `session`, not an error, so an app can show its sign-in page.
 */
export class SessionClient {
  constructor(private readonly deps: SessionClientDeps) {}

  async authConfig(): Promise<AuthConfig> {
    return authConfigSchema.parse(await (await this.deps.call('/auth/config', {})).json());
  }

  /** Who is signed in and where; null when nobody is. */
  async session(): Promise<SessionState | null> {
    let response: Response;
    try {
      response = await this.deps.call('/auth/session', {});
    } catch (error) {
      if (this.deps.isUnauthorized(error)) return null;
      throw error;
    }
    return sessionStateSchema.parse(await response.json());
  }

  /** Signs in with an email and password, where the server allows it, and answers the new session. */
  async signIn(email: string, password: string): Promise<SessionState> {
    await this.deps.call('/auth/login', { method: 'POST', body: { email, password } });
    const state = await this.session();
    if (state === null)
      throw new Error('Switch accepted the sign-in, but the session it made is not readable.');
    return state;
  }

  /**
   * Trades the one-time code a single sign-on handed back to this page
   * (`startSsoHandoff`) for a session, with the verifier kept when it began,
   * and answers the new session. The cookie is set on the address the page
   * calls the gateway through, so an app on its own address gets its own.
   */
  async exchangeSsoCode(code: string, verifier: string): Promise<SessionState> {
    await this.deps.call('/auth/oidc/exchange', { method: 'POST', body: { code, verifier } });
    const state = await this.session();
    if (state === null)
      throw new Error('Switch accepted the sign-in, but the session it made is not readable.');
    return state;
  }

  async signOut(): Promise<void> {
    await this.deps.call('/auth/logout', { method: 'POST' });
  }

  /** Makes `workspaceId` this session's workspace, for a person in several. */
  async selectWorkspace(workspaceId: string): Promise<SessionState> {
    await this.deps.call(`/tenants/${encodeURIComponent(workspaceId)}/switch`, { method: 'POST' });
    const state = await this.session();
    if (state === null) throw new Error('The session ended while choosing a workspace.');
    return state;
  }
}

/**
 * The gateway path that starts single sign-on, to open in the browser (with
 * the gateway's base before it); `next` is where to come back to: a page of
 * the dashboard, or the whole address of a client app the server is
 * configured to send sign-ins back to (`AuthConfig.clientAppUrls`,
 * `ssoReturnsTo`).
 */
export function oidcLoginPath(provider: string | null, next: string | null): string {
  const params = new URLSearchParams();
  if (provider) params.set('provider', provider);
  if (next) params.set('next', next);
  const query = params.toString();
  return query ? `/auth/oidc/login?${query}` : '/auth/oidc/login';
}

/**
 * Whether single sign-on started from `href` comes back to it: the server
 * sends sign-ins back only to the client apps it is configured with, and to
 * the dashboard otherwise.
 */
export function ssoReturnsTo(config: AuthConfig, href: string): boolean {
  let here: URL;
  try {
    here = new URL(href);
  } catch {
    return false;
  }
  return config.clientAppUrls.some((base) => {
    const app = new URL(base);
    return app.origin === here.origin && here.pathname.startsWith(app.pathname);
  });
}

/** A single sign-on started from a page, kept until the browser comes back to it. */
export type SsoHandoff = { state: string; verifier: string };

function base64Url(bytes: Uint8Array): string {
  let text = '';
  for (const byte of bytes) text += String.fromCharCode(byte);
  return btoa(text).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

/**
 * Starts a single sign-on that comes back to the page at `here` with a
 * one-time code rather than a cookie: the gateway path to open (with the
 * gateway's base before it), and what to keep (in session storage) until it
 * does. The code is good only with the verifier, which never leaves the
 * page; trade it with `SessionClient.exchangeSsoCode`. The server hands back
 * only to a page of an installed app (`ssoReturnsTo`).
 */
export async function startSsoHandoff(
  provider: string | null,
  here: string
): Promise<{ path: string; handoff: SsoHandoff }> {
  const page = new URL(here);
  const verifier = base64Url(crypto.getRandomValues(new Uint8Array(32)));
  const state = base64Url(crypto.getRandomValues(new Uint8Array(24)));
  const digest = new Uint8Array(
    await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier))
  );
  const params = new URLSearchParams();
  if (provider) params.set('provider', provider);
  params.set('return_to', `${page.origin}${page.pathname}`);
  params.set('state', state);
  params.set('challenge', base64Url(digest));
  return { path: `/auth/oidc/login?${params.toString()}`, handoff: { state, verifier } };
}

/**
 * What a single sign-on brought back to the page at `href`: its code, or why
 * it did not finish, with the state it was started with; null when the
 * address carries neither.
 */
export function ssoReturn(
  href: string
): { state: string; code: string } | { state: string; error: string } | null {
  const params = new URL(href).searchParams;
  const state = params.get('state');
  if (!state) return null;
  const code = params.get('code');
  if (code) return { state, code };
  const error = params.get('error');
  return error ? { state, error } : null;
}
