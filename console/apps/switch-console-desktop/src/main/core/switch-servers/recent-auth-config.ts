import type { SwitchAuthConfig } from '@shared/core/switch-servers/switch-servers';

/** How long sign-in settings just read stand in for reading them again. */
export const AUTH_CONFIG_FRESH_MS = 60_000;

const last = new Map<string, { config: SwitchAuthConfig; readAt: number }>();

/** Keeps the sign-in settings the server at `serverUrl` just gave. */
export function rememberAuthConfig(serverUrl: string, config: SwitchAuthConfig): void {
  last.set(serverUrl, { config, readAt: Date.now() });
}

/** The sign-in settings read from `serverUrl` within the last minute, or null. */
export function recentAuthConfig(serverUrl: string): SwitchAuthConfig | null {
  const kept = last.get(serverUrl);
  if (kept === undefined || Date.now() - kept.readAt >= AUTH_CONFIG_FRESH_MS) return null;
  return kept.config;
}
