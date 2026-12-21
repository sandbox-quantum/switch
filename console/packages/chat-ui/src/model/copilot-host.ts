/**
 * A Copilot token for GitHub Enterprise Cloud with data residency (GHE.com)
 * signs in only to its tenant, `<name>.ghe.com`, which the login names beside
 * the token. As agent-providers' `copilot/ghe-host.ts`, which reads it.
 */

/** A GHE.com tenant's host: one DNS label under `ghe.com`. */
const GHE_HOST = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.ghe\.com$/;

/**
 * The tenant host `value` names (its URL, its host or its slug), or null for
 * anything else; `''` for a field left empty, which is github.com.
 */
export function copilotHostOf(value: string): string | null {
  const bare = value
    .trim()
    .toLowerCase()
    .replace(/^https:\/\//, '')
    .replace(/\/+$/, '');
  if (bare === '') return '';
  const host = bare.includes('.') ? bare : `${bare}.ghe.com`;
  return GHE_HOST.test(host) ? host : null;
}

/** The credential a Copilot token login is given as: the token alone, or with its tenant as JSON. */
export function copilotLoginCredential(token: string, host: string): string {
  return host === '' ? token : JSON.stringify({ token, host });
}
