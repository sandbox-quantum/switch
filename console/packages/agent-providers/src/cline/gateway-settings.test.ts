import { mkdtemp, readFile, rm, stat } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import { clineLaunch } from './cline-adapter';
import {
  CLINE_GATEWAY_SETTINGS,
  clineGatewaySettings,
  clineProviderSettingsFile,
  writeClineGatewaySettings,
} from './gateway-settings';

const ENDPOINT = 'http://127.0.0.1:41000';
const TOKEN = `swpg_${'t'.repeat(43)}`;

describe("Cline's provider settings for the provider gateway", () => {
  let dir: string | null = null;
  afterEach(async () => {
    if (dir) await rm(dir, { recursive: true, force: true });
    dir = null;
  });

  it('point each model provider at the gateway, as its client takes a base URL', () => {
    const settings = (provider: string, region?: string) =>
      clineGatewaySettings({
        provider: provider as never,
        endpoint: ENDPOINT,
        token: TOKEN,
        model: 'm',
        region,
      });
    expect(settings('anthropic')).toEqual({
      provider: 'anthropic',
      model: 'm',
      baseUrl: `${ENDPOINT}/v1`,
    });
    expect(settings('openai')).toMatchObject({
      provider: 'openai-native',
      baseUrl: `${ENDPOINT}/v1`,
    });
    expect(settings('google')).toMatchObject({ provider: 'gemini', baseUrl: `${ENDPOINT}/v1beta` });
    expect(settings('xai')).toMatchObject({ provider: 'xai', baseUrl: `${ENDPOINT}/v1` });
    expect(settings('openrouter')).toMatchObject({ baseUrl: `${ENDPOINT}/api/v1` });
    expect(settings('groq')).toMatchObject({ baseUrl: `${ENDPOINT}/openai/v1` });
    expect(settings('amazon-bedrock', 'eu-central-1')).toEqual({
      provider: 'bedrock',
      model: 'm',
      aws: { authentication: 'api-key', region: 'eu-central-1', endpoint: ENDPOINT },
    });
    // Never the token: Cline takes the key from CLINE_API_KEY.
    expect(JSON.stringify(settings('anthropic'))).not.toContain(TOKEN);
    expect(() => settings('vertex')).toThrow(/can't be pointed/);
  });

  it('are written in the shape Cline saves, in the launch’s own folder, private to this user', async () => {
    dir = await mkdtemp(join(tmpdir(), 'cline-gateway-'));
    const settings = { provider: 'groq', baseUrl: `${ENDPOINT}/openai/v1` };
    const env = await writeClineGatewaySettings(dir, {
      [CLINE_GATEWAY_SETTINGS]: JSON.stringify(settings),
    });
    expect(env).toEqual({ CLINE_PROVIDER_SETTINGS_PATH: join(dir, 'providers.json') });
    const written = JSON.parse(await readFile(join(dir, 'providers.json'), 'utf8'));
    expect(written).toMatchObject({
      version: 1,
      lastUsedProvider: 'groq',
      providers: { groq: { settings, tokenSource: 'manual' } },
    });
    if (process.platform !== 'win32')
      expect((await stat(join(dir, 'providers.json'))).mode & 0o777).toBe(0o600);
    expect(await writeClineGatewaySettings(dir, {})).toEqual({});
    expect(clineProviderSettingsFile(settings)).toContain('"lastUsedProvider":"groq"');
  });

  it('reach the CLI through its launch, which names the file and drops the variable', async () => {
    const launch = await clineLaunch({
      binaryPath: '/usr/bin/cline',
      cwd: '/tmp',
      env: {
        CLINE_API_KEY: TOKEN,
        CLINE_PROVIDER: 'xai',
        [CLINE_GATEWAY_SETTINGS]: JSON.stringify({ provider: 'xai', baseUrl: `${ENDPOINT}/v1` }),
      },
    } as never);
    try {
      const path = launch.env.CLINE_PROVIDER_SETTINGS_PATH!;
      expect(JSON.parse(await readFile(path, 'utf8')).providers.xai.settings.baseUrl).toBe(
        `${ENDPOINT}/v1`
      );
      expect(launch.env[CLINE_GATEWAY_SETTINGS]).toBeUndefined();
    } finally {
      await launch.cleanup?.();
    }
  });
});
