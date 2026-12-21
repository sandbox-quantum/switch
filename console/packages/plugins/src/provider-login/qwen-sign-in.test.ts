import { chmod, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { type SignInPage, startBrowserSignIn } from './browser-sign-in';
import { QWEN_SUBSCRIPTION_FILE } from './qwen-sign-in';

/**
 * Stands in for Qwen Code 0.29.7's `qwen serve`, as far as its sign-in
 * routes go: it prints where it listens, takes only its bearer token, starts
 * a sign-in, names chat.qwen.ai's page with the code in its address on the
 * next ask, and on the one after writes the login file Qwen writes and says
 * `ready`. `FAKE_QWEN_ERROR` makes it end in that error instead.
 */
const FAKE_QWEN = `#!/usr/bin/env node
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const want = 'serve --port 0 --hostname 127.0.0.1 --no-web --require-auth --workspace';
const args = process.argv.slice(2);
if (args.slice(0, 8).join(' ') !== want) { console.log('bad args: ' + args.join(' ')); process.exit(2); }
for (const [name, value] of [['NODE_USE_ENV_PROXY', '1'], ['QWEN_HOME', path.join(process.env.HOME, '.qwen')]])
  if (process.env[name] !== value) { console.log(name + ' is ' + process.env[name]); process.exit(2); }
if (process.env.OPENAI_API_KEY) { console.log("a key of the machine's"); process.exit(2); }
if (!/127\\.0\\.0\\.1/.test(process.env.NO_PROXY || '')) { console.log('loopback goes through the proxy'); process.exit(2); }
const log = process.env.FAKE_QWEN_LOG;
const note = (line) => log && fs.appendFileSync(log, line + '\\n');
let asks = 0;
const server = http.createServer((req, res) => {
  if (req.headers.authorization !== 'Bearer ' + process.env.QWEN_SERVER_TOKEN) { res.writeHead(401); return res.end(); }
  note(req.method + ' ' + req.url);
  const json = (status, body) => { res.writeHead(status, { 'content-type': 'application/json' }); res.end(JSON.stringify(body)); };
  if (req.method === 'POST' && req.url === '/auth/subscription/flows?paywallScene=cli') return json(201, { id: 'flow-1', status: 'waiting' });
  if (req.method === 'DELETE' && req.url === '/auth/subscription/flows/flow-1') { res.writeHead(204); return res.end(); }
  if (req.method === 'GET' && req.url === '/auth/subscription/flows/flow-1') {
    asks += 1;
    const url = 'https://chat.qwen.ai/authorize?user_code=QW-1234&client=cli&entry=qwen_code&paywallScene=cli';
    if (asks === 1) return json(200, { id: 'flow-1', status: 'waiting' });
    if (asks === 2 || process.env.FAKE_QWEN_NEVER) return json(200, { id: 'flow-1', status: 'waiting', authorizationUrl: url });
    if (process.env.FAKE_QWEN_ERROR) return json(200, { id: 'flow-1', status: 'error', errorCode: process.env.FAKE_QWEN_ERROR });
    fs.mkdirSync(process.env.QWEN_HOME, { recursive: true });
    fs.writeFileSync(path.join(process.env.QWEN_HOME, 'subscription_credentials.json'), '{"revision":"r","tokens":{"access_token":"a"}}');
    return json(200, { id: 'flow-1', status: 'ready', authorizationUrl: url, userInfo: { name: 'n' } });
  }
  json(404, { code: 'not_found' });
});
server.listen(0, '127.0.0.1', () => console.log('qwen serve listening on http://127.0.0.1:' + server.address().port + ' (mode=http-bridge)'));
process.on('SIGTERM', () => process.exit(0));
`;

let dir: string;

beforeEach(async () => {
  dir = await mkdtemp(join(tmpdir(), 'qwen-sign-in-test-'));
});

afterEach(async () => {
  await rm(dir, { recursive: true, force: true });
  delete process.env.FAKE_QWEN_ERROR;
  delete process.env.FAKE_QWEN_NEVER;
  delete process.env.FAKE_QWEN_LOG;
});

async function fakeQwen(): Promise<string> {
  const path = join(dir, 'qwen');
  await writeFile(path, FAKE_QWEN);
  await chmod(path, 0o755);
  return path;
}

function start(binaryPath: string, keepLoginFiles: boolean, timeoutMs = 20_000) {
  const pages: SignInPage[] = [];
  const signIn = startBrowserSignIn({
    provider: 'qwen',
    binaryPath,
    timeoutMs,
    signal: new AbortController().signal,
    onPage: (page) => pages.push(page),
    keepLoginFiles,
    env: { OPENAI_API_KEY: '' },
  });
  return { signIn, pages };
}

const unix = process.platform === 'linux' || process.platform === 'darwin';

describe.runIf(unix)("Qwen Code's subscription sign-in", { timeout: 30_000 }, () => {
  it('shows Qwen’s page with its code, and ends with the login file Qwen wrote', async () => {
    process.env.OPENAI_API_KEY = 'a-key-of-the-machines';
    try {
      const { signIn, pages } = start(await fakeQwen(), true);
      await expect(signIn.done).resolves.toEqual({
        kind: 'login-files',
        files: { [QWEN_SUBSCRIPTION_FILE]: '{"revision":"r","tokens":{"access_token":"a"}}' },
      });
      expect(pages).toEqual([
        {
          url: 'https://chat.qwen.ai/authorize?user_code=QW-1234&client=cli&entry=qwen_code&paywallScene=cli',
          userCode: 'QW-1234',
          needsCode: false,
        },
      ]);
    } finally {
      delete process.env.OPENAI_API_KEY;
    }
  });

  it('fails in words of its own when Qwen ends the sign-in, and ends it at Qwen too', async () => {
    process.env.FAKE_QWEN_ERROR = 'expired_token';
    process.env.FAKE_QWEN_LOG = join(dir, 'requests.log');
    const { signIn } = start(await fakeQwen(), true);
    await expect(signIn.done).rejects.toThrow(
      'The code expired before the sign-in was finished. Start it again.'
    );
    expect(await readFile(process.env.FAKE_QWEN_LOG, 'utf8')).toContain(
      'DELETE /auth/subscription/flows/flow-1'
    );
  });

  it('is given up on cancel, ending the sign-in at Qwen', async () => {
    process.env.FAKE_QWEN_NEVER = '1';
    process.env.FAKE_QWEN_LOG = join(dir, 'requests.log');
    const { signIn, pages } = start(await fakeQwen(), true);
    for (let i = 0; i < 400 && pages.length === 0; i++) await new Promise((r) => setTimeout(r, 25));
    expect(pages).toHaveLength(1);
    signIn.cancel('The sign-in was cancelled.');
    await expect(signIn.done).rejects.toThrow('The sign-in was cancelled.');
    expect(await readFile(process.env.FAKE_QWEN_LOG, 'utf8')).toContain('DELETE');
  });

  it('says the daemon’s last words when it does not start', async () => {
    const path = join(dir, 'qwen');
    await writeFile(path, '#!/bin/sh\necho "Unknown command: serve"\nexit 1\n');
    await chmod(path, 0o755);
    const { signIn } = start(path, true);
    await expect(signIn.done).rejects.toThrow(/qwen serve ended \(exit 1\)[\s\S]*Unknown command/);
  });

  it('is offered only on a Switch Cloud box: elsewhere the sign-in is made in Qwen itself', async () => {
    const { signIn } = start(await fakeQwen(), false);
    await expect(signIn.done).rejects.toThrow(/only on a Switch Cloud box/);
  });
});
