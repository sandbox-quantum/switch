/**
 * Whether a Switch server takes this Console's agent controller, asked before
 * agent migration heals a machine. A server that does not speak the
 * controller's protocol refuses every call it makes, enrollment first, with
 * HTTP 426; so the probe is an empty enrollment carrying the protocol header,
 * which any server that does speak it answers 422 (the body is not an
 * enrollment).
 *
 * The answer only changes when the server or this Console is upgraded, and
 * every probe is a refused request in the server's log, so a "yes" is kept per
 * server address and protocol for `COMPATIBLE_FOR_MS`. A "no" is never kept:
 * the next heal asks again, on agent migration's own back-off, so a server
 * upgraded meanwhile is seen.
 */

export const COMPATIBLE_FOR_MS = 6 * 60 * 60_000;

export type ProbeServer = { url: string; name: string };

export type ControllerProtocolProbeDeps = {
  fetch: typeof fetch;
  now: () => number;
  protocol: () => Promise<string>;
  server: (serverId: string) => Promise<ProbeServer | null>;
};

/** Returns why the server cannot take this Console's controller, or null when it can. */
export function createControllerRefusalProbe(
  deps: ControllerProtocolProbeDeps
): (serverId: string) => Promise<string | null> {
  const compatibleAt = new Map<string, number>();
  return async (serverId) => {
    const server = await deps.server(serverId);
    if (!server) throw new Error('Console no longer knows this Switch server.');
    const protocol = await deps.protocol();
    const key = `${serverId}\n${server.url}\n${protocol}`;
    const at = compatibleAt.get(key);
    if (at !== undefined && deps.now() - at < COMPATIBLE_FOR_MS) return null;
    const response = await deps.fetch(`${server.url}/v1/management/controllers/enroll`, {
      method: 'POST',
      headers: { 'content-type': 'application/json', 'Switch-Controller-Protocol': protocol },
      body: '{}',
      signal: AbortSignal.timeout(15_000),
    });
    if (response.status !== 426) {
      compatibleAt.set(key, deps.now());
      return null;
    }
    compatibleAt.delete(key);
    const accepts = response.headers.get('switch-controller-protocol-accepts');
    return `${server.name} accepts agent controller protocol ${accepts ?? 'older than this Console’s'}, but this Console’s controller speaks ${protocol}. Upgrade the server to move agents onto it.`;
  };
}
