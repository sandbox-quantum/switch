// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import {
  ChatTimeline,
  type TimelineApi,
} from '@switch-console/switch-client/stores/chat-timeline-store';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ChatHostProvider } from '../host';
import {
  BUDDY_PRESET_CHATS,
  HOW_TO_USE_PRESET_COPY,
  buddyPresetChatGreeting,
} from '../model/buddy-welcome-message';
import { stubChatHost } from '../testing';
import { BuddyPresetMessage } from './buddy-preset-message';
import { NO_ENTRANCE } from './chat-entrance';
import { ChatTimelineView } from './chat-timeline';

afterEach(() => {
  cleanup();
});

function renderPreset(
  presetKey: Parameters<typeof BuddyPresetMessage>[0]['presetKey'],
  options?: {
    agentName?: string;
    disabled?: boolean;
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
        disabled={options?.disabled}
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

  it('disables the prompt send button while that prompt is already sending or composer is disabled', () => {
    const prompt =
      'Make a room for our weekly planning, with an agent that keeps the agenda and tracks action items';
    const { onSendPrompt } = renderPreset('how-to-use-switch-buddy', {
      pendingPrompts: new Set([prompt]),
    });
    const button = screen.getByRole('button', { name: `Sending prompt: ${prompt}` });
    expect(button).toBeDisabled();
    fireEvent.click(button);
    expect(onSendPrompt).not.toHaveBeenCalled();

    cleanup();
    const { onSendPrompt: disabledSend } = renderPreset('how-to-use-switch-buddy', {
      disabled: true,
    });
    const disabledButton = screen.getByRole('button', { name: `Send prompt: ${prompt}` });
    expect(disabledButton).toBeDisabled();
    fireEvent.click(disabledButton);
    expect(disabledSend).not.toHaveBeenCalled();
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
    const templateTab = screen.getByRole('tab', { name: 'Use a template' });
    const templatePrompt = 'Find me a template for running incidents, and set it up for my team';
    expect(templateTab).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByText(templatePrompt)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: `Send prompt: ${templatePrompt}` }));
    expect(onSendPrompt).toHaveBeenCalledWith(templatePrompt);

    // ArrowLeft moves back to Start a room; End jumps to Add resources; Home jumps back to Start a room.
    fireEvent.keyDown(templateTab, { key: 'ArrowLeft' });
    expect(startTab).toHaveAttribute('aria-selected', 'true');
    fireEvent.keyDown(startTab, { key: 'End' });
    const addResourcesTab = screen.getByRole('tab', { name: 'Add resources' });
    expect(addResourcesTab).toHaveAttribute('aria-selected', 'true');
    fireEvent.keyDown(addResourcesTab, { key: 'Home' });
    expect(startTab).toHaveAttribute('aria-selected', 'true');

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

  it('sends through ChatTimelineView on click and keeps the button disabled on a failed/uncertain send', async () => {
    const send = vi.fn().mockRejectedValue(new Error('network timeout'));
    const api: TimelineApi = {
      messages: async () => ({ messages: [], hasMore: false, headSeq: 0 }),
      threadMessages: async () => [],
      upload: async () => {
        throw new Error('No uploads in this test.');
      },
      send,
      press: async () => [],
      newId: () => 'req-fallback',
    };
    const timeline = new ChatTimeline('room-1', api);
    timeline.apply({
      messageId: 'm1',
      seq: 1,
      roomId: 'room-1',
      sentAt: '2026-12-02T12:00:00Z',
      sender: {
        clientId: 'c',
        name: 'switch-buddy-alex',
        kind: 'agent',
        agentId: 'buddy-1',
        userId: null,
      },
      source: 'switch',
      body: 'fallback',
      format: null,
      threadRootId: null,
      threadReplyCount: 0,
      threadLastReplySeq: null,
      attachments: [],
      clientTxn: null,
      namedAgentIds: [],
      namedUserIds: [],
      mentions: [],
      kickoff: null,
      agentChange: null,
      agentChangeSettled: null,
      secretRequest: null,
      ui: null,
      uiAnswer: null,
      uiPress: null,
    });

    const host = stubChatHost({
      chats: {
        chat: (id: string) =>
          id === 'room-1'
            ? {
                roomId: 'room-1',
                name: 'How to use Switch Buddy',
                channelType: 'direct',
                bridgeType: null,
              }
            : undefined,
      } as never,
      isOwnBuddy: (_s, id) => id === 'buddy-1',
    });

    render(
      <ChatHostProvider host={host}>
        <ChatTimelineView
          serverId="s"
          timeline={timeline}
          agents={[]}
          people={[]}
          activities={[]}
          onReply={() => {}}
          entrance={NO_ENTRANCE}
          direct={false}
        />
      </ChatHostProvider>
    );

    const prompt = HOW_TO_USE_PRESET_COPY.prompt;
    fireEvent.click(screen.getByRole('button', { name: `Send prompt: ${prompt}` }));

    // After the send fails (marked failed/uncertain in timeline.pending), the
    // prompt button stays disabled so it cannot post a duplicate under a fresh id.
    await waitFor(() => {
      expect(send).toHaveBeenCalledTimes(1);
      expect(timeline.pending[0]?.state).toBe('failed');
    });
    const pendingButton = screen.getByRole('button', { name: `Sending prompt: ${prompt}` });
    expect(pendingButton).toBeDisabled();
    fireEvent.click(pendingButton);
    expect(send).toHaveBeenCalledTimes(1);
  });
});
