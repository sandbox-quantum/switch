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
