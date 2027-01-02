import { describe, expect, it } from 'vitest';
import { bedrockLoginCredential } from './bedrock-login';
import { bedrockKeyExpiry, expiryWords, givenLoginExpiry } from './login-expiry';
import { modelKeyLoginCredential } from './model-key-login';

/** A short-term Bedrock API key's shape, as AWS's token generator makes one: a placeholder, signed by nothing. */
function shortTermKey(query: string): string {
  return `bedrock-api-key-${Buffer.from(
    `bedrock.amazonaws.com/?Action=CallWithBearerToken&X-Amz-Algorithm=AWS4-HMAC-SHA256&${query}&X-Amz-SignedHeaders=host&X-Amz-Signature=placeholder&Version=1`
  ).toString('base64')}`;
}

describe('a given login’s expiry', () => {
  const key = shortTermKey('X-Amz-Date=20261218T091500Z&X-Amz-Expires=43200');

  it('reads a short-term Bedrock key’s: when it was signed, and for how long', () => {
    expect(bedrockKeyExpiry(key)?.toISOString()).toBe('2026-12-18T21:15:00.000Z');
    expect(
      givenLoginExpiry({
        kind: 'bedrock',
        credential: bedrockLoginCredential({ key, region: 'eu-west-1' }),
      })?.toISOString()
    ).toBe('2026-12-18T21:15:00.000Z');
    expect(
      givenLoginExpiry({
        kind: 'model-key',
        credential: modelKeyLoginCredential({
          provider: 'amazon-bedrock',
          key,
          region: 'eu-west-1',
        }),
      })?.toISOString()
    ).toBe('2026-12-18T21:15:00.000Z');
  });

  it('knows none for a long-term key, another login, or one it cannot read', () => {
    expect(bedrockKeyExpiry('ABSKplaceholderlongtermkey')).toBeNull();
    expect(bedrockKeyExpiry('bedrock-api-key-not base64 at all %%%')).toBeNull();
    expect(bedrockKeyExpiry(shortTermKey('X-Amz-Date=20261218T091500Z'))).toBeNull();
    expect(bedrockKeyExpiry(shortTermKey('X-Amz-Date=yesterday&X-Amz-Expires=43200'))).toBeNull();
    expect(
      givenLoginExpiry({
        kind: 'model-key',
        credential: modelKeyLoginCredential({ provider: 'openai', key }),
      })
    ).toBeNull();
    expect(givenLoginExpiry({ kind: 'api-key', credential: key })).toBeNull();
    expect(givenLoginExpiry({ kind: 'bedrock', credential: 'not json' })).toBeNull();
  });

  it('says a time in UTC, to the minute', () => {
    expect(expiryWords(new Date('2026-12-18T21:15:42.000Z'))).toBe('2026-12-18 21:15 UTC');
  });
});
