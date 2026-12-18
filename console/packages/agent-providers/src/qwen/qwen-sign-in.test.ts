import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import { checkAcpSignIn } from '../acp/acp-adapter';
import { writeNodeCli } from '../testing/node-cli';
import { JsonRpcError } from '../transport/stdio-json-rpc';
import {
  parseQwenSessionNew,
  QWEN_OAUTH_ENDED,
  QWEN_SIGN_IN,
  QWEN_SUBSCRIPTION_SIGNED_OUT,
  qwenAcp,
  qwenAuthTypeArgs,
} from './qwen-acp';

/** What qwen-code 0.26.1 answers `session/new` with when no provider is set up. */
const SIGNED_OUT = {
  code: -32000,
  message: 'Authentication required: Use Qwen Code CLI to authenticate first.',
  data: { authMethods: [{ id: 'openai', name: 'Use OpenAI API key' }] },
};
const EXPIRED = {
  ...SIGNED_OUT,
  message:
    'Authentication required: Authentication failed: Qwen OAuth credentials expired. Please use /auth to re-authenticate with qwen-oauth.',
};
const SESSION = {
  sessionId: 'b8f5f3d4-1c1e-4d0e-9a51-1f8a4f9f2c10',
  models: {
    currentModelId: '$runtime|openai|qwen3-coder-plus(openai)',
    availableModels: [
      { modelId: '$runtime|openai|qwen3-coder-plus(openai)', name: 'qwen3-coder-plus' },
    ],
  },
};

describe('parseQwenSessionNew', () => {
  it('reads a session as signed in, naming its model', () => {
    expect(parseQwenSessionNew(SESSION)).toEqual({
      status: 'authenticated',
      message: 'Signed in to Qwen Code (qwen3-coder-plus).',
      models: [],
    });
  });
  it('reads "Authentication required" as signed out, pointing at a model provider key', () => {
    expect(
      parseQwenSessionNew(new JsonRpcError(SIGNED_OUT.code, SIGNED_OUT.message, SIGNED_OUT.data))
    ).toEqual({ status: 'unauthenticated', message: QWEN_SIGN_IN, models: [] });
    expect(QWEN_SIGN_IN).toBe(
      'Give Qwen Code a model provider key (OpenAI-compatible or Anthropic), or run qwen on this device and connect a provider with an API key or a Qwen Plus or Pro subscription.'
    );
  });
  it("passes on Qwen's reason when the configured sign-in failed", () => {
    expect(
      parseQwenSessionNew(
        new JsonRpcError(
          -32000,
          'Authentication required: Authentication failed: Missing API key for OpenAI-compatible auth. Set the OPENAI_API_KEY environment variable.'
        )
      )
    ).toEqual({
      status: 'unauthenticated',
      message: `${QWEN_SIGN_IN} Qwen Code said: Missing API key for OpenAI-compatible auth. Set the OPENAI_API_KEY environment variable.`,
      models: [],
    });
  });
  it('says Qwen OAuth’s free tier has ended instead of passing on its advice to sign in there again', () => {
    const result = parseQwenSessionNew(new JsonRpcError(EXPIRED.code, EXPIRED.message));
    expect(result).toEqual({ status: 'unauthenticated', message: QWEN_OAUTH_ENDED, models: [] });
    expect(result.message).toContain('free tier, which ended on 2026-04-15');
    // A Qwen Plus or Pro subscription, which signs in through Qwen OAuth too, still works.
    expect(result.message).toContain('a Qwen Plus or Pro subscription');
    expect(result.message).not.toMatch(/\/auth|re-authenticate/);
  });
  it.each([
    ['another protocol error', new JsonRpcError(-32603, 'Internal error')],
    ['a timeout', new Error('Provider request session/new timed out')],
    ['a session without an id', {}],
  ])('reports %s as unknown', (_case, answer) => {
    expect(parseQwenSessionNew(answer).status).toBe('unknown');
  });
});

