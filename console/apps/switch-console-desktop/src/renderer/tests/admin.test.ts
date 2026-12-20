import { describe, expect, it } from 'vitest';
import { settingsForAdminSection } from '@renderer/features/admin/admin-sections';
import {
  cannotWorkOnThisServer,
  switchStanding,
  switchTiles,
} from '@renderer/features/admin/workspace-switches';
import type {
  ConnectionCatalogEntry,
  WorkspaceService,
} from '@shared/core/switch-servers/connection-catalog';

function service(overrides: Partial<WorkspaceService> = {}): WorkspaceService {
  return {
    slug: 'example',
    name: 'Example',
    enabled: true,
    updated_by_name: null,
    updated_at: null,
    connected_members: 0,
    granted_agents: 0,
    unavailable_code: null,
    unavailable_reason: null,
    can_change: true,
    organization_locked: false,
    replaced_by: [],
    ...overrides,
  };
}

function entry(slug: string, category: string): ConnectionCatalogEntry {
  return {
    slug,
    name: slug,
    category,
    description: '',
    publisher: null,
    links: null,
    enabled: true,
    auth_type: 'oauth',
    connectable: true,
    status: 'not_connected',
    unavailable_reason: null,
    unavailable_code: null,
    sign_in_unavailable_reason: null,
    server_setup_needed: false,
    read_only_reason: null,
    pass_through: true,
    grant_levels: false,
    levels_from_vendor: false,
    token_lifetime: 3600,
    agent_access_note: null,
    loopback_ports: null,
    key: null,
    sign_in_choices: null,
    paste: [],
    method: null,
    access_note: null,
    reconnect_code: null,
    reconnect_reason: null,
    external_identity: null,
    choices: null,
    consent: null,
    connect_levels: [],
    replaced_by: [],
    access_limit: null,
    app: null,
    workspace_enabled: true,
    organization_locked: false,
    custom: null,
  };
}

describe('where an Admin link lands now that its pages are in Settings', () => {
  it('opens the Settings tab each section became', () => {
    expect(settingsForAdminSection('messaging-apps')).toEqual({ tab: 'messaging-apps' });
    expect(settingsForAdminSection('connectors')).toEqual({ tab: 'connectors' });
    expect(settingsForAdminSection('decision')).toEqual({ tab: 'decision-routing' });
    expect(settingsForAdminSection('switch-trust')).toEqual({ tab: 'guardrails' });
    expect(settingsForAdminSection('apps')).toEqual({ tab: 'connector-apps' });
  });

  it('keeps the connector app a link opened, and only on Connector apps', () => {
    expect(settingsForAdminSection('apps', 'github')).toEqual({
      tab: 'connector-apps',
      app: 'github',
    });
    expect(settingsForAdminSection('connectors', 'github')).toEqual({ tab: 'connectors' });
  });

  it('opens Preferences for a section it does not know, or none', () => {
    expect(settingsForAdminSection('nonsense')).toEqual({ tab: 'preferences' });
    expect(settingsForAdminSection(undefined)).toEqual({ tab: 'preferences' });
    expect(settingsForAdminSection('constructor')).toEqual({ tab: 'preferences' });
  });
});

describe('the workspace switches as tiles', () => {
  const services = [
    service({ slug: 'atlassian', name: 'Atlassian' }),
    service({ slug: 'linear', name: 'Linear', enabled: false }),
    service({ slug: 'figma', name: 'Figma' }),
  ];
  const catalog = [entry('atlassian', 'Project management'), entry('figma', 'Design')];

  it('keeps the server’s order whatever each switch says, with the catalog’s category', () => {
    expect(switchTiles(services, catalog, '')).toEqual([
      { service: services[0], category: 'Project management' },
      { service: services[1], category: null },
      { service: services[2], category: 'Design' },
    ]);
  });

  it('has no category before the catalog is read', () => {
    expect(switchTiles(services, undefined, '').map((tile) => tile.category)).toEqual([
      null,
      null,
      null,
    ]);
  });

  it('searches by name and by category, ignoring case', () => {
    expect(switchTiles(services, catalog, ' LIN ').map((tile) => tile.service.slug)).toEqual([
      'linear',
    ]);
    expect(switchTiles(services, catalog, 'design').map((tile) => tile.service.slug)).toEqual([
      'figma',
    ]);
    expect(switchTiles(services, catalog, 'nothing')).toEqual([]);
  });

  it('says who a switch reaches', () => {
    expect(switchStanding(service())).toBe('Nobody has connected it yet');
    expect(switchStanding(service({ connected_members: 1, granted_agents: 0 }))).toBe(
      '1 member connected · 0 agents use it'
    );
    expect(switchStanding(service({ connected_members: 3, granted_agents: 1 }))).toBe(
      '3 members connected · 1 agent uses it'
    );
  });

  it('says nothing of who a switch reaches when the server keeps it to admins', () => {
    expect(switchStanding(service({ connected_members: null, granted_agents: null }))).toBeNull();
  });

  it('marks a service the server can never serve, excluding operator-fixable codes', () => {
    expect(cannotWorkOnThisServer('switched_off')).toBe(true);
    expect(cannotWorkOnThisServer('needs_https')).toBe(true);
    expect(cannotWorkOnThisServer('key_never_expires')).toBe(true);
    expect(cannotWorkOnThisServer('coming_soon')).toBe(true);
    expect(cannotWorkOnThisServer('app_not_set_up')).toBe(false);
    expect(cannotWorkOnThisServer('needs_public_url')).toBe(false);
    expect(cannotWorkOnThisServer('not_set_up')).toBe(false);
    expect(cannotWorkOnThisServer(null)).toBe(false);
  });
});
