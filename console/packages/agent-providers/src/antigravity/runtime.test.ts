import { mkdtemp, readFile, rm, writeFile, mkdir } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, expect, it, vi } from 'vitest';
import * as catalogRelay from './model-catalog-relay';
import {
  antigravityLaunch,
  antigravityProfile,
  antigravitySignedIn,
  isLegacyAntigravityRuntime,
  loggedModelCatalogReports,
  signsInWithAdc,
} from './runtime';

const roots: string[] = [];
afterEach(async () => {
  await Promise.all(roots.splice(0).map((root) => rm(root, { recursive: true, force: true })));
});

it('runs agy as `agy acp` in the user’s own profile, on every OS', async () => {
  for (const binaryPath of [
    'agy',
    '/home/u/.local/bin/agy',
    '/Users/u/.local/bin/agy',
    'C:\\Users\\u\\AppData\\Local\\agy\\bin\\agy.exe',
  ]) {
    const launch = await antigravityLaunch({
      binaryPath,
      cwd: '/work',
      env: { HOME: '/home/u', PATH: '/usr/bin' },
      mcpServers: {},
    });
    expect(launch).toEqual({
      command: binaryPath,
      args: ['acp'],
      env: { HOME: '/home/u', PATH: '/usr/bin', BROWSER: 'false' },
    });
  }
});

it('adds the folder holding the session skills, at `.agents/skills` inside it, to agy’s workspace', async () => {
  const skillsDir = join('/session', 'switch-skills', '.agents', 'skills');
  const launch = await antigravityLaunch({ binaryPath: 'agy', cwd: '/work', env: {}, skillsDir });
  expect(launch.args).toEqual(['acp', '--add-dir', join('/session', 'switch-skills')]);
});

it('turns agy’s terminal sandbox on or off as the agent’s setting says, and leaves it to agy when unset', async () => {
  const launch = (settings?: Record<string, string>) =>
    antigravityLaunch({
      binaryPath: 'agy',
      cwd: '/work',
      env: {},
      ...(settings ? { settings } : {}),
    });
  expect((await launch({ sandbox: 'true' })).args).toEqual(['acp', '--sandbox']);
  expect((await launch({ sandbox: 'false' })).args).toEqual(['acp', '--sandbox=false']);
  expect((await launch({ effort: 'high' })).args).toEqual(['acp']);
  expect((await launch()).args).toEqual(['acp']);
  await expect(launch({ sandbox: 'on' })).rejects.toThrow(
    "Antigravity's terminal sandbox setting is 'on', not true or false."
  );
});

it('refuses a terminal sandbox setting on the legacy runtime, which has no such flag', async () => {
  await expect(
    antigravityLaunch({
      binaryPath: '/home/u/.local/bin/antigravity-acp',
      cwd: '/work',
      env: { HOME: '/home/u' },
      settings: { sandbox: 'false' },
    })
  ).rejects.toThrow('which only Google’s agy CLI takes. Install agy, or clear the setting.');
});

it('sends a Vertex AI agy’s model catalog calls through a relay that lives as long as the process', async () => {
  const env = {
    HOME: '/home/u',
    AGY_ADC_AUTH: 'true',
    GOOGLE_CLOUD_PROJECT: 'p',
    GOOGLE_APPLICATION_CREDENTIALS: '/state/google-credentials.json',
  };
  const launch = await antigravityLaunch({ binaryPath: 'agy', cwd: '/work', env, mcpServers: {} });
  const relay = launch.env.BAICODE_MANAGEMENT_ENDPOINT_URL;
  expect(relay).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
  expect(launch).toEqual({
    command: 'agy',
    args: ['acp'],
    env: { ...env, BROWSER: 'false', BAICODE_MANAGEMENT_ENDPOINT_URL: relay },
    cleanup: expect.any(Function),
  });
  await launch.cleanup!();
  await expect(fetch(`${relay}/v1beta:fetchDefaultConfig`)).rejects.toThrow();
});

it('gives no relay to agy signed in any other way, to one pointed elsewhere on purpose, or to the legacy runtime', async () => {
  for (const env of [
    { AGY_ADC_AUTH: 'false' } as Record<string, string>,
    { AGY_ADC_AUTH: 'true', BAICODE_MANAGEMENT_ENDPOINT_URL: 'https://example.test' },
    { AGY_ADC_AUTH: 'true', BAICODE_ENDPOINT_URL: 'https://example.test' },
  ]) {
    const launch = await antigravityLaunch({
      binaryPath: 'agy',
      cwd: '/work',
      env,
      mcpServers: {},
    });
    expect(launch).toEqual({ command: 'agy', args: ['acp'], env: { ...env, BROWSER: 'false' } });
  }
  const profile = await mkdtemp(join(tmpdir(), 'antigravity-profile-'));
  roots.push(profile);
  const legacy = await antigravityLaunch({
    binaryPath: '/home/u/.local/bin/antigravity-acp',
    cwd: '/work',
    env: { AGY_ADC_AUTH: 'true', GEMINI_HOME: profile },
    mcpServers: {},
  });
  expect(legacy.env.BAICODE_MANAGEMENT_ENDPOINT_URL).toBeUndefined();
  expect(legacy.cleanup).toBeUndefined();
});

