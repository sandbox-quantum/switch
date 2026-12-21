import { createHash } from 'node:crypto';
import { describe, expect, it } from 'vitest';
import { ssoReturn, startSsoHandoff } from './session-client';

describe('single sign-on handed back to a page', () => {
  it('asks to come back to the page, with the challenge of a verifier it keeps', async () => {
    const { path, handoff } = await startSsoHandoff(
      'okta',
      'https://designs.example.test/design/r1?tab=x#top'
    );
    const params = new URL(path, 'https://x.test').searchParams;
    expect(new URL(path, 'https://x.test').pathname).toBe('/auth/oidc/login');
    expect(params.get('provider')).toBe('okta');
    expect(params.get('return_to')).toBe('https://designs.example.test/design/r1');
    expect(params.get('state')).toBe(handoff.state);
    expect(handoff.state).toMatch(/^[A-Za-z0-9_-]{16,256}$/);
    expect(handoff.verifier).toMatch(/^[A-Za-z0-9_-]{43,128}$/);
    const challenge = createHash('sha256').update(handoff.verifier).digest('base64url');
    expect(params.get('challenge')).toBe(challenge);
  });

  it('reads what came back: a code, or why it did not finish', () => {
    expect(ssoReturn('https://a.test/?code=c1&state=s1')).toEqual({ state: 's1', code: 'c1' });
    expect(ssoReturn('https://a.test/?error=cancelled&state=s1')).toEqual({
      state: 's1',
      error: 'cancelled',
    });
    expect(ssoReturn('https://a.test/?code=c1')).toBeNull();
    expect(ssoReturn('https://a.test/')).toBeNull();
  });
});
