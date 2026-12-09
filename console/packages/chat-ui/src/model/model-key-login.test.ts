import { describe, expect, it } from 'vitest';
import * as agentHost from '../../../agent-providers/src/model-key-login';
import { MODEL_PROVIDERS, modelKeyLoginCredential } from './model-key-login';

const blank = { model: '', baseUrl: '', region: '' };

describe('a model provider key made in a browser', () => {
  it('names the model providers the agent host takes', () => {
    expect([...MODEL_PROVIDERS]).toEqual([...agentHost.MODEL_PROVIDERS]);
  });

  it('is a login the agent host reads back as it was filled in', () => {
    const made = [
      modelKeyLoginCredential({ ...blank, provider: 'openai', key: ' k ', model: 'gpt-5.6' }),
      modelKeyLoginCredential({
        ...blank,
        provider: 'anthropic',
        key: 'k',
        baseUrl: 'https://gateway.example.test',
      }),
      modelKeyLoginCredential({
        ...blank,
        provider: 'amazon-bedrock',
        key: 'k',
        model: 'eu.anthropic.claude-sonnet-5',
        region: 'eu-central-1',
      }),
    ];
    for (const credential of made)
      expect(agentHost.parseModelKeyLogin(credential)).toEqual(JSON.parse(credential));
    expect(JSON.parse(made[0]!)).toEqual({ v: 1, provider: 'openai', key: 'k', model: 'gpt-5.6' });
  });

  it('refuses what the agent host would, saying so here', () => {
    expect(() => modelKeyLoginCredential({ ...blank, provider: 'openai', key: '' })).toThrow(
      'Enter the API key.'
    );
    expect(() =>
      modelKeyLoginCredential({ ...blank, provider: 'google', key: 'k', baseUrl: 'https://x.test' })
    ).toThrow('Only an Anthropic or OpenAI key takes an endpoint.');
    expect(() =>
      modelKeyLoginCredential({ ...blank, provider: 'amazon-bedrock', key: 'k' })
    ).toThrow(/AWS region/);
  });
});
