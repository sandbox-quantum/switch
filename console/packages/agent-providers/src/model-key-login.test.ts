import { describe, expect, it } from 'vitest';
import { bedrockLoginCredential } from './bedrock-login';
import { DSH_GIVEN_LOGIN, DSH_LOGIN_ROUTE } from './deepseek-harness/login-route';
import { applyHostedProvider } from './host/hosted-provider';
import { hostedCredentialSchema, providerLoginEnvironment } from './host/provider-login';
import {
  MODEL_PROVIDERS,
  type ModelProvider,
  modelKeyLoginCredential,
  modelKeyRefusal,
  parseModelKeyLogin,
} from './model-key-login';
import {
  PI_BASE_URL_ENV,
  PI_CHATGPT_BASE_URL_ENV,
  PI_OPENAI_COMPATIBLE_MODEL_ENV,
} from './pi/extension';
import { PI_LOGIN_MODEL, PI_LOGIN_PROVIDER } from './pi/sign-in';
import { defaultModel } from './providers/default-models';
import { providerRuntime } from './providers/registry';
import {
  boxLoginRefusal,
  CLINE_SUPPORT,
  claudeBedrockEnvironment,
  GOOSE_SUPPORT,
  gooseCallsMantle,
  PI_SUPPORT,
  QWEN_SUPPORT,
} from './providers/support';
import { QWEN_AUTH_TYPE_ENV } from './qwen/qwen-acp';
import { providerLoginSchema } from './sealed-login';

/** A placeholder key: no real one is ever in a fixture. */
const KEY = 'test-model-key-placeholder';
/** A placeholder service account key, for a Vertex AI login. */
const VERTEX_KEY = JSON.stringify({
  type: 'service_account',
  client_email: 'vertex-user@example-project.iam.gserviceaccount.com',
  private_key: '-----BEGIN PRIVATE KEY-----\nplaceholder\n-----END PRIVATE KEY-----\n',
});

function given(provider: string, login: Parameters<typeof modelKeyLoginCredential>[0]) {
  return {
    status: 'connected' as const,
    revision: '1',
    provider,
    kind: 'model-key' as const,
    credential: modelKeyLoginCredential(login),
  };
}

