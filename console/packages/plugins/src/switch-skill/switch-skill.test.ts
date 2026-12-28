import { describe, expect, it } from 'vitest';
import { SWITCH_SKILL_CONTEXT, SWITCH_SKILL_FILE, SWITCH_SKILL_NAME } from './index';

describe('switch skill', () => {
  it('makes a one-off post in another room post_message with room_id, never a connect', () => {
    const text = SWITCH_SKILL_CONTEXT.replace(/\s+/g, ' ');
    expect(text).toContain(
      'A one-off post in another room is `post_message` with `room_id`, never a `connect_to_room`.'
    );
    expect(text).toContain('Never connect just to post in another room:');
    expect(text).toContain('Keep `connect_to_room` for moving to work in the other room.');
  });

  it('declares the name its skills folder is given', () => {
    const name = /^---\n(?:.*\n)*?name:\s*"?([\w-]+)"?\s*$/m.exec(SWITCH_SKILL_FILE)?.[1];
    expect(name).toBe(SWITCH_SKILL_NAME);
  });

  it('gives context hosts the body without the frontmatter', () => {
    expect(SWITCH_SKILL_CONTEXT.startsWith('# Switch Room Workflow\n')).toBe(true);
    expect(SWITCH_SKILL_FILE.endsWith(SWITCH_SKILL_CONTEXT)).toBe(true);
  });

  it('describes messages Switch routes to the agent, and the room command behind them', () => {
    const text = SWITCH_SKILL_CONTEXT.replace(/\s+/g, ' ');
    expect(text).toContain('without tagging anyone, and Switch picked you to answer');
    expect(text).toContain('`!auto-route on`');
    expect(text).toContain('`!auto-route off`');
    expect(text).toMatch(/not really yours to answer.*stay silent/);
  });

  it("describes each workspace's decision service, the room notice and the triage agent", () => {
    const text = SWITCH_SKILL_CONTEXT.replace(/\s+/g, ' ');
    expect(text).toContain('Switch Console → Settings → Message routing');
    expect(text).toContain('Auto-route is unavailable right now; tag an agent to reach it.');
    expect(text).toContain('`!auto-route fallback @agent`');
    expect(text).toContain('`!auto-route fallback off`');
    expect(text).toContain("came to you as the room's triage agent");
  });

  it('says where an untagged thread reply goes while the decision service is down', () => {
    const text = SWITCH_SKILL_CONTEXT.replace(/\s+/g, ' ');
    expect(text).toContain(
      "while the decision service is down, a reply in your thread that doesn't tag you reaches you only if you are the room's triage agent, and otherwise nobody"
    );
  });

  it('describes the four routing modes and the commands that set them', () => {
    const text = SWITCH_SKILL_CONTEXT.replace(/\s+/g, ' ');
    for (const mode of ['**Follow-ups**', '**Auto-route**', '**Mentions only**', '**One agent**']) {
      expect(text).toContain(mode);
    }
    expect(text).toContain('`!routing auto|follow-ups|mentions|one-agent @agent|default`');
    expect(text).toContain("A room that has not chosen a mode follows its workspace's default");
    expect(text).toContain('`!follow-ups off` Mentions only');
    expect(text).toContain('`!assign-agent @name` sets One agent');
  });

  it('says who may change the routing mode, and who may name the triage agent', () => {
    const text = SWITCH_SKILL_CONTEXT.replace(/\s+/g, ' ');
    expect(text).toContain("Changing it is for the room's owner or a room admin.");
    expect(text).toContain(
      "The room's owner or a room admin can name a triage agent for those messages"
    );
  });

  it('says auto-route needs a decision service, and not to suggest it where it is missing', () => {
    const text = SWITCH_SKILL_CONTEXT.replace(/\s+/g, ' ');
    expect(text).toContain('Auto-route needs a decision service');
    expect(text).toContain('`!auto-route` answers "Unknown command"');
    expect(text).toMatch(/so don't suggest it, and offer tagging the agent/);
  });

  it("says a connected service's own confirmation forms may never reach the session", () => {
    const text = SWITCH_SKILL_CONTEXT.replace(/\s+/g, ' ');
    expect(text).toContain('in other hosts it may never reach your session');
    expect(text).toContain('your own confirmation is the safeguard');
  });
});
