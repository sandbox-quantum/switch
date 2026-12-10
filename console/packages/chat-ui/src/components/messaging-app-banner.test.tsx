import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ChatHostProvider } from '../host';
import { stubChatHost } from '../testing';
import { MessagingAppBanner } from './messaging-app-banner';

const LABELS: Record<string, string> = {
  slack: 'Slack',
  discord: 'Discord',
  teams: 'Microsoft Teams',
  telegram: 'Telegram',
  mattermost: 'Mattermost',
};

const ACTIVE = { type: 'slack', status: 'active' };
const STOPPED = { type: 'discord', status: 'error' };
const active = (type: string) => ({ type, status: 'active' });

function banner(
  canConnect: boolean,
  connections: readonly { type: string; status: string }[] | null
) {
  const onOpen = vi.fn();
  const { container } = render(
    <ChatHostProvider
      host={stubChatHost({ bridgePlatformLabel: (type) => LABELS[type ?? ''] ?? 'messaging app' })}
    >
      <MessagingAppBanner canConnect={canConnect} connections={connections} onOpen={onOpen} />
    </ChatHostProvider>
  );
  return { container, onOpen };
}

describe('MessagingAppBanner', () => {
  afterEach(cleanup);

  it('is one button named for connecting a messaging app, with Slack and Discord stacked out of reach of a screen reader', () => {
    const { container, onOpen } = banner(true, [ACTIVE]);
    const button = screen.getByRole('button', { name: 'Connect a messaging app' });
    expect(button).toHaveAccessibleDescription('Bring your agents to Slack or Discord');
    const icons = [...container.querySelectorAll('[data-bridge-icon]')];
    expect(icons.map((icon) => icon.getAttribute('data-bridge-icon'))).toEqual([
      'slack',
      'discord',
    ]);
    expect(icons.every((icon) => icon.closest('[aria-hidden]') !== null)).toBe(true);
    fireEvent.click(button);
    expect(onOpen).toHaveBeenCalledOnce();
  });

  it('asks an admin to connect one whatever is connected, before the connections are read too', () => {
    for (const connections of [[], [STOPPED], null]) {
      banner(true, connections);
      expect(screen.getByRole('button', { name: 'Connect a messaging app' })).toBeTruthy();
      cleanup();
    }
  });

  it('asks someone who cannot connect an app to link their account instead, on the same page, once one is connected', () => {
    const { onOpen } = banner(false, [STOPPED, ACTIVE]);
    expect(screen.queryByRole('button', { name: 'Connect a messaging app' })).toBeNull();
    const button = screen.getByRole('button', { name: 'Use your agents in Slack' });
    expect(button).toHaveAccessibleDescription('Link your account');
    fireEvent.click(button);
    expect(onOpen).toHaveBeenCalledOnce();
  });

  it('names for someone who cannot connect an app only the apps connected and working, each once, with their icons', () => {
    const { container } = banner(false, [active('teams')]);
    expect(screen.getByRole('button', { name: 'Use your agents in Microsoft Teams' })).toBeTruthy();
    expect(
      [...container.querySelectorAll('[data-bridge-icon]')].map((icon) =>
        icon.getAttribute('data-bridge-icon')
      )
    ).toEqual(['teams']);
    cleanup();

    banner(false, [active('slack'), STOPPED, active('telegram'), active('slack')]);
    expect(
      screen.getByRole('button', { name: 'Use your agents in Slack or Telegram' })
    ).toBeTruthy();
    cleanup();

    banner(false, [active('mattermost')]);
    expect(screen.getByRole('button', { name: 'Use your agents in Mattermost' })).toBeTruthy();
    cleanup();

    const many = banner(false, [
      active('slack'),
      active('teams'),
      active('discord'),
      active('telegram'),
    ]);
    expect(
      screen.getByRole('button', {
        name: 'Use your agents in Slack, Microsoft Teams, Discord or Telegram',
      })
    ).toBeTruthy();
    expect(many.container.querySelectorAll('[data-bridge-icon]')).toHaveLength(3);
  });

  it('keeps the same words for an admin whatever is connected', () => {
    banner(true, [active('teams')]);
    const button = screen.getByRole('button', { name: 'Connect a messaging app' });
    expect(button).toHaveAccessibleDescription('Bring your agents to Slack or Discord');
  });

  it('is not there for someone who cannot connect an app while none is connected and working', () => {
    banner(false, []);
    expect(screen.queryByRole('button')).toBeNull();
    cleanup();
    banner(false, [STOPPED]);
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('is not there for someone who cannot connect an app until the connections are read, or when they could not be', () => {
    banner(false, null);
    expect(screen.queryByRole('button')).toBeNull();
  });
});
