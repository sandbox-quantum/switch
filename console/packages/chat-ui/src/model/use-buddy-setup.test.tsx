import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { BuddyLogin } from '../components/buddy-login-form';
import { READY_SHOWN_MS } from './buddy-setup';
import { type BuddySetupDevice, type BuddySetupHost, useBuddySetup } from './use-buddy-setup';

const KEY: BuddyLogin = { source: 'typed', kind: 'api-key', credential: 'sk-test' };

function makeHost() {
  return {
    give: vi.fn<BuddySetupHost['give']>().mockResolvedValue('op-1'),
    outcome: vi.fn<BuddySetupHost['outcome']>().mockResolvedValue({ state: 'succeeded' }),
    browser: {
      start: vi.fn<BuddySetupHost['browser']['start']>().mockResolvedValue('sign-in-1'),
      read: vi.fn<BuddySetupHost['browser']['read']>().mockResolvedValue({
        state: 'open',
        url: 'https://example.com',
        userCode: null,
        needsCode: true,
      }),
      sendCode: vi.fn<BuddySetupHost['browser']['sendCode']>(),
      openPage: null,
    },
    create: vi
      .fn<BuddySetupHost['create']>()
      .mockResolvedValue({ agentId: 'a-1', name: 'switch-buddy-ada' }),
    refresh: vi.fn(),
    failureText: (error: unknown, fallback: string) =>
      error instanceof Error ? error.message : fallback,
  };
}

let host: ReturnType<typeof makeHost>;
const onRefused = vi.fn();
const onCreated = vi.fn();
const onStep = vi.fn();

beforeEach(() => {
  vi.useFakeTimers();
  host = makeHost();
  onRefused.mockReset();
  onCreated.mockReset();
  onStep.mockReset();
});

afterEach(() => vi.useRealTimers());

function setup(device: BuddySetupDevice, login: BuddyLogin | null) {
  return renderHook(
    ({ device: current }: { device: BuddySetupDevice }) =>
      useBuddySetup({
        device: current,
        host,
        login,
        providerName: 'Claude Code',
        deviceName: 'Switch Cloud',
        onRefused,
        onCreated,
        onStep,
      }),
    { initialProps: { device } }
  );
}

const flush = () => act(async () => await vi.advanceTimersByTimeAsync(0));

describe('useBuddySetup', () => {
  it('holds the login while the machine starts, then gives it, and makes buddy once signed in', async () => {
    const hook = setup({ up: false, providerReady: false, loginProblem: null }, KEY);
    await flush();
    expect(hook.result.current.stage).toBe(0);
    expect(host.give).not.toHaveBeenCalled();

    hook.rerender({ device: { up: true, providerReady: false, loginProblem: null } });
    await flush();
    expect(host.give).toHaveBeenCalledWith(KEY);
    expect(hook.result.current.stage).toBe(1);

    await act(async () => await vi.advanceTimersByTimeAsync(1500));
    expect(host.outcome).toHaveBeenCalledWith('op-1');
    expect(host.refresh).toHaveBeenCalled();

    hook.rerender({ device: { up: true, providerReady: true, loginProblem: null } });
    await flush();
    expect(host.create).toHaveBeenCalledOnce();
    expect(hook.result.current.done).toBe(true);
    expect(onCreated).toHaveBeenCalledWith(
      { agentId: 'a-1', name: 'switch-buddy-ada' },
      expect.any(Promise)
    );
    expect(onStep.mock.calls.map(([step]) => step)).toEqual([
      'device_ready',
      'login_given',
      'created',
    ]);
    const shown = onCreated.mock.calls[0]![1] as Promise<void>;
    let over = false;
    void shown.then(() => (over = true));
    await act(async () => await vi.advanceTimersByTimeAsync(READY_SHOWN_MS));
    expect(over).toBe(true);
  });

  it('runs the browser sign-in picked once the machine is up, and follows it', async () => {
    const hook = setup({ up: true, providerReady: false, loginProblem: null }, 'browser');
    await flush();
    expect(host.browser.start).toHaveBeenCalledOnce();
    await act(async () => await vi.advanceTimersByTimeAsync(1500));
    expect(hook.result.current.signIn).toEqual({
      id: 'sign-in-1',
      state: { state: 'open', url: 'https://example.com', userCode: null, needsCode: true },
    });
  });

  it('goes back with the machine’s reason when it turns the login down', async () => {
    host.outcome.mockResolvedValue({
      state: 'failed',
      message: 'The cloud device could not sign in with that login.',
    });
    setup({ up: true, providerReady: false, loginProblem: null }, KEY);
    await flush();
    await act(async () => await vi.advanceTimersByTimeAsync(1500));
    expect(onRefused).toHaveBeenCalledWith('The cloud device could not sign in with that login.');
    expect(host.create).not.toHaveBeenCalled();
  });

  it('goes back when the sign-in it was to keep is gone', async () => {
    setup({ up: true, providerReady: false, loginProblem: null }, null);
    await flush();
    expect(onRefused).toHaveBeenCalledWith(
      'Claude Code is no longer signed in on Switch Cloud. Sign in again.'
    );
  });

  it('uses the sign-in the machine has without giving it anything', async () => {
    const hook = setup({ up: true, providerReady: true, loginProblem: null }, null);
    await flush();
    expect(host.give).not.toHaveBeenCalled();
    expect(host.create).toHaveBeenCalledOnce();
    expect(hook.result.current.done).toBe(true);
  });

  it('says why buddy could not be made, and makes it once more on Try again', async () => {
    host.create.mockRejectedValueOnce(new Error('Switch created no agent for switch-buddy.'));
    const hook = setup({ up: true, providerReady: true, loginProblem: null }, null);
    await flush();
    expect(hook.result.current.error).toBe('Switch created no agent for switch-buddy.');
    expect(hook.result.current.done).toBe(false);

    act(() => hook.result.current.tryAgain());
    await flush();
    expect(host.create).toHaveBeenCalledTimes(2);
    expect(hook.result.current.done).toBe(true);
  });

  it('says a long setup is expected after a while', async () => {
    const hook = setup({ up: false, providerReady: false, loginProblem: null }, KEY);
    expect(hook.result.current.long).toBe(false);
    await act(async () => await vi.advanceTimersByTimeAsync(30_000));
    expect(hook.result.current.long).toBe(true);
    expect(onStep).toHaveBeenCalledWith('long_setup');
  });
});
