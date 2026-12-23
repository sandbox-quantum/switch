import { describe, expect, it } from 'vitest';
import { cantStartLine } from './agent-start-failure';

describe('cantStartLine', () => {
  it('says why a running agent host could not start a session', () => {
    expect(
      cantStartLine('running', {
        process: 'running',
        reason: 'internal',
        detail: 'Pi names models provider/model; nope is not one.',
      })
    ).toBe("Can't start: Pi names models provider/model; nope is not one.");
  });

  it('says why an agent host that will not start is down', () => {
    expect(
      cantStartLine('running', {
        process: 'failed',
        reason: 'definition_invalid',
        detail: 'The working directory is missing.',
      })
    ).toBe("Can't start: The working directory is missing.");
  });

  it('says nothing while nothing stands in its way, or for one stopped on purpose', () => {
    expect(cantStartLine('running', { process: 'running' })).toBeNull();
    expect(cantStartLine('running', null)).toBeNull();
    // Reconnecting gives a detail but no reason: it isn't a failure to start.
    expect(
      cantStartLine('running', {
        process: 'running',
        detail: "Reconnecting to the controller's relay",
      })
    ).toBeNull();
    expect(
      cantStartLine('stopped', { process: 'failed', reason: 'internal', detail: 'Gone.' })
    ).toBeNull();
  });
});
