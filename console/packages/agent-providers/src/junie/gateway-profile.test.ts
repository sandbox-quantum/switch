import { existsSync } from 'node:fs';
import {
  chmod,
  mkdir,
  mkdtemp,
  readdir,
  readFile,
  rm,
  stat,
  symlink,
  writeFile,
} from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import {
  JUNIE_GATEWAY_PROFILE,
  JUNIE_GATEWAY_PROXY,
  junieGatewayEnvironment,
  junieOnGateway,
  prepareJunieGatewayHome,
} from './gateway-profile';

const ENDPOINT = 'http://127.0.0.1:41000';
const TOKEN = `swpg_${'t'.repeat(43)}`;

describe("Junie's model profile at the provider gateway", () => {
  let dir: string | null = null;
  afterEach(async () => {
    if (dir) await rm(dir, { recursive: true, force: true });
    dir = null;
  });

  it('blanks a service account and inline proxies a machine has, so only the gateway signs Junie in', () => {
    for (const provider of ['openai', 'amazon-bedrock', 'vertex'] as const)
      expect(
        junieGatewayEnvironment({
          provider,
          endpoint: ENDPOINT,
          token: TOKEN,
          region: 'us-east-1',
          project: 'example-project',
        })
      ).toMatchObject({
        JUNIE_API_KEY: '',
        JUNIE_SERVICE_ACCOUNT_ID: '',
        JUNIE_SERVICE_ACCOUNT_SECRET: '',
        JUNIE_PROXY_CONFIG: '',
      });
  });

  it('runs every model provider on a profile, a faster model beside the one asked for', () => {
    const profile = (provider: string, model?: string) =>
      JSON.parse(
        junieGatewayEnvironment({
          provider: provider as never,
          endpoint: ENDPOINT,
          token: TOKEN,
          model,
        })[JUNIE_GATEWAY_PROFILE]!
      );
    expect(profile('openai', 'gpt-5')).toMatchObject({
      id: 'gpt-5',
      apiType: 'OpenAIResponses',
      baseUrl: `${ENDPOINT}/v1/responses`,
      apiKey: '${JUNIE_LITELLM_API_KEY}',
      fasterModel: { id: 'gpt-5-mini' },
    });
    expect(profile('google', 'gemini-2.5-flash')).toMatchObject({
      apiType: 'Google',
      baseUrl: `${ENDPOINT}/v1beta/models/gemini-2.5-flash:generateContent`,
      fasterModel: {
        id: 'gemini-2.5-pro',
        baseUrl: `${ENDPOINT}/v1beta/models/gemini-2.5-pro:generateContent`,
      },
    });
    expect(profile('groq').baseUrl).toBe(`${ENDPOINT}/openai/v1/chat/completions`);
    expect(profile('xai').apiType).toBe('OpenAICompletion');
    // The token stays in the variable the profile names, never in the profile.
    expect(JSON.stringify(profile('anthropic'))).not.toContain(TOKEN);
  });

  it('runs Vertex AI with the token in the path: Claude on rawPredict, Gemini on generateContent', () => {
    const vertex = (model: string) =>
      JSON.parse(
        junieGatewayEnvironment({
          provider: 'vertex',
          endpoint: ENDPOINT,
          token: TOKEN,
          model,
          project: 'example-project',
          region: 'europe-west1',
        })[JUNIE_GATEWAY_PROFILE]!
      );
    const claude = vertex('claude-sonnet-5');
    expect(claude).toMatchObject({
      apiType: 'Anthropic',
      baseUrl: `${ENDPOINT}/t/${TOKEN}/v1/projects/example-project/locations/europe-west1/publishers/anthropic/models/claude-sonnet-5:rawPredict`,
      extraBody: { anthropic_version: 'vertex-2023-10-16' },
      fasterModel: { id: 'claude-haiku-5-5' },
    });
    expect(claude.apiKey).toBeUndefined();
    expect(vertex('gemini-2.5-pro').baseUrl).toMatch(
      /publishers\/google\/models\/gemini-2.5-pro:generateContent$/
    );
  });

  it('runs Bedrock on a proxy whose headers carry the gateway token, in the agent’s own home', () => {
    const env = junieGatewayEnvironment({
      provider: 'amazon-bedrock',
      endpoint: ENDPOINT,
      token: TOKEN,
      region: 'eu-central-1',
      root: '/agents/a1',
    });
    expect(env.JUNIE_HOME).toBe(join('/agents/a1', 'junie-home'));
    expect(JSON.parse(env[JUNIE_GATEWAY_PROXY]!)).toEqual({
      name: 'switch-bedrock',
      kind: 'Bedrock',
      'api-url': ENDPOINT,
      'available-models': ['eu.anthropic.claude-opus-5-5', 'eu.anthropic.claude-haiku-5-5'],
      headers: [`Authorization: Bearer ${TOKEN}`],
    });
  });

  it('writes the profile into the given home, keeping what else Junie saved there', async () => {
    dir = await mkdtemp(join(tmpdir(), 'junie-gateway-'));
    await writeFile(
      join(dir, 'config.json'),
      JSON.stringify({ theme: 'dark', provider: 'switch-bedrock' })
    );
    const env = junieGatewayEnvironment({
      provider: 'xai',
      endpoint: ENDPOINT,
      token: TOKEN,
      model: 'grok-4',
    });
    const prepared = await prepareJunieGatewayHome({ ...env, JUNIE_HOME: dir });
    expect(prepared.cleanup).toBeUndefined();
    expect(prepared.env.JUNIE_HOME).toBe(dir);
    expect(prepared.env[JUNIE_GATEWAY_PROFILE]).toBeUndefined();
    expect(JSON.parse(await readFile(join(dir, 'config.json'), 'utf8'))).toEqual({
      theme: 'dark',
      model: 'custom:switch',
    });
    const profile = join(dir, 'models', 'switch.json');
    expect(JSON.parse(await readFile(profile, 'utf8')).id).toBe('grok-4');
    if (process.platform !== 'win32') expect((await stat(profile)).mode & 0o777).toBe(0o600);
  });

  it('replaces a config and profile left readable to others with private ones, whole, leaving nothing behind', async () => {
    dir = await mkdtemp(join(tmpdir(), 'junie-gateway-'));
    const config = join(dir, 'config.json');
    const profile = join(dir, 'models', 'switch.json');
    await mkdir(join(dir, 'models'));
    await writeFile(config, JSON.stringify({ theme: 'dark' }), { mode: 0o644 });
    await writeFile(profile, '{}', { mode: 0o644 });
    await chmod(config, 0o644);
    await chmod(profile, 0o644);
    const env = junieGatewayEnvironment({ provider: 'openai', endpoint: ENDPOINT, token: TOKEN });
    await prepareJunieGatewayHome({ ...env, JUNIE_HOME: dir });
    expect(JSON.parse(await readFile(config, 'utf8'))).toEqual({
      theme: 'dark',
      model: 'custom:switch',
    });
    if (process.platform !== 'win32') {
      expect((await stat(config)).mode & 0o777).toBe(0o600);
      expect((await stat(profile)).mode & 0o777).toBe(0o600);
    }
    // No temporary file is left beside them.
    expect((await readdir(dir)).sort()).toEqual(['config.json', 'models']);
    expect(await readdir(join(dir, 'models'))).toEqual(['switch.json']);
  });

  it.skipIf(process.platform === 'win32')(
    'writes through no link left where the config goes',
    async () => {
      dir = await mkdtemp(join(tmpdir(), 'junie-gateway-'));
      const elsewhere = join(dir, 'elsewhere.json');
      await writeFile(elsewhere, '{"kept":true}');
      await mkdir(join(dir, 'home'));
      await symlink(elsewhere, join(dir, 'home', 'config.json'));
      const env = junieGatewayEnvironment({ provider: 'openai', endpoint: ENDPOINT, token: TOKEN });
      await prepareJunieGatewayHome({ ...env, JUNIE_HOME: join(dir, 'home') });
      expect(await readFile(elsewhere, 'utf8')).toBe('{"kept":true}');
      expect((await stat(join(dir, 'home', 'config.json'))).isFile()).toBe(true);
    }
  );

  it('switches the home to the Bedrock proxy, and back', async () => {
    dir = await mkdtemp(join(tmpdir(), 'junie-gateway-'));
    const bedrock = junieGatewayEnvironment({
      provider: 'amazon-bedrock',
      endpoint: ENDPOINT,
      token: TOKEN,
      region: 'us-east-1',
    });
    await prepareJunieGatewayHome({ ...bedrock, JUNIE_HOME: dir });
    const config = JSON.parse(await readFile(join(dir, 'config.json'), 'utf8'));
    expect(config.provider).toBe('switch-bedrock');
    expect(config.proxies).toHaveLength(1);
    expect(existsSync(join(dir, 'models', 'switch.json'))).toBe(false);
    const openai = junieGatewayEnvironment({
      provider: 'openai',
      endpoint: ENDPOINT,
      token: TOKEN,
    });
    await prepareJunieGatewayHome({ ...openai, JUNIE_HOME: dir });
    expect(JSON.parse(await readFile(join(dir, 'config.json'), 'utf8'))).toEqual({
      model: 'custom:switch',
    });
  });

  it('keeps a sign-in check’s home in a folder of its own, removed after', async () => {
    const env = junieGatewayEnvironment({ provider: 'openai', endpoint: ENDPOINT, token: TOKEN });
    expect(junieOnGateway(env)).toBe(true);
    const prepared = await prepareJunieGatewayHome(env);
    const home = prepared.env.JUNIE_HOME!;
    expect(existsSync(join(home, 'models', 'switch.json'))).toBe(true);
    await prepared.cleanup!();
    expect(existsSync(home)).toBe(false);
    // Junie on its own key: nothing written, nothing changed.
    expect(await prepareJunieGatewayHome({ JUNIE_API_KEY: 'k' })).toEqual({
      env: { JUNIE_API_KEY: 'k' },
    });
  });
});
