import { describe, expect, it } from 'vitest';
import { roomSettingsPhrases } from './room-agent-settings';

describe('roomSettingsPhrases', () => {
  it('says nothing for an agent that runs in the room as it does everywhere', () => {
    expect(roomSettingsPhrases(undefined)).toEqual([]);
    expect(roomSettingsPhrases({})).toEqual([]);
  });

  it('names the model, each advanced setting and that there are instructions', () => {
    expect(
      roomSettingsPhrases({
        model: 'opus',
        advanced_config: { effort: 'high', maxTurns: 3 },
        instructions: 'Answer in French.',
      })
    ).toEqual(['model opus', 'effort high', 'maxTurns 3', 'instructions of its own']);
  });
});
