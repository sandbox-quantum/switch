import { describe, expect, it } from 'vitest';
import type { DeviceDetail, DeviceWords } from '../contracts/devices';
import { arrangeMachines, deviceState } from './device-state';

const WORDS: DeviceWords = {
  machineWord: 'device',
  switchLost: 'Switch',
  loginsRow: 'Takes logins',
  providerName: (provider) => provider,
};

const { machineConnection, machineNotices } = deviceState(WORDS);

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
