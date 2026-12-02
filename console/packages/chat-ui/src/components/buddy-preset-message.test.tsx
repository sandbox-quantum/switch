// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ChatHostProvider } from '../host';
import { BUDDY_PRESET_CHATS, buddyPresetChatGreeting } from '../model/buddy-welcome-message';
import { stubChatHost } from '../testing';
import { BuddyPresetMessage } from './buddy-preset-message';

afterEach(() => {
  cleanup();
});

function renderPreset(
  presetKey: Parameters<typeof BuddyPresetMessage>[0]['presetKey'],
  options?: {
    agentName?: string;
    pendingPrompts?: ReadonlySet<string>;
    onSendPrompt?: (prompt: string) => void;
    openLink?: (href: string) => void;
  }
) {
  const onSendPrompt = options?.onSendPrompt ?? vi.fn();
  const openLink = options?.openLink ?? vi.fn();
  const host = stubChatHost({ openLink });
  render(
    <ChatHostProvider host={host}>
      <BuddyPresetMessage
        presetKey={presetKey}
        agentName={options?.agentName ?? 'switch-buddy-alex'}
        pendingPrompts={options?.pendingPrompts}
        onSendPrompt={onSendPrompt}
      />
    </ChatHostProvider>
  );
  return { onSendPrompt, openLink };
}

describe('BuddyPresetMessage', () => {
  it('renders How to use Switch Buddy with a clickable prompt box and docs link', () => {
    const { onSendPrompt, openLink } = renderPreset('how-to-use-switch-buddy');
    const prompt =
      'Make a room for our weekly planning, with an agent that keeps the agenda and tracks action items';
    expect(screen.getByText(prompt)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: `Send prompt: ${prompt}` }));
    expect(onSendPrompt).toHaveBeenCalledWith(prompt);

    fireEvent.click(screen.getByRole('link', { name: 'Work with switch-buddy' }));
    expect(openLink).toHaveBeenCalledWith(
      'https://docs.switchagents.ai/switch-rooms/getting-started/work-with-switch-buddy'
    );
  });

  it('disables the prompt send button while that prompt is already sending', () => {
    const prompt =
      'Make a room for our weekly planning, with an agent that keeps the agenda and tracks action items';
    const { onSendPrompt } = renderPreset('how-to-use-switch-buddy', {
      pendingPrompts: new Set([prompt]),
    });
    const button = screen.getByRole('button', { name: `Sending prompt: ${prompt}` });
    expect(button).toBeDisabled();
    fireEvent.click(button);
    expect(onSendPrompt).not.toHaveBeenCalled();
  });

  it('renders Onboarding agents with location cards and a clickable prompt', () => {
    const { onSendPrompt } = renderPreset('onboarding-agents');
    expect(screen.getByText('Switch Cloud')).toBeInTheDocument();
    expect(screen.getByText('Your computer')).toBeInTheDocument();
    expect(screen.getByText('Any other machine')).toBeInTheDocument();

    const prompt = 'Make an agent that reviews PRs in our main repo';
    fireEvent.click(screen.getByRole('button', { name: `Send prompt: ${prompt}` }));
    expect(onSendPrompt).toHaveBeenCalledWith(prompt);
  });

  it('renders Set up rooms with the 5 room-part cards, keyboard-navigable tabs, and tabpanel wiring', () => {
    const { onSendPrompt } = renderPreset('set-up-rooms');
    for (const heading of [
      'People and agents',
      'Instructions',
      'Resources',
      'Roles',
      'Schedules',
    ]) {
      expect(screen.getByText(heading)).toBeInTheDocument();
    }

    const startTab = screen.getByRole('tab', { name: 'Start a room' });
    expect(startTab).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('tabpanel')).toHaveAttribute('aria-labelledby', startTab.id);

    // ArrowRight moves to Use a template.
    fireEvent.keyDown(startTab, { key: 'ArrowRight' });
    const templatePrompt = 'Find me a template for running incidents, and set it up for my team';
    expect(screen.getByRole('tab', { name: 'Use a template' })).toHaveAttribute(
      'aria-selected',
      'true'
    );
    expect(screen.getByText(templatePrompt)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: `Send prompt: ${templatePrompt}` }));
    expect(onSendPrompt).toHaveBeenCalledWith(templatePrompt);

    fireEvent.click(screen.getByRole('tab', { name: 'Existing channel' }));
    expect(
      screen.getByText('Invite the Switch app to any channel and it becomes a room.')
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Send prompt:/ })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('tab', { name: 'Add resources' }));
    expect(
      screen.getByText('Already have a doc? Drop it straight into the chat.')
    ).toBeInTheDocument();
  });

  it('renders Pro-tips! with !routing and interpolated agentName for !set-alias', () => {
    renderPreset('pro-tips', { agentName: 'switch-buddy-alex-rivera' });
    expect(screen.getByText('!help')).toBeInTheDocument();
    expect(screen.getByText('!routing')).toBeInTheDocument();
    expect(screen.getByText('!set-alias @switch-buddy-alex-rivera @buddy')).toBeInTheDocument();
    expect(screen.queryByText(/!assign-agent/)).not.toBeInTheDocument();
  });

  it('keeps every rendered prompt and doc link in sync with the stored markdown fallback', () => {
    const agentName = 'switch-buddy-sync-check';
    for (const preset of BUDDY_PRESET_CHATS) {
      cleanup();
      renderPreset(preset.key, { agentName });
      const markdown = buddyPresetChatGreeting(preset, { agentName });

      // Every doc link href rendered in the rich UI must appear in the stored markdown.
      for (const link of screen.getAllByRole('link')) {
        expect(markdown).toContain(link.getAttribute('href')!);
      }

      // Every clickable prompt (across all tabs if tabbed) must appear in the stored markdown.
      const tabs = screen.queryAllByRole('tab');
      if (tabs.length > 0) {
        for (const tab of tabs) {
          fireEvent.click(tab);
          for (const button of screen.queryAllByRole('button', { name: /^Send prompt: / })) {
            const prompt = button.getAttribute('aria-label')!.replace(/^Send prompt: /, '');
            expect(markdown).toContain(prompt);
          }
        }
      } else {
        for (const button of screen.queryAllByRole('button', { name: /^Send prompt: / })) {
          const prompt = button.getAttribute('aria-label')!.replace(/^Send prompt: /, '');
          expect(markdown).toContain(prompt);
        }
      }
    }
  });
});
