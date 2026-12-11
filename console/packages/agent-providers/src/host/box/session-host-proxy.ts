/**
 * Split boxes only: Node's own `fetch` for the session hosts the launcher
 * starts in the agents container.
 *
 * A box has no DNS and leaves only through its egress proxy. Node's `fetch`
 * ignores `HTTPS_PROXY` unless `NODE_USE_ENV_PROXY` is set when the process
 * starts. A session host makes such calls itself (a vendor CLI's download, a
 * vendor's MCP server), so without it they fail with a bare "fetch failed".
 *
 * The launcher adds the setting to the environment it starts a host's
 * supervisor with, which passes it to the watcher and on to each session
 * host. The session host takes it out of its own environment at start (Node
 * has read it by then), so nothing a session host starts inherits it. The
 * marker says the launcher added it: a setting the box was given itself is
 * left alone, by the launcher and by the session host.
 */
const NODE_ENV_PROXY = 'NODE_USE_ENV_PROXY';
export const SESSION_HOST_PROXY_MARKER = 'SWITCH_SESSION_HOST_ENV_PROXY';

/** What the launcher adds for a host's supervisor: the setting and its marker, only with a proxy set and no setting given. */
export function sessionHostProxyEnv(env: NodeJS.ProcessEnv): Record<string, string> {
  if (env[NODE_ENV_PROXY] !== undefined) return {};
  if (!env.HTTPS_PROXY && !env.https_proxy) return {};
  return { [NODE_ENV_PROXY]: '1', [SESSION_HOST_PROXY_MARKER]: '1' };
}

/** A session host's first step: the setting and marker out of its environment, if the launcher added them. */
export function takeSessionHostProxyEnv(env: NodeJS.ProcessEnv): void {
  if (env[SESSION_HOST_PROXY_MARKER] !== '1') return;
  delete env[SESSION_HOST_PROXY_MARKER];
  delete env[NODE_ENV_PROXY];
}
