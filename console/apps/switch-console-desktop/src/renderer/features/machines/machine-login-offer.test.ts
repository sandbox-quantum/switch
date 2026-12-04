import { describe, expect, it } from 'vitest';
import type { OwnedMachine } from '@shared/core/managed-agents/managed-agents';
import { machineLoginOffer, machineLoginShown, signsInWithBrowser } from './machine-login-offer';

const BOX: OwnedMachine = {
  id: 'controller-1',
  name: 'Switch Cloud',
  kind: 'ec2',
  state: 'online',
  providers: [],
  acceptsLogins: true,
  cloud: true,
  browserSignIn: true,
  workspacesDir: null,
  os: null,
  lastSeenAt: '2026-12-04T09:00:00Z',
  local: null,
};

const kinds = (machine: OwnedMachine, provider: string) =>
  machineLoginOffer(machine, provider).kinds.map((kind) => kind.value);

describe('the logins Console offers a machine', () => {
  it.each(['cursor', 'antigravity'])(
    'offers Switch Cloud a browser sign-in for %s, its only way in',
    (provider) => {
      expect(kinds(BOX, provider)).toEqual(['browser']);
      expect(machineLoginShown(BOX, provider)).toBe(true);
    }
  );

  it('offers it on a cloud box that has not reported yet, which runs Switch’s own image', () => {
    const fresh = { ...BOX, browserSignIn: false, lastSeenAt: null };
    expect(signsInWithBrowser(fresh)).toBe(true);
    expect(kinds(fresh, 'antigravity')).toEqual(['browser']);
  });

  it('says to update a cloud box too old to sign in through a browser, rather than offering nothing', () => {
    const old = { ...BOX, browserSignIn: false };
    expect(machineLoginOffer(old, 'antigravity')).toEqual({
      kinds: [],
      note: 'Update this machine to sign in with a browser.',
    });
    expect(machineLoginShown(old, 'antigravity')).toBe(true);
  });

  it('keeps the browser sign-in first beside the logins a box takes pasted', () => {
    expect(kinds(BOX, 'codex')).toEqual(['browser', 'api-key']);
  });

  it('leaves a machine of the person’s own as it was', () => {
    const own = { ...BOX, kind: 'daemon', cloud: false, browserSignIn: true };
    expect(kinds(own, 'antigravity')).toEqual(['this-computer', 'vertex']);
    expect(kinds(own, 'cursor')).toEqual(['api-key']);
    expect(signsInWithBrowser(own)).toBe(false);
  });
});
