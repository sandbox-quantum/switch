import { existsSync } from 'node:fs';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { basename, join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { verifyClineSignIn } from './cline/cline-adapter';
import {
  DSH_SAVED_CREDENTIALS_PATCH,
  verifyDshSignIn,
} from './deepseek-harness/deepseek-harness-acp';
import { DSH_LOGIN_ROUTE, dshRoutePatch } from './deepseek-harness/login-route';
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
      ['JUNIE_SKIP_UPDATE_CHECK', 'JUNIE_HOME']
    );
    const result = await verifyJunieSignIn({
      binaryPath,
      cwd: dir,
      env: { PATH, HOME: join(dir, 'home'), JUNIE_API_KEY: 'placeholder' },
    });
    expect(result?.status).toBe('unauthenticated');
    const run = await ran();
    expect(run.env.JUNIE_SKIP_UPDATE_CHECK).toBe('1');
    // In the home it was given, not the one the user database names.
    if (process.platform !== 'win32') expect(run.env.JUNIE_HOME).toBe(join(dir, 'home', '.junie'));
    expect(run.args).toContain('--output-format');
    const project = run.args[run.args.indexOf('--project') + 1]!;
    expect(basename(project)).toMatch(/^junie-test-prompt-/);
    expect(basename(run.cwd)).toBe(basename(project));
    // Removed once the task has answered.
    expect(existsSync(project)).toBe(false);
  });

  it('gives a provider key of its own the model a session would run on, which a task does not pick', async () => {
    const session = JSON.stringify(
      (await captured('junie/26.12.1/acp-anthropic-key.jsonl'))
        .split('\n')
        .filter(Boolean)
        .map((line) => JSON.parse(line) as { id?: number })
        .find((line) => line.id === 2)
    );
    const ok = await captured('junie/26.12.1/task-ok.stdout');
    const noModel = await captured('junie/26.12.1/task-no-sign-in.stdout');
    const binaryPath = await writeNodeCli(
      dir,
      'junie',
      `const { writeFileSync } = require('node:fs');
       if (process.argv.includes('--acp=true')) {
         require('node:readline').createInterface({ input: process.stdin }).on('line', (line) => {
           const { id, method } = JSON.parse(line);
           if (method === 'initialize')
             process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id, result: { protocolVersion: 1, authMethods: [] } }) + '\\n');
           if (method === 'session/new')
             process.stdout.write(JSON.stringify({ ...${session}, id }) + '\\n');
         });
       } else {
         writeFileSync(${JSON.stringify(join(dir, 'ran.json'))}, JSON.stringify({ args: process.argv.slice(2), cwd: process.cwd(), env: { JUNIE_MODEL: process.env.JUNIE_MODEL ?? null } }));
         process.stdout.write(process.env.JUNIE_MODEL ? ${JSON.stringify(ok)} : ${JSON.stringify(noModel)});
       }`
    );
    const result = await verifyJunieSignIn({
      binaryPath,
      cwd: dir,
      env: {
        PATH,
        JUNIE_API_KEY: '',
        JUNIE_ANTHROPIC_API_KEY: 'placeholder',
        JUNIE_LLM_PROVIDER: 'anthropic',
      },
    });
    expect(result?.status).toBe('authenticated');
    expect((await ran()).env.JUNIE_MODEL).toBe('claude-sonnet-5');
  });

  it('has nothing to try for a JetBrains account, which its check already asked about', async () => {
    const binaryPath = await cli('junie', { stdout: '', exitCode: 0 });
    expect(await verifyJunieSignIn({ binaryPath, cwd: dir, env: { PATH } })).toBeNull();
  });
});

describe('DeepSeek Harness’s test prompt', () => {
  it('runs one task through its headless profile, with its saved credentials on', async () => {
    const binaryPath = await cli('dsh', {
      stdout: await captured('deepseek-harness/0.2.2-rc.5/headless-ok.stdout'),
      exitCode: 0,
    });
    expect(
      await verifyDshSignIn({
        binaryPath,
        cwd: dir,
        env: { PATH, HOME: dir, DEEPSEEK_API_KEY: 'x' },
      })
    ).toMatchObject({ status: 'authenticated' });
    const { args } = await ran();
    expect([...args.slice(0, 3), ...args.slice(4, 5)]).toEqual([
      '--profile',
      'headless',
      '--patch',
      '--json',
    ]);
    // The headless profile ships with them off; the sessions read them first.
    expect(await readFile(args[3]!, 'utf8')).toBe(DSH_SAVED_CREDENTIALS_PATCH);
  });

  it('keeps the check’s warning that a saved key is used over the given one, once the key answers', async () => {
    const binaryPath = await cli('dsh', {
      stdout: await captured('deepseek-harness/0.2.2-rc.5/headless-ok.stdout'),
      exitCode: 0,
    });
    await mkdir(join(dir, '.dsh'));
    await writeFile(
      join(dir, '.dsh', '.credentials.yaml'),
      'version: 1\nrefs:\n  DEEPSEEK_API_KEY: sk-saved-placeholder\n',
      { mode: 0o600 }
    );
    const result = await checkProviderReadiness({
      provider: 'deepseek-harness',
      binaryPath,
      cwd: dir,
      env: { PATH, HOME: dir, DEEPSEEK_API_KEY: 'sk-given-placeholder' },
      verify: true,
    });
    expect(result).toMatchObject({
      status: 'authenticated',
      message: 'Signed in, and answered a test prompt.',
      warning: expect.stringContaining('not the DEEPSEEK_API_KEY it was given'),
    });
  });

  it('runs it along a model provider route given through Switch, saying a refusal is its key', async () => {
    const binaryPath = await cli('dsh', {
      stdout: await captured('deepseek-harness/0.2.2-rc.5/headless-route-bad-key.stdout'),
      stderr: await captured('deepseek-harness/0.2.2-rc.5/headless-route-bad-key.stderr'),
      exitCode: 1,
    });
    const route = { provider: 'amazon-bedrock' as const, model: 'eu.anthropic.claude-sonnet-5' };
    expect(
      await verifyDshSignIn({
        binaryPath,
        cwd: dir,
        env: {
          PATH,
          HOME: dir,
          AWS_BEARER_TOKEN_BEDROCK: 'placeholder',
          AWS_REGION: 'eu-central-1',
          [DSH_LOGIN_ROUTE]: JSON.stringify(route),
        },
      })
    ).toMatchObject({
      status: 'unauthenticated',
      message: expect.stringContaining('Give it a key that works.'),
    });
    const { args } = await ran();
    expect(args.filter((arg) => arg === '--patch')).toHaveLength(2);
    expect(await readFile(args[5]!, 'utf8')).toBe(dshRoutePatch(route));
  });
});
