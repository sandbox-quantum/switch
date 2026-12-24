import { describe, expect, it } from 'vitest';
import { buddyAgentName, expectedBuddyName } from './buddy';

describe('expectedBuddyName', () => {
  it('is the name the buddy is created under when nothing is taken', () => {
    const person = { name: 'Max Müller', email: 'max@example.com' };
    expect(expectedBuddyName(person)).toBe(buddyAgentName(person, new Set()));
    expect(expectedBuddyName(person)).toBe('switch-buddy-max-muller');
  });

  it('falls back to the part of the e-mail before the @', () => {
    expect(expectedBuddyName({ name: null, email: 'ada.l@example.com' })).toBe(
      'switch-buddy-ada.l'
    );
  });

  it('is plain switch-buddy for nobody known', () => {
    expect(expectedBuddyName(null)).toBe('switch-buddy');
    expect(expectedBuddyName({ name: null, email: null })).toBe('switch-buddy');
  });
});
