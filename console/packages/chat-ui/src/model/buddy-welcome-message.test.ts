import { describe, expect, it } from 'vitest';
import {
  BUDDY_PRESET_CHATS,
  BUDDY_WELCOME_CHAT_NAME,
  LEGACY_BUDDY_WELCOME_CHAT_NAME,
  buddyPresetChatForName,
  buddyPresetChatGreeting,
  buddyPresetChatRequestId,
  buddyWelcomeMessage,
  gatewayBuddyWelcomeMessage,
  isBuddyWelcomeChatName,
} from './buddy-welcome-message';

describe('buddyWelcomeMessage', () => {
  it('greets the person by first name and leads into connecting a messaging app', () => {
    const message = buddyWelcomeMessage({
      firstName: 'Max',
      agentName: 'switch-buddy-max',
      administers: true,
    });
    expect(message).toBe(
      [
        'Hey Max 👋',
        '',
        'I’m your personal assistant for everything Switch Rooms.',
        '',
        'Let’s get you connected to a messaging app first, so you can start working with your team:',
      ].join('\n')
    );
  });

  it('promises no messaging app to someone who cannot connect one', () => {
    const message = buddyWelcomeMessage({
      firstName: 'Max',
      agentName: 'switch-buddy-max',
      administers: false,
    });
    expect(message.split('\n').at(-1)).toBe(
      'Ask me anything right here, or tell me what you work on and I’ll help you get set up.'
    );
  });

  it('omits the first name cleanly when none is known', () => {
    const first = buddyWelcomeMessage({
      firstName: null,
      agentName: 'switch-buddy',
      administers: true,
    }).split('\n')[0];
    expect(first).toBe('Hey 👋');
  });
});

describe('gatewayBuddyWelcomeMessage', () => {
  it('offers a workspace admin the choice of messaging app', () => {
    const message = gatewayBuddyWelcomeMessage({ administers: true });
    expect(message).toContain('Welcome to the Gateway!');
    expect(message).toContain('move straight to the messaging app you prefer');
  });

  it('promises a member no move to a messaging app they cannot connect', () => {
    const message = gatewayBuddyWelcomeMessage({ administers: false });
    expect(message).toContain('Welcome to the Gateway!');
    expect(message).not.toMatch(/messaging app|Your choice/);
    expect(message).toContain('Ask me anything right here');
  });
});

describe('isBuddyWelcomeChatName', () => {
  it('matches both the current Welcome! name and the legacy Welcome name', () => {
    expect(isBuddyWelcomeChatName(BUDDY_WELCOME_CHAT_NAME)).toBe(true);
    expect(isBuddyWelcomeChatName(LEGACY_BUDDY_WELCOME_CHAT_NAME)).toBe(true);
    expect(isBuddyWelcomeChatName('Onboarding agents')).toBe(false);
    expect(isBuddyWelcomeChatName(null)).toBe(false);
    expect(isBuddyWelcomeChatName(undefined)).toBe(false);
  });
});

describe('BUDDY_PRESET_CHATS', () => {
  it('defines the four topic presets in sidebar order with stable request ids', () => {
    expect(BUDDY_PRESET_CHATS.map((preset) => preset.name)).toEqual([
      'How to use Switch Buddy',
      'Onboarding agents',
      'Set up rooms',
      'Pro-tips!',
    ]);
    expect(buddyPresetChatRequestId('a-1', 'pro-tips')).toBe('buddy-preset:a-1:pro-tips');
    const proTips = BUDDY_PRESET_CHATS.find((preset) => preset.key === 'pro-tips')!;
    const proTipsGreeting = buddyPresetChatGreeting(proTips, { agentName: 'switch-buddy-max' });
    expect(proTipsGreeting).toContain('`!set-alias @switch-buddy-max @buddy`');
    expect(proTipsGreeting).toContain('`!routing`');
    expect(proTipsGreeting).not.toContain('!assign-agent');
  });

  it('prepends an optional illustration image when provided', () => {
    const preset = BUDDY_PRESET_CHATS[0]!;
    expect(buddyPresetChatGreeting(preset)).toBe(preset.body);
    expect(
      buddyPresetChatGreeting({
        ...preset,
        image: { src: 'https://example.com/buddy.svg', alt: 'Switch Buddy' },
      })
    ).toBe(`![Switch Buddy](https://example.com/buddy.svg)\n\n${preset.body}`);
  });

  it('resolves preset definitions by chat name', () => {
    expect(buddyPresetChatForName('Set up rooms')?.key).toBe('set-up-rooms');
    expect(buddyPresetChatForName('Pro-tips!')?.key).toBe('pro-tips');
    expect(buddyPresetChatForName('Welcome!')).toBeNull();
    expect(buddyPresetChatForName(null)).toBeNull();
  });
});
