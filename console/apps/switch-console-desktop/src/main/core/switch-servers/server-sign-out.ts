import { shell } from 'electron';
import { z } from 'zod';
import {
  managedServerHostBlocked,
  managedServerStoppedPhase,
} from '@main/core/managed-switch-server/managed-server-status';
import { log } from '@main/lib/logger';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
import { CLIENT_HEADERS } from './client-header';
import { consoleIdentityHeaders } from './console-identity';
import { getSessionCookie } from './servers-store';

const SIGN_OUT_TIMEOUT_MS = 5_000;

const signOutAnswerSchema = z.object({ end_session_url: z.string().nullish() });

/**
 * Signs this Console's session out on the server, with the session cookie it
 * holds, before that copy is forgotten. Sent directly rather than through the
 * gateway client, which would renew a session near its expiry, or sign a
 * managed server in again, on the way to ending it.
 *
 * A session that stood on the identity provider's own (WorkOS AuthKit) comes
 * back with where to end that one too: the browser Console signed in through
 * keeps it, and would otherwise sign the next sign-in straight back in to the
 * same account without asking. It is opened in that browser, as the web
 * dashboard's sign-out sends itself there. A server leaves it out while the
 * browser is still signed in to it on the web.
 *
 * Never throws: signing out of this Console cannot wait on a server that does
 * not answer. A server that is down, or refuses, is logged and the local copy
 * still goes.
 */
export async function signOutOnServer(server: SwitchServer): Promise<void> {
  const fields = { serverId: server.id };
  let cookie: string | null;
  try {
    cookie = await getSessionCookie(server.id);
  } catch (error) {
    log.warn('Could not read the session to sign out of on the server; forgetting it here only', {
      ...fields,
      error: String(error),
    });
    return;
  }
  if (!cookie) return;
  if (managedServerHostBlocked(server) || managedServerStoppedPhase(server)) {
    log.warn('The server is not reachable, so its session is forgotten here only', fields);
    return;
  }
  try {
    const response = await fetch(`${server.url}/gateway/auth/logout`, {
      method: 'POST',
      headers: {
        Accept: 'application/json',
        Cookie: `switch_auth=${cookie}`,
        ...CLIENT_HEADERS,
        ...(await consoleIdentityHeaders(server)),
      },
      redirect: 'manual',
      signal: AbortSignal.timeout(SIGN_OUT_TIMEOUT_MS),
    });
    if (!response.ok) {
      log.warn('The server refused to sign the session out; forgetting it here only', {
        ...fields,
        status: response.status,
      });
      return;
    }
    await endIdentityProviderSession(server, await response.json().catch(() => null));
  } catch (error) {
    log.warn('Could not reach the server to sign the session out; forgetting it here only', {
      ...fields,
      error: error instanceof Error ? error.message : String(error),
    });
  }
}

async function endIdentityProviderSession(server: SwitchServer, answer: unknown): Promise<void> {
  const fields = { serverId: server.id };
  const parsed = signOutAnswerSchema.safeParse(answer);
  if (!parsed.success) {
    log.warn('The server signed the session out but its answer could not be read', {
      ...fields,
      error: parsed.error.message,
    });
    return;
  }
  const url = parsed.data.end_session_url;
  if (!url) return;
  let protocol: string;
  try {
    protocol = new URL(url).protocol;
  } catch {
    protocol = '';
  }
  if (protocol !== 'https:' && protocol !== 'http:') {
    log.warn('The server named somewhere other than a web page to end its sign-in at', fields);
    return;
  }
  try {
    await shell.openExternal(url);
  } catch (error) {
    log.warn(
      'Could not open the browser to end the identity provider’s session; the next browser sign-in may not ask for a password',
      { ...fields, error: error instanceof Error ? error.message : String(error) }
    );
  }
}
