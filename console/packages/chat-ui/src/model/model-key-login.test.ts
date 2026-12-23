import { describe, expect, it } from 'vitest';
import * as agentHostBedrock from '../../../agent-providers/src/bedrock-login';
import * as agentHost from '../../../agent-providers/src/model-key-login';
import { defaultModel } from '../../../agent-providers/src/providers/default-models';
import { qwenMantleModel } from '../../../agent-providers/src/providers/support';
import { bedrockLoginCredential } from './bedrock-login';
import {
  bedrockDefaultModel,
  MODEL_PROVIDERS,
  modelKeyHint,
  modelKeyLoginCredential,
  modelProviderLabel,
  regionKind,
} from './model-key-login';

const blank = { model: '', baseUrl: '', region: '' };

const serviceAccount = {
  type: 'service_account',
  client_email: 'vertex-user@example-project.iam.gserviceaccount.com',
  private_key: '-----BEGIN PRIVATE KEY-----\nplaceholder\n-----END PRIVATE KEY-----\n',
};
const vertex = {
  ...blank,
  provider: 'vertex' as const,
  key: JSON.stringify(serviceAccount),
  project: 'example-project',
  region: 'europe-west1',
};

describe('a model provider key made in a browser', () => {
  it('names the model providers the agent host takes, each with its label', () => {
    expect([...MODEL_PROVIDERS]).toEqual([...agentHost.MODEL_PROVIDERS]);
    for (const provider of MODEL_PROVIDERS)
      expect(modelProviderLabel(provider)).toBe(agentHost.modelProviderLabel(provider));
    expect(modelProviderLabel('xai')).toBe('xAI');
    expect(modelProviderLabel('groq')).toBe('Groq');
    expect(modelProviderLabel('vertex')).toBe('Vertex AI');
  });

  it('is a login the agent host reads back as it was filled in, for every model provider', () => {
    const made = [
      modelKeyLoginCredential({ ...blank, provider: 'openai', key: ' k ', model: 'gpt-5.6' }),
      modelKeyLoginCredential({
        ...blank,
        provider: 'anthropic',
        key: 'k',
        baseUrl: 'https://gateway.example.test',
      }),
      modelKeyLoginCredential({ ...blank, provider: 'google', key: 'k', model: 'gemini-2.5-pro' }),
      modelKeyLoginCredential({ ...blank, provider: 'openrouter', key: 'k', model: 'a/b' }),
      modelKeyLoginCredential({
        ...blank,
        provider: 'amazon-bedrock',
        key: 'k',
        model: 'eu.anthropic.claude-sonnet-5',
        region: 'eu-central-1',
      }),
      modelKeyLoginCredential({ ...blank, provider: 'xai', key: 'k', model: 'grok-4' }),
      modelKeyLoginCredential({ ...blank, provider: 'groq', key: 'k', model: 'some-model' }),
      modelKeyLoginCredential({ ...vertex, model: 'gemini-2.5-pro' }),
    ];
    for (const credential of made)
      expect(agentHost.parseModelKeyLogin(credential)).toEqual(JSON.parse(credential));
    expect(JSON.parse(made[0]!)).toEqual({ v: 1, provider: 'openai', key: 'k', model: 'gpt-5.6' });
    expect(JSON.parse(made[7]!)).toEqual({
      v: 1,
      provider: 'vertex',
      serviceAccount,
      project: 'example-project',
      region: 'europe-west1',
      model: 'gemini-2.5-pro',
    });
  });

  it('refuses what the agent host would, saying so here', () => {
    expect(() => modelKeyLoginCredential({ ...blank, provider: 'openai', key: '' })).toThrow(
      'Enter the API key.'
    );
    expect(() =>
      modelKeyLoginCredential({ ...blank, provider: 'google', key: 'k', baseUrl: 'https://x.test' })
    ).toThrow('Only an Anthropic or OpenAI key takes an endpoint.');
    expect(() =>
      modelKeyLoginCredential({ ...blank, provider: 'xai', key: 'k', baseUrl: 'https://x.test' })
    ).toThrow('Only an Anthropic or OpenAI key takes an endpoint.');
    expect(() =>
      modelKeyLoginCredential({ ...blank, provider: 'amazon-bedrock', key: 'k' })
    ).toThrow(/AWS region/);
    expect(() =>
      modelKeyLoginCredential({
        ...blank,
        provider: 'amazon-bedrock',
        key: 'k',
        region: 'europe-west1',
      })
    ).toThrow(/AWS region/);
  });

  it('takes a Vertex AI service account key the Claude Vertex login would, with its project and region', () => {
    expect(() => modelKeyLoginCredential({ ...vertex, key: '' })).toThrow(
      'Paste the service account key.'
    );
    expect(() => modelKeyLoginCredential({ ...vertex, key: '{' })).toThrow(
      'The service account key is not JSON.'
    );
    expect(() =>
      modelKeyLoginCredential({
        ...vertex,
        key: JSON.stringify({ type: 'authorized_user', client_id: 'a', client_secret: 'b' }),
      })
    ).toThrow(/Only a service account key/);
    expect(() =>
      modelKeyLoginCredential({ ...vertex, key: JSON.stringify({ type: 'service_account' }) })
    ).toThrow('The service account key is missing client_email, private_key.');
    expect(() => modelKeyLoginCredential({ ...vertex, project: 'X' })).toThrow(
      'not a Google Cloud project id'
    );
    expect(() => modelKeyLoginCredential({ ...vertex, region: 'eu-central-1' })).toThrow(
      'is not a Google Cloud region for Vertex AI'
    );
    for (const region of ['global', 'us', 'eu', 'us-east5', 'northamerica-northeast1'])
      expect(() => modelKeyLoginCredential({ ...vertex, region })).not.toThrow();
  });

  it('asks for a region only where the model provider takes one', () => {
    expect(regionKind('amazon-bedrock')).toBe('aws');
    expect(regionKind('vertex')).toBe('gcp');
    for (const provider of ['anthropic', 'openai', 'google', 'openrouter', 'xai', 'groq'] as const)
      expect(regionKind(provider)).toBeNull();
  });

  it('says what to paste for each model provider, naming an endpoint only where the form takes one', () => {
    for (const provider of MODEL_PROVIDERS) {
      expect(modelKeyHint(provider)).not.toMatch(/endpoint/i);
      expect(modelKeyHint(provider).length).toBeGreaterThan(10);
    }
    expect(modelKeyHint('openai', true)).toMatch(/endpoint below/);
    expect(modelKeyHint('xai')).toMatch(/xAI API key/);
    expect(modelKeyHint('groq')).toMatch(/Groq API key/);
    expect(modelKeyHint('vertex')).toMatch(/service account/);
  });
});

