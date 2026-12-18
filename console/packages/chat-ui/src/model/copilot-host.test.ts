import { expect, it } from 'vitest';
import { copilotHostOf, copilotLoginCredential } from './copilot-host';

it('reads the GHE.com tenant a Copilot token is for, and nothing else', () => {
  expect(copilotHostOf('  ')).toBe('');
  for (const value of ['https://octocorp.ghe.com/', 'OctoCorp.ghe.com', 'octocorp'])
    expect(copilotHostOf(value)).toBe('octocorp.ghe.com');
  for (const value of [
    'github.com',
    'api.octocorp.ghe.com',
    'http://octocorp.ghe.com',
    'octo corp',
  ])
    expect(copilotHostOf(value)).toBeNull();
});

it('gives a github.com token as it is, and a tenant token with its host', () => {
  expect(copilotLoginCredential('github_pat_placeholder', '')).toBe('github_pat_placeholder');
  expect(JSON.parse(copilotLoginCredential('github_pat_placeholder', 'octocorp.ghe.com'))).toEqual({
    token: 'github_pat_placeholder',
    host: 'octocorp.ghe.com',
  });
});
