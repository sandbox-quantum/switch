import { describe, expect, it } from 'vitest';
import { inviteTokenFrom, inviteTokenFromHash } from './invite-link';

describe('inviteTokenFrom', () => {
  it('reads a token from a full link or a bare token', () => {
    expect(inviteTokenFrom('https://switch.example.com/invite#token=abc123')).toBe('abc123');
    expect(inviteTokenFrom('  abc123  ')).toBe('abc123');
  });

  it('decodes a token the link encoded', () => {
    expect(inviteTokenFrom('https://switch.example.com/invite#token=a%2Bb%2Fc%3D')).toBe('a+b/c=');
  });

  it('finds none in empty input, a link without one, or prose', () => {
    expect(inviteTokenFrom('   ')).toBeNull();
    expect(inviteTokenFrom('https://switch.example.com/invite')).toBeNull();
    expect(inviteTokenFrom('https://switch.example.com/invite?token=abc123')).toBeNull();
    expect(inviteTokenFrom('please let me in')).toBeNull();
  });
});

describe('inviteTokenFromHash', () => {
  it('reads the token from a fragment, with or without its #', () => {
    expect(inviteTokenFromHash('#token=abc123')).toBe('abc123');
    expect(inviteTokenFromHash('token=abc123')).toBe('abc123');
    expect(inviteTokenFromHash('#other=1')).toBeNull();
  });
});