describe('a model provider key (`model-key`)', () => {
  it('is the provider, the key and what else was filled in, blank fields left out', () => {
    const credential = modelKeyLoginCredential({
      provider: 'anthropic',
      key: `  ${KEY} `,
      model: ' claude-sonnet-5 ',
      baseUrl: '',
      region: '  ',
    });
    expect(JSON.parse(credential)).toEqual({
      v: 1,
      provider: 'anthropic',
      key: KEY,
      model: 'claude-sonnet-5',
    });
    expect(parseModelKeyLogin(credential)).toEqual(JSON.parse(credential));
  });

  it('refuses what no CLI could use, saying why', () => {
    expect(() => modelKeyLoginCredential({ provider: 'anthropic', key: ' ' })).toThrow(
      'Enter the API key.'
    );
    expect(() => modelKeyLoginCredential({ provider: 'claude-max', key: KEY })).toThrow();
    expect(() => modelKeyLoginCredential({ provider: 'openai', key: 'two words' })).toThrow(
      /one line of printable characters/
    );
    expect(() =>
      modelKeyLoginCredential({ provider: 'openrouter', key: KEY, baseUrl: 'https://x.test' })
    ).toThrow('Only an Anthropic or OpenAI key takes an endpoint.');
    expect(() => modelKeyLoginCredential({ provider: 'amazon-bedrock', key: KEY })).toThrow(
      'An Amazon Bedrock key needs the AWS region it was made in.'
    );
    expect(() =>
      modelKeyLoginCredential({ provider: 'openai', key: KEY, region: 'eu-central-1' })
    ).toThrow('Only an Amazon Bedrock or Vertex AI login takes a region.');
    expect(() =>
      modelKeyLoginCredential({ provider: 'amazon-bedrock', key: KEY, region: 'europe-west1' })
    ).toThrow('The region must be an AWS region, such as eu-central-1.');
    expect(() =>
      modelKeyLoginCredential({ provider: 'openai', key: KEY, baseUrl: 'ftp://x.test' })
    ).toThrow();
  });

  it('never repeats the key when the login cannot be read', () => {
    const bad = JSON.stringify({ v: 1, provider: 'nobody', key: KEY });
    expect(() => parseModelKeyLogin(bad)).toThrow(/invalid/);
    try {
      parseModelKeyLogin(bad);
    } catch (error) {
      expect(String(error)).not.toContain(KEY);
    }
    expect(() => parseModelKeyLogin('not json')).toThrow('The model provider login is not JSON.');
  });

  it('is sealed and opened like any other login, and refused when it is not one', () => {
    const credential = modelKeyLoginCredential({ provider: 'openai', key: KEY });
    expect(providerLoginSchema.safeParse({ kind: 'model-key', credential }).success).toBe(true);
    expect(providerLoginSchema.safeParse({ kind: 'model-key', credential: KEY }).success).toBe(
      false
    );
  });

  it('reaches an agent host only for a provider that can use it', () => {
    const accepted = (provider: string, login: Parameters<typeof modelKeyLoginCredential>[0]) =>
      hostedCredentialSchema.safeParse(given(provider, login)).success;
    expect(accepted('goose', { provider: 'anthropic', key: KEY, model: 'claude-sonnet-5' })).toBe(
      true
    );
    // Goose will not start without a model.
    expect(accepted('goose', { provider: 'anthropic', key: KEY })).toBe(false);
    // Qwen Code reaches OpenRouter only through a Switch Cloud box's gateway:
    // the login is taken, and a machine of the person's own refuses to apply it.
    expect(accepted('qwen', { provider: 'openrouter', key: KEY })).toBe(true);
    expect(() =>
      providerLoginEnvironment('/root', given('qwen', { provider: 'openrouter', key: KEY }))
    ).toThrow('Qwen Code takes no openrouter key.');
    // Pi's endpoint goes to the Switch extension, which registers it as the provider's base URL.
    expect(accepted('pi', { provider: 'openai', key: KEY, baseUrl: 'https://x.test/v1' })).toBe(
      true
    );
    // A provider with no model-key support at all.
    expect(accepted('droid', { provider: 'openai', key: KEY })).toBe(false);
    expect(accepted('claude', { provider: 'anthropic', key: KEY })).toBe(false);
  });

  it('says why a CLI cannot take a login', () => {
    const login = parseModelKeyLogin(modelKeyLoginCredential({ provider: 'google', key: KEY }));
    expect(modelKeyRefusal('Qwen Code', providerRuntime('qwen').modelKey, login)).toBe(
      'Qwen Code cannot use a Google Gemini key.'
    );
    expect(modelKeyRefusal('Factory Droid', null, login)).toBe(
      'Factory Droid takes no model provider key.'
    );
    expect(modelKeyRefusal('Pi', providerRuntime('pi').modelKey, login)).toBeNull();
  });

  it('names only model providers Switch knows', () => {
    expect([...MODEL_PROVIDERS]).toEqual([
      'anthropic',
      'openai',
      'google',
      'openrouter',
      'amazon-bedrock',
      'xai',
      'groq',
      'vertex',
    ]);
  });

  it('is a key and a model for xAI and Groq, like the other API keys', () => {
    for (const provider of ['xai', 'groq'] as const) {
      const credential = modelKeyLoginCredential({ provider, key: KEY, model: 'some-model' });
      expect(parseModelKeyLogin(credential)).toEqual({
        v: 1,
        provider,
        key: KEY,
        model: 'some-model',
      });
      expect(() =>
        modelKeyLoginCredential({ provider, key: KEY, baseUrl: 'https://x.test' })
      ).toThrow('Only an Anthropic or OpenAI key takes an endpoint.');
    }
  });

  it('is a service account key, a project and a region for Vertex AI, with no API key', () => {
    const serviceAccount = {
      type: 'service_account',
      client_email: 'vertex-user@example-project.iam.gserviceaccount.com',
      private_key: '-----BEGIN PRIVATE KEY-----\nplaceholder\n-----END PRIVATE KEY-----\n',
    };
    const credential = modelKeyLoginCredential({
      provider: 'vertex',
      key: JSON.stringify(serviceAccount),
      project: ' example-project ',
      region: 'europe-west1',
      model: 'gemini-2.5-pro',
    });
    expect(parseModelKeyLogin(credential)).toEqual({
      v: 1,
      provider: 'vertex',
      serviceAccount,
      project: 'example-project',
      region: 'europe-west1',
      model: 'gemini-2.5-pro',
    });
    expect(providerLoginSchema.safeParse({ kind: 'model-key', credential }).success).toBe(true);
    const vertex = (extra: Partial<Parameters<typeof modelKeyLoginCredential>[0]>) => () =>
      modelKeyLoginCredential({
        provider: 'vertex',
        key: JSON.stringify(serviceAccount),
        project: 'example-project',
        region: 'global',
        ...extra,
      });
    expect(vertex({})).not.toThrow();
    expect(vertex({ key: '' })).toThrow('Paste the service account key.');
    expect(vertex({ key: 'not json' })).toThrow('The service account key is not JSON.');
    expect(vertex({ key: JSON.stringify({ type: 'authorized_user' }) })).toThrow(/service_account/);
    expect(vertex({ key: JSON.stringify({ type: 'service_account' }) })).toThrow(
      /client_email and private_key/
    );
    expect(vertex({ project: '' })).toThrow('A Vertex AI login needs its Google Cloud project.');
    expect(vertex({ project: 'Bad_Project' })).toThrow(/Google Cloud project id/);
    expect(vertex({ region: '' })).toThrow('A Vertex AI login needs the region to call it in.');
    expect(vertex({ region: 'eu-central-1' })).toThrow(/Google Cloud region/);
    expect(() =>
      modelKeyLoginCredential({ provider: 'openai', key: KEY, project: 'example-project' })
    ).toThrow('Only a Vertex AI login takes a project.');
    expect(() =>
      parseModelKeyLogin(
        JSON.stringify({
          v: 1,
          provider: 'vertex',
          key: KEY,
          serviceAccount,
          project: 'example-project',
          region: 'global',
        })
      )
    ).toThrow(/not an API key/);
  });
});

