import type { ProviderReadiness } from '../readiness';
import { gheHost } from './ghe-host';

/** The header GitHub names an expiring token's expiry in, on every answer to it. */
const EXPIRY_HEADER = 'github-authentication-token-expiration';

const EXPIRY_CHECK_TIMEOUT_MS = 10_000;

/**
 * The GitHub host whose `api.<host>` answers for a Copilot token:
 * `github.com` or a GHE.com tenant (`<tenant>.ghe.com`), or null for any
 * other host.
 */
function githubApiHost(value: string): string | null {
  const bare = value
    .trim()
    .toLowerCase()
    .replace(/^https:\/\//, '')
    .replace(/\/+$/, '');
  if (bare === 'github.com') return bare;
  return bare.includes('.') ? gheHost(bare) : null;
}

/**
 * When a GitHub token stops working by itself, as GitHub says in its answer
 * to it (`github-authentication-token-expiration`, `2026-12-31 00:00:00 UTC`):
 * a fine-grained token's chosen expiry. Asks for the token's rate limit,
 * which costs nothing and counts against nothing, on the API of `host`
 * (github.com, or a GHE.com tenant's). Null for a token that does not
 * expire, and where GitHub could not be asked: nothing is known then.
 */
export async function githubTokenExpiry(
  token: string,
  host = 'github.com',
  fetchImpl: typeof fetch = fetch
): Promise<Date | null> {
  const target = githubApiHost(host);
  if (!target) return null;
  try {
    const answer = await fetchImpl(`https://api.${target}/rate_limit`, {
      headers: {
        authorization: `Bearer ${token}`,
        accept: 'application/vnd.github+json',
        'user-agent': 'switch-agent-controller',
      },
      signal: AbortSignal.timeout(EXPIRY_CHECK_TIMEOUT_MS),
    });
    await answer.body?.cancel();
    const said = answer.ok ? answer.headers.get(EXPIRY_HEADER) : null;
    const parts = said
      ? /^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2}) (UTC|[+-]\d{4})$/.exec(said.trim())
      : null;
    if (!parts) return null;
    const [, date, month, day, hour, minute, second, zone] = parts;
    const offset = zone === 'UTC' ? 'Z' : `${zone!.slice(0, 3)}:${zone!.slice(3)}`;
    const at = new Date(`${date}-${month}-${day}T${hour}:${minute}:${second}${offset}`);
    return Number.isNaN(at.getTime()) ? null : at;
  } catch {
    // Never the error: it could carry what was sent.
    return null;
  }
}

/**
 * `verdict` with the expiry of the GitHub token Copilot was given in `env`
 * (`COPILOT_GITHUB_TOKEN`), where it signed in with it and GitHub names one.
 */
export async function withGitHubTokenExpiry(
  verdict: ProviderReadiness,
  env: Record<string, string>,
  fetchImpl: typeof fetch = fetch
): Promise<ProviderReadiness> {
  const token = env.COPILOT_GITHUB_TOKEN?.trim();
  if (verdict.status !== 'authenticated' || !token) return verdict;
  const host = env.COPILOT_GH_HOST?.trim() || env.GH_HOST?.trim() || 'github.com';
  const expiry = await githubTokenExpiry(token, host, fetchImpl);
  return expiry ? { ...verdict, expiresAt: expiry.toISOString() } : verdict;
}
