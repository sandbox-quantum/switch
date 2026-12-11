import { describe, expect, it } from 'vitest';
import { explainCopilotFailure } from './org-policy';

// Copilot CLI 1.0.124's own wording, from its bundle; no test organization
// was at hand to record them from a seat a policy limits.
describe("what the room says when an organization's Copilot policy blocks Copilot", () => {
  it('names MCP servers, which is how Switch reaches it', () => {
    for (const said of [
      "Third-party MCP servers are disabled by your organization's Copilot policy. Only built-in servers are available.",
      "Third-party MCP servers are disabled by your organization's Copilot policy, and so is the built-in GitHub MCP server.",
    ])
      expect(explainCopilotFailure(said)).toMatch(
        /^Your organization's Copilot policy turns off MCP servers, and Switch's tools reach Copilot as one.*Ask your organization's Copilot admin to allow MCP servers/
      );
  });

  it('names a model it does not allow', () => {
    expect(
      explainCopilotFailure(
        'Execution failed: 400 The requested model is not supported. You may need to contact your organization administrator to enable this model.'
      )
    ).toMatch(/doesn't allow this model\. Choose another model for this agent, or ask/);
  });

  it('names the Copilot CLI policy for a seat refused the CLI', () => {
    expect(
      explainCopilotFailure('Execution failed: 403 Copilot CLI is disabled for this account.')
    ).toMatch(/doesn't let your seat use Copilot CLI\. Ask your organization's Copilot admin/);
  });

  it('points to the admin for any other policy', () => {
    expect(
      explainCopilotFailure(
        'Bypass permissions mode has been disabled by policy. Contact your administrator for more information.'
      )
    ).toBe(
      "Your organization's Copilot policy blocks this. Ask your organization's Copilot admin to allow it for your seat."
    );
  });

  it('adds nothing to a failure that is not a policy, or that already names the admin', () => {
    for (const said of [
      'Execution failed: 400 The requested model is not supported.',
      'Authentication required',
      'Error: No authentication information found.',
      "Copilot CLI offers no Assisted permissions in this session, so auto mode has no review to run with. An organization policy can turn Assisted off, and an older Copilot CLI may not have it. Turn auto mode off for this agent, or ask your organization's Copilot admin to allow Assisted permissions.",
    ])
      expect(explainCopilotFailure(said)).toBeUndefined();
  });
});
