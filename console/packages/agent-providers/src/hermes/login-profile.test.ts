import { mkdtemp, readFile, rm, stat, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { parse } from 'yaml';
import {
  HERMES_LOGIN_ROUTE,
  HERMES_PROFILE,
  hermesModelEnvironment,
  hermesProfileName,
  parseHermesRoute,
  prepareHermesProfile,
} from './login-profile';

/** A placeholder key: no real one is ever in a fixture. */
const KEY = 'test-model-key-placeholder';
/** A Hermes that is never run where a test expects none (a profile, no daemon to stop). */
const HERMES = '/nonexistent/hermes';

let home: string;
beforeEach(async () => {
  home = await mkdtemp(join(tmpdir(), 'hermes-profile-'));
});
afterEach(async () => {
  await rm(home, { recursive: true, force: true });
});

describe('a model provider key for Hermes', () => {
  it('is its route and the key, the other providers’ keys blank', () => {
    const env = hermesModelEnvironment({
      provider: 'amazon-bedrock',
      key: KEY,
      model: 'eu.anthropic.claude-sonnet-5',
      region: 'eu-central-1',
    });
    expect(env).toEqual({
      ANTHROPIC_API_KEY: '',
      OPENAI_API_KEY: '',
      AWS_BEARER_TOKEN_BEDROCK: KEY,
      AWS_REGION: 'eu-central-1',
      [HERMES_LOGIN_ROUTE]: JSON.stringify({
        provider: 'bedrock',
        model: 'eu.anthropic.claude-sonnet-5',
        key: 'AWS_BEARER_TOKEN_BEDROCK',
        region: 'eu-central-1',
      }),
    });
    // On a box, the gateway as Bedrock's runtime endpoint, never the instance role.
    expect(
      hermesModelEnvironment({
        provider: 'amazon-bedrock',
        key: KEY,
        model: 'm',
        region: 'eu-central-1',
        bedrockEndpoint: 'http://127.0.0.1:41000',
      })
    ).toMatchObject({
      AWS_ENDPOINT_URL_BEDROCK_RUNTIME: 'http://127.0.0.1:41000',
      AWS_EC2_METADATA_DISABLED: 'true',
    });
  });

  it('reads only a route Switch writes', () => {
    expect(parseHermesRoute(undefined)).toBeNull();
    expect(parseHermesRoute(' ')).toBeNull();
    expect(
      parseHermesRoute('{"provider":"openai-api","model":"gpt-5","key":"OPENAI_API_KEY"}')
    ).toEqual({ provider: 'openai-api', model: 'gpt-5', key: 'OPENAI_API_KEY' });
    for (const text of [
      'not json',
      '{"provider":"nous","model":"m","key":"OPENAI_API_KEY"}',
      '{"provider":"anthropic","model":"m","key":"PATH"}',
      '{"provider":"anthropic","model":"two words","key":"ANTHROPIC_API_KEY"}',
      '{"provider":"anthropic","model":"m","key":"ANTHROPIC_API_KEY","baseUrl":"file:///x"}',
    ])
      expect(parseHermesRoute(text), text).toBe('invalid');
  });

  it('names each agent’s profile after its own state folder', () => {
    expect(hermesProfileName('/data/agents/a/state')).toMatch(/^switch-[0-9a-f]{12}$/);
    expect(hermesProfileName('/data/agents/a/state')).not.toBe(
      hermesProfileName('/data/agents/b/state')
    );
  });
});

describe('a Hermes launch', () => {
  const given = (extra: Record<string, string> = {}) => ({
    HOME: home,
    [HERMES_PROFILE]: 'switch-0123456789ab',
    ...hermesModelEnvironment({
      provider: 'openai',
      key: KEY,
      model: 'gpt-5',
      baseUrl: 'http://127.0.0.1:41000/v1',
    }),
    ...extra,
  });
  const profile = () => join(home, '.hermes', 'profiles', 'switch-0123456789ab');

  it('writes the login into the agent’s own profile and starts Hermes on it, the key out of its environment', async () => {
    const env = await prepareHermesProfile(given(), HERMES);
    expect(env.HERMES_HOME).toBe(profile());
    expect(env.OPENAI_API_KEY).toBeUndefined();
    expect(parse(await readFile(join(profile(), 'config.yaml'), 'utf8'))).toEqual({
      model: { provider: 'openai-api', default: 'gpt-5', base_url: 'http://127.0.0.1:41000/v1' },
    });
    expect(await readFile(join(profile(), '.env'), 'utf8')).toBe(
      `OPENAI_API_KEY="${KEY}"\nOPENAI_BASE_URL="http://127.0.0.1:41000/v1"\n`
    );
    if (process.platform !== 'win32') {
      expect((await stat(join(profile(), '.env'))).mode & 0o077).toBe(0);
      expect((await stat(profile())).mode & 0o077).toBe(0);
    }
  });

  it('puts the profile under the machine’s own Hermes home, or the root of the profile it names', async () => {
    const own = join(home, 'elsewhere');
    expect((await prepareHermesProfile(given({ HERMES_HOME: own }), HERMES)).HERMES_HOME).toBe(
      join(own, 'profiles', 'switch-0123456789ab')
    );
    expect(
      (await prepareHermesProfile(given({ HERMES_HOME: join(own, 'profiles', 'work') }), HERMES))
        .HERMES_HOME
    ).toBe(join(own, 'profiles', 'switch-0123456789ab'));
  });

  it('takes a withdrawn login’s key back out of the profile, and runs on the person’s own setup', async () => {
    await prepareHermesProfile(given(), HERMES);
    const env = { HOME: home, [HERMES_PROFILE]: 'switch-0123456789ab' };
    expect(await prepareHermesProfile(env, HERMES)).toBe(env);
    await expect(stat(join(profile(), '.env'))).rejects.toThrow();
  });

  it('on a box, writes the login into the agent’s own home and stops a daemon started on another environment', async () => {
    if (process.platform === 'win32') return;
    const own = join(home, 'agent', 'hermes-home');
    const calls = join(home, 'calls');
    const fake = join(home, 'hermes');
    await writeFile(fake, `#!/bin/sh\necho "$HERMES_HOME $*" >> '${calls}'\n`, { mode: 0o755 });
    const box = (extra: Record<string, string> = {}) =>
      given({
        ...hermesModelEnvironment({
          provider: 'amazon-bedrock',
          key: 'swpg_token',
          model: 'eu.anthropic.claude-sonnet-5',
          region: 'eu-central-1',
          bedrockEndpoint: 'http://127.0.0.1:41000',
          ownHome: own,
        }),
        OPENAI_API_KEY: '',
        ...extra,
      });
    const env = await prepareHermesProfile(box(), fake);
    expect(env.HERMES_HOME).toBe(own);
    expect(env.AWS_BEARER_TOKEN_BEDROCK).toBeUndefined();
    expect(env.AWS_ENDPOINT_URL_BEDROCK_RUNTIME).toBe('http://127.0.0.1:41000');
    expect(await readFile(join(own, '.env'), 'utf8')).toBe(
      'AWS_BEARER_TOKEN_BEDROCK="swpg_token"\n'
    );
    expect(parse(await readFile(join(own, 'config.yaml'), 'utf8'))).toEqual({
      model: { provider: 'bedrock', default: 'eu.anthropic.claude-sonnet-5' },
      bedrock: { region: 'eu-central-1' },
    });
    // The same environment again: the daemon it started stays.
    await prepareHermesProfile(box(), fake);
    // Another endpoint (a restarted controller's gateway): stopped, to start again on it.
    await prepareHermesProfile(
      box({ AWS_ENDPOINT_URL_BEDROCK_RUNTIME: 'http://127.0.0.1:42000' }),
      fake
    );
    expect(await readFile(calls, 'utf8')).toBe(`${own} gateway stop\n${own} gateway stop\n`);
  });

  it('refuses a route with no key, or one this version does not read', async () => {
    await expect(prepareHermesProfile(given({ OPENAI_API_KEY: '' }), HERMES)).rejects.toThrow(
      'not its key'
    );
    await expect(
      prepareHermesProfile(given({ [HERMES_LOGIN_ROUTE]: '{"x":1}' }), HERMES)
    ).rejects.toThrow('does not read');
    await expect(
      prepareHermesProfile(given({ [HERMES_PROFILE]: '../../somewhere' }), HERMES)
    ).rejects.toThrow('not a Hermes profile');
  });
});
