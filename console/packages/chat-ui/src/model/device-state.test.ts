import { describe, expect, it } from 'vitest';
import type { DeviceDetail, DeviceWords } from '../contracts/devices';
import { arrangeMachines, deviceState } from './device-state';

const WORDS: DeviceWords = {
  machineWord: 'device',
  switchLost: 'Switch',
  loginsRow: 'Takes logins',
  providerName: (provider) => provider,
};

const { machineConnection, machineNotices, controllerRelease, controllerUpdates } =
  deviceState(WORDS);

function device(overrides: Partial<DeviceDetail>): DeviceDetail {
  return {
    id: 'd1',
    name: 'laptop',
    description: null,
    kind: 'daemon',
    state: 'offline',
    cloud: false,
    rest: null,
    local: null,
    acceptsLogins: false,
    workspacesDir: null,
    providers: [],
    platform: null,
    version: null,
    connection: {
      connectedAt: '2026-12-07T10:00:00Z',
      disconnectedAt: '2026-12-07T11:00:00Z',
      disconnectReason: 'heartbeat_lapsed',
    },
    release: null,
    releaseWithheld: null,
    updatedBy: null,
    update: null,
    resources: null,
    agents: [],
    lastSeenAt: null,
    createdAt: null,
    revokedAt: null,
    ...overrides,
  };
}

const cloud = { id: 'cloud', name: 'Switch Cloud', kind: 'ec2', cloud: true } as const;

describe('machineConnection', () => {
  it('says a person’s own computer that went is offline, in red', () => {
    expect(machineConnection(device({}))).toMatchObject({ label: 'Offline', tone: 'problem' });
  });

  it('says a sleeping Switch Cloud device is asleep, muted, and wakes on the next message', () => {
    expect(machineConnection(device({ ...cloud, rest: 'asleep' }))).toEqual({
      label: 'Asleep',
      tone: 'idle',
      title: 'Wakes on the next message.',
    });
  });

  it('says a box put away is asleep and starts to wake', () => {
    const badge = machineConnection(device({ ...cloud, rest: 'put-away' }));
    expect(badge).toMatchObject({ label: 'Asleep', tone: 'idle' });
    expect(badge.title).toContain('Start it to wake it');
  });

  it('says a cloud device waking up is on its way, in amber', () => {
    expect(machineConnection(device({ ...cloud, rest: 'waking' }))).toMatchObject({
      label: 'Waking up',
      tone: 'warning',
    });
    expect(
      machineConnection(device({ ...cloud, state: 'unknown', connection: null, rest: 'starting' }))
    ).toMatchObject({ label: 'Starting', tone: 'warning' });
  });

  it('keeps a Switch Cloud device in trouble red: nothing explains it resting', () => {
    expect(machineConnection(device({ ...cloud, rest: null }))).toMatchObject({
      label: 'Offline',
      tone: 'problem',
    });
  });

  it('says a connected device is online whatever its rest says', () => {
    expect(machineConnection(device({ ...cloud, state: 'online', rest: 'asleep' }))).toMatchObject({
      label: 'Online',
      tone: 'ok',
    });
  });
});

describe('machineNotices', () => {
  it('says a sleeping cloud device is asleep, not that its agents are down', () => {
    expect(machineNotices(device({ ...cloud, rest: 'asleep' }), null)).toEqual([
      { key: 'connection', tone: 'idle', title: 'Asleep', body: 'Wakes on the next message.' },
    ]);
  });

  it('warns that an offline computer’s agents do not run', () => {
    const [notice] = machineNotices(device({}), null);
    expect(notice).toMatchObject({ key: 'connection', tone: 'problem', title: 'Offline' });
  });
});

describe('arrangeMachines', () => {
  it('lists a sleeping cloud device after the connected ones and before the offline ones', () => {
    const { live } = arrangeMachines([
      device({ id: 'a', name: 'a-offline' }),
      device({ ...cloud, rest: 'asleep' }),
      device({ id: 'b', name: 'b-online', state: 'online' }),
      device({ id: 'c', name: 'c-never', state: 'unknown', connection: null }),
    ]);
    expect(live.map((machine) => machine.name)).toEqual([
      'b-online',
      'Switch Cloud',
      'a-offline',
      'c-never',
    ]);
  });
});

