import { expect, it } from 'vitest';
import { agentProviderIds, providerSupportsAutoMode } from '../providers/agent-provider-registry';
import { newAgentPermissions } from './agents';

it('starts new Cursor agents approval-required because ACP has no Auto mode', () => {
  expect(providerSupportsAutoMode('cursor')).toBe(false);
  expect(newAgentPermissions('cursor')).toEqual({ autoMode: false, autoApprove: false });
  expect(newAgentPermissions('claude')).toEqual({ autoMode: true, autoApprove: false });
  expect(() => newAgentPermissions('unknown-provider')).toThrow('unknown agent provider');
});

it('never makes bypass the default for a provider without automatic review', () => {
  const ids = agentProviderIds().filter((id) => !providerSupportsAutoMode(id));
  expect(ids.length).toBeGreaterThan(0);
  for (const id of ids) {
    expect(newAgentPermissions(id)).toEqual({ autoMode: false, autoApprove: false });
  }
});
