import { describe, expect, it } from 'vitest';
import { setupChoice } from './setup-choice';

const offer = (devBuild: boolean) => ({ release: { version: '0.33.4' }, devBuild });
const target = 'build-box|workspace-1';

describe('the setup choice', () => {
  it('asks only for an SSH host whose server offers a release, and sends nothing when it did not ask', () => {
    expect(setupChoice({ sshHost: null, offer: offer(true), chosen: null, target })).toEqual({
      offered: false,
      checked: false,
      choice: {},
    });
    expect(
      setupChoice({
        sshHost: 'build-box',
        offer: { release: null, devBuild: true },
        chosen: null,
        target,
      })
    ).toEqual({ offered: false, checked: false, choice: {} });
    // Not read yet: not asked either.
    expect(
      setupChoice({ sshHost: 'build-box', offer: undefined, chosen: null, target }).choice
    ).toEqual({});
  });

  it('starts ticked on a development build and unticked on a release, and sends what was shown', () => {
    expect(setupChoice({ sshHost: 'build-box', offer: offer(true), chosen: null, target })).toEqual(
      {
        offered: true,
        checked: true,
        choice: { useConsoleController: true },
      }
    );
    expect(
      setupChoice({ sshHost: 'build-box', offer: offer(false), chosen: null, target }).choice
    ).toEqual({ useConsoleController: false });
  });

  it('keeps what the person chose only for the host and workspace they chose it for', () => {
    const chosen = { target, value: false };
    expect(setupChoice({ sshHost: 'build-box', offer: offer(true), chosen, target }).checked).toBe(
      false
    );
    expect(
      setupChoice({
        sshHost: 'other-box',
        offer: offer(true),
        chosen,
        target: 'other-box|workspace-1',
      }).checked
    ).toBe(true);
  });
});
