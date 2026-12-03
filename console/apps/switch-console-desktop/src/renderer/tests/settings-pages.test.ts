import { parseConsoleLink } from '@switch-console/chat-ui/model/console-links';
import { describe, expect, it } from 'vitest';
import {
  resolveSettingsTab,
  type SettingsAudience,
  settingsSections,
  shownSettingsTab,
} from '@renderer/features/settings/settings-tabs';
import { settingsPagePath } from '@shared/core/switch-servers/dashboard-pages';

const everyone: SettingsAudience = {
  hasServer: true,
  agentManagement: true,
  workspaceSettings: true,
  organizationSettings: false,
  workspaceAdmin: false,
  operatesGatewaylessServer: false,
  serviceConnections: true,
  decisionRouting: true,
};

const nobody: SettingsAudience = {
  hasServer: false,
  agentManagement: false,
  workspaceSettings: false,
  organizationSettings: false,
  workspaceAdmin: false,
  operatesGatewaylessServer: false,
  serviceConnections: false,
  decisionRouting: false,
};

const ids = (audience: SettingsAudience) =>
  settingsSections(audience).map((items) => items.map((item) => item.id));

describe('Settings sections', () => {
  it('lists the design order: your things, then your account, then the ways out', () => {
    expect(ids(everyone)).toEqual([
      [
        'preferences',
        'messaging-apps',
        'clis-models',
        'devices',
        'remote-hosts',
        'managed-agents',
        'status',
      ],
      ['account'],
      ['workspace-settings', 'docs'],
    ]);
  });

  it('keeps only what stands without a server when there is none', () => {
    expect(ids(nobody)).toEqual([
      ['preferences', 'clis-models', 'remote-hosts', 'status'],
      [],
      ['docs'],
    ]);
  });

  it('gives workspace admins its connectors, decision routing and guardrails, after agent providers', () => {
    expect(ids({ ...everyone, workspaceAdmin: true })[0]).toEqual([
      'preferences',
      'messaging-apps',
      'clis-models',
      'connectors',
      'decision-routing',
      'guardrails',
      'devices',
      'remote-hosts',
      'managed-agents',
      'status',
    ]);
  });

  it('keeps Connectors behind service connections, but not decision routing', () => {
    const main = ids({ ...everyone, workspaceAdmin: true, serviceConnections: false })[0];
    expect(main).not.toContain('connectors');
    expect(main).toContain('decision-routing');
  });

  // Auto-route does not exist on a server with `decision_routing` off.
  it('keeps Decision routing behind auto-route, and sends a link to it elsewhere', () => {
    const admin = { ...everyone, workspaceAdmin: true, decisionRouting: false };
    expect(ids(admin)[0]).not.toContain('decision-routing');
    expect(ids(admin)[0]).toContain('connectors');
    expect(shownSettingsTab('decision-routing', settingsSections(admin))).toBe('preferences');
  });

  it('gives connector apps only to whoever runs a Switch with no gateway', () => {
    const admin = { ...everyone, workspaceAdmin: true };
    expect(ids(admin)[0]).not.toContain('connector-apps');
    expect(ids({ ...admin, operatesGatewaylessServer: true })[0].slice(3, 7)).toEqual([
      'connectors',
      'decision-routing',
      'guardrails',
      'connector-apps',
    ]);
  });

  it('shows a member none of the admin pages, and sends them to Preferences if they ask', () => {
    const member = settingsSections(everyone);
    for (const tab of ['connectors', 'decision-routing', 'guardrails', 'connector-apps'] as const)
      expect(shownSettingsTab(tab, member)).toBe('preferences');
  });

  it('offers workspace settings only where a gateway serves them', () => {
    expect(ids({ ...everyone, workspaceSettings: false })[2]).toEqual(['docs']);
  });

  it("offers the organization's settings to its admins, after the workspace's", () => {
    expect(ids({ ...everyone, organizationSettings: true })[2]).toEqual([
      'workspace-settings',
      'organization-settings',
      'docs',
    ]);
    expect(ids(everyone)[2]).not.toContain('organization-settings');
  });

  it('opens the settings in the gateway', () => {
    expect(settingsPagePath('workspace-settings')).toBe('settings');
    expect(settingsPagePath('organization-settings')).toBe('settings/org');
  });

  it('offers your devices and managed agents only with agent management', () => {
    const main = ids({ ...everyone, agentManagement: false })[0];
    expect(main).not.toContain('managed-agents');
    expect(main).not.toContain('devices');
    expect(main).toContain('remote-hosts');
  });

  it('falls back to Preferences for a tab the sidebar does not offer', () => {
    const noServer = settingsSections(nobody);
    expect(shownSettingsTab('account', noServer)).toBe('preferences');
    expect(shownSettingsTab('remote-hosts', noServer)).toBe('remote-hosts');
    expect(shownSettingsTab('devices', noServer)).toBe('preferences');
  });

  it('sends the tabs Settings used to have where they went', () => {
    expect(resolveSettingsTab('general')).toBe('preferences');
    expect(resolveSettingsTab('interface')).toBe('preferences');
    expect(resolveSettingsTab('remote-hosts')).toBe('remote-hosts');
    expect(resolveSettingsTab('api-keys')).toBe('account');
    expect(resolveSettingsTab('nonsense')).toBe('preferences');
    expect(resolveSettingsTab(undefined)).toBe('preferences');
  });

  it("still opens an older switch-buddy's links to retired tabs", () => {
    for (const tab of ['general', 'interface', 'api-keys', 'remote-hosts', 'devices', 'account']) {
      expect(parseConsoleLink(`switchdash://open/settings?tab=${tab}`)).toMatchObject({ ok: true });
    }
    expect(parseConsoleLink('switchdash://open/settings?tab=browser')).toMatchObject({ ok: false });
  });
});
