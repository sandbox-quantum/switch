import { readFileSync } from 'node:fs';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { writeNodeCli } from '../testing/node-cli';
import { checkPiSignIn, parsePiModelList, PI_SIGN_IN_REQUIRED } from './sign-in';

// What Pi 1.5.0 printed, signed in to Mistral (two of its rows) and to nothing.
const TABLE = [
  'provider  model                     context  max-out  thinking  images',
  'mistral   devstral-medium-latest    262.1K   262.1K   no        no    ',
  'mistral   mistral-medium-latest     262.1K   262.1K   yes       yes   ',
  '',
].join('\n');
const NO_MODELS = [
  'No models available. Use /login to log into a provider via OAuth or API key. See:',
  '  /opt/node/lib/node_modules/@earendil-works/pi-coding-agent/docs/providers.md',
  '  /opt/node/lib/node_modules/@earendil-works/pi-coding-agent/docs/models.md',
  '',
].join('\n');

describe('reading what pi --list-models prints', () => {
  it('is signed in to every provider with a model listed', () => {
    expect(parsePiModelList(TABLE)).toEqual({
      status: 'authenticated',
      message: 'Signed in to mistral.',
      models: [],
    });
    expect(
      parsePiModelList(
        `${TABLE}openai    gpt-5.1                   400K     128K     yes       yes   \n`
      ).message
    ).toBe('Signed in to mistral, openai.');
  });

  it('says how to sign in within what a device’s status carries, and never through a Claude subscription', () => {
    expect(PI_SIGN_IN_REQUIRED.length).toBeLessThanOrEqual(300);
    expect(PI_SIGN_IN_REQUIRED).not.toContain('/login');
    expect(PI_SIGN_IN_REQUIRED).toContain('not a Claude subscription');
  });

  it('is signed out when Pi has no model it can use', () => {
    expect(parsePiModelList(NO_MODELS)).toMatchObject({
      status: 'unauthenticated',
      message: PI_SIGN_IN_REQUIRED,
    });
  });

  it('does not know, and says what Pi said, for anything else', () => {
    expect(parsePiModelList('', 'Error: Cannot find module "@earendil-works/pi-ai"\n')).toEqual({
      status: 'unknown',
      message:
        'Pi did not list the models it can use ("Error: Cannot find module "@earendil-works/pi-ai"").',
      models: [],
    });
  });
});

describe('checking the sign-in', () => {
  let dir: string;
  beforeEach(async () => {
    dir = await mkdtemp(join(tmpdir(), 'pi-sign-in-'));
  });
  afterEach(async () => {
    await rm(dir, { recursive: true, force: true });
  });

  const FIXTURES = join(import.meta.dirname, '../testing/fixtures/sign-in/pi/1.8.0');
  const captured = (name: string) => readFileSync(join(FIXTURES, name), 'utf8');

  /**
   * A `pi` that answers `--list-models` offline with `models`, and
   * `auth check` with `checks[provider]` and the exit code Pi gives it, and
   * records every run.
   */
  async function pi(models: string, checks: Record<string, string> = {}): Promise<string> {
    return await writeNodeCli(
      dir,
      'pi',
      `const fs = require('node:fs');
const args = process.argv.slice(2);
fs.appendFileSync(${JSON.stringify(join(dir, 'runs'))}, args.join(' ') + '\\n');
if (process.env.PI_OFFLINE !== '1') process.exit(3);
if (args.join(' ') === '--list-models') {
  process.stdout.write(${JSON.stringify(models)});
  process.exit(0);
}
const checks = ${JSON.stringify(checks)};
if (args[0] === 'auth' && args[1] === 'check' && args.includes('--no-refresh') && args.includes('--json')) {
  const answer = checks[args[args.indexOf('--provider') + 1]] ?? '{"status":"not_ready","provider":"x","reason":"provider_not_found"}';
  process.stdout.write(answer);
  const status = JSON.parse(answer).status;
  process.exit(status === 'ready' ? 0 : status === 'invalid' ? 2 : 1);
}
console.error('unexpected: ' + args.join(' '));
process.exit(2);`
    );
  }

  const runs = async () => (await readFile(join(dir, 'runs'), 'utf8')).trim().split('\n');

  it('asks pi auth check about each provider it lists models for, offline, starting no login', async () => {
    const binaryPath = await pi(TABLE, {
      mistral: '{"status":"ready","provider":"mistral","authType":"api_key"}',
    });
    expect(
      await checkPiSignIn({ binaryPath, cwd: dir, env: { PATH: process.env.PATH ?? '' } })
    ).toEqual({
      status: 'authenticated',
      message: 'Signed in to mistral with an API key.',
      models: [],
    });
    expect(await runs()).toEqual([
      '--list-models',
      'auth check --provider mistral --json --no-refresh',
    ]);
  });

  it('reads what Pi 1.8.0 answered for a provider with a key', async () => {
    const binaryPath = await pi(captured('list-models-anthropic.stdout'), {
      anthropic: captured('auth-check-ready-api-key.stdout'),
    });
    expect(
      await checkPiSignIn({ binaryPath, cwd: dir, env: { PATH: process.env.PATH ?? '' } })
    ).toMatchObject({
      status: 'authenticated',
      message: 'Signed in to anthropic with an API key.',
    });
  });

  it('reads a signed-out Pi', async () => {
    const binaryPath = await pi(NO_MODELS, { anthropic: captured('auth-check-not-ready.stdout') });
    expect(
      await checkPiSignIn({ binaryPath, cwd: dir, env: { PATH: process.env.PATH ?? '' } })
    ).toMatchObject({
      status: 'unauthenticated',
      message: PI_SIGN_IN_REQUIRED,
    });
  });

  it('says so when its credentials file can’t be read, which lists no models either', async () => {
    const binaryPath = await pi(NO_MODELS, { anthropic: captured('auth-check-invalid.stdout') });
    const result = await checkPiSignIn({
      binaryPath,
      cwd: dir,
      env: { PATH: process.env.PATH ?? '' },
    });
    expect(result.status).toBe('unauthenticated');
    expect(result.message).toContain('invalid_state');
    // Never "sign in again": Pi's own sign-in offers a Claude subscription.
    expect(result.message).not.toMatch(/sign in again|\/login/);
    expect(result.message).toContain(PI_SIGN_IN_REQUIRED);
  });

  it('does not take an auth check it cannot read for signed in', async () => {
    const binaryPath = await pi(TABLE, { mistral: 'Usage: pi [options]' });
    expect(
      await checkPiSignIn({ binaryPath, cwd: dir, env: { PATH: process.env.PATH ?? '' } })
    ).toMatchObject({ status: 'unknown' });
  });
});