describe('the Qwen sign-in check', () => {
  const dirs: string[] = [];
  afterEach(async () => {
    await Promise.all(dirs.splice(0).map((dir) => rm(dir, { recursive: true, force: true })));
  });
  /** A qwen that records its arguments and every request, and answers like the real one. */
  async function fakeQwen(sessionNew: { result: unknown } | { error: unknown }) {
    const dir = await mkdtemp(join(tmpdir(), 'qwen-sign-in-'));
    dirs.push(dir);
    const calls = join(dir, 'calls');
    const binaryPath = await writeNodeCli(
      dir,
      'qwen',
      `const fs = require('node:fs');
fs.appendFileSync(${JSON.stringify(calls)}, JSON.stringify(process.argv.slice(2)) + '\\n');
const answers = {
  initialize: { result: { protocolVersion: 1, authMethods: [{ id: 'openai', name: 'Use OpenAI API key' }], agentCapabilities: { loadSession: true } } },
  'session/new': ${JSON.stringify(sessionNew)},
};
require('node:readline').createInterface({ input: process.stdin }).on('line', (line) => {
  const message = JSON.parse(line);
  fs.appendFileSync(${JSON.stringify(calls)}, message.method + '\\n');
  const answer = answers[message.method] ?? { error: { code: -32601, message: 'Method not found' } };
  process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: message.id, ...answer }) + '\\n');
});`
    );
    return {
      binaryPath,
      dir,
      calls: async () => (await readFile(calls, 'utf8')).trim().split('\n'),
    };
  }

  it('starts a session and nothing else, so the check never signs in', async () => {
    const qwen = await fakeQwen({ result: SESSION });
    expect(
      await checkAcpSignIn(qwenAcp, { binaryPath: qwen.binaryPath, cwd: qwen.dir, env: {} })
    ).toMatchObject({ status: 'authenticated' });
    expect(await qwen.calls()).toEqual(['["--acp"]', 'initialize', 'session/new']);
  });

  it('reads the error a signed-out qwen answers session/new with', async () => {
    const qwen = await fakeQwen({ error: SIGNED_OUT });
    expect(
      await checkAcpSignIn(qwenAcp, { binaryPath: qwen.binaryPath, cwd: qwen.dir, env: {} })
    ).toMatchObject({ status: 'unauthenticated' });
    expect(await qwen.calls()).not.toContain('authenticate');
  });
});

describe('the Qwen subscription a Switch Cloud box keeps', () => {
  const dirs: string[] = [];
  afterEach(async () => {
    await Promise.all(dirs.splice(0).map((dir) => rm(dir, { recursive: true, force: true })));
  });
  const TOKENS = { access_token: 'a', refresh_token: 'r', token_type: 'Bearer' };
  /** A home whose ~/.qwen holds a kept subscription sign-in with `tokens`, or none. */
  async function home(tokens: object | null): Promise<string> {
    const dir = await mkdtemp(join(tmpdir(), 'qwen-home-'));
    dirs.push(dir);
    if (tokens) {
      await mkdir(join(dir, '.qwen'));
      await writeFile(
        join(dir, '.qwen', 'subscription_credentials.json'),
        JSON.stringify({ revision: 'r1', tokens })
      );
    }
    return dir;
  }
  const BOX = { SWITCH_QWEN_KEPT_SUBSCRIPTION: '1' };

  it('runs a session on it, where the box keeps one and gives no model provider key', async () => {
    const HOME = await home(TOKENS);
    expect(await qwenAuthTypeArgs({ ...BOX, HOME })).toEqual(['--auth-type', 'qwen-subscription']);
    // Blank keys are no login.
    expect(await qwenAuthTypeArgs({ ...BOX, HOME, OPENAI_API_KEY: '' })).toEqual([
      '--auth-type',
      'qwen-subscription',
    ]);
    // QWEN_HOME, where set, is Qwen's home itself.
    expect(await qwenAuthTypeArgs({ ...BOX, QWEN_HOME: join(HOME, '.qwen') })).toHaveLength(2);
  });

  it('leaves Qwen as it is set up anywhere else: off a box, with no sign-in kept, or with a key given', async () => {
    const HOME = await home(TOKENS);
    expect(await qwenAuthTypeArgs({ HOME })).toEqual([]);
    expect(await qwenAuthTypeArgs({ ...BOX, HOME: await home(null) })).toEqual([]);
    for (const key of ['OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'GEMINI_API_KEY'])
      expect(await qwenAuthTypeArgs({ ...BOX, HOME, [key]: 'swpg_token' }), key).toEqual([]);
  });

  it('is checked with it: signed in where its file holds a token, saying a prompt confirms the plan', async () => {
    const dir = await mkdtemp(join(tmpdir(), 'qwen-sign-in-'));
    dirs.push(dir);
    const calls = join(dir, 'calls');
    const binaryPath = await writeNodeCli(
      dir,
      'qwen',
      `const fs = require('node:fs');
fs.appendFileSync(${JSON.stringify(calls)}, JSON.stringify(process.argv.slice(2)) + '\\n');
require('node:readline').createInterface({ input: process.stdin }).on('line', (line) => {
  const message = JSON.parse(line);
  const result = message.method === 'initialize'
    ? { protocolVersion: 1, authMethods: [], agentCapabilities: {} }
    : ${JSON.stringify(SESSION)};
  process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: message.id, result }) + '\\n');
});`
    );
    const HOME = await home(TOKENS);
    const checked = await checkAcpSignIn(qwenAcp, { binaryPath, cwd: dir, env: { ...BOX, HOME } });
    expect(checked).toMatchObject({ status: 'authenticated' });
    expect(checked.message).toContain('Qwen subscription kept on this machine');
    expect((await readFile(calls, 'utf8')).trim()).toBe(
      '["--acp","--auth-type","qwen-subscription"]'
    );
    // Qwen keeps the file without its tokens once a renewal is refused mid sign-in: signed out.
    const emptied = await home({});
    expect(
      await checkAcpSignIn(qwenAcp, { binaryPath, cwd: dir, env: { ...BOX, HOME: emptied } })
    ).toMatchObject({ status: 'unauthenticated', message: QWEN_SUBSCRIPTION_SIGNED_OUT });
  });
});
