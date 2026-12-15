import { describe, expect, it } from 'vitest';
import { moveTargetOn, providerReadiness, wakesForPlacement } from './provider-placement';

describe('providerReadiness', () => {
  it('takes a provider signed in, and one whose sign-in is not checked yet', () => {
    expect(providerReadiness('Codex', { ready: true, problem: null })).toEqual({
      usable: true,
      tone: 'ok',
      line: 'Ready: Codex signed in',
    });
    expect(
      providerReadiness('Codex', { ready: false, problem: 'sign-in not checked yet' })
    ).toMatchObject({
      usable: true,
      tone: 'warning',
    });
  });

  it("refuses what Switch refuses, in Console's words and the web's", () => {
    for (const problem of [
      'not installed',
      'not available',
      'not logged in',
      'not signed in',
      'login expired',
      'sign-in expired',
    ])
      expect(providerReadiness('Codex', { ready: false, problem }).usable).toBe(false);
    expect(providerReadiness('Codex', undefined).line).toBe("Codex isn't installed here.");
  });
});

describe('wakesForPlacement', () => {
  it('wakes a box asleep while idle, but not one put away or stopped', () => {
    expect(wakesForPlacement('asleep')).toBe(true);
    expect(wakesForPlacement('waking')).toBe(true);
    expect(wakesForPlacement('put-away')).toBe(false);
    expect(wakesForPlacement('stopped')).toBe(false);
    expect(wakesForPlacement(null)).toBe(false);
  });
});

describe('moveTargetOn', () => {
  const claude = { id: 'claude', name: 'Claude Code' };
  const offered = [claude, { id: 'codex', name: 'Codex' }];
  const ready = { ready: true, problem: null };

  it('offers the providers that run there when the agent’s own does not', () => {
    expect(
      moveTargetOn({
        state: 'online',
        rest: null,
        report: (id) => (id === 'codex' ? ready : undefined),
        provider: claude,
        offered,
      })
    ).toEqual({
      selectable: true,
      tone: 'warning',
      line: 'No Claude Code here: runs with Codex instead.',
      otherProviders: [{ id: 'codex', name: 'Codex' }],
    });
  });

  it('takes a sleeping Switch Cloud box, saying the move wakes it', () => {
    expect(
      moveTargetOn({
        state: 'offline',
        rest: 'asleep',
        report: () => ready,
        provider: claude,
        offered,
      })
    ).toEqual({
      selectable: true,
      tone: 'ok',
      line: 'Wakes for the move. Ready: Claude Code signed in',
    });
  });

  it('refuses an offline machine, and one that runs none of the providers', () => {
    expect(
      moveTargetOn({ state: 'offline', rest: null, report: () => ready, provider: claude, offered })
        .selectable
    ).toBe(false);
    expect(
      moveTargetOn({
        state: 'online',
        rest: null,
        report: () => undefined,
        provider: claude,
        offered,
      }).selectable
    ).toBe(false);
  });
});
