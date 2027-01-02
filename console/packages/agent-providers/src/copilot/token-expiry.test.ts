import { describe, expect, it } from 'vitest';
import { githubTokenExpiry, withGitHubTokenExpiry } from './token-expiry';

const TOKEN = 'github_pat_placeholder';

/** A fetch that answers `status` with GitHub's expiry header `said`, recording what was asked. */
function github(status: number, said: string | null, asked: { url: string; auth: string }[] = []) {
  return (async (url: string | URL | Request, init?: RequestInit) => {
    asked.push({
      url: String(url),
      auth: new Headers(init?.headers).get('authorization') ?? '',
    });
    return new Response('{}', {
      status,
      headers: said ? { 'github-authentication-token-expiration': said } : {},
    });
  }) as typeof fetch;
}

describe("a GitHub token's expiry", () => {
  it('is what GitHub names in its answer to the token, asked for its rate limit', async () => {
    const asked: { url: string; auth: string }[] = [];
    expect(
      (
        await githubTokenExpiry(TOKEN, 'github.com', github(200, '2026-12-31 00:00:00 UTC', asked))
      )?.toISOString()
    ).toBe('2026-12-31T00:00:00.000Z');
    expect(asked).toEqual([{ url: 'https://api.github.com/rate_limit', auth: `Bearer ${TOKEN}` }]);
    expect(
      (
        await githubTokenExpiry(TOKEN, 'github.com', github(200, '2026-12-31 09:30:00 +0200'))
      )?.toISOString()
    ).toBe('2026-12-31T07:30:00.000Z');
  });

  it('is unknown for a token that does not expire, a refusal or no answer', async () => {
    expect(await githubTokenExpiry(TOKEN, 'github.com', github(200, null))).toBeNull();
    expect(
      await githubTokenExpiry(TOKEN, 'github.com', github(401, '2026-12-31 00:00:00 UTC'))
    ).toBeNull();
    expect(await githubTokenExpiry(TOKEN, 'github.com', github(200, 'next week'))).toBeNull();
    const offline = (async () => {
      throw new Error('getaddrinfo ENOTFOUND');
    }) as typeof fetch;
    expect(await githubTokenExpiry(TOKEN, 'github.com', offline)).toBeNull();
  });

  it('goes on a Copilot check that signed in with the token given, on its GitHub host', async () => {
    const signedIn = { status: 'authenticated' as const, message: 'Signed in.', models: [] };
    const asked: { url: string; auth: string }[] = [];
    expect(
      await withGitHubTokenExpiry(
        signedIn,
        { COPILOT_GITHUB_TOKEN: TOKEN, COPILOT_GH_HOST: 'example.ghe.com' },
        github(200, '2026-12-31 00:00:00 UTC', asked)
      )
    ).toEqual({ ...signedIn, expiresAt: '2026-12-31T00:00:00.000Z' });
    expect(asked[0]?.url).toBe('https://api.example.ghe.com/rate_limit');
    // Not signed in, or no token given: GitHub isn't asked.
    const never = github(200, '2026-12-31 00:00:00 UTC', asked);
    const refused = { ...signedIn, status: 'unauthenticated' as const };
    expect(await withGitHubTokenExpiry(refused, { COPILOT_GITHUB_TOKEN: TOKEN }, never)).toBe(
      refused
    );
    expect(await withGitHubTokenExpiry(signedIn, {}, never)).toBe(signedIn);
    expect(asked).toHaveLength(1);
  });
});
