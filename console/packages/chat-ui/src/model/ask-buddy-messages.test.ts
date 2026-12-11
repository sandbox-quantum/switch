import { describe, expect, it } from 'vitest';
import { newAgentMessage, newRoomMessage } from './ask-buddy-messages';

describe('ask switch-buddy messages', () => {
  it('asks for help alone when nothing was typed yet', () => {
    expect(newAgentMessage({ name: '', description: '  ' })).toBe('Help me create a new agent.');
    expect(newRoomMessage({ name: '', participants: [], description: '', instructions: '' })).toBe(
      'Help me set up a new room.'
    );
  });

  it('carries over what was typed, one line each, leaving out what was not', () => {
    expect(newAgentMessage({ name: ' helper ', description: '' })).toBe(
      'Help me create a new agent.\nName: helper'
    );
    expect(
      newRoomMessage({
        name: 'launch',
        participants: ['helper', 'Ada'],
        description: '',
        instructions: 'Keep it short',
      })
    ).toBe(
      'Help me set up a new room.\nName: launch\nWho should be in it: helper, Ada\nInstructions for its agents: Keep it short'
    );
  });
});
