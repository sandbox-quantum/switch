import { spawn } from 'node:child_process';
import { createServer } from 'node:net';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const STUB_PATH = resolve(
  dirname(fileURLToPath(import.meta.url)),
  '../tooling/gateway-stub/stub.mjs'
);

async function getFreePort(): Promise<number> {
  return new Promise((resolvePort, reject) => {
    const srv = createServer();
    srv.once('error', reject);
    srv.listen(0, '127.0.0.1', () => {
      const addr = srv.address();
      const port = typeof addr === 'object' && addr ? addr.port : 0;
      srv.close((err) => (err ? reject(err) : resolvePort(port)));
    });
  });
}

describe('gateway-stub', () => {
  it('rejects malformed percent-encoded paths without crashing and continues serving valid routes', async () => {
    const port = await getFreePort();
    const child = spawn(process.execPath, [STUB_PATH], {
      env: { ...process.env, STUB_PORT: String(port), STUB_HOST: '127.0.0.1', STUB_LOG: '' },
      stdio: ['ignore', 'pipe', 'pipe'],
    });

    try {
      await new Promise<void>((resolveReady, rejectReady) => {
        let stderr = '';
        child.once('exit', (code) => {
          rejectReady(new Error(`stub exited early with code ${code}: ${stderr}`));
        });
        child.stderr.on('data', (chunk: Buffer) => {
          stderr += chunk.toString('utf8');
          if (stderr.includes('gateway stub on http://')) resolveReady();
        });
      });

      const base = `http://127.0.0.1:${port}`;

      const malformed = await fetch(`${base}/%FF`);
      expect(malformed.status).toBe(400);
      const malformedBody = (await malformed.json()) as { error?: { type?: string } };
      expect(malformedBody.error?.type).toBe('bad_request');

      const badPost = await fetch(`${base}/messages/%C0%AF`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ model: 'claude-sonnet-5' }),
      });
      expect(badPost.status).toBe(400);

      const models = await fetch(`${base}/v1/models`);
      expect(models.status).toBe(200);

      const converse = await fetch(
        `${base}/model/anthropic.claude-sonnet-4-20250514-v1%3A0/converse`,
        {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({}),
        }
      );
      expect(converse.status).toBe(200);
    } finally {
      child.kill('SIGTERM');
      await new Promise((resolveExit) => child.once('exit', resolveExit));
    }
  });
});
