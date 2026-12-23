import { describe, expect, it } from 'vitest';
import { deleteRoomsText, unshareRoomsText } from './room-skills';

describe('the warnings for a skill on rooms', () => {
  it('say how many rooms, and say nothing for none', () => {
    expect(unshareRoomsText(1)).toBe(
      "Used in 1 room. Other people's agents in those rooms will lose this skill at their next session reload; your own agents there will keep it."
    );
    expect(deleteRoomsText(3)).toBe(
      'Also attached to 3 rooms. Every agent in those rooms will lose this skill at its next session reload.'
    );
    for (const none of [0, null, undefined]) {
      expect(unshareRoomsText(none)).toBeNull();
      expect(deleteRoomsText(none)).toBeNull();
    }
  });
});
