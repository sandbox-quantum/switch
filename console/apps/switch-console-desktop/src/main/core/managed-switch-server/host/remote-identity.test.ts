import { describe, expect, it } from 'vitest';
import { hostSlug, remoteSecretsKey } from './remote-identity';

describe('hostSlug', () => {
  it('keeps safe characters and replaces the rest', () => {
    expect(hostSlug('prod-box')).toBe('prod-box');
    expect(hostSlug('user@1.2.3.4')).toBe('user_1.2.3.4');
    expect(hostSlug('host with spaces/and:colons')).toBe('host_with_spaces_and_colons');
  });

  it('sanitizes dot path traversal sequences and empty inputs', () => {
    expect(hostSlug('.')).toBe('_');
    expect(hostSlug('..')).toBe('__');
    expect(hostSlug('...')).toBe('___');
    expect(hostSlug('../etc/passwd')).toBe('___etc_passwd');
    expect(hostSlug('.hidden')).toBe('_hidden');
    expect(hostSlug('host.')).toBe('host_');
    expect(hostSlug('')).toBe('_');
  });
});

describe('remoteSecretsKey', () => {
  it('namespaces the key per host slug', () => {
    expect(remoteSecretsKey('prod-box')).toBe('remote-switch-server:prod-box:secrets');
    expect(remoteSecretsKey('user@1.2.3.4')).toBe('remote-switch-server:user_1.2.3.4:secrets');
  });

  it('is distinct across hosts', () => {
    expect(remoteSecretsKey('a')).not.toBe(remoteSecretsKey('b'));
  });
});