describe('the controller and its release', () => {
  const online = { state: 'online' as const, updatedBy: 'self' as const, version: '0.33.3' };
  const named = (release: Partial<NonNullable<DeviceDetail['release']>>) => ({
    wanted: '0.33.4',
    running: '0.33.3',
    current: false,
    ...release,
  });

  it('says behind only when the server says so, or on any difference from a server too old to say', () => {
    expect(
      controllerRelease(device({ ...online, release: named({ behind: true }) })).badge
    ).toEqual({
      label: 'Behind',
      tone: 'warning',
    });
    expect(
      controllerRelease(device({ ...online, version: '0.33.5', release: named({ behind: false }) }))
        .badge
    ).toBeNull();
    expect(
      controllerRelease(device({ ...online, release: named({ behind: null }) })).badge
    ).toBeNull();
    expect(controllerRelease(device({ ...online, release: named({}) })).badge).toEqual({
      label: 'Behind',
      tone: 'warning',
    });
  });

  it('shows up to date on the Controller updates card, and leaves the notices to it', () => {
    const current = device({
      ...online,
      version: '0.33.4',
      release: named({ running: '0.33.4', current: true, behind: false }),
    });
    expect(controllerUpdates(current)).toMatchObject({
      badge: { label: 'Up to date', tone: 'ok' },
      running: '0.33.4',
      serverRelease: '0.33.4',
      failed: null,
    });
    const behind = device({ ...online, release: named({ behind: true }) });
    expect(machineNotices(behind, null).map((notice) => notice.key)).not.toContain('release');
  });

  it('says an update failed, and why, as the start guard reported it', () => {
    const reverted = device({
      ...online,
      release: named({ behind: true }),
      update: {
        target: '0.33.4',
        state: 'failed',
        problem:
          '0.33.4 was installed but did not start (exit code 2). This device went back to 0.33.3.',
      },
    });
    expect(controllerUpdates(reverted)).toMatchObject({
      badge: { label: 'Update failed', tone: 'problem' },
      failed: {
        title: 'Update to 0.33.4 failed',
        body: '0.33.4 was installed but did not start (exit code 2). This device went back to 0.33.3.',
      },
    });
    // Offline, the failure is still the last thing it said: the badge agrees with the notice.
    expect(controllerUpdates({ ...reverted, state: 'offline' }).badge).toEqual({
      label: 'Update failed',
      tone: 'problem',
    });
  });

  it('says a restart is needed, and waits for idle, only while the device is connected', () => {
    const update = { target: '0.33.4', state: 'restart_needed', problem: null };
    const restart = device({ ...online, release: named({ behind: true }), update });
    expect(controllerUpdates(restart)).toMatchObject({
      badge: { label: 'Restart needed', tone: 'warning' },
      restartNeeded: 'It installed it; restart it to run it.',
    });
    const waiting = { ...restart, update: { ...update, state: 'waiting_idle' } };
    expect(controllerUpdates(waiting)).toMatchObject({
      badge: { label: 'Updating when idle', tone: 'warning' },
      waiting: 'Waiting for running sessions to finish before installing 0.33.4 and restarting.',
    });
    for (const offline of [restart, waiting].map((m) => ({ ...m, state: 'offline' as const })))
      expect(controllerUpdates(offline)).toMatchObject({
        badge: { label: 'Behind', tone: 'warning' },
        waiting: null,
        restartNeeded: null,
      });
  });

  it('explains a release on the other line with no badge, and says when the server names none', () => {
    const withheld = device({
      ...online,
      version: '0.33.4-dev.997.g84b768d',
      releaseWithheld: {
        reason: 'different_line',
        named: '0.33.4',
        running: '0.33.4-dev.997.g84b768d',
      },
    });
    const updates = controllerUpdates(withheld);
    expect(updates.badge).toBeNull();
    expect(updates.noRelease).toBe(false);
    expect(updates.withheld).toBe(
      "This device runs a development build (0.33.4-dev.997.g84b768d). This server offers 0.33.4, a stable release, so it doesn't update this device. To move it, install the server's release on that device."
    );
    expect(controllerUpdates(device({ ...online, version: '0.33.4' })).noRelease).toBe(true);
  });

  it('says a version it couldn’t read couldn’t be read, rather than that Switch names no release', () => {
    for (const version of [null, 'v0.33.4'])
      expect(controllerUpdates(device({ ...online, version }))).toMatchObject({
        noRelease: false,
        unreadable: expect.stringContaining("controller version couldn't be read"),
      });
  });
});
