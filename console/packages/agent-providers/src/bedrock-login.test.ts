import { describe, expect, it } from 'vitest';
import { bedrockLoginCredential, parseBedrockLogin } from './bedrock-login';
import { providerLoginSchema } from './sealed-login';

/** A placeholder key: no real one is ever in a fixture. */
const KEY = 'test-bedrock-key-placeholder';

describe('a Bedrock API key login (`bedrock`)', () => {
  it('is the key, the region and maybe the model, trimmed', () => {
    const credential = bedrockLoginCredential({
      key: ` ${KEY} `,
      region: ' eu-central-1 ',
      model: ' eu.anthropic.claude-sonnet-5 ',
    });
    expect(parseBedrockLogin(credential)).toEqual({
      v: 1,
      key: KEY,
      region: 'eu-central-1',
      model: 'eu.anthropic.claude-sonnet-5',
    });
    expect(
      JSON.parse(bedrockLoginCredential({ key: KEY, region: 'us-east-1', model: '' }))
    ).toEqual({ v: 1, key: KEY, region: 'us-east-1' });
    expect(providerLoginSchema.safeParse({ kind: 'bedrock', credential }).success).toBe(true);
  });

  it('refuses a login no Claude Code could use, never repeating the key', () => {
    expect(() => bedrockLoginCredential({ key: '', region: 'eu-central-1' })).toThrow(
      'Enter the Bedrock API key.'
    );
    expect(() => bedrockLoginCredential({ key: KEY, region: '' })).toThrow(/AWS region/);
    expect(() => bedrockLoginCredential({ key: KEY, region: 'europe-west1' })).toThrow(
      'The region must be an AWS region, such as eu-central-1.'
    );
    expect(providerLoginSchema.safeParse({ kind: 'bedrock', credential: KEY }).success).toBe(false);
    try {
      parseBedrockLogin(JSON.stringify({ v: 1, key: KEY, region: 'nowhere' }));
    } catch (error) {
      expect(String(error)).not.toContain(KEY);
    }
  });
});
