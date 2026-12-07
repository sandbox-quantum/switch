import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ChatHostProvider } from '../host';
import { stubChatHost } from '../testing';
import { MessagingAppBanner } from './messaging-app-banner';

const ACTIVE = { status: 'active' };
const STOPPED = { status: 'error' };

function banner(canConnect: boolean, connections: readonly { status: string }[] | null) {
  const onOpen = vi.fn();
  const { container } = render(
    <ChatHostProvider host={stubChatHost()}>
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
    const button = screen.getByRole('button', { name: 'Use your agents in Slack or Discord' });
    expect(button).toHaveAccessibleDescription('Link your account');
    fireEvent.click(button);
    expect(onOpen).toHaveBeenCalledOnce();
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
