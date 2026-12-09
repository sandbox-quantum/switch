import { existsSync } from 'node:fs';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { basename, join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { verifyClineSignIn } from './cline/cline-adapter';
import { verifyDshSignIn } from './deepseek-harness/deepseek-harness-acp';
import { checkProviderReadiness } from './host/provider-readiness';
import { verifyJunieSignIn } from './junie/junie-adapter';
import { writeNodeCli } from './testing/node-cli';

const FIXTURES = join(import.meta.dirname, 'testing', 'fixtures', 'sign-in');

let dir: string;
beforeEach(async () => {
  dir = await mkdtemp(join(tmpdir(), 'verify-sign-in-'));
});
afterEach(async () => {
  await rm(dir, { recursive: true, force: true });
});

/** A CLI that records its arguments, working folder and `envNames`, then prints `stdout` and `stderr`. */
async function cli(
  name: string,
  out: { stdout: string; stderr?: string; exitCode: number },
  envNames: string[] = []
): Promise<string> {
  return await writeNodeCli(
    dir,
    name,
    `require('node:fs').writeFileSync(${JSON.stringify(join(dir, 'ran.json'))}, JSON.stringify({
  args: process.argv.slice(2),
  cwd: process.cwd(),
  env: Object.fromEntries(${JSON.stringify(envNames)}.map((n) => [n, process.env[n] ?? null])),
}));
process.stdout.write(${JSON.stringify(out.stdout)});
process.stderr.write(${JSON.stringify(out.stderr ?? '')});
process.exit(${out.exitCode});`
  );
}

const ran = async () =>
  JSON.parse(await readFile(join(dir, 'ran.json'), 'utf8')) as {
    args: string[];
    cwd: string;
    env: Record<string, string | null>;
  };
const captured = (path: string) => readFile(join(FIXTURES, path), 'utf8');
const PATH = process.env.PATH ?? '';

describe('a login its check cannot read', () => {
  async function keychainLogin(): Promise<string> {
    const home = join(dir, 'copilot-home');
    await mkdir(home);
    const user = { host: 'https://github.com', login: 'octocat' };
    await writeFile(
      join(home, 'config.json'),
      JSON.stringify({ lastLoggedInUser: user, loggedInUsers: [user] })
    );
    return home;
  }

  it('reads as unconfirmed on a check, and is tried with one prompt when rechecked', async () => {
    const home = await keychainLogin();
    const binaryPath = await cli('copilot', {
      stdout: await captured('copilot/1.0.124/prompt-byok-ok.stdout'),
      exitCode: 0,
    });
    const input = { provider: 'copilot', binaryPath, cwd: dir, env: { PATH, COPILOT_HOME: home } };
    expect((await checkProviderReadiness(input)).status).toBe('unconfirmed');
    await expect(readFile(join(dir, 'ran.json'))).rejects.toThrow();
    expect(await checkProviderReadiness({ ...input, verify: true })).toMatchObject({
      status: 'authenticated',
      message: 'Signed in, and answered a test prompt.',
    });
    expect((await ran()).args[0]).toBe('-p');
  });

  it('is shown as not working when the prompt is refused, with Copilot’s reason', async () => {
    const home = await keychainLogin();
    const binaryPath = await cli('copilot', {
      stdout: await captured('copilot/1.0.124/prompt-signed-out.stdout'),
      stderr: await captured('copilot/1.0.124/prompt-signed-out.stderr'),
      exitCode: 1,
    });
    expect(
      await checkProviderReadiness({
        provider: 'copilot',
        binaryPath,
        cwd: dir,
        env: { PATH, COPILOT_HOME: home },
        verify: true,
      })
    ).toMatchObject({ status: 'unauthenticated' });
  });
});

describe('Cline’s test prompt', () => {
  it('signs in as ACP would, in this process rather than its background hub, with no update', async () => {
    const binaryPath = await cli(
      'cline',
      { stdout: await captured('cline/3.0.76/prompt-cline-key-rejected.stdout'), exitCode: 1 },
      ['CLINE_SESSION_BACKEND_MODE', 'CLINE_NO_AUTO_UPDATE']
    );
    const result = await verifyClineSignIn({
      binaryPath,
      cwd: dir,
      env: { PATH, CLINE_API_KEY: 'placeholder' },
    });
    expect(result?.status).toBe('unauthenticated');
    const run = await ran();
    expect(run.env).toEqual({ CLINE_SESSION_BACKEND_MODE: 'local', CLINE_NO_AUTO_UPDATE: '1' });
    expect(run.args.slice(0, 8)).toEqual([
      '--json',
      '--auto-approve',
      'false',
      '--timeout',
      '40',
      '--provider',
      'cline',
      '--cwd',
    ]);
  });

  it('tries the provider and model CLINE_PROVIDER and CLINE_MODEL pick, as ACP runs on', async () => {
    const binaryPath = await cli('cline', {
      stdout: await captured('cline/3.0.76/prompt-ok.stdout'),
      exitCode: 0,
    });
    const result = await verifyClineSignIn({
      binaryPath,
      cwd: dir,
      env: {
        PATH,
        CLINE_API_KEY: 'placeholder',
        CLINE_PROVIDER: 'bedrock',
        CLINE_MODEL: 'anthropic.claude-sonnet-5',
      },
    });
    expect(result?.status).toBe('authenticated');
    const { args } = await ran();
    expect(args[args.indexOf('--provider') + 1]).toBe('bedrock');
    expect(args[args.indexOf('--model') + 1]).toBe('anthropic.claude-sonnet-5');
  });

  it('has nothing to try when ACP has no sign-in to use', async () => {
    const binaryPath = await cli('cline', { stdout: '', exitCode: 0 });
    const settings = join(dir, 'providers.json');
    await writeFile(settings, await captured('cline/3.0.76/providers-openai-compatible.txt'));
    expect(
      await verifyClineSignIn({
        binaryPath,
        cwd: dir,
        env: { PATH, CLINE_PROVIDER_SETTINGS_PATH: settings },
      })
    ).toBeNull();
    await expect(readFile(join(dir, 'ran.json'))).rejects.toThrow();
  });
});

describe('Junie’s test prompt', () => {
  it('runs a task in an empty folder of its own for a key, with no update check', async () => {
    const binaryPath = await cli(
      'junie',
      { stdout: await captured('junie/26.12.1/task-malformed-key.stdout'), exitCode: 1 },
      ['JUNIE_SKIP_UPDATE_CHECK']
    );
    const result = await verifyJunieSignIn({
      binaryPath,
      cwd: dir,
      env: { PATH, JUNIE_API_KEY: 'placeholder' },
    });
    expect(result?.status).toBe('unauthenticated');
    const run = await ran();
    expect(run.env.JUNIE_SKIP_UPDATE_CHECK).toBe('1');
    expect(run.args).toContain('--output-format');
    const project = run.args[run.args.indexOf('--project') + 1]!;
    expect(basename(project)).toMatch(/^junie-test-prompt-/);
    expect(basename(run.cwd)).toBe(basename(project));
    // Removed once the task has answered.
    expect(existsSync(project)).toBe(false);
  });

  it('has nothing to try for a JetBrains account, which its check already asked about', async () => {
    const binaryPath = await cli('junie', { stdout: '', exitCode: 0 });
    expect(await verifyJunieSignIn({ binaryPath, cwd: dir, env: { PATH } })).toBeNull();
  });
});

describe('DeepSeek Harness’s test prompt', () => {
  it('runs one task through its headless profile', async () => {
    const binaryPath = await cli('dsh', {
      stdout: await captured('deepseek-harness/0.2.2-rc.5/headless-ok.stdout'),
      exitCode: 0,
    });
    expect(
      await verifyDshSignIn({ binaryPath, cwd: dir, env: { PATH, DEEPSEEK_API_KEY: 'x' } })
    ).toMatchObject({ status: 'authenticated' });
    expect((await ran()).args.slice(0, 3)).toEqual(['--profile', 'headless', '--json']);
  });
});