describe('a Bedrock API key for Claude made in a browser', () => {
  it('is a login the agent host reads back as it was filled in', () => {
    const credential = bedrockLoginCredential({
      key: ' k ',
      region: 'eu-central-1',
      model: 'eu.anthropic.claude-sonnet-5',
    });
    expect(agentHostBedrock.parseBedrockLogin(credential)).toEqual(JSON.parse(credential));
    expect(
      JSON.parse(bedrockLoginCredential({ key: 'k', region: 'us-east-1', model: '' }))
    ).toEqual({ v: 1, key: 'k', region: 'us-east-1' });
  });

  it('refuses a missing key or a region that is not AWS’s', () => {
    expect(() => bedrockLoginCredential({ key: '', region: 'eu-central-1', model: '' })).toThrow(
      'Enter the Bedrock API key.'
    );
    expect(() => bedrockLoginCredential({ key: 'k', region: 'global', model: '' })).toThrow(
      'A Bedrock API key needs the AWS region it was made in'
    );
  });
});

describe('the model a Bedrock login with no model runs on', () => {
  it('is the one the machine uses, for every kind of region', () => {
    for (const region of [
      'eu-west-1',
      'us-east-2',
      'ap-northeast-1',
      'ap-northeast-3',
      'ap-southeast-2',
      'ap-southeast-4',
      'ap-south-1',
      'ap-southeast-1',
      'ca-central-1',
      'us-gov-west-1',
    ])
      expect(bedrockDefaultModel(region)).toBe(defaultModel('amazon-bedrock', region));
  });

  it('names the geography Pi and Cline list in Asia-Pacific: jp., au., else global.', () => {
    expect(bedrockDefaultModel('ap-northeast-1')).toBe('jp.anthropic.claude-opus-5-5');
    expect(bedrockDefaultModel('ap-southeast-2')).toBe('au.anthropic.claude-opus-5-5');
    expect(bedrockDefaultModel('ap-southeast-4')).toBe('au.anthropic.claude-opus-5-5');
    expect(bedrockDefaultModel('ap-south-1')).toBe('global.anthropic.claude-opus-5-5');
  });

  it('is not said before the region is an AWS region', () => {
    expect(bedrockDefaultModel('')).toBeNull();
    expect(bedrockDefaultModel('eu-west')).toBeNull();
    expect(bedrockDefaultModel('eu-west', 'qwen')).toBeNull();
  });

  it("names Qwen Code's own, a model Bedrock's Mantle API serves, as Qwen gets it", () => {
    expect(bedrockDefaultModel('eu-west-1', 'qwen')).toBe(qwenMantleModel(undefined));
    expect(bedrockDefaultModel('eu-west-1', 'pi')).toBe('eu.anthropic.claude-opus-5-5');
  });
});
