import { describe, expect, it } from 'vitest';
import {
  anyUpdateUnderway,
  type CloudVersion,
  REFUSAL_TEXT,
  refusalCode,
  releaseName,
  updateRefusal,
  updateUnderway,
  updateView,
} from './cloud-update';

function version(extra: Partial<CloudVersion> = {}): CloudVersion {
  return {
    current: '0.3.0',
    target: '0.4.0',
    update_available: true,
    can_update: true,
    busy_agents: 0,
    update: null,
    ...extra,
  };
}

function updating(state: NonNullable<CloudVersion['update']>['state']): CloudVersion {
  return version({
    update: {
      mode: 'when_idle',
      state,
      started_at: '2026-12-15T10:00:00Z',
      wait_until: null,
      error: null,
    },
  });
}

describe('updateView', () => {
  it('says up to date when there is nothing to install', () => {
    expect(updateView(version({ update_available: false }), false, false)).toEqual({
      kind: 'current',
    });
  });

  it('offers the update, and only the version line to someone who may not update', () => {
    expect(updateView(version(), false, false)).toEqual({ kind: 'available', canUpdate: true });
    expect(updateView(version({ can_update: false }), false, false)).toEqual({
      kind: 'available',
      canUpdate: false,
    });
  });

  it('tells an asleep device it updates when it wakes', () => {
    expect(updateView(version(), true, false)).toEqual({ kind: 'asleep', canUpdate: true });
    expect(updateView(updating('waiting'), true, false)).toEqual({ kind: 'asleep-queued' });
  });

  it('follows each state of an update under way', () => {
    expect(updateView(updating('waiting'), false, false)).toEqual({ kind: 'waiting' });
    expect(updateView(updating('still_busy'), false, false)).toEqual({ kind: 'still-busy' });
    expect(updateView(updating('restarting'), false, false)).toEqual({
      kind: 'steps',
      step: 'restarting',
    });
    expect(updateView(updating('starting'), false, false)).toEqual({
      kind: 'steps',
      step: 'starting',
    });
    expect(updateView(updating('failed'), false, false)).toEqual({
      kind: 'failed',
      canUpdate: true,
    });
  });

  it('says done for a while, then goes back to the usual view', () => {
    const done = { ...updating('done'), current: '0.4.0', update_available: false };
    expect(updateView(done, false, true)).toEqual({ kind: 'done' });
    expect(updateView(done, false, false)).toEqual({ kind: 'current' });
  });
});

describe('updateUnderway', () => {
  it('is true until the update is done or failed', () => {
    expect(updateUnderway(undefined)).toBe(false);
    expect(updateUnderway(version())).toBe(false);
    for (const state of ['waiting', 'still_busy', 'restarting', 'starting'] as const)
      expect(updateUnderway(updating(state))).toBe(true);
    expect(updateUnderway(updating('done'))).toBe(false);
    expect(updateUnderway(updating('failed'))).toBe(false);
  });

  it('reads a list where older servers send no version', () => {
    expect(anyUpdateUnderway(null)).toBe(false);
    expect(anyUpdateUnderway([{}, { version: updating('restarting') }])).toBe(true);
    expect(anyUpdateUnderway([{}, { version: version() }])).toBe(false);
  });
});

describe('refusals', () => {
  it('reads the code wherever the body puts it', () => {
    expect(refusalCode({ detail: 'Not yours.', code: 'not_owner' })).toBe('not_owner');
    expect(refusalCode({ detail: { code: 'limit' } })).toBe('limit');
    expect(refusalCode({ detail: 'in_progress' })).toBe('in_progress');
    expect(refusalCode({ detail: 'Some sentence.' })).toBeNull();
    expect(refusalCode(null)).toBeNull();
  });

  it('names each refusal, and a 403 without a known code is the owner check', () => {
    expect(updateRefusal(403, 'not_owner')).toBe('not_owner');
    expect(updateRefusal(409, 'not_available')).toBe('not_available');
    expect(updateRefusal(409, 'in_progress')).toBe('in_progress');
    expect(updateRefusal(429, 'limit')).toBe('limit');
    expect(updateRefusal(429, 'busy')).toBe('busy');
    expect(updateRefusal(403, null)).toBe('not_owner');
    expect(updateRefusal(409, 'something_new')).toBe('unknown');
  });

  it('says each in a plain sentence, with no code in it', () => {
    expect(REFUSAL_TEXT.not_owner).toBe(
      'Only the person who owns this cloud device can update it.'
    );
    expect(REFUSAL_TEXT.busy).toBe('Lots of updates are running. Try again in a few minutes.');
    for (const text of Object.values(REFUSAL_TEXT)) expect(text).not.toMatch(/_|\d{3}/);
  });
});

it('names a release Switch has no name for', () => {
  expect(releaseName('0.3.0')).toBe('0.3.0');
  expect(releaseName(null)).toBe('an older version');
});
