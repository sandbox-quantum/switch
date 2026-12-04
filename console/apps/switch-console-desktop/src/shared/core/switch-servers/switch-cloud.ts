import { sameApiEndpoint, type SwitchServer, urlHost } from './switch-servers';

/** The name a Switch Cloud connection is registered under. */
export const SWITCH_CLOUD_NAME = 'Switch Cloud';

/**
 * The name a server row is shown under, given where this build or run says
 * Switch Cloud is (`cloudUrl`, null when it names none or cannot say).
 *
 * The Cloud row is registered under {@link SWITCH_CLOUD_NAME}, but which
 * server is the Cloud is decided by address when it is drawn. Once the Cloud
 * is somewhere else — a newer build, a launch without `SWITCH_CLOUD_URL` —
 * the old row is an ordinary server, and calling it "Switch Cloud" would
 * claim otherwise and sit beside the new row that adding the Cloud again
 * makes. It is shown with its own address instead. Nothing is renamed: the
 * stored name comes back if the Cloud does, and a build that names no Cloud
 * has nothing to tell the row apart from, so the name stands.
 */
export function shownServerName(
  server: Pick<SwitchServer, 'name' | 'url' | 'managed'>,
  cloudUrl: string | null
): string {
  if (server.managed || cloudUrl === null || server.name !== SWITCH_CLOUD_NAME) return server.name;
  if (sameApiEndpoint(cloudUrl, server.url)) return server.name;
  return `${SWITCH_CLOUD_NAME} (${urlHost(server.url)})`;
}

/**
 * Where Switch Cloud is, as far as this build or run has been told.
 *
 * One URL, not the gateway/API pair an arbitrary server is registered with: a
 * hosted deployment serves the management API under `/gateway` and the agent
 * API at the root of the same origin, so both are that origin.
 */
export type SwitchCloudEndpoint = {
  url: string;
};

/**
 * The server an invite link points at: one this install can already sign in
 * to, and how it was reached — or one it has never heard of, named by the web
 * address the link carries and nothing more.
 */
export type InviteServer =
  | { kind: 'known'; server: SwitchServer; via: 'external' | 'cloud' }
  | { kind: 'unknown'; origin: string };
