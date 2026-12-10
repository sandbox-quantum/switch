import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { expect, it, vi } from 'vitest';
import type { BuddyProvider } from './buddy-providers';

vi.mock('@renderer/lib/open-external', () => ({ openExternalUrl: () => {} }));
vi.mock('@renderer/lib/components/agent-icon', () => ({ AgentIcon: () => null }));
const registered = vi.hoisted(() => ({
  provider: {
    loginCommand: 'copilot login' as string | null,
    docUrl: 'https://example.com',
    consoleSignIn: true,
  },
}));
vi.mock('@shared/core/providers/agent-provider-registry', () => ({
  requireProvider: () => registered.provider,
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

it('offers Pi only its key form, never a command to run in a terminal', () => {
  registered.provider = { loginCommand: null, docUrl: 'https://example.com', consoleSignIn: false };
  const pi: BuddyProvider = {
    id: 'pi',
    name: 'Pi',
    state: 'sign-in',
    detail: 'Pi has no model it can use on the execution machine.',
    loginHelps: true,
  };
  const panel = (keyForm: React.ReactNode) =>
    renderToStaticMarkup(
      React.createElement(SelectedPanel, {
        provider: pi,
        login: null,
        checked: null,
        busy: null,
        onStart: noop,
        onSignIn: noop,
        onCancelSignIn: noop,
        onSignInCode: noop,
        onInstall: noop,
        onCheckAgain: noop,
        keyForm,
      })
    );
  const withForm = panel(React.createElement('form', null, 'key form'));
  expect(withForm).toContain('key form');
  expect(withForm).not.toContain('in a terminal');
  expect(withForm).not.toContain('Or run');
  const withoutForm = panel(null);
  expect(withoutForm).toContain('Pi signs in only with an API key.');
  expect(withoutForm).not.toContain('terminal');
});
