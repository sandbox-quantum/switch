/**
 * GitHub Enterprise Cloud with data residency (GHE.com) for Copilot CLI. A
 * Copilot token made in a tenant `<name>.ghe.com` signs in only there:
 * Copilot CLI 1.0.124 reads the tenant from COPILOT_GH_HOST (else GH_HOST),
 * and then calls the tenant's own API and Copilot hosts
 * (`api.<tenant>` and `copilot-api.<tenant>`, from its binary) in place of
 * github.com's. A login given for a tenant names it beside the token.
 */

/** A GHE.com tenant's host: one DNS label under `ghe.com`. */
const GHE_HOST = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.ghe\.com$/;

/**
 * The GHE.com tenant host `value` names, as Copilot takes one (its URL, its
 * bare host or its slug: `https://octocorp.ghe.com`, `octocorp.ghe.com` or
 * `octocorp`), or null for anything else, github.com included.
 */
export function gheHost(value: string): string | null {
  const bare = value
    .trim()
    .toLowerCase()
    .replace(/^https:\/\//, '')
    .replace(/\/+$/, '');
  const host = bare.includes('.') ? bare : `${bare}.ghe.com`;
  return GHE_HOST.test(host) ? host : null;
}

/** A Copilot token login: the token, and the GHE.com tenant it is for, or null for github.com. */
export type CopilotLogin = { token: string; host: string | null };

/**
 * The credential of a Copilot login given for `host`: the token alone for
 * github.com, as before, and `{"token", "host"}` as JSON for a GHE.com tenant.
 */
export function copilotLoginCredential(token: string, host: string | null): string {
  return host === null ? token : JSON.stringify({ token, host });
}

/**
 * Reads a Copilot login's credential (`copilotLoginCredential`). A token is
 * never JSON, so a credential that is JSON is a tenant's login, and one
 * that names no valid GHE.com tenant is refused.
 */
export function parseCopilotLogin(credential: string): CopilotLogin {
  if (!credential.trimStart().startsWith('{')) return { token: credential, host: null };
  let parsed: unknown;
  try {
    parsed = JSON.parse(credential);
  } catch {
    throw new Error('This Copilot login is not a token, nor a token with its GHE.com host.');
  }
  const { token, host } = (parsed ?? {}) as { token?: unknown; host?: unknown };
  if (typeof token !== 'string' || !token.trim())
    throw new Error('This Copilot login names a GHE.com host but no token.');
  const tenant = typeof host === 'string' ? gheHost(host) : null;
  if (tenant === null || tenant !== host)
    throw new Error(
      `A Copilot login's host must be a GHE.com tenant, such as octocorp.ghe.com; ${JSON.stringify(host)} is not.`
    );
  return { token, host: tenant };
}

/**
 * The hosts Copilot CLI calls for a GHE.com tenant's login, where a Switch
 * Cloud box's agents must be let through to: the tenant's API (its user and
 * Copilot token endpoints) and its Copilot API. Nothing else of the tenant.
 */
export function gheEgressHosts(host: string): string[] {
  return [`api.${host}`, `copilot-api.${host}`];
}
