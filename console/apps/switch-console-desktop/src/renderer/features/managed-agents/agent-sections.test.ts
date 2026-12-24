import { describe, expect, it } from 'vitest';
import type { ServiceGrants } from '@shared/core/switch-servers/service-grants';
import { agentSections, isAgentSection, shownAgentRoom, shownAgentSection } from './agent-sections';

const GRANTS: ServiceGrants = { grants: [], addressing_open: false };

describe("a managed agent's sections", () => {
  it('offers Connections above Skills and Agent settings for an agent whose grants are yours', () => {
    expect(agentSections(true, GRANTS, null)).toEqual(['connections', 'skills', 'settings']);
  });

  it('offers Connections while the grants load, since the page lists only your agents', () => {
    expect(agentSections(true, undefined, null)).toEqual(['connections', 'skills', 'settings']);
  });

  it("hides Connections for an agent whose grants return null, and hides Skills when the viewer isn't the owner", () => {
    expect(agentSections(true, null, null)).toEqual(['skills', 'settings']);
    expect(agentSections(true, null, null, true, false)).toEqual(['settings']);
    expect(agentSections(false, undefined, null, true, false)).toEqual(['settings']);
  });

  it('hides Connections when the server has service connections off', () => {
    expect(agentSections(false, GRANTS, null)).toEqual(['skills', 'settings']);
  });

  it('hides Skills when the server does not support skills yet', () => {
    expect(agentSections(true, GRANTS, null, false)).toEqual(['connections', 'settings']);
    expect(agentSections(false, GRANTS, null, false)).toEqual(['settings']);
  });

  it('offers Secrets unless the server keeps no agent secrets', () => {
    expect(agentSections(true, GRANTS, [])).toEqual([
      'connections',
      'secrets',
      'skills',
      'settings',
    ]);
    expect(agentSections(false, GRANTS, undefined, false)).toEqual(['secrets', 'settings']);
    expect(agentSections(false, GRANTS, null, false)).toEqual(['settings']);
  });

  it('shows the chosen section, or the chat when Connections was chosen and is no longer offered', () => {
    expect(shownAgentSection('connections', agentSections(true, GRANTS, null))).toBe('connections');
    expect(shownAgentSection('connections', agentSections(true, null, null))).toBeNull();
    expect(shownAgentSection('settings', agentSections(false, GRANTS, null))).toBe('settings');
    expect(shownAgentSection(undefined, agentSections(true, GRANTS, null))).toBeNull();
  });

  it('accepts only the known sections from a link or saved params', () => {
    expect(isAgentSection('connections')).toBe(true);
    expect(isAgentSection('skills')).toBe(true);
    expect(isAgentSection('settings')).toBe(true);
    expect(isAgentSection('secrets')).toBe(true);
    expect(isAgentSection('chats')).toBe(false);
    expect(isAgentSection(undefined)).toBe(false);
  });

  it('shows the chosen room unless a section is chosen or the agent has left it', () => {
    const rooms = [{ roomId: '!a' }];
    expect(shownAgentRoom('!a', null, rooms)).toBe('!a');
    expect(shownAgentRoom('!a', 'settings', rooms)).toBeNull();
    expect(shownAgentRoom('!b', null, rooms)).toBeNull();
    expect(shownAgentRoom('!b', null, undefined)).toBe('!b');
    expect(shownAgentRoom(undefined, null, rooms)).toBeNull();
  });
});
