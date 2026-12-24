import { describe, expect, it } from 'vitest';
import { roomSettingsRows } from './room-agent-settings';

describe('roomSettingsRows', () => {
  it('has nothing for an agent that runs in the room as it does everywhere', () => {
    expect(roomSettingsRows(undefined)).toEqual([]);
    expect(roomSettingsRows({})).toEqual([]);
  });

  it('gives the model, each advanced setting and the instructions, in that order', () => {
    expect(
      roomSettingsRows({
        model: 'opus',
        advanced_config: { effort: 'high', maxTurns: 3 },
        instructions: 'Answer in French.',
      })
    ).toEqual([
      ['Model', 'opus'],
      ['Effort', 'high'],
      ['MaxTurns', '3'],
      ['Instructions', 'Answer in French.'],
    ]);
  });
});
