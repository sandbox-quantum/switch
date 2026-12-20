import { expect, it } from 'vitest';
import { providerSupportsAutoMode } from '../providers/agent-provider-registry';
import { newAgentPermissions } from './agents';

it('uses bypass for new Cursor agents because ACP has no Auto mode', () => {
  expect(providerSupportsAutoMode('cursor')).toBe(false);
  expect(newAgentPermissions('cursor')).toEqual({ autoMode: false, autoApprove: true });
  expect(newAgentPermissions('claude')).toEqual({ autoMode: true, autoApprove: false });
  expect(() => newAgentPermissions('unknown-provider')).toThrow('unknown agent provider');
});

it('starts new agents asking where the provider has no review of its own', () => {
  // No auto mode to offer: it asks, rather than bypassing as Cursor does.
  for (const provider of ['pi', 'kiro', 'cline', 'deepseek-harness', 'hermes']) {
    expect(providerSupportsAutoMode(provider), provider).toBe(false);
    expect(newAgentPermissions(provider), provider).toEqual({
      autoMode: false,
      autoApprove: false,
    });
  }
  // Auto mode that can run a risky command unasked starts off.
  for (const provider of ['droid', 'copilot'])
    expect(newAgentPermissions(provider), provider).toEqual({
      autoMode: false,
      autoApprove: false,
    });
  // Auto mode that is the provider's own review starts on.
  for (const provider of ['goose', 'qwen', 'junie', 'mistral-vibe'])
    expect(newAgentPermissions(provider), provider).toEqual({ autoMode: true, autoApprove: false });
});

it('starts new Pi agents on a Switch Cloud machine with bypass on, and asking elsewhere', () => {
  expect(newAgentPermissions('pi', { cloud: true })).toEqual({
    autoMode: false,
    autoApprove: true,
  });
  expect(newAgentPermissions('pi', { cloud: false })).toEqual({
    autoMode: false,
    autoApprove: false,
  });
  // Others start the same on Switch Cloud as anywhere.
  for (const provider of ['kiro', 'cline', 'claude', 'cursor'])
    expect(newAgentPermissions(provider, { cloud: true }), provider).toEqual(
      newAgentPermissions(provider)
    );
});
