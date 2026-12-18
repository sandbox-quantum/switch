import { describe, expect, it } from 'vitest';
import { hostControllerView } from './host-controller-view';

describe('the Agent controller card', () => {
  const standard = { kind: 'standard' as const, installedVersion: '0.33.4-dev.998.gd043cf2' };

  it('says what a standard controller runs now, against the server’s release, with the install only as where it came from', () => {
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
        'Runs 0.33.4-dev.1002.ga99bd0c; the server names 0.33.4-dev.1002.ga99bd0c. Installed at 0.33.4-dev.998.gd043cf2.',
      ],
      badge: { label: 'Up to date', tone: 'ok' },
    });
    expect(
      hostControllerView(standard, {
        version: '0.33.4-dev.998.gd043cf2',
        release: {
          wanted: '0.33.4-dev.1002.ga99bd0c',
          running: '0.33.4-dev.998.gd043cf2',
          current: false,
          behind: true,
        },
      }).badge
    ).toEqual({ label: 'Behind', tone: 'warning' });
  });

  it('gives this Console’s controller its reason and no badge', () => {
    expect(hostControllerView({ kind: 'console', reason: 'no_npm' }, null)).toEqual({
      title: 'This Console’s controller',
      lines: ['npm was not found on this host (neither beside node nor on PATH).'],
      badge: null,
    });
  });
});
