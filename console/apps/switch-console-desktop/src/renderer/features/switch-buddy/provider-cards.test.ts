import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { expect, it, vi } from 'vitest';
import type { BuddyProvider } from './buddy-providers';

vi.mock('@renderer/lib/open-external', () => ({ openExternalUrl: () => {} }));
vi.mock('@renderer/lib/components/agent-icon', () => ({ AgentIcon: () => null }));
vi.mock('@shared/core/providers/agent-provider-registry', () => ({
  requireProvider: () => ({ loginCommand: 'copilot login', docUrl: 'https://example.com' }),
}));

const { ProviderCard, SelectedPanel } = await import('./provider-cards');

const copilot: BuddyProvider = {
  id: 'copilot',
  name: 'GitHub Copilot',
  state: 'unconfirmed',
  detail: 'Its token is in the system keychain, which this check can’t read.',
  loginHelps: true,
};
const noop = () => {};

it('tags a sign-in that could not be confirmed as such, and not as signed in', () => {
  const html = renderToStaticMarkup(
    React.createElement(ProviderCard, {
      provider: copilot,
      selected: false,
      disabled: false,
      onSelect: noop,
    })
  );
  expect(html).toContain('Sign-in not confirmed');
  expect(html).not.toContain('Signed in');
});

it('offers to check it again, which tries it, or to sign in again, with the reason', () => {
  const html = renderToStaticMarkup(
    React.createElement(SelectedPanel, {
      provider: copilot,
      login: null,
      checked: null,
      busy: null,
      onStart: noop,
      onSignIn: noop,
      onCancelSignIn: noop,
      onSignInCode: noop,
      onInstall: noop,
      onCheckAgain: noop,
      keyForm: null,
    })
  );
  expect(html).toContain('couldn’t be confirmed');
  expect(html).toContain('Check again');
  expect(html).toContain('Sign in again');
  expect(html).toContain(copilot.detail!);
  expect(html).not.toContain('Start with');
});
