import { describe, expect, it } from 'vitest';
import { connectIntro, levelReach, sameAccountNote } from './connect-level-choice';

describe("the connect step's words", () => {
  it('says what a Google product reaches in its own words', () => {
    expect(connectIntro({ slug: 'google-calendar', name: 'Google Calendar' })).toBe(
      "Sets the maximum access for your calendar. Fine-tune each agent's permissions after connecting."
    );
    expect(levelReach('google-calendar', 'Google Calendar', 'read')).toBe('View calendar events.');
    expect(levelReach('google-calendar', 'Google Calendar', 'write')).toBe(
      'View and manage calendar events.'
    );
  });

  it('says any other service in general terms', () => {
    expect(connectIntro({ slug: 'linear', name: 'Linear' })).toBe(
      "Sets the maximum access for Linear. Fine-tune each agent's permissions after connecting."
    );
    expect(levelReach('linear', 'Linear', 'write')).toBe('View and change what you can in Linear.');
  });

  it('names a Notion workspace rather than an account', () => {
    expect(sameAccountNote({ slug: 'google-docs', name: 'Google Docs', publisher: 'Google' })).toBe(
      'Switching Google accounts disables all agent access until re-enabled.'
    );
    expect(sameAccountNote({ slug: 'notion', name: 'Notion', publisher: 'Notion' })).toBe(
      'Switching Notion workspaces disables all agent access until re-enabled.'
    );
  });
});
