import { expect, it } from 'vitest';
import { turnErrorKind } from './turn-error-kind';

it.each([
  ['429 Too Many Requests', 'rate_limited'],
  ['Rate limit exceeded for this organization', 'rate_limited'],
  ['You have hit your weekly usage limit', 'rate_limited'],
  ['401 Unauthorized', 'auth'],
  ['Invalid API key · Please run /login', 'auth'],
  ['OAuth token has expired. Please log in again.', 'auth'],
  ['Request too large: exceeds 32 MB limit', 'too_large'],
  ['prompt is too long: 210000 tokens > 200000 maximum', 'too_large'],
  ['529 {"type":"overloaded_error","message":"Overloaded"}', 'overloaded'],
  ['503 Service Unavailable', 'overloaded'],
  ['connect ECONNREFUSED 127.0.0.1:443', 'network'],
  ['TypeError: fetch failed', 'network'],
  ['The process exited with code 1', 'other'],
  [null, 'other'],
] as const)('reads %j as %s', (message, kind) => {
  expect(turnErrorKind(message, null)).toBe(kind);
});

it('counts a usage limit the adapter recognised as a rate limit, whatever the text says', () => {
  expect(turnErrorKind('The process exited', { resetsAt: null })).toBe('rate_limited');
});
