import { afterEach, describe, expect, it, vi } from 'vitest';
import { resolveFeedUrl } from './release-feed';

const DOWNLOAD = 'https://github.com/sandbox-quantum/switch/releases/download';

function release(tag_name: string, opts: { draft?: boolean; prerelease?: boolean } = {}) {
  return { tag_name, draft: opts.draft ?? false, prerelease: opts.prerelease ?? false };
}

function controllerBuilds(count: number) {
  return Array.from({ length: count }, (_, i) =>
    release(`switch-agent-controller-v0.31.1-dev.${i}.gabc1234`, { prerelease: true })
  );
}

function serve(pages: unknown[][]) {
  const fetchMock = vi.fn(async (url: string) => {
    const page = Number(new URL(url).searchParams.get('page'));
    return new Response(JSON.stringify(pages[page - 1] ?? []), { status: 200 });
  });
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('resolveFeedUrl for stable', () => {
  it('skips a newer core release, which carries no Switch Console manifests', async () => {
    serve([
      [
        release('switch-console-v0.42.0', { draft: true }),
        release('switch-v0.33.0'),
        release('switch-agent-controller-v0.33.0'),
        release('v0.42.0-canary.8', { prerelease: true }),
        release('switch-console-v0.41.1'),
      ],
    ]);

    await expect(resolveFeedUrl(false)).resolves.toBe(`${DOWNLOAD}/switch-console-v0.41.1`);
  });

  it('finds a release pushed off the first page by agents controller builds', async () => {
    const fetchMock = serve([controllerBuilds(100), [release('switch-console-v0.41.1')]]);

    await expect(resolveFeedUrl(false)).resolves.toBe(`${DOWNLOAD}/switch-console-v0.41.1`);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('fails loudly when no stable release is published', async () => {
    serve([[release('switch-v0.33.0'), release('v0.42.0-canary.8', { prerelease: true })]]);

    await expect(resolveFeedUrl(false)).rejects.toThrow(/No published stable/);
  });
});

describe('resolveFeedUrl for canary', () => {
  it('finds a canary pushed off the first page by agents controller builds', async () => {
    const fetchMock = serve([
      controllerBuilds(100),
      [
        release('switch-console-v0.40.1'),
        release('v0.41.0-canary.1', { prerelease: true }),
        release('v0.40.0-canary.13', { prerelease: true }),
      ],
    ]);

    await expect(resolveFeedUrl(true)).resolves.toBe(`${DOWNLOAD}/v0.41.0-canary.1`);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('skips a draft, whose assets may still be uploading', async () => {
    serve([
      [
        release('v0.41.0-canary.2', { draft: true, prerelease: true }),
        release('v0.41.0-canary.rc.1', { prerelease: true }),
      ],
    ]);

    await expect(resolveFeedUrl(true)).resolves.toBe(`${DOWNLOAD}/v0.41.0-canary.rc.1`);
  });

  it('fails loudly when no canary is published', async () => {
    serve([controllerBuilds(3)]);

    await expect(resolveFeedUrl(true)).rejects.toThrow(/No published canary/);
  });

  it('stops paging after a bounded number of pages', async () => {
    const fetchMock = serve(Array.from({ length: 10 }, () => controllerBuilds(100)));

    await expect(resolveFeedUrl(true)).rejects.toThrow(/No published canary/);
    expect(fetchMock).toHaveBeenCalledTimes(5);
  });

  it('surfaces a GitHub error rather than reporting no release', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response('rate limited', { status: 403 }))
    );

    await expect(resolveFeedUrl(true)).rejects.toThrow(/HTTP 403/);
  });
});
