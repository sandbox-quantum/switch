import { describe, expect, it } from 'vitest';
import { providerRuntime, PROVIDER_RUNTIMES } from './providers/registry';
import { consoleLoginCommandOf } from './readiness';

describe('the sign-in Console runs with no terminal', () => {
  it('is the device flow where the CLI has one', () => {
    expect(consoleLoginCommandOf(providerRuntime('copilot'), '/bin/copilot')).toBe(
      'copilot login --device-code'
    );
    expect(consoleLoginCommandOf(providerRuntime('kiro'), '/bin/kiro-cli')).toBe(
      'kiro-cli login --use-device-flow'
    );
    // Grok Build's own CLI; Cursor's `agent login` prints its page by itself.
    expect(consoleLoginCommandOf(providerRuntime('cursor'), '/home/a/.grok/bin/grok')).toBe(
      'grok login --device-code'
    );
    expect(consoleLoginCommandOf(providerRuntime('cursor'), '/usr/local/bin/agent')).toBe(
      providerRuntime('cursor').loginCommand
    );
  });

  it('is the sign-in command otherwise, which a terminal still runs', () => {
    expect(consoleLoginCommandOf(providerRuntime('claude'), '/bin/claude')).toBe(
      'claude auth login'
    );
    for (const runtime of PROVIDER_RUNTIMES)
      if (!runtime.deviceLoginCommand && !runtime.deviceLoginCommandFor)
        expect(consoleLoginCommandOf(runtime, ''), runtime.id).toBe(runtime.loginCommand);
  });

  it('is none for Pi, whose `/login` offers a Claude subscription: it takes a key instead', () => {
    const runtime = providerRuntime('pi');
    expect(runtime.loginCommand).toBeNull();
    expect(consoleLoginCommandOf(runtime, '/bin/pi')).toBeNull();
    // A model provider's key, or an OpenCode Go key.
    expect(runtime.loginKinds).toEqual(['model-key', 'api-key']);
    // Only Pi has none.
    expect(
      PROVIDER_RUNTIMES.filter((each) => each.loginCommand === null).map((each) => each.id)
    ).toEqual(['pi']);
  });

  it('is never a terminal app: those sign in with a key from Console instead', () => {
    const terminalOnly = PROVIDER_RUNTIMES.filter(
      (runtime) => runtime.terminalLogin && !runtime.deviceLoginCommand
    ).map((runtime) => runtime.id);
    expect(terminalOnly.sort()).toEqual(
      ['cline', 'deepseek-harness', 'droid', 'goose', 'junie', 'mistral-vibe', 'qwen'].sort()
    );
    // Each can be given a key from the form.
    for (const id of terminalOnly)
      expect(providerRuntime(id).loginKinds.length, id).toBeGreaterThan(0);
  });
});