it('logs what the relay reports: a refused catalog as a warning naming the project, its own failure as an error', () => {
  const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
  const error = vi.spyOn(console, 'error').mockImplementation(() => {});
  const reports = loggedModelCatalogReports({ GOOGLE_CLOUD_PROJECT: 'p' });
  reports.refused();
  expect(warn).toHaveBeenCalledWith(expect.stringContaining('for Vertex AI project p'));
  expect(warn).toHaveBeenCalledWith(
    expect.stringContaining('roles/serviceusage.serviceUsageConsumer')
  );
  reports.failed(new Error('accept EMFILE'));
  expect(error).toHaveBeenCalledWith("Antigravity's model catalog relay failed: accept EMFILE");
  reports.skipped('a reason');
  expect(warn).toHaveBeenLastCalledWith(
    expect.stringMatching(
      /^Antigravity runs without Switch's model catalog relay: a reason\. .*for Vertex AI project p.*roles\/serviceusage\.serviceUsageConsumer/
    )
  );
  vi.restoreAllMocks();
});

it('runs a Vertex AI agy behind a proxy without the relay, saying why, on a Node that cannot proxy its calls', async () => {
  vi.spyOn(catalogRelay, 'nodeFollowsProxySettings').mockReturnValue(false);
  const start = vi.spyOn(catalogRelay, 'startModelCatalogRelay');
  const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
  const env = { AGY_ADC_AUTH: 'true', HTTPS_PROXY: 'http://proxy.test:3128' };
  const launch = await antigravityLaunch({ binaryPath: 'agy', cwd: '/work', env, mcpServers: {} });
  expect(launch).toEqual({ command: 'agy', args: ['acp'], env: { ...env, BROWSER: 'false' } });
  expect(start).not.toHaveBeenCalled();
  expect(warn).toHaveBeenCalledWith(
    expect.stringContaining('agy reaches Google through a proxy (HTTPS_PROXY)')
  );
  vi.restoreAllMocks();
});

it('gives a Vertex AI agy behind a proxy the relay, with the proxy, on a Node that can proxy its calls', async () => {
  vi.spyOn(catalogRelay, 'nodeFollowsProxySettings').mockReturnValue(true);
  const start = vi.spyOn(catalogRelay, 'startModelCatalogRelay');
  const env = { AGY_ADC_AUTH: 'true', HTTPS_PROXY: 'http://proxy.test:3128' };
  const launch = await antigravityLaunch({ binaryPath: 'agy', cwd: '/work', env, mcpServers: {} });
  expect(launch.env.BAICODE_MANAGEMENT_ENDPOINT_URL).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
  expect(start).toHaveBeenCalledWith(expect.objectContaining({ env }));
  await launch.cleanup!();
  vi.restoreAllMocks();
});

it('reads AGY_ADC_AUTH as agy does', () => {
  for (const value of ['true', 'TRUE', 'True', '1', 't', 'T'])
    expect(signsInWithAdc({ AGY_ADC_AUTH: value })).toBe(true);
  for (const value of ['', 'false', '0', 'yes', 'tRUE'])
    expect(signsInWithAdc({ AGY_ADC_AUTH: value })).toBe(false);
  expect(signsInWithAdc({})).toBe(false);
});

it('refuses the Antigravity IDE launcher, which would take `acp` for a folder to open', async () => {
  for (const binaryPath of [
    'antigravity',
    '/usr/bin/antigravity',
    'C:\\Users\\u\\AppData\\Local\\Programs\\Antigravity\\bin\\antigravity.cmd',
  ])
    await expect(
      antigravityLaunch({ binaryPath, cwd: '/work', env: {}, mcpServers: {} })
    ).rejects.toThrow('Antigravity IDE launcher');
});

it('tells a legacy wrapper install from Google’s agy', () => {
  expect(isLegacyAntigravityRuntime('/home/u/.local/bin/antigravity-acp')).toBe(true);
  expect(isLegacyAntigravityRuntime('/opt/acp/agy_acp_server.par')).toBe(true);
  expect(isLegacyAntigravityRuntime('C:\\Users\\u\\AppData\\Local\\agy\\bin\\agy.exe')).toBe(false);
  expect(isLegacyAntigravityRuntime('agy')).toBe(false);
});

it('records the auth type where every Antigravity ACP version reads it, keeping one already there', async () => {
  const profile = await mkdtemp(join(tmpdir(), 'antigravity-profile-'));
  roots.push(profile);
  await mkdir(join(profile, 'antigravity-acp'), { recursive: true });
  await writeFile(join(profile, 'antigravity-acp', 'settings.json'), '{"auth":{"type":"kept"}}');
  await antigravityLaunch({
    binaryPath: '/home/u/.local/bin/antigravity-acp',
    cwd: profile,
    env: { GEMINI_HOME: profile, PATH: '/usr/bin:/bin' },
    mcpServers: {},
  });
  expect(JSON.parse(await readFile(join(profile, 'settings.json'), 'utf8'))).toEqual({
    auth: { type: 'oauth-personal' },
  });
  expect(await readFile(join(profile, 'antigravity-acp', 'settings.json'), 'utf8')).toBe(
    '{"auth":{"type":"kept"}}'
  );
});

it('counts a profile as signed in by the token --login writes, with a refresh token', async () => {
  const profile = await mkdtemp(join(tmpdir(), 'antigravity-token-'));
  roots.push(profile);
  expect(await antigravitySignedIn(profile)).toBe(false);
  await mkdir(join(profile, 'antigravity-acp'), { recursive: true });
  await writeFile(join(profile, 'antigravity-acp', 'acp_token.json'), '{"access_token":"a"}');
  expect(await antigravitySignedIn(profile)).toBe(false);
  await writeFile(
    join(profile, 'antigravity-acp', 'acp_token.json'),
    '{"access_token":"a","refresh_token":"r"}'
  );
  expect(await antigravitySignedIn(profile)).toBe(true);
  expect(antigravityProfile({ GEMINI_HOME: profile, HOME: '/home/x' })).toBe(profile);
});
