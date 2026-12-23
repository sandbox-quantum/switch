import { describe, expect, it } from 'vitest';
import {
  bedrockLoginCredential,
  bedrockModelBoxRefusal,
  isApplicationProfileArn,
  parseBedrockLogin,
} from './bedrock-login';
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

describe('a Bedrock model on a Switch Cloud box', () => {
  const ARN = 'arn:aws:bedrock:eu-west-1:111122223333:application-inference-profile/abc123';

  it('takes a model id, or an application inference profile ARN in the key’s region', () => {
    for (const model of [undefined, 'eu.anthropic.claude-opus-5-5', 'anthropic.claude-v2:1', ARN])
      expect(bedrockModelBoxRefusal(model, 'eu-west-1'), model).toBeNull();
    expect(isApplicationProfileArn(ARN, 'eu-west-1')).toBe(true);
    expect(isApplicationProfileArn(ARN, 'eu-central-1')).toBe(false);
  });

  it('refuses any other ARN, saying what to give instead', () => {
    expect(bedrockModelBoxRefusal(ARN, 'eu-central-1')).toMatch(
      /in eu-west-1, but the Bedrock API key is for eu-central-1/
    );
    for (const model of [
      'arn:aws:bedrock:eu-west-1:111122223333:inference-profile/eu.anthropic.claude-opus-5-5',
      'arn:aws:bedrock:eu-west-1::foundation-model/anthropic.claude-opus-5-5',
      'arn:aws:bedrock:eu-west-1:111122223333:provisioned-model/abc',
      'arn:aws-cn:bedrock:eu-west-1:111122223333:application-inference-profile/abc123',
      'arn:aws:bedrock:eu-west-1:1111:application-inference-profile/abc123',
      `${ARN}/x`,
    ]) {
      expect(bedrockModelBoxRefusal(model, 'eu-west-1'), model).toMatch(
        /must be an application inference profile's/
      );
      expect(isApplicationProfileArn(model, 'eu-west-1'), model).toBe(false);
    }
  });
});
