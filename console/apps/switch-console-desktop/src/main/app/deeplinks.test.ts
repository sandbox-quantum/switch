import { beforeEach, describe, expect, it, vi } from 'vitest';

const app = vi.hoisted(() => ({
  isPackaged: true,
  defaultFor: new Set<string>(),
  /** Which app the OS opens a scheme with, by scheme; '' when none. */
  handlers: new Map<string, string>(),
  isDefaultProtocolClient: vi.fn((scheme: string) => app.defaultFor.has(scheme)),
  setAsDefaultProtocolClient: vi.fn((_scheme: string, ..._rest: unknown[]) => true),
  getApplicationNameForProtocol: vi.fn((url: string) => app.handlers.get(url) ?? ''),
  on: vi.fn(),
  focus: vi.fn(),
}));
const focusMainWindow = vi.hoisted(() => vi.fn());
const emit = vi.hoisted(() => vi.fn());

vi.mock('electron', () => ({ app }));
vi.mock('@shared/app-identity', () => ({ OWN_DEEPLINK_SCHEME: 'switchdash-canary' }));
vi.mock('./window', () => ({
  focusMainWindow,
  getMainWindow: () => ({ webContents: { isLoading: () => false } }),
}));
vi.mock('../lib/events', () => ({ events: { emit } }));
vi.mock('../lib/logger', () => ({ log: { warn: vi.fn(), info: vi.fn() } }));

const { appReturnUrl, deeplinkFromArgv, handleDeeplinkUrl, isAppDeeplink, setupDeeplinks } =
  await import('./deeplinks');

beforeEach(() => {
  app.isPackaged = true;
  app.defaultFor.clear();
  app.handlers.clear();
  app.setAsDefaultProtocolClient.mockClear();
  focusMainWindow.mockClear();
  emit.mockClear();
});

describe('a build with a scheme of its own (canary)', () => {
  it('hands the browser a link back on its own scheme, not the one stable claims', () => {
    expect(appReturnUrl()).toBe('switchdash-canary://focus');
  });

  it('comes forward for that link, and for the shared one', () => {
    handleDeeplinkUrl('switchdash-canary://focus');
    handleDeeplinkUrl('switchdash://focus/');

    expect(focusMainWindow).toHaveBeenCalledTimes(2);
  });

  it('still opens the links servers post on the shared scheme', () => {
    handleDeeplinkUrl('switchdash://open/rooms');
    handleDeeplinkUrl('switchdash-canary://open/rooms');

    expect(emit).toHaveBeenCalledTimes(2);
    for (const [, payload] of emit.mock.calls)
      expect(payload).toEqual({ url: 'switchdash://open/rooms', coldStart: false });
  });

  it('finds a launch link on either scheme, and nothing else', () => {
    expect(deeplinkFromArgv(['--flag', 'switchdash-canary://focus'])).toBe(
      'switchdash-canary://focus'
    );
    expect(deeplinkFromArgv(['switchdash://open/rooms'])).toBe('switchdash://open/rooms');
    expect(deeplinkFromArgv(['https://example.invalid'])).toBeUndefined();
    expect(isAppDeeplink('switchdash-dev://focus')).toBe(false);
  });

  it('claims its own scheme, and leaves the shared one to a stable install that has it', () => {
    app.handlers.set('switchdash://', 'Switch Console');

    setupDeeplinks();

    const claimed = app.setAsDefaultProtocolClient.mock.calls.map(([scheme]) => scheme);
    expect(claimed).toEqual(['switchdash-canary']);
  });

  it('claims the shared scheme too when no other app handles it', () => {
    setupDeeplinks();

    const claimed = app.setAsDefaultProtocolClient.mock.calls.map(([scheme]) => scheme);
    expect(claimed).toEqual(['switchdash', 'switchdash-canary']);
  });

  it('claims nothing it already holds', () => {
    app.defaultFor.add('switchdash').add('switchdash-canary');

    setupDeeplinks();

    expect(app.setAsDefaultProtocolClient).not.toHaveBeenCalled();
  });
});
