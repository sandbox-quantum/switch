import { describe, expect, it } from 'vitest';
import type { ConnectionCatalogEntry } from '@shared/core/switch-servers/connection-catalog';
import { connectionMonogram, filterConnections } from './connections-filter';

function entry(name: string, category: string): ConnectionCatalogEntry {
  return {
    slug: name.toLowerCase().replace(/\s+/g, '-'),
    name,
    category,
    description: `${name} access.`,
    publisher: null,
    links: null,
    enabled: false,
    auth_type: 'oauth',
    connectable: false,
    status: 'coming_soon',
    unavailable_reason: null,
    unavailable_code: null,
    sign_in_unavailable_reason: null,
    server_setup_needed: false,
    read_only_reason: null,
    pass_through: false,
    grant_levels: false,
    levels_from_vendor: false,
    token_lifetime: null,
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
    workspace_enabled: null,
    organization_locked: false,
    custom: null,
  };
}

const catalog = [
  entry('GitHub', 'Source control'),
  entry('GitLab', 'Source control'),
  entry('Jira', 'Project management'),
  entry('Datadog', 'Observability'),
];

describe('filtering the connections grid', () => {
  it('shows every connection for an empty or blank query', () => {
    expect(filterConnections(catalog, '')).toEqual(catalog);
    expect(filterConnections(catalog, '   ')).toEqual(catalog);
  });

  it('matches the name case-insensitively', () => {
    expect(filterConnections(catalog, 'git').map((c) => c.name)).toEqual(['GitHub', 'GitLab']);
    expect(filterConnections(catalog, ' JIRA ').map((c) => c.name)).toEqual(['Jira']);
  });

  it('matches the category', () => {
    expect(filterConnections(catalog, 'observ').map((c) => c.name)).toEqual(['Datadog']);
    expect(filterConnections(catalog, 'source').map((c) => c.name)).toEqual(['GitHub', 'GitLab']);
  });

  it('lists enabled connections first and keeps the catalog order otherwise', () => {
    const withEnabled = [...catalog, { ...entry('Vercel', 'Deployment'), enabled: true }];
    expect(filterConnections(withEnabled, '').map((c) => c.name)).toEqual([
      'Vercel',
      'GitHub',
      'GitLab',
      'Jira',
      'Datadog',
    ]);
  });

  it('lists custom connectors before the built-in ones', () => {
    const custom = {
      ...entry('Acme', 'Data'),
      enabled: true,
      custom: {} as ConnectionCatalogEntry['custom'],
    };
    const withCustom = [{ ...entry('Vercel', 'Deployment'), enabled: true }, ...catalog, custom];
    expect(filterConnections(withCustom, '').map((c) => c.name)).toEqual([
      'Acme',
      'Vercel',
      'GitHub',
      'GitLab',
      'Jira',
      'Datadog',
    ]);
  });

  it('leaves out a connection others replace unless it is still connected', () => {
    const replaced = { ...entry('Google Workspace', 'Productivity'), replaced_by: ['google-docs'] };
    expect(filterConnections([...catalog, replaced], '').map((c) => c.name)).not.toContain(
      'Google Workspace'
    );
    const connected = { ...replaced, status: 'connected' as const };
    expect(filterConnections([...catalog, connected], 'google').map((c) => c.name)).toEqual([
      'Google Workspace',
    ]);
    const broken = { ...replaced, status: 'needs_reauthorization' as const };
    expect(filterConnections([...catalog, broken], 'google').map((c) => c.name)).toEqual([
      'Google Workspace',
    ]);
  });

  it('shows nothing when no name or category matches', () => {
    expect(filterConnections(catalog, 'salesforce')).toEqual([]);
  });
});

describe('the connection monogram', () => {
  it('uses the initials of the first two words, skipping numbers', () => {
    expect(connectionMonogram('GitHub')).toBe('G');
    expect(connectionMonogram('Google Workspace')).toBe('GW');
    expect(connectionMonogram('Microsoft 365')).toBe('M');
    expect(connectionMonogram('New Relic')).toBe('NR');
  });
});
