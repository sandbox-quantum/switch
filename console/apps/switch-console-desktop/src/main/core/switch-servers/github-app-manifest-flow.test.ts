import * as http from 'http';
import { describe, expect, it } from 'vitest';
import { ManifestFlowCancelledError, runManifestFlow, startPage } from './github-app-manifest-flow';

const FORM = {
  action: 'https://github.com/settings/apps/new',
  manifest: { name: 'Switch (example)', url: 'https://switch.example.com' },
};

/** Run a flow whose browser is this test: it reads the start page and returns to `back`. */
function flow(back: (start: string, created: string) => Promise<void>, signal?: AbortSignal) {
  let created = '';
  const converted: string[] = [];
  const result = runManifestFlow({
    start: async (redirectUrl) => {
      created = redirectUrl;
      return FORM;
    },
    open: (url) => back(url, created),
    convert: async (code) => {
      converted.push(code);
      return { saved: code };
    },
    signal: signal ?? new AbortController().signal,
  });
  return { result, converted };
}

function stateOf(html: string): string {
  const match = /action="[^"]*\?state=([^"]+)"/.exec(html);
  if (!match) throw new Error('no state in the start page');
  return decodeURIComponent(match[1]);
}

describe('runManifestFlow', () => {
  it('posts the manifest from the browser and saves the App GitHub sends back', async () => {
    const { result, converted } = flow(async (start, created) => {
      const page = await (await fetch(start)).text();
      expect(page).toContain('action="https://github.com/settings/apps/new?state=');
      expect(page).toContain('name="manifest"');
      expect(page).toContain('Switch (example)');
      const back = await fetch(`${created}?code=example-code&state=${stateOf(page)}`);
      expect(back.status).toBe(200);
      expect(await back.text()).toContain('GitHub is set up');
    });
    await expect(result).resolves.toEqual({ saved: 'example-code' });
    expect(converted).toEqual(['example-code']);
  });

  it('refuses a code that comes back with another state, and waits on', async () => {
    const { result, converted } = flow(async (start, created) => {
      const page = await (await fetch(start)).text();
      const stray = await fetch(`${created}?code=someone-elses&state=other`);
      expect(stray.status).toBe(400);
      await fetch(`${created}?code=example-code&state=${stateOf(page)}`);
    });
    await expect(result).resolves.toEqual({ saved: 'example-code' });
    expect(converted).toEqual(['example-code']);
  });

  it('gives up when cancelled, and saves nothing', async () => {
    const abort = new AbortController();
    const { result, converted } = flow(async () => {
      abort.abort();
    }, abort.signal);
    await expect(result).rejects.toBeInstanceOf(ManifestFlowCancelledError);
    expect(converted).toEqual([]);
  });

  it('serves the start page once, and only to requests addressed to 127.0.0.1', async () => {
    const { result } = flow(async (start, created) => {
      const port = new URL(start).port;
      const rebound = await new Promise<number>((resolve, reject) => {
        http
          .get(start, { headers: { host: `attacker.example:${port}` } }, (res) => {
            res.resume();
            resolve(res.statusCode ?? 0);
          })
          .on('error', reject);
      });
      expect(rebound).toBe(421);
      expect(new URL(start).pathname).toMatch(/^\/start\/[\w-]{20,}$/);
      expect((await fetch(new URL('/start', start))).status).toBe(404);
      const page = await (await fetch(start)).text();
      expect((await fetch(start)).status).toBe(404);
      await fetch(`${created}?code=example-code&state=${stateOf(page)}`);
    });
    await expect(result).resolves.toEqual({ saved: 'example-code' });
  });

  it('finishes saving an App GitHub made, even if cancelled or sent back twice', async () => {
    const abort = new AbortController();
    let release: () => void = () => {};
    const converting = new Promise<void>((resolve) => (release = resolve));
    const result = runManifestFlow({
      start: async () => FORM,
      open: async (start) => {
        const page = await (await fetch(start)).text();
        const created = new URL('/created', start);
        created.search = `?code=example-code&state=${encodeURIComponent(stateOf(page))}`;
        const first = fetch(created);
        await new Promise((resolve) => setTimeout(resolve, 50));
        expect((await fetch(created)).status).toBe(409);
        abort.abort();
        release();
        expect((await first).status).toBe(200);
      },
      convert: async (code) => {
        await converting;
        return { saved: code };
      },
      signal: abort.signal,
    });
    await expect(result).resolves.toEqual({ saved: 'example-code' });
  });

  it('escapes the manifest into the page', () => {
    const page = startPage(
      { action: FORM.action, manifest: { name: '"><script>alert(1)</script>' } },
      'state'
    );
    expect(page).not.toContain('"><script>alert(1)');
  });
});
