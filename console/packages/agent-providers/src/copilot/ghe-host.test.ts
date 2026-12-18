import { expect, it } from 'vitest';
import { hostedCredentialSchema, providerLoginEnvironment } from '../host/provider-login';
import { COPILOT_SUPPORT, loginVariables } from '../providers/support';
import { copilotLoginCredential, gheEgressHosts, gheHost, parseCopilotLogin } from './ghe-host';

it('reads a GHE.com tenant as Copilot takes one: its URL, host or slug, and nothing else', () => {
  for (const value of ['https://octocorp.ghe.com/', 'OctoCorp.ghe.com', ' octocorp '])
    expect(gheHost(value)).toBe('octocorp.ghe.com');
  for (const value of [
    'github.com',
    'http://octocorp.ghe.com',
    'api.octocorp.ghe.com',
    'octocorp.ghe.com.example.com',
    'octo_corp',
    '-octo.ghe.com',
    '',
    'octocorp.ghe.com/path',
  ])
    expect(gheHost(value)).toBeNull();
});

it('keeps a github.com token as it was, and a tenant token with its host', () => {
  expect(copilotLoginCredential('github_pat_placeholder', null)).toBe('github_pat_placeholder');
  expect(parseCopilotLogin('github_pat_placeholder')).toEqual({
    token: 'github_pat_placeholder',
    host: null,
  });
  const tenant = copilotLoginCredential('github_pat_placeholder', 'octocorp.ghe.com');
  expect(parseCopilotLogin(tenant)).toEqual({
    token: 'github_pat_placeholder',
    host: 'octocorp.ghe.com',
  });
  for (const bad of [
    '{"token":"t"',
    '{"host":"octocorp.ghe.com"}',
    '{"token":"t","host":"github.com"}',
    '{"token":"t","host":"OctoCorp.ghe.com"}',
  ])
    expect(() => parseCopilotLogin(bad)).toThrow();
});

it('signs Copilot in to the tenant through COPILOT_GH_HOST, the token in its own variable', () => {
  const login = (credential: string) =>
    ({
      status: 'connected',
      revision: '1',
      provider: 'copilot',
      kind: 'api-key',
      credential,
    }) as const;
  expect(providerLoginEnvironment('/root', login('github_pat_placeholder'))).toEqual({
    COPILOT_GITHUB_TOKEN: 'github_pat_placeholder',
  });
  expect(
    providerLoginEnvironment(
      '/root',
      login(copilotLoginCredential('github_pat_placeholder', 'octocorp.ghe.com'))
    )
  ).toEqual({
    COPILOT_GITHUB_TOKEN: 'github_pat_placeholder',
    COPILOT_GH_HOST: 'octocorp.ghe.com',
  });
  // Only the token is a credential to hold to the split box's rule; the host is not.
  expect(loginVariables(COPILOT_SUPPORT)).toEqual(['COPILOT_GITHUB_TOKEN']);
  expect(
    hostedCredentialSchema.safeParse(login('{"token":"t","host":"evil.example.com"}')).success
  ).toBe(false);
});

it("lets a box's agents reach the tenant's API and Copilot API only", () => {
  expect(gheEgressHosts('octocorp.ghe.com')).toEqual([
    'api.octocorp.ghe.com',
    'copilot-api.octocorp.ghe.com',
  ]);
});
