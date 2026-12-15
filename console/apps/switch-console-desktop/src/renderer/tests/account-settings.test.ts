import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createElement, type ReactNode } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { AccountSettingsPage } from '@renderer/features/settings/pages/account-page';
import type { SignedInServer } from '@renderer/features/settings/pages/settings-server';

const capability = vi.hoisted(() => ({
  enabled: undefined as boolean | undefined,
  deleteEnabled: undefined as boolean | undefined,
  configFailed: false,
  configFailure: null as string | null,
  dev: true,
}));
vi.mock('@renderer/lib/ipc', () => ({ rpc: {} }));
vi.mock('@renderer/lib/dev-tools', () => ({ showDevTools: () => capability.dev }));
vi.mock('@renderer/lib/modal/modal-provider', () => ({ useShowModal: () => vi.fn() }));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: {
    authConfigFor: () => ({
      accountDeletionEnabled: capability.deleteEnabled,
      testAccountResetEnabled: capability.enabled,
    }),
    authConfigCheckFailed: () => capability.configFailed,
    authConfigFailure: () => capability.configFailure,
  },
}));
vi.mock('@renderer/features/settings/pages/settings-server', () => ({
  OnSignedInServer: ({ children }: { children: (state: SignedInServer) => ReactNode }) =>
    children({
      server: {
        id: 's',
        name: 'Server',
        url: 'https://switch.example.com',
        dashboardUrl: null,
        managed: false,
        managementKind: null,
        sshHost: null,
        createdAt: '',
        updatedAt: '',
      },
      user: { id: 'u', name: 'Viewer', email: 'viewer@example.com', role: 'user', server: null },
    }),
}));

describe('test-account reset visibility', () => {
  it.each([
    [true, true, true],
    [true, false, false],
    [true, undefined, false],
    [false, true, false],
  ] as const)('dev build %s, server capability %s', (dev, enabled, visible) => {
    Object.assign(capability, { dev, enabled, deleteEnabled: false });
    const html = renderToStaticMarkup(
      createElement(
        QueryClientProvider,
        { client: new QueryClient() },
        createElement(AccountSettingsPage)
      )
    );
    expect(html.includes('Reset test account')).toBe(visible);
    expect(html).not.toContain('Delete my account');
    expect(html).toContain('Your organizations');
  });
});

describe('account deletion visibility', () => {
  it.each([
    [true, true],
    [false, false],
    [undefined, false],
  ] as const)('server capability %s', (deleteEnabled, visible) => {
    Object.assign(capability, {
      dev: false,
      enabled: false,
      deleteEnabled,
      configFailed: false,
      configFailure: null,
    });
    const html = renderToStaticMarkup(
      createElement(
        QueryClientProvider,
        { client: new QueryClient() },
        createElement(AccountSettingsPage)
      )
    );
    expect(html.includes('Delete my account')).toBe(visible);
    expect(html).not.toContain("Couldn&#x27;t load account options");
  });

  it('warns when server account options failed to load', () => {
    Object.assign(capability, {
      dev: false,
      enabled: false,
      deleteEnabled: undefined,
      configFailed: true,
      configFailure: 'server unreachable',
    });
    const html = renderToStaticMarkup(
      createElement(
        QueryClientProvider,
        { client: new QueryClient() },
        createElement(AccountSettingsPage)
      )
    );
    expect(html).toContain('load account options from the server (server unreachable)');
    expect(html).not.toContain('Delete my account');
  });
});
