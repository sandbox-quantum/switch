import { describe, expect, it } from 'vitest';
import { hostControllerView } from './host-controller-view';

describe('the Agent controller card', () => {
  const standard = { kind: 'standard' as const, installedVersion: '0.33.4-dev.998.gd043cf2' };

  it('says what a standard controller runs now, against the server’s release, each version once, with the install only as where it came from', () => {
    expect(
      hostControllerView(standard, {
        version: '0.33.4-dev.1002.ga99bd0c',
        release: {
          wanted: '0.33.4-dev.1002.ga99bd0c',
          running: '0.33.4-dev.1002.ga99bd0c',
          current: true,
          behind: false,
        },
      })
    ).toEqual({
      title: 'Standard self-updating controller',
      lines: [
        'Follows the controller release named by this Switch server.',
        'Runs 0.33.4-dev.1002.ga99bd0c (installed at 0.33.4-dev.998.gd043cf2).',
      ],
      badge: { label: 'Up to date', tone: 'ok' },
    });
    const behind = hostControllerView(standard, {
      version: '0.33.4-dev.998.gd043cf2',
      release: {
        wanted: '0.33.4-dev.1002.ga99bd0c',
        running: '0.33.4-dev.998.gd043cf2',
        current: false,
        behind: true,
      },
    });
    expect(behind.badge).toEqual({ label: 'Behind', tone: 'warning' });
    expect(behind.lines[1]).toBe(
      'Runs 0.33.4-dev.998.gd043cf2; the server names 0.33.4-dev.1002.ga99bd0c.'
    );
  });

  it('gives this Console’s controller its reason and no badge', () => {
    expect(hostControllerView({ kind: 'console', reason: 'no_npm' }, null)).toEqual({
      title: 'This Console’s controller',
      lines: ['npm was not found on this host (neither beside node nor on PATH).'],
      badge: null,
    });
  });

  it('names a reason a newer Console recorded as one it can’t name', () => {
    expect(hostControllerView({ kind: 'console', reason: 'unknown' }, null).lines[0]).toContain(
      'a reason this version can’t name'
    );
  });

  it('says when Console took back the controller it found on the host', () => {
    expect(
      hostControllerView({ kind: 'console', reason: 'chosen', tookBack: true }, null).lines
    ).toContain('Took back the controller already on this host.');
  });
});
