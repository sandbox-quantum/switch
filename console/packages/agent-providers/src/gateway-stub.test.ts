import { spawn } from 'node:child_process';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { createServer as createHttpServer, request as httpRequest } from 'node:http';
import { createServer } from 'node:net';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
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

  it('refuses path traversal attempts across the forwarding prefix while forwarding legitimate model routes', async () => {
    const forwarded: { method?: string; url?: string; auth?: string }[] = [];
    const upstream = createHttpServer((req, res) => {
      forwarded.push({
        method: req.method,
        url: req.url,
        auth: req.headers.authorization,
      });
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ ok: true }));
    });
    const upstreamPort = await new Promise<number>((resolvePort, reject) => {
      upstream.once('error', reject);
      upstream.listen(0, '127.0.0.1', () => {
        const addr = upstream.address();
        resolvePort(typeof addr === 'object' && addr ? addr.port : 0);
      });
    });

    const tempDir = mkdtempSync(join(tmpdir(), 'gateway-stub-test-'));
    const keyFile = join(tempDir, 'forward.key');
    writeFileSync(keyFile, 'real-forward-secret\n', 'utf8');

    const port = await getFreePort();
    const child = spawn(process.execPath, [STUB_PATH], {
      env: {
        ...process.env,
        STUB_PORT: String(port),
        STUB_HOST: '127.0.0.1',
        STUB_LOG: '',
        STUB_FORWARD_ORIGIN: `http://127.0.0.1:${upstreamPort}`,
        STUB_FORWARD_KEY_FILE: keyFile,
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    });

    const sendRaw = (path: string) =>
      new Promise<{ status: number; body: string }>((resolveReq, rejectReq) => {
        const req = httpRequest(
          {
            host: '127.0.0.1',
            port,
            method: 'POST',
            path,
            headers: { 'content-type': 'application/json' },
          },
          (res) => {
            let data = '';
            res.setEncoding('utf8');
            res.on('data', (chunk) => {
              data += chunk;
            });
            res.on('end', () => resolveReq({ status: res.statusCode ?? 0, body: data }));
          }
        );
        req.on('error', rejectReq);
        req.end(JSON.stringify({ query: 'data' }));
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

      for (const badPath of [
        '/model/%2e%2e/v1/organizations',
        '/model/..%2fv1/organizations',
        '/model/%2e%2e%2fv1/organizations',
        '/model/%252e%252e/v1/organizations',
        '/model/..%5cv1/organizations',
        '/t/stubkey-token/model/%2e%2e/v1/organizations',
        '/t/stubkey-token/model/..%2fv1/organizations',
      ]) {
        const res = await sendRaw(badPath);
        expect(res.status, badPath).toBe(400);
      }
      expect(forwarded).toEqual([]);

      const okRes = await sendRaw('/model/anthropic.claude-sonnet-4-20250514-v1%3A0/converse');
      expect(okRes.status).toBe(200);
      expect(forwarded).toEqual([
        {
          method: 'POST',
          url: '/model/anthropic.claude-sonnet-4-20250514-v1%3A0/converse',
          auth: 'Bearer real-forward-secret',
        },
      ]);
    } finally {
      child.kill('SIGTERM');
      await new Promise<void>((resolveClose) => upstream.close(() => resolveClose()));
      rmSync(tempDir, { recursive: true, force: true });
    }
  });

  it('enforces STUB_REFUSE on percent-encoded and token-prefixed routes while allowing non-matching routes', async () => {
    const port = await getFreePort();
    const child = spawn(process.execPath, [STUB_PATH], {
      env: {
        ...process.env,
        STUB_PORT: String(port),
        STUB_HOST: '127.0.0.1',
        STUB_LOG: '',
        STUB_REFUSE: '^/foundation-models$',
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    });

    const getRaw = (path: string) =>
      new Promise<{ status: number; body: string }>((resolveReq, rejectReq) => {
        const req = httpRequest(
          {
            host: '127.0.0.1',
            port,
            method: 'GET',
            path,
          },
          (res) => {
            let data = '';
            res.setEncoding('utf8');
            res.on('data', (chunk) => {
              data += chunk;
            });
            res.on('end', () => resolveReq({ status: res.statusCode ?? 0, body: data }));
          }
        );
        req.on('error', rejectReq);
        req.end();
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

      for (const refusedPath of [
        '/foundation-models',
        '/%66oundation-models',
        '/foundation-%6dodels',
        '/foundation-models/',
        '/%66oundation-models/',
        '/t/stubkey-token/%66oundation-models',
        '/%74/stubkey-token/%66oundation-models',
      ]) {
        const res = await getRaw(refusedPath);
        expect(res.status, refusedPath).toBe(403);
        const parsed = JSON.parse(res.body) as { error?: { type?: string } };
        expect(parsed.error?.type).toBe('forbidden');
      }

      const allowedModels = await getRaw('/v1/models');
      expect(allowedModels.status).toBe(200);

      const allowedProfiles = await getRaw('/%69nference-profiles');
      expect(allowedProfiles.status).toBe(200);
    } finally {
      child.kill('SIGTERM');
    }
  });
});
