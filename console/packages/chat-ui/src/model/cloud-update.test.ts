import { describe, expect, it } from 'vitest';
import {
  anyUpdateUnderway,
  type CloudVersion,
  failedReason,
  machinesPollMs,
  failedText,
  offersTryAgain,
  REFUSAL_TEXT,
  refusalCode,
  updateAvailableText,
  updateRefusal,
  updateUnderway,
  updateView,
  upToDateText,
  versionName,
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
  it('says up to date when it runs the target', () => {
    expect(
      updateView(version({ target: null, up_to_date: true, update_available: false }), false, false)
    ).toEqual({ kind: 'current' });
  });

  it('says on hold while the rollout is paused or stopped', () => {
    expect(updateView(version({ on_hold: true, update_available: false }), false, false)).toEqual({
      kind: 'on-hold',
    });
  });

  it('shows the version alone when Switch knows no target', () => {
    expect(
      updateView(
        version({ target: null, up_to_date: false, update_available: false }),
        false,
        false
      )
    ).toEqual({ kind: 'version' });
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
    // Not "ready" until it has been moved.
    expect(updateView(updating('waiting'), true, false)).toEqual({ kind: 'asleep-moving' });
    expect(
      updateView(
        {
          ...updating('restarting'),
          update: { ...updating('restarting').update!, was_asleep: true },
        },
        true,
        false
      )
    ).toEqual({ kind: 'asleep-moving' });
    // Put to sleep for the move: its steps, not "while it sleeps".
    expect(updateView(updating('restarting'), true, false)).toEqual({
      kind: 'steps',
      step: 'restarting',
    });
    expect(
      updateView(
        {
          ...updating('ready_on_wake'),
          update: { ...updating('ready_on_wake').update!, was_asleep: true },
        },
        true,
        false
      )
    ).toEqual({ kind: 'asleep-queued' });
    // Days ready on wake: nothing to poll for meanwhile.
    expect(updateUnderway(updating('ready_on_wake'))).toBe(false);
  });

  it('follows each state of an update under way', () => {
    expect(updateView(updating('waiting'), false, false)).toEqual({
      kind: 'waiting',
      downgraded: false,
      lateReply: false,
    });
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
      reason: 'other',
      canUpdate: true,
    });
  });

  it('says done for a while, then goes back to the usual view', () => {
    const done = {
      ...updating('done'),
      current: '0.4.0',
      target: null,
      up_to_date: true,
      update_available: false,
    };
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
    expect(updateRefusal(429, 'daily_limit')).toBe('daily_limit');
    expect(updateRefusal(409, 'target_changed')).toBe('target_changed');
    expect(updateRefusal(403, null)).toBe('not_owner');
    expect(updateRefusal(409, 'something_new')).toBe('unknown');
  });

  it('says each in a plain sentence, with no code in it', () => {
    expect(REFUSAL_TEXT.not_owner).toBe(
      'Only the person who owns this cloud device can update it.'
    );
    expect(REFUSAL_TEXT.busy).toBe('Lots of updates are running. Try again in a few minutes.');
    expect(REFUSAL_TEXT.target_changed).toBeNull();
    for (const text of Object.values(REFUSAL_TEXT))
      if (text !== null) expect(text).not.toMatch(/_|\d{3}/);
  });
});

it('words why an update did not finish, claiming nothing it does not know', () => {
  expect(failedReason('start_failed', false)).toBe('back');
  expect(failedReason('update_failed', false)).toBe('unchanged');
  expect(failedReason('update_failed', true)).toBe('unchanged_asleep');
  expect(failedReason('not_available', false)).toBe('not_started');
  expect(failedReason('stopped', false)).toBe('stopped');
  expect(failedReason('rollback_failed', false)).toBe('rollback_failed');
  expect(failedReason('stayed_busy', false)).toBe('stayed_busy');
  expect(failedReason('newer_testing', false)).toBe('newer_testing');
  expect(failedReason('something_new', false)).toBe('other');
  // Only a device seen running its old version again is "back on" it.
  for (const reason of ['unchanged', 'not_started', 'stopped', 'rollback_failed', 'other'] as const)
    expect(failedText(reason, '0.3.0')).not.toContain('back on');
  expect(failedText('back', '0.3.0')).toBe(
    "The update didn't finish. Your cloud device is back on 0.3.0 and your agents are running."
  );
  expect(failedText('rollback_failed', '0.3.0')).not.toContain('0.3.0');
  expect(offersTryAgain('rollback_failed')).toBe(false);
  expect(offersTryAgain('newer_testing')).toBe(false);
  expect(offersTryAgain('stayed_busy')).toBe(true);
});

describe('a version by name, or without one', () => {
  it('says Up to date beside a name, and Latest in place of none', () => {
    expect(upToDateText('0.4.0')).toBe('Up to date');
    expect(upToDateText(null)).toBe('Latest');
  });

  it('names the update on offer only where Switch has a name for it', () => {
    expect(updateAvailableText('0.4.0')).toBe('Update available (0.4.0)');
    expect(updateAvailableText(null)).toBe('Update available');
  });

  it('gives the Software card a name, else how it stands, never "an older version"', () => {
    // Named, latest and behind.
    expect(versionName(version({ current: '0.4.0', target: null, up_to_date: true }))).toBe(
      '0.4.0'
    );
    expect(versionName(version())).toBe('0.3.0');
    // No name, latest and behind (with and without a target name).
    expect(
      versionName(
        version({ current: null, target: null, up_to_date: true, update_available: false })
      )
    ).toBe('Latest');
    expect(versionName(version({ current: null }))).toBe('Update available');
    expect(versionName(version({ current: null, target: null }))).toBe('Update available');
    // The list says neither.
    expect(
      versionName(
        version({ current: null, target: null, up_to_date: false, update_available: false })
      )
    ).toBe('Unknown');
  });

  it('says a failed update left a nameless version as it was', () => {
    expect(failedText('back', null)).toBe(
      "The update didn't finish. Your cloud device is back on its previous version and your agents are running."
    );
    expect(failedText('unchanged', null)).toBe(
      "The update didn't finish. Nothing changed: your cloud device is still on the same version."
    );
    expect(failedText('unchanged_asleep', null)).toBe(
      "The update didn't finish. Nothing changed: your cloud device is still on the same version and wakes on it next time."
    );
  });
});

it('reads the list every 3 seconds only while an update is under way', () => {
  expect(machinesPollMs([{ version: updating('restarting') }], 5000)).toBe(3000);
  expect(machinesPollMs([{ version: updating('waiting') }], false)).toBe(3000);
  expect(machinesPollMs([{ version: version() }], 5000)).toBe(5000);
  expect(machinesPollMs([{ version: updating('done') }], false)).toBe(false);
  expect(machinesPollMs(null, false)).toBe(false);
});
