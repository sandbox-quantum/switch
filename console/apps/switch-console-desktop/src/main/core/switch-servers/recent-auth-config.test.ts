import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { SwitchAuthConfig } from '@shared/core/switch-servers/switch-servers';
import { AUTH_CONFIG_FRESH_MS, recentAuthConfig, rememberAuthConfig } from './recent-auth-config';

const CONFIG = { oidcEnabled: true } as SwitchAuthConfig;

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
});

it('gives back what a server just said, for that server only', () => {
  rememberAuthConfig('https://a.example.com', CONFIG);

  expect(recentAuthConfig('https://a.example.com')).toBe(CONFIG);
  expect(recentAuthConfig('https://b.example.com')).toBeNull();
});

it('forgets it after a minute', () => {
  rememberAuthConfig('https://a.example.com', CONFIG);

  vi.advanceTimersByTime(AUTH_CONFIG_FRESH_MS - 1);
  expect(recentAuthConfig('https://a.example.com')).toBe(CONFIG);
  vi.advanceTimersByTime(1);
  expect(recentAuthConfig('https://a.example.com')).toBeNull();
});
