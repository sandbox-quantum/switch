// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const rpc = vi.hoisted(() => ({
  switchServers: { wakeCloudMachine: vi.fn() },
}));
vi.mock('@renderer/lib/ipc', () => ({ rpc }));
const log = vi.hoisted(() => ({ warn: vi.fn() }));
vi.mock('@renderer/utils/logger', () => ({ log }));
vi.mock('./use-cloud-agents', () => ({ CLOUD_MACHINES_KEY: 'cloud-machines' }));

const { WAKE_EVERY_MS, WAKE_RETRY_MS } = await import('./cloud-rest');
const { useWakeOnReturn } = await import('./use-wake-on-return');

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const wake = rpc.switchServers.wakeCloudMachine;
const START = Date.parse('2026-01-15T00:00:00Z');
let unmount: () => void = () => {};

/** Mounts the hook on `serverId`: each test takes a server of its own, since the throttle is kept per server. */
async function open(serverId: string, client = new QueryClient(), workspaceId = 'w-1') {
  const host = document.createElement('div');
  const root = createRoot(host);
  function Probe({ workspace }: { workspace: string }) {
    useWakeOnReturn(serverId, workspace);
    return null;
  }
  const show = (workspace: string) =>
    act(async () => {
      root.render(
        createElement(QueryClientProvider, { client }, createElement(Probe, { workspace }))
      );
    });
  await show(workspaceId);
  unmount = () => act(() => root.unmount());
  return { client, show };
}

/** A sign of the person at the window, and the wake it sends (if any) settled. */
async function sign(target: EventTarget, type: string) {
  await act(async () => {
    target.dispatchEvent(new Event(type));
  });
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(START);
  wake.mockReset().mockResolvedValue({ machine_id: 'm-1' });
});

afterEach(() => {
  unmount();
  unmount = () => {};
  vi.useRealTimers();
});

describe('useWakeOnReturn', () => {
  it('wakes when the app opens, then at most once a minute at a sign of the person', async () => {
    await open('opens');
    expect(wake).toHaveBeenCalledTimes(1);
    expect(wake).toHaveBeenLastCalledWith('opens');

    await sign(window, 'focus');
    await sign(window, 'pointerdown');
    await sign(window, 'keydown');
    expect(wake).toHaveBeenCalledTimes(1);

    // Someone who never left the window: a click is enough, a minute on.
    vi.setSystemTime(START + WAKE_EVERY_MS);
    await sign(window, 'pointerdown');
    expect(wake).toHaveBeenCalledTimes(2);
  });

  it('reads the machines again once the wake is answered', async () => {
    const client = new QueryClient();
    const invalidated = vi.spyOn(client, 'invalidateQueries');
    await open('reads', client);
    expect(invalidated).toHaveBeenCalledWith({ queryKey: ['cloud-machines', 'reads'] });
  });

  it('tries again soon after a wake that failed', async () => {
    const offline = new Error('offline');
    wake.mockRejectedValueOnce(offline);
    await open('fails');
    expect(wake).toHaveBeenCalledTimes(1);
    // Said in the log, so a wake that keeps failing can be found.
    expect(log.warn).toHaveBeenCalledWith('Switch Cloud could not be woken:', offline);

    vi.setSystemTime(START + WAKE_RETRY_MS);
    await sign(window, 'keydown');
    expect(wake).toHaveBeenCalledTimes(2);
  });

  it('asks rarely where the server has no machine to wake', async () => {
    wake.mockResolvedValue(null);
    await open('none');
    expect(wake).toHaveBeenCalledTimes(1);

    vi.setSystemTime(START + WAKE_EVERY_MS);
    await sign(window, 'focus');
    expect(wake).toHaveBeenCalledTimes(1);
  });

  it('wakes the box of another workspace on the same server at once', async () => {
    const { show } = await open('two');
    expect(wake).toHaveBeenCalledTimes(1);
    // Each workspace has a box of its own: the minute just spent on the
    // first does not hold this one off.
    await show('w-2');
    expect(wake).toHaveBeenCalledTimes(2);
    await show('w-1');
    expect(wake).toHaveBeenCalledTimes(2);
  });

  it('stops listening once it is gone', async () => {
    await open('gone');
    unmount();
    unmount = () => {};
    vi.setSystemTime(START + WAKE_EVERY_MS);
    await sign(window, 'focus');
    expect(wake).toHaveBeenCalledTimes(1);
  });
});