describe("each CLI's variables for a model provider key", () => {
  it('Pi: that provider’s key, the others blank, and the model as Pi names it', () => {
    expect(
      providerLoginEnvironment(
        '/root',
        given('pi', { provider: 'openai', key: KEY, model: 'gpt-5.6' })
      )
    ).toEqual({
      // Read ahead of ANTHROPIC_API_KEY: an inherited Claude subscription token would win.
      ANTHROPIC_AUTH_TOKEN: '',
      ANTHROPIC_OAUTH_TOKEN: '',
      ANTHROPIC_API_KEY: '',
      OPENAI_API_KEY: KEY,
      GEMINI_API_KEY: '',
      OPENROUTER_API_KEY: '',
      AWS_BEARER_TOKEN_BEDROCK: '',
      XAI_API_KEY: '',
      GROQ_API_KEY: '',
      GOOGLE_CLOUD_API_KEY: '',
      ...Object.fromEntries(Object.values(PI_BASE_URL_ENV).map((name) => [name, ''])),
      [PI_OPENAI_COMPATIBLE_MODEL_ENV]: '',
      [PI_LOGIN_MODEL]: 'openai/gpt-5.6',
      [PI_LOGIN_PROVIDER]: 'openai',
      // Its other logins' variables (OpenCode Go, ChatGPT on a box), blank.
      OPENCODE_API_KEY: '',
      [PI_CHATGPT_BASE_URL_ENV]: '',
    });
    expect(
      providerLoginEnvironment(
        '/root',
        given('pi', { provider: 'anthropic', key: KEY, baseUrl: 'https://llm.example.test' })
      )
    ).toMatchObject({
      ANTHROPIC_API_KEY: KEY,
      [PI_BASE_URL_ENV.anthropic]: 'https://llm.example.test',
      [PI_BASE_URL_ENV.openai]: '',
      [PI_OPENAI_COMPATIBLE_MODEL_ENV]: '',
    });
    // An OpenAI-compatible endpoint's model, which Pi's catalogue does not know.
    expect(
      providerLoginEnvironment(
        '/root',
        given('pi', {
          provider: 'openai',
          key: KEY,
          baseUrl: 'https://llm.example.test/v1',
          model: 'qwen3-coder',
        })
      )
    ).toMatchObject({
      OPENAI_API_KEY: KEY,
      [PI_BASE_URL_ENV.openai]: 'https://llm.example.test/v1',
      [PI_OPENAI_COMPATIBLE_MODEL_ENV]: 'qwen3-coder',
      [PI_LOGIN_MODEL]: 'openai/qwen3-coder',
    });
    expect(
      providerLoginEnvironment(
        '/root',
        given('pi', { provider: 'amazon-bedrock', key: KEY, region: 'eu-central-1' })
      )
    ).toMatchObject({
      AWS_BEARER_TOKEN_BEDROCK: KEY,
      AWS_REGION: 'eu-central-1',
      ANTHROPIC_API_KEY: '',
      // Pi's own Bedrock default is a US-only model, which an EU key is refused.
      [PI_LOGIN_MODEL]: 'amazon-bedrock/eu.anthropic.claude-opus-5-5',
    });
    // Any other model provider with no model keeps Pi's own default.
    expect(
      providerLoginEnvironment('/root', given('pi', { provider: 'openai', key: KEY }))
    ).toMatchObject({ [PI_LOGIN_MODEL]: '' });
  });

  it('a Bedrock login with no model takes the profile Pi and Cline list for its region', () => {
    // Pi 1.8.0's and Cline 3.0.76's catalogues list Claude Opus and Haiku 5.5
    // as us., eu., jp., au. and global. profiles, and no apac. one.
    const geography = (region: string) => defaultModel('amazon-bedrock', region).split('.')[0];
    expect(
      Object.fromEntries(
        [
          'us-east-1',
          'us-west-2',
          'us-gov-west-1',
          'eu-west-1',
          'eu-central-2',
          'ap-northeast-1',
          'ap-southeast-2',
          'ap-southeast-4',
          'ap-northeast-2',
          'ap-northeast-3',
          'ap-south-1',
          'ap-southeast-1',
          'ca-central-1',
          'sa-east-1',
          'me-central-1',
        ].map((region) => [region, geography(region)])
      )
    ).toEqual({
      'us-east-1': 'us',
      'us-west-2': 'us',
      'us-gov-west-1': 'us',
      'eu-west-1': 'eu',
      'eu-central-2': 'eu',
      'ap-northeast-1': 'jp',
      'ap-southeast-2': 'au',
      'ap-southeast-4': 'au',
      'ap-northeast-2': 'global',
      'ap-northeast-3': 'global',
      'ap-south-1': 'global',
      'ap-southeast-1': 'global',
      'ca-central-1': 'global',
      'sa-east-1': 'global',
      'me-central-1': 'global',
    });
    expect(defaultModel('amazon-bedrock', 'ap-northeast-1')).toBe('jp.anthropic.claude-opus-5-5');
    expect(defaultModel('amazon-bedrock', 'ap-south-1', true)).toBe(
      'global.anthropic.claude-haiku-5-5'
    );
  });

  it('a Bedrock login with no model runs on its region’s Claude inference profile', () => {
    const box = (support: typeof GOOSE_SUPPORT, region: string, model?: string) =>
      support.gatewayModelKeyEnvironment!({
        provider: 'amazon-bedrock',
        endpoint: 'http://127.0.0.1:41000',
        token: 'gateway-token-placeholder',
        region,
        ...(model ? { model } : {}),
      });
    expect(box(PI_SUPPORT, 'eu-west-1')[PI_LOGIN_MODEL]).toBe(
      'amazon-bedrock/eu.anthropic.claude-opus-5-5'
    );
    expect(box(PI_SUPPORT, 'us-east-2')[PI_LOGIN_MODEL]).toBe(
      'amazon-bedrock/us.anthropic.claude-opus-5-5'
    );
    expect(box(PI_SUPPORT, 'eu-west-1', 'eu.anthropic.claude-opus-5')[PI_LOGIN_MODEL]).toBe(
      'amazon-bedrock/eu.anthropic.claude-opus-5'
    );
    expect(box(PI_SUPPORT, 'eu-west-1')).toMatchObject({
      ANTHROPIC_AUTH_TOKEN: '',
      ANTHROPIC_OAUTH_TOKEN: '',
    });
    const cline = box(CLINE_SUPPORT, 'ap-northeast-1');
    expect(cline.CLINE_MODEL).toBe('jp.anthropic.claude-opus-5-5');
    expect(JSON.parse(cline.SWITCH_CLINE_PROVIDER_SETTINGS!)).toMatchObject({
      model: 'jp.anthropic.claude-opus-5-5',
    });
    expect(
      providerLoginEnvironment(
        '/root',
        given('cline', { provider: 'amazon-bedrock', key: KEY, region: 'eu-central-1' })
      ).CLINE_MODEL
    ).toBe('eu.anthropic.claude-opus-5-5');
    expect(
      claudeBedrockEnvironment(bedrockLoginCredential({ key: KEY, region: 'eu-west-3' }))
    ).toMatchObject({
      ANTHROPIC_MODEL: 'eu.anthropic.claude-opus-5-5',
    });
    expect(
      claudeBedrockEnvironment(
        bedrockLoginCredential({
          key: KEY,
          region: 'eu-west-3',
          model: 'eu.anthropic.claude-opus-5',
        })
      )
    ).toMatchObject({ ANTHROPIC_MODEL: 'eu.anthropic.claude-opus-5' });
    // Claude Code's own models take the same geography, not its `apac.` in Asia-Pacific.
    expect(
      claudeBedrockEnvironment(bedrockLoginCredential({ key: KEY, region: 'ap-northeast-1' }))
    ).toMatchObject({
      ANTHROPIC_MODEL: 'jp.anthropic.claude-opus-5-5',
      ANTHROPIC_BEDROCK_REGION_PREFIX: 'jp',
    });
  });

  it('Goose: its provider, the model, the key, an endpoint, and no keyring', () => {
    expect(
      providerLoginEnvironment(
        '/root',
        given('goose', {
          provider: 'openai',
          key: KEY,
          model: 'qwen.qwen3-coder-next',
          baseUrl: 'https://llm.example.test/v1/',
        })
      )
    ).toEqual({
      GOOSE_PROVIDER: 'openai',
      GOOSE_MODEL: 'qwen.qwen3-coder-next',
      GOOSE_DISABLE_KEYRING: '1',
      OPENAI_API_KEY: KEY,
      OPENAI_HOST: 'https://llm.example.test',
      OPENAI_BASE_PATH: 'v1/chat/completions',
    });
    expect(
      providerLoginEnvironment(
        '/root',
        given('goose', {
          provider: 'amazon-bedrock',
          key: KEY,
          model: 'eu.anthropic.claude-sonnet-5',
          region: 'eu-central-1',
        })
      )
    ).toEqual({
      GOOSE_PROVIDER: 'aws_bedrock',
      GOOSE_MODEL: 'eu.anthropic.claude-sonnet-5',
      GOOSE_DISABLE_KEYRING: '1',
      AWS_BEARER_TOKEN_BEDROCK: KEY,
      AWS_REGION: 'eu-central-1',
      AWS_IGNORE_CONFIGURED_ENDPOINT_URLS: 'true',
    });
    expect(
      providerLoginEnvironment(
        '/root',
        given('goose', { provider: 'google', key: KEY, model: 'gemini-3-pro' })
      )
    ).toMatchObject({ GOOSE_PROVIDER: 'google', GOOGLE_API_KEY: KEY });
  });

  it('Goose: a login with no endpoint sets its provider’s own host, over one left in config.yaml', () => {
    const env = (provider: 'anthropic' | 'openai' | 'google' | 'openrouter') =>
      providerLoginEnvironment('/root', given('goose', { provider, key: KEY, model: 'm' }));
    expect(env('anthropic')).toMatchObject({ ANTHROPIC_HOST: 'https://api.anthropic.com' });
    expect(env('openai')).toMatchObject({
      OPENAI_HOST: 'https://api.openai.com',
      OPENAI_BASE_PATH: 'v1/chat/completions',
    });
    expect(env('google')).toMatchObject({
      GOOGLE_HOST: 'https://generativelanguage.googleapis.com',
    });
    expect(env('openrouter')).toMatchObject({ OPENROUTER_HOST: 'https://openrouter.ai' });
    // Only the chosen provider's host: the others are never read.
    expect(env('anthropic').OPENAI_HOST).toBeUndefined();
    // An endpoint of the login's own still wins.
    expect(
      providerLoginEnvironment(
        '/root',
        given('goose', {
          provider: 'anthropic',
          key: KEY,
          model: 'm',
          baseUrl: 'https://llm.example.test',
        })
      )
    ).toMatchObject({ ANTHROPIC_HOST: 'https://llm.example.test' });
  });

  it('xAI and Groq on a machine of the person’s own: each CLI’s own provider of them', () => {
    const own = (provider: string, login: Parameters<typeof modelKeyLoginCredential>[0]) =>
      providerLoginEnvironment('/root', given(provider, login));
    // Goose's own Groq provider, not OpenAI at Groq's path as on a box: it needs no host.
    expect(own('goose', { provider: 'groq', key: KEY, model: 'openai/gpt-oss-120b' })).toEqual({
      GOOSE_PROVIDER: 'groq',
      GOOSE_MODEL: 'openai/gpt-oss-120b',
      GOOSE_DISABLE_KEYRING: '1',
      GROQ_API_KEY: KEY,
    });
    expect(own('goose', { provider: 'xai', key: KEY, model: 'grok-4.5' })).toEqual({
      GOOSE_PROVIDER: 'xai',
      GOOSE_MODEL: 'grok-4.5',
      GOOSE_DISABLE_KEYRING: '1',
      XAI_API_KEY: KEY,
    });
    expect(own('pi', { provider: 'xai', key: KEY })).toMatchObject({
      XAI_API_KEY: KEY,
      GROQ_API_KEY: '',
      OPENAI_API_KEY: '',
      [PI_LOGIN_PROVIDER]: 'xai',
    });
    expect(own('pi', { provider: 'groq', key: KEY, model: 'openai/gpt-oss-120b' })).toMatchObject({
      GROQ_API_KEY: KEY,
      XAI_API_KEY: '',
      [PI_LOGIN_MODEL]: 'groq/openai/gpt-oss-120b',
    });
    expect(own('cline', { provider: 'xai', key: KEY })).toEqual({
      CLINE_API_KEY: KEY,
      CLINE_PROVIDER: 'xai',
      CLINE_MODEL: '',
      SWITCH_CLINE_PROVIDER_SETTINGS: '',
    });
    expect(own('cline', { provider: 'groq', key: KEY })).toMatchObject({ CLINE_PROVIDER: 'groq' });
    expect(own('junie', { provider: 'xai', key: KEY, model: 'grok-4.5' })).toEqual({
      JUNIE_API_KEY: '',
      JUNIE_GROK_API_KEY: KEY,
      JUNIE_LLM_PROVIDER: 'xai',
      JUNIE_MODEL: 'grok-4.5',
    });
    for (const cli of ['goose', 'pi', 'cline'])
      expect(providerRuntime(cli).modelKey?.providers, cli).toEqual(
        expect.arrayContaining(['xai', 'groq'])
      );
    expect(providerRuntime('junie').modelKey?.providers).toContain('xai');
  });

  it('Cline: an endpoint of the person’s own in the settings file its launch writes', () => {
    const own = (login: Parameters<typeof modelKeyLoginCredential>[0]) =>
      providerLoginEnvironment('/root', given('cline', login));
    const compatible = own({
      provider: 'openai',
      key: KEY,
      model: 'qwen3-coder',
      baseUrl: 'https://llm.example.test/v1/',
    });
    // Cline's OpenAI Compatible provider, which runs any model the endpoint serves.
    expect(compatible).toMatchObject({
      CLINE_API_KEY: KEY,
      CLINE_PROVIDER: 'openai-compatible',
      CLINE_MODEL: 'qwen3-coder',
    });
    expect(JSON.parse(compatible.SWITCH_CLINE_PROVIDER_SETTINGS!)).toEqual({
      provider: 'openai-compatible',
      model: 'qwen3-coder',
      baseUrl: 'https://llm.example.test/v1',
    });
    // Anthropic's endpoint as its SDK takes it; Cline's client takes it at /v1. No key in it.
    const anthropic = own({
      provider: 'anthropic',
      key: KEY,
      baseUrl: 'https://proxy.example.test',
    });
    expect(anthropic.CLINE_PROVIDER).toBe('anthropic');
    expect(JSON.parse(anthropic.SWITCH_CLINE_PROVIDER_SETTINGS!)).toEqual({
      provider: 'anthropic',
      baseUrl: 'https://proxy.example.test/v1',
    });
    expect(anthropic.SWITCH_CLINE_PROVIDER_SETTINGS).not.toContain(KEY);
    // Without one, blank: an endpoint given before does not stay.
    expect(own({ provider: 'openai', key: KEY })).toMatchObject({
      CLINE_PROVIDER: 'openai-native',
      SWITCH_CLINE_PROVIDER_SETTINGS: '',
    });
    expect(providerRuntime('cline').modelKey?.baseUrl).toBe(true);
  });

  it('Pi on a box: offline, as the box lets it reach no catalogue host, but on OpenRouter', () => {
    const onBox = (provider: 'anthropic' | 'openrouter' | 'groq') =>
      PI_SUPPORT.gatewayModelKeyEnvironment!({
        provider,
        endpoint: 'http://127.0.0.1:41000',
        token: 'gateway-token-placeholder',
      });
    expect(onBox('anthropic').PI_OFFLINE).toBe('1');
    expect(onBox('groq').PI_OFFLINE).toBe('1');
    // OpenRouter's catalogue is the key's own model list, which the gateway fronts.
    expect(onBox('openrouter')).not.toHaveProperty('PI_OFFLINE');
    // Off the box Pi refreshes its catalogue as it does by itself.
    expect(
      providerLoginEnvironment('/root', given('pi', { provider: 'anthropic', key: KEY }))
    ).not.toHaveProperty('PI_OFFLINE');
  });

  it('Goose on a box: the model provider’s usual model where the login names none', () => {
    const onBox = (provider: 'anthropic' | 'xai' | 'amazon-bedrock', region?: string) =>
      GOOSE_SUPPORT.gatewayModelKeyEnvironment!({
        provider,
        endpoint: 'http://127.0.0.1:41000',
        token: 'gateway-token-placeholder',
        ...(region ? { region } : {}),
      });
    expect(onBox('anthropic').GOOSE_MODEL).toBe(defaultModel('anthropic'));
    expect(onBox('xai').GOOSE_MODEL).toBe(defaultModel('xai'));
    expect(onBox('amazon-bedrock', 'eu-central-1').GOOSE_MODEL).toBe(
      defaultModel('amazon-bedrock', 'eu-central-1')
    );
    expect(onBox('amazon-bedrock', 'eu-central-1').GOOSE_MODEL).not.toBe('');
  });

  it('Goose on a box: refuses a Bedrock model it would call past the gateway, on Mantle', () => {
    for (const model of [
      'openai.gpt-5.5',
      'openai.gpt-5.6-terra',
      'openai.gpt-5.5-high',
      'gpt-5.4',
      'gpt-4o',
      'google.gemma-4-31b',
    ])
      expect(gooseCallsMantle(model), model).toBe(true);
    for (const model of [
      'eu.anthropic.claude-opus-5-5',
      'openai.gpt-oss-120b-1:0',
      'google.gemma-3-27b-it',
      'arn:aws:bedrock:eu-west-1:111122223333:application-inference-profile/abc123',
    ])
      expect(gooseCallsMantle(model), model).toBe(false);
    const bedrock = (provider: string, model: string) =>
      given(provider, { provider: 'amazon-bedrock', key: KEY, model, region: 'eu-west-1' });
    expect(boxLoginRefusal(GOOSE_SUPPORT, bedrock('goose', 'openai.gpt-5.5'))).toMatch(
      /Goose calls openai\.gpt-5\.5 through Bedrock's Mantle API/
    );
    expect(
      boxLoginRefusal(GOOSE_SUPPORT, bedrock('goose', 'eu.anthropic.claude-opus-5-5'))
    ).toBeNull();
    // Only Goose sends them past the gateway, and only for Bedrock.
    expect(boxLoginRefusal(PI_SUPPORT, bedrock('pi', 'openai.gpt-5.5'))).toBeNull();
    expect(
      boxLoginRefusal(
        GOOSE_SUPPORT,
        given('goose', { provider: 'openai', key: KEY, model: 'gpt-5.5' })
      )
    ).toBeNull();
  });

  it('says a model provider a CLI takes nowhere is taken nowhere, not only on a box', () => {
    const vertex = {
      provider: 'vertex',
      key: VERTEX_KEY,
      project: 'example-project',
      region: 'europe-west1',
    };
    const onBox = (support: typeof GOOSE_SUPPORT) =>
      support.gatewayModelKeyEnvironment!({
        provider: 'vertex',
        endpoint: 'http://127.0.0.1:41000',
        token: 'gateway-token-placeholder',
        project: 'example-project',
        region: 'europe-west1',
      });
    expect(() => providerLoginEnvironment('/root', given('goose', vertex))).toThrow(
      'Goose takes no Vertex AI login, on a Switch Cloud box or elsewhere.'
    );
    expect(() => onBox(GOOSE_SUPPORT)).toThrow(
      'Goose takes no Vertex AI login, on a Switch Cloud box or elsewhere.'
    );
    expect(() => onBox(QWEN_SUPPORT)).toThrow(
      'Qwen Code takes no Vertex AI login, on a Switch Cloud box or elsewhere.'
    );
    expect(() => providerLoginEnvironment('/root', given('cline', vertex))).toThrow(
      'Cline takes no Vertex AI login, on a Switch Cloud box or elsewhere.'
    );
    // One a box takes for it: only there.
    expect(() => providerLoginEnvironment('/root', given('pi', vertex))).toThrow(
      'Pi takes a Vertex AI login only on a Switch Cloud box, through its provider gateway.'
    );
    expect(PI_SUPPORT.box?.modelProviders).toContain('vertex');
    expect(CLINE_SUPPORT.box?.modelProviders).not.toContain('vertex');
  });

  it('Qwen Code: the chosen API’s key, endpoint and model, the other’s key blank', () => {
    expect(
      providerLoginEnvironment(
        '/root',
        given('qwen', {
          provider: 'openai',
          key: KEY,
          model: 'qwen.qwen3-coder-next',
          baseUrl: 'https://llm.example.test/v1',
        })
      )
    ).toEqual({
      ANTHROPIC_API_KEY: '',
      OPENAI_API_KEY: KEY,
      OPENAI_BASE_URL: 'https://llm.example.test/v1',
      OPENAI_MODEL: 'qwen.qwen3-coder-next',
      [QWEN_AUTH_TYPE_ENV]: 'openai',
    });
  });

  it('Qwen Code: a plain key gets its auth type, the model provider’s endpoint and a model', () => {
    // Qwen picks a provider from its environment only with key, model and
    // endpoint all set, and a provider in its settings.json before that.
    expect(
      providerLoginEnvironment('/root', given('qwen', { provider: 'openai', key: KEY }))
    ).toEqual({
      ANTHROPIC_API_KEY: '',
      OPENAI_API_KEY: KEY,
      OPENAI_BASE_URL: 'https://api.openai.com/v1',
      OPENAI_MODEL: defaultModel('openai'),
      [QWEN_AUTH_TYPE_ENV]: 'openai',
    });
    expect(
      providerLoginEnvironment('/root', given('qwen', { provider: 'anthropic', key: KEY }))
    ).toEqual({
      OPENAI_API_KEY: '',
      ANTHROPIC_API_KEY: KEY,
      ANTHROPIC_BASE_URL: 'https://api.anthropic.com',
      ANTHROPIC_MODEL: defaultModel('anthropic'),
      [QWEN_AUTH_TYPE_ENV]: 'anthropic',
    });
    // Another OpenAI-compatible service with no model: Qwen's own default
    // (a Qwen model, as Model Studio and QwenCloud serve), never OpenAI's.
    expect(
      providerLoginEnvironment(
        '/root',
        given('qwen', {
          provider: 'openai',
          key: KEY,
          baseUrl: 'https://dashscope-intl.aliyuncs.com/compatible-mode/v1',
        })
      )
    ).toEqual({
      ANTHROPIC_API_KEY: '',
      OPENAI_API_KEY: KEY,
      OPENAI_BASE_URL: 'https://dashscope-intl.aliyuncs.com/compatible-mode/v1',
      OPENAI_MODEL: '',
      [QWEN_AUTH_TYPE_ENV]: 'openai',
    });
    // An Anthropic-compatible one still needs a model: Qwen has none for Anthropic.
    expect(
      providerLoginEnvironment(
        '/root',
        given('qwen', { provider: 'anthropic', key: KEY, baseUrl: 'https://llm.example.test' })
      )
    ).toMatchObject({
      ANTHROPIC_BASE_URL: 'https://llm.example.test',
      ANTHROPIC_MODEL: defaultModel('anthropic'),
    });
  });

  it('Qwen Code on a box: every model provider with its auth type and a model, none named', () => {
    const box = (provider: ModelProvider, region?: string) =>
      QWEN_SUPPORT.gatewayModelKeyEnvironment!({
        provider,
        endpoint: 'http://127.0.0.1:41000',
        token: 'gateway-token-placeholder',
        ...(region ? { region } : {}),
      });
    expect(box('openai')).toEqual({
      ANTHROPIC_API_KEY: '',
      GEMINI_API_KEY: '',
      OPENAI_API_KEY: 'gateway-token-placeholder',
      OPENAI_BASE_URL: 'http://127.0.0.1:41000/v1',
      OPENAI_MODEL: defaultModel('openai'),
      [QWEN_AUTH_TYPE_ENV]: 'openai',
    });
    expect(box('anthropic')).toMatchObject({
      ANTHROPIC_BASE_URL: 'http://127.0.0.1:41000',
      ANTHROPIC_MODEL: defaultModel('anthropic'),
      [QWEN_AUTH_TYPE_ENV]: 'anthropic',
    });
    expect(box('google')).toMatchObject({
      GEMINI_MODEL: defaultModel('google'),
      [QWEN_AUTH_TYPE_ENV]: 'gemini',
    });
    // Mantle serves no Claude 5.5 model: Sonnet 5, which it does.
    expect(box('amazon-bedrock', 'eu-west-1')).toMatchObject({
      ANTHROPIC_MODEL: 'anthropic.claude-sonnet-5',
      [QWEN_AUTH_TYPE_ENV]: 'anthropic',
    });
    for (const provider of ['xai', 'openrouter', 'groq'] as const)
      expect(box(provider)).toMatchObject({
        OPENAI_MODEL: defaultModel(provider),
        [QWEN_AUTH_TYPE_ENV]: 'openai',
      });
  });

  it('Junie: its own key, or a provider’s key named as its provider', () => {
    expect(
      providerLoginEnvironment(
        '/root',
        given('junie', { provider: 'anthropic', key: KEY, model: 'claude-sonnet-5' })
      )
    ).toEqual({
      JUNIE_API_KEY: '',
      JUNIE_ANTHROPIC_API_KEY: KEY,
      JUNIE_LLM_PROVIDER: 'anthropic',
      JUNIE_MODEL: 'claude-sonnet-5',
    });
    expect(
      providerLoginEnvironment('/root', {
        status: 'connected',
        revision: '1',
        provider: 'junie',
        kind: 'api-key',
        credential: KEY,
      })
    ).toEqual({ JUNIE_API_KEY: KEY });
    // One of the machine's custom model profiles, which reads the key itself.
    expect(
      providerLoginEnvironment(
        '/root',
        given('junie', { provider: 'anthropic', key: KEY, model: 'custom:gateway-sonnet' })
      )
    ).toEqual({
      JUNIE_API_KEY: '',
      JUNIE_ANTHROPIC_API_KEY: KEY,
      JUNIE_MODEL: 'custom:gateway-sonnet',
    });
  });

  it('DeepSeek Harness: its own key, or a provider’s key and the route to it', () => {
    expect(
      providerLoginEnvironment('/root', {
        status: 'connected',
        revision: '1',
        provider: 'deepseek-harness',
        kind: 'api-key',
        credential: KEY,
      })
    ).toEqual({ DEEPSEEK_API_KEY: KEY, [DSH_LOGIN_ROUTE]: '', [DSH_GIVEN_LOGIN]: '1' });
    expect(
      providerLoginEnvironment(
        '/root',
        given('deepseek-harness', {
          provider: 'amazon-bedrock',
          key: KEY,
          region: 'eu-central-1',
          model: 'eu.anthropic.claude-sonnet-5',
        })
      )
    ).toEqual({
      ANTHROPIC_API_KEY: '',
      OPENAI_API_KEY: '',
      AWS_BEARER_TOKEN_BEDROCK: KEY,
      AWS_REGION: 'eu-central-1',
      [DSH_LOGIN_ROUTE]: '{"provider":"amazon-bedrock","model":"eu.anthropic.claude-sonnet-5"}',
      // So its sessions read no key saved in dsh's own credentials file.
      [DSH_GIVEN_LOGIN]: '1',
    });
    expect(
      providerLoginEnvironment(
        '/root',
        given('deepseek-harness', {
          provider: 'openai',
          key: KEY,
          model: 'gpt-oss-120b',
          baseUrl: 'https://gw.example/v1',
        })
      )
    ).toEqual({
      ANTHROPIC_API_KEY: '',
      OPENAI_API_KEY: KEY,
      AWS_BEARER_TOKEN_BEDROCK: '',
      [DSH_LOGIN_ROUTE]:
        '{"provider":"openai","model":"gpt-oss-120b","baseUrl":"https://gw.example/v1"}',
      [DSH_GIVEN_LOGIN]: '1',
    });
    // Its route needs the model, and pi-ai's other model providers are not offered.
    const support = providerRuntime('deepseek-harness').modelKey;
    expect(
      modelKeyRefusal(
        'DeepSeek Harness',
        support,
        parseModelKeyLogin(modelKeyLoginCredential({ provider: 'anthropic', key: KEY }))
      )
    ).toBe('DeepSeek Harness needs the model to use with the Anthropic key.');
    expect(
      modelKeyRefusal(
        'DeepSeek Harness',
        support,
        parseModelKeyLogin(
          modelKeyLoginCredential({ provider: 'google', key: KEY, model: 'gemini-3-pro' })
        )
      )
    ).toBe('DeepSeek Harness cannot use a Google Gemini key.');
  });

  it('Cline: its own key on its own provider, or a provider’s key with that provider named', () => {
    expect(
      providerLoginEnvironment(
        '/root',
        given('cline', {
          provider: 'amazon-bedrock',
          key: KEY,
          model: 'eu.anthropic.claude-sonnet-5',
          region: 'eu-central-1',
        })
      )
    ).toEqual({
      CLINE_API_KEY: KEY,
      CLINE_PROVIDER: 'bedrock',
      CLINE_MODEL: 'eu.anthropic.claude-sonnet-5',
      SWITCH_CLINE_PROVIDER_SETTINGS: '',
      AWS_REGION: 'eu-central-1',
    });
    // Cline's own names for the others; with no model, Cline picks the provider's default.
    for (const [provider, id] of [
      ['anthropic', 'anthropic'],
      ['openai', 'openai-native'],
      ['google', 'gemini'],
      ['openrouter', 'openrouter'],
    ] as const)
      expect(providerLoginEnvironment('/root', given('cline', { provider, key: KEY }))).toEqual({
        CLINE_API_KEY: KEY,
        CLINE_PROVIDER: id,
        CLINE_MODEL: '',
        SWITCH_CLINE_PROVIDER_SETTINGS: '',
      });
    // A Cline API key runs on Cline's own provider, whatever the machine names.
    expect(
      providerLoginEnvironment('/root', {
        status: 'connected',
        revision: '1',
        provider: 'cline',
        kind: 'api-key',
        credential: KEY,
      })
    ).toEqual({ CLINE_API_KEY: KEY, CLINE_PROVIDER: 'cline', CLINE_MODEL: '' });
    // An endpoint for Anthropic or OpenAI only: it goes in Cline's own settings file.
    expect(
      hostedCredentialSchema.safeParse(
        given('cline', { provider: 'openai', key: KEY, baseUrl: 'https://x.test/v1' })
      ).success
    ).toBe(true);
  });

  it('Factory Droid and Mistral Vibe: their API key', () => {
    const key = (provider: string) =>
      providerLoginEnvironment('/root', {
        status: 'connected',
        revision: '1',
        provider,
        kind: 'api-key',
        credential: KEY,
      });
    expect(key('droid')).toEqual({ FACTORY_API_KEY: KEY });
    // A route given before is cleared, so the Mistral key's model is the one used.
    expect(key('mistral-vibe')).toEqual({
      MISTRAL_API_KEY: KEY,
      VIBE_PROVIDERS: '',
      VIBE_MODELS: '',
      VIBE_ACTIVE_MODEL: '',
    });
  });

  it('Mistral Vibe: a provider of its config at the model provider, its model active, the key in its own variable', () => {
    const bedrock = providerLoginEnvironment(
      '/root',
      given('mistral-vibe', { provider: 'amazon-bedrock', key: KEY, region: 'eu-central-1' })
    );
    expect(bedrock).toMatchObject({
      MISTRAL_API_KEY: '',
      ANTHROPIC_API_KEY: '',
      OPENAI_API_KEY: '',
      AWS_BEARER_TOKEN_BEDROCK: KEY,
      VIBE_ACTIVE_MODEL: 'switch',
    });
    expect(JSON.parse(bedrock.VIBE_PROVIDERS!)).toEqual([
      {
        name: 'switch',
        api_base: 'https://bedrock-runtime.eu-central-1.amazonaws.com/anthropic',
        api_key_env_var: 'AWS_BEARER_TOKEN_BEDROCK',
        api_style: 'bedrock-anthropic',
        backend: 'generic',
        region: 'eu-central-1',
      },
    ]);
    // With no model, the region's Claude inference profile.
    expect(JSON.parse(bedrock.VIBE_MODELS!)).toEqual([
      {
        name: defaultModel('amazon-bedrock', 'eu-central-1'),
        provider: 'switch',
        alias: 'switch',
      },
    ]);
    const openai = providerLoginEnvironment(
      '/root',
      given('mistral-vibe', {
        provider: 'openai',
        key: KEY,
        model: 'gpt-5',
        baseUrl: 'https://gw.example/v1',
      })
    );
    expect(openai).toMatchObject({ OPENAI_API_KEY: KEY, AWS_BEARER_TOKEN_BEDROCK: '' });
    expect(JSON.parse(openai.VIBE_PROVIDERS!)).toMatchObject([
      { api_base: 'https://gw.example/v1', api_key_env_var: 'OPENAI_API_KEY', api_style: 'openai' },
    ]);
    const anthropic = providerLoginEnvironment(
      '/root',
      given('mistral-vibe', { provider: 'anthropic', key: KEY, model: 'claude-sonnet-5' })
    );
    expect(JSON.parse(anthropic.VIBE_PROVIDERS!)).toMatchObject([
      { api_base: 'https://api.anthropic.com', api_style: 'anthropic' },
    ]);
    expect(
      modelKeyRefusal(
        'Mistral Vibe',
        providerRuntime('mistral-vibe').modelKey,
        parseModelKeyLogin(modelKeyLoginCredential({ provider: 'google', key: KEY }))
      )
    ).toBe('Mistral Vibe cannot use a Google Gemini key.');
  });

  it('lands in the environment an agent host checks the sign-in with', () => {
    const env: Record<string, string> = {};
    applyHostedProvider(
      env,
      given('goose', { provider: 'anthropic', key: KEY, model: 'claude-sonnet-5' }),
      '/root'
    );
    expect(env).toMatchObject({ GOOSE_PROVIDER: 'anthropic', ANTHROPIC_API_KEY: KEY });
    const keyed: Record<string, string> = {};
    applyHostedProvider(
      keyed,
      { status: 'connected', revision: '1', provider: 'droid', kind: 'api-key', credential: KEY },
      '/root'
    );
    expect(keyed).toEqual({ FACTORY_API_KEY: KEY });
    const kiro: Record<string, string> = {};
    applyHostedProvider(
      kiro,
      { status: 'connected', revision: '1', provider: 'kiro', kind: 'api-key', credential: KEY },
      '/root'
    );
    expect(kiro).toEqual({ KIRO_API_KEY: KEY });
    expect(() =>
      applyHostedProvider(
        {},
        {
          status: 'connected',
          revision: '1',
          provider: 'hermes',
          kind: 'api-key',
          credential: KEY,
        },
        '/root'
      )
    ).toThrow('This provider requires its native authentication file.');
  });
});
