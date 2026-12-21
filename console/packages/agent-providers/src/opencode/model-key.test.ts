import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { modelKeyLoginCredential, parseModelKeyLogin } from '../model-key-login';
import { OPENCODE_SUPPORT } from '../providers/support';
import {
  openCodeGatewayModelKeyEnvironment,
  openCodeModelKeyAuth,
  openCodeModelKeyEnvironment,
  openCodeModelKeyProviderOf,
} from './model-key';

const key = (fields: Record<string, string>) =>
  parseModelKeyLogin(modelKeyLoginCredential({ key: 'given-key', ...fields } as never));

describe("OpenCode on a model provider's key, on a machine of the person's own", () => {
  it('signs in inline with the key, in place of its auth.json, on its own provider', () => {
    const env = openCodeModelKeyEnvironment(key({ provider: 'anthropic' }));
    expect(JSON.parse(env.OPENCODE_AUTH_CONTENT!)).toEqual({
      anthropic: { type: 'api', key: 'given-key' },
    });
    // No model named: OpenCode picks its own.
    expect(JSON.parse(env.OPENCODE_CONFIG_CONTENT!)).toEqual({});
    const openrouter = openCodeModelKeyEnvironment(
      key({ provider: 'openrouter', model: 'anthropic/claude-sonnet-5' })
    );
    expect(JSON.parse(openrouter.OPENCODE_CONFIG_CONTENT!)).toEqual({
      model: 'openrouter/anthropic/claude-sonnet-5',
      small_model: 'openrouter/anthropic/claude-sonnet-5',
    });
  });

  it("runs Bedrock in the key's region, on the region's Claude model when the login names none", () => {
    const env = openCodeModelKeyEnvironment(
      key({ provider: 'amazon-bedrock', region: 'eu-central-1' })
    );
    expect(JSON.parse(env.OPENCODE_AUTH_CONTENT!)).toEqual({
      'amazon-bedrock': { type: 'api', key: 'given-key' },
    });
    const config = JSON.parse(env.OPENCODE_CONFIG_CONTENT!) as Record<string, unknown>;
    expect(config.provider).toEqual({ 'amazon-bedrock': { options: { region: 'eu-central-1' } } });
    expect(config.model).toMatch(/^amazon-bedrock\/eu\.anthropic\.claude-/);
  });

  it('takes no other model provider, nor an endpoint of its own', () => {
    expect(() => openCodeModelKeyEnvironment(key({ provider: 'openai' }))).toThrow(/no openai/);
    expect(() =>
      openCodeModelKeyEnvironment(key({ provider: 'anthropic', baseUrl: 'https://llm.test' }))
    ).toThrow(/another endpoint/);
  });

  it('is what its login environment gives, beside its own data folder', () => {
    const env = OPENCODE_SUPPORT.loginEnvironment!('/root', {
      provider: 'opencode',
      kind: 'model-key',
      credential: modelKeyLoginCredential({ provider: 'anthropic', key: 'given-key' }),
    });
    expect(env).toEqual({
      XDG_DATA_HOME: join('/root', 'provider-data'),
      // Blank, so an inherited OpenCode Go key doesn't sign OpenCode's own providers in beside it.
      OPENCODE_API_KEY: '',
      ...openCodeModelKeyEnvironment(key({ provider: 'anthropic' })),
    });
  });
});

describe('OpenCode on a box, at the provider gateway', () => {
  const gateway = (provider: string, fields: Record<string, string> = {}) =>
    openCodeGatewayModelKeyEnvironment({
      provider: provider as never,
      endpoint: 'http://127.0.0.1:41000',
      token: 'swpg_token',
      ...fields,
    });

  it('holds only the token, and turns OpenCode Zen off', () => {
    for (const provider of ['anthropic', 'openrouter', 'amazon-bedrock', 'vertex']) {
      const env = gateway(provider, provider === 'amazon-bedrock' ? { region: 'eu-west-1' } : {});
      expect(env.OPENCODE_AUTH_CONTENT, provider).toBe(
        openCodeModelKeyAuth(provider as never, 'swpg_token')
      );
      expect(JSON.parse(env.OPENCODE_CONFIG_CONTENT!).disabled_providers, provider).toEqual([
        'opencode',
      ]);
    }
  });

  it('runs a Vertex AI login naming no model on a Gemini model of its own catalogue', () => {
    const config = JSON.parse(gateway('vertex').OPENCODE_CONFIG_CONTENT!) as Record<
      string,
      unknown
    >;
    expect(config.model).toBe('google-vertex/gemini-3.1-pro-preview');
    expect(
      JSON.parse(gateway('vertex', { model: 'gemini-3-flash-preview' }).OPENCODE_CONFIG_CONTENT!)
        .model
    ).toBe('google-vertex/gemini-3-flash-preview');
  });

  it('is pointed at nothing else', () => {
    expect(() => gateway('openai')).toThrow();
    expect(() => gateway('groq')).toThrow();
  });

  it('reads back which model provider an inline sign-in is for', () => {
    expect(openCodeModelKeyProviderOf('google-vertex')).toBe('vertex');
    expect(openCodeModelKeyProviderOf('anthropic')).toBe('anthropic');
    expect(openCodeModelKeyProviderOf('opencode-go')).toBeNull();
  });
});
