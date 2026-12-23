import type { MachineRest } from '@switch-console/chat-ui/model/cloud-machine-state';
import {
  arrangeMachines,
  lastContact,
  machineCategory,
  placedAgents,
  platformLabel,
  sessionsLabel,
} from '@switch-console/chat-ui/model/device-state';
import { describe, expect, it } from 'vitest';
import type {
  MachineDetail,
  MachineProviderDetail,
  ManagedAgentView,
  OwnedMachine,
} from '@shared/core/managed-agents/managed-agents';
import {
  addDeviceRefusal,
  devicesIn,
  controllerRelease,
  emptyCategoryText,
  machineConnection,
  machineNotices,
  moveTarget,
  namesakeLabel,
} from './machine-state';

type ShownMachine = MachineDetail & { rest: MachineRest | null };

function machine(patch: Partial<ShownMachine> & { id: string }): ShownMachine {
  return {
    name: patch.id,
    rest: null,
    kind: 'daemon',
    state: 'online',
    providers: [],
    acceptsLogins: false,
    browserSignIn: false,
    cloud: false,
    workspacesDir: null,
    os: null,
    local: null,
    description: null,
    platform: null,
    version: null,
    connection: {
      connectedAt: '2026-10-01T10:00:00Z',
      disconnectedAt: null,
      disconnectReason: null,
    },
    release: null,
    releaseWithheld: null,
    updatedBy: null,
    update: null,
    resources: null,
    agents: [],
    lastSeenAt: null,
    observedAt: null,
    createdAt: null,
    revokedAt: null,
    ...patch,
  };
}

describe('machineConnection', () => {
  it('shows the Switch Cloud machine asleep, muted, where it would read as offline', () => {
    const asleep = machine({
      id: 'cloud',
      kind: 'ec2',
      cloud: true,
      state: 'offline',
      rest: 'asleep',
    });
    expect(machineConnection(asleep)).toEqual({
      label: 'Asleep',
      tone: 'idle',
      title: 'Wakes on the next message.',
    });
    expect(machineNotices(asleep, null)).toEqual([
      { key: 'connection', tone: 'idle', title: 'Asleep', body: 'Wakes on the next message.' },
    ]);
    expect(machineConnection({ ...asleep, rest: 'waking' })).toMatchObject({
      label: 'Waking up',
      tone: 'warning',
    });
    expect(machineConnection({ ...asleep, rest: null })).toMatchObject({
      label: 'Offline',
      tone: 'problem',
    });
  });

  it('says why an offline machine went', () => {
    const shown = machineConnection(
      machine({
        id: 'm',
        state: 'offline',
        connection: {
          connectedAt: '2026-10-01T10:00:00Z',
          disconnectedAt: '2026-10-01T11:00:00Z',
          disconnectReason: 'heartbeat_lapsed',
        },
      })
    );
    expect(shown.label).toBe('Offline');
    expect(shown.tone).toBe('problem');
    expect(shown.title).toContain('its connection stopped responding');
  });

  it('tells a machine that never connected from one that went', () => {
    expect(machineConnection(machine({ id: 'm', state: 'unknown', connection: null })).label).toBe(
      'Never connected'
    );
  });

  it('calls a machine the server says is online online, with no connection recorded yet', () => {
    const online = machine({ id: 'm', state: 'online', connection: null });
    expect(machineConnection(online)).toEqual({ label: 'Online', tone: 'ok', title: 'Connected.' });
    expect(machineNotices(online, null).map((notice) => notice.key)).not.toContain('connection');
  });
});

describe('controllerRelease', () => {
  it('flags nothing for a machine Console updates', () => {
    expect(controllerRelease(machine({ id: 'm', kind: 'console' }))).toEqual({
      title: 'Updates with Switch Console, which runs it.',
      badge: null,
    });
  });

  it('says a controller waiting for its sessions to end will update when idle', () => {
    const shown = controllerRelease(
      machine({
        id: 'm',
        version: '1.0.0',
        release: { wanted: '1.1.0', running: '1.0.0', current: false },
        update: { target: '1.1.0', state: 'waiting_idle', problem: null },
      })
    );
    expect(shown.badge).toEqual({ label: 'Updating when idle', tone: 'warning' });
  });

  it('calls a controller behind when it says nothing about the release', () => {
    const shown = controllerRelease(
      machine({ id: 'm', release: { wanted: '1.1.0', running: '1.0.0', current: false } })
    );
    expect(shown.badge?.label).toBe('Behind');
  });
});

describe('lastContact', () => {
  it('is the latest of what Switch heard while the machine is offline', () => {
    expect(
      lastContact(
        machine({
          id: 'm',
          state: 'offline',
          lastSeenAt: '2026-10-01T10:30:00Z',
          connection: {
            connectedAt: '2026-10-01T10:00:00Z',
            disconnectedAt: '2026-10-01T11:00:00Z',
            disconnectReason: null,
          },
        }),
        new Date('2026-10-02T00:00:00Z')
      )
    ).toBe('2026-10-01T11:00:00Z');
  });
});

describe('platformLabel', () => {
  it('names the operating system the way people do', () => {
    expect(platformLabel({ os: 'macos', arch: 'arm64', osVersion: '15.1' })).toBe(
      'macOS 15.1 · arm64'
    );
    expect(platformLabel(null)).toBeNull();
  });
});

describe('arrangeMachines', () => {
  it('puts this computer first, connected machines next, and removed ones apart', () => {
    const { live, removed } = arrangeMachines([
      machine({ id: 'b-offline', state: 'offline' }),
      machine({ id: 'a-online' }),
      machine({ id: 'gone', state: 'revoked' }),
      machine({ id: 'z-laptop', local: { kind: 'this-computer' } }),
    ]);
    expect(live.map((m) => m.id)).toEqual(['z-laptop', 'a-online', 'b-offline']);
    expect(removed.map((m) => m.id)).toEqual(['gone']);
  });
});

describe('machineNotices', () => {
  it('has nothing to say about a healthy machine', () => {
    expect(machineNotices(machine({ id: 'm' }), null)).toEqual([]);
  });

  it('says a machine is offline, and why', () => {
    const [notice] = machineNotices(
      machine({
        id: 'm',
        state: 'offline',
        connection: {
          connectedAt: '2026-10-01T10:00:00Z',
          disconnectedAt: '2026-10-01T11:00:00Z',
          disconnectReason: 'heartbeat_lapsed',
        },
      }),
      null
    );
    expect(notice).toMatchObject({ key: 'connection', tone: 'problem', title: 'Offline' });
    expect(notice!.body).toContain('its connection stopped responding');
  });

  it('says only that a removed machine is removed', () => {
    const notices = machineNotices(
      machine({
        id: 'm',
        state: 'revoked',
        revokedAt: '2026-10-02T10:00:00Z',
        release: { wanted: '1.1.0', running: '1.0.0', current: false },
      }),
      null
    );
    expect(notices.map((n) => n.title)).toEqual(['Removed']);
  });

  it('flags a controller behind its release and providers that cannot run', () => {
    const notices = machineNotices(
      machine({
        id: 'm',
        release: { wanted: '1.1.0', running: '1.0.0', current: false },
        providers: [
          {
            provider: 'acme',
            ready: false,
            problem: 'login expired',
            detail: null,
            version: null,
            authSource: null,
            checkedAt: null,
            loginHelps: true,
          },
          {
            provider: 'other',
            ready: false,
            problem: 'not installed',
            detail: null,
            version: null,
            authSource: null,
            checkedAt: null,
            loginHelps: true,
          },
        ],
      }),
      null
    );
    expect(notices.map((n) => n.key)).toEqual(['release', 'providers']);
    expect(notices[1]!.body).toBe('acme: login expired');
  });

  it('flags a provider never signed in only when an agent on the machine runs on it', () => {
    const signedOut = (provider: string) => ({
      provider,
      ready: false,
      problem: 'not logged in',
      detail: null,
      version: null,
      authSource: null,
      checkedAt: null,
      loginHelps: true,
    });
    const box = machine({ id: 'm', providers: [signedOut('acme'), signedOut('other')] });
    expect(machineNotices(box, null)).toEqual([]);
    expect(machineNotices(box, new Set())).toEqual([]);
    const [notice] = machineNotices(box, new Set(['acme']));
    expect(notice).toMatchObject({ key: 'providers', body: 'acme: not logged in' });
  });
});

describe('sessionsLabel', () => {
  const resources = {
    diskFreeBytes: 1,
    diskTotalBytes: 2,
    memFreeBytes: 1,
    memTotalBytes: 2,
    sessionsRunning: 1,
  };

  it('shows the limit when there is one', () => {
    expect(sessionsLabel({ ...resources, sessionsMax: 4 })).toBe('1 of 4');
  });

  it('shows only the count when the controller enforces no limit', () => {
    expect(sessionsLabel({ ...resources, sessionsMax: 0 })).toBe('1');
  });
});

describe('moveTarget', () => {
  const ready: MachineProviderDetail = {
    provider: 'claude',
    ready: true,
    problem: null,
    detail: null,
    version: null,
    authSource: null,
    checkedAt: null,
    loginHelps: true,
  };

  it('takes an agent on a connected machine with its provider signed in', () => {
    expect(moveTarget(machine({ id: 'm', providers: [ready] }), 'claude', null, [])).toMatchObject({
      selectable: true,
      tone: 'ok',
    });
  });

  it('refuses what Switch refuses: offline, not installed, signed out', () => {
    expect(
      moveTarget(machine({ id: 'm', state: 'offline', providers: [ready] }), 'claude', null, [])
    ).toMatchObject({
      selectable: false,
      line: 'Offline. Bring it online to move agents here.',
    });
    expect(moveTarget(machine({ id: 'm', providers: [] }), 'claude', null, []).selectable).toBe(
      false
    );
    for (const problem of ['not installed', 'not logged in', 'login expired'])
      expect(
        moveTarget(
          machine({ id: 'm', providers: [{ ...ready, ready: false, problem }] }),
          'claude',
          null,
          []
        ).selectable
      ).toBe(false);
  });

  it('takes a sleeping Switch Cloud machine, which the move wakes', () => {
    expect(
      moveTarget(
        machine({ id: 'cloud', kind: 'ec2', cloud: true, state: 'offline', providers: [ready] }),
        'claude',
        'asleep',
        []
      )
    ).toEqual({
      selectable: true,
      tone: 'ok',
      line: 'Wakes for the move.',
    });
  });

  it('refuses a Switch Cloud machine put away, which only its owner starts', () => {
    expect(
      moveTarget(
        machine({ id: 'cloud', kind: 'ec2', cloud: true, state: 'offline', providers: [ready] }),
        'claude',
        'put-away',
        []
      )
    ).toEqual({
      selectable: false,
      tone: 'idle',
      line: 'Asleep. It can take agents once it is up.',
    });
  });

  it('takes a machine without the provider when another offered one runs there', () => {
    const codex = { ...ready, provider: 'codex' };
    const offered = [
      { id: 'claude', name: 'Claude Code' },
      { id: 'codex', name: 'Codex' },
      { id: 'cursor', name: 'Cursor' },
    ];
    expect(moveTarget(machine({ id: 'm', providers: [codex] }), 'claude', null, offered)).toEqual({
      selectable: true,
      tone: 'warning',
      line: 'No Claude Code here: runs with Codex instead.',
    });
    expect(moveTarget(machine({ id: 'm', providers: [] }), 'claude', null, offered)).toMatchObject({
      selectable: false,
    });
  });

  it('lets a sign-in not checked yet through, as Switch does', () => {
    expect(
      moveTarget(
        machine({
          id: 'm',
          providers: [{ ...ready, ready: false, problem: 'login not checked yet' }],
        }),
        'claude',
        null,
        []
      )
    ).toMatchObject({ selectable: true, tone: 'warning' });
  });
});

describe('machineCategory', () => {
  it('groups the cloud machine, SSH hosts and every other computer', () => {
    expect(machineCategory(machine({ id: 'c', cloud: true }))).toBe('cloud');
    expect(machineCategory(machine({ id: 's', local: { kind: 'ssh-host', sshHost: 'box' } }))).toBe(
      'ssh-host'
    );
    expect(machineCategory(machine({ id: 't', local: { kind: 'this-computer' } }))).toBe(
      'computer'
    );
    expect(machineCategory(machine({ id: 'd' }))).toBe('computer');
  });
});

describe('placedAgents', () => {
  const on = (id: string | null) =>
    ({
      machine: id ? { id, name: id, kind: 'daemon', state: 'online' } : null,
    }) as ManagedAgentView;

  it('counts the agents placed on the device once the list is read', () => {
    expect(
      placedAgents({ data: [on('m1'), on('m1'), on('m2'), on(null)], isError: false }, 'm1')
    ).toEqual({ kind: 'known', count: 2 });
    expect(placedAgents({ data: null, isError: false }, 'm1')).toEqual({ kind: 'known', count: 0 });
  });

  it('says when the list is not read yet, or could not be', () => {
    expect(placedAgents({ data: undefined, isError: false }, 'm1')).toEqual({ kind: 'loading' });
    expect(placedAgents({ data: undefined, isError: true }, 'm1')).toEqual({ kind: 'unreadable' });
  });
});

describe('emptyCategoryText', () => {
  const external = {
    name: 'Acme',
    url: 'https://switch.example.com',
    managed: false,
    managementKind: null,
    sshHost: null,
  };

  it('says an SSH host joins when an agent is created on it, on a server it can reach', () => {
    expect(emptyCategoryText('ssh-host', external)).toMatch(/joins when you create an agent/);
  });

  it('says no SSH host can run agents for a server only this computer reaches', () => {
    for (const server of [
      { ...external, managed: true, managementKind: 'local' as const },
      { ...external, url: 'http://localhost:8001' },
    ])
      expect(emptyCategoryText('ssh-host', server)).toMatch(/an SSH host cannot run its agents/);
  });

  it('names the one host that can run agents for a server Console runs on it', () => {
    expect(
      emptyCategoryText('ssh-host', {
        ...external,
        managed: true,
        managementKind: 'remote',
        sshHost: 'build-box',
      })
    ).toMatch(/only that host/);
  });

  it('says how a cloud device appears', () => {
    expect(emptyCategoryText('cloud', external)).toMatch(/Switch Cloud as its run location/);
  });

  it('points to Add device only where it is offered', () => {
    expect(emptyCategoryText('computer', external)).toMatch(/enrolled with Add device/);
    expect(
      emptyCategoryText('computer', { ...external, managed: true, managementKind: 'local' })
    ).not.toMatch(/Add device/);
  });
});

describe('addDeviceRefusal', () => {
  const server = { name: 'Local Switch', managed: false, managementKind: null };

  it('refuses on a server Console runs on this computer, and says why', () => {
    for (const managementKind of ['local', null] as const)
      expect(addDeviceRefusal({ ...server, managed: true, managementKind })).toMatch(
        /^Local Switch runs on this computer and only this computer can reach it/
      );
  });

  it('leaves a server Console runs on an SSH host, or anyone else’s, to the server to answer', () => {
    expect(addDeviceRefusal({ ...server, managed: true, managementKind: 'remote' })).toBeNull();
    expect(addDeviceRefusal(server)).toBeNull();
  });
});

describe('namesakeLabel', () => {
  const NOW = new Date('2026-11-18T10:00:00Z');
  const device = (id: string, patch: Partial<OwnedMachine> = {}): OwnedMachine => ({
    id,
    name: 'GCXWMY2NX4',
    kind: 'console',
    state: 'offline',
    providers: [],
    acceptsLogins: false,
    browserSignIn: false,
    cloud: false,
    workspacesDir: null,
    os: 'macos',
    lastSeenAt: null,
    local: null,
    ...patch,
  });

  it('tells devices of one name apart by when each was last seen', () => {
    const here = device('here', { state: 'online', local: { kind: 'this-computer' } });
    const last = device('last-night', { lastSeenAt: '2026-11-17T20:00:00Z' });
    const never = device('never');
    const machines = [here, last, never];
    expect(namesakeLabel(last, machines, NOW)).toBe('Last seen 14 hours ago');
    expect(namesakeLabel(never, machines, NOW)).toBe('Never seen');
    // This computer, and a device online now, need no telling apart.
    expect(namesakeLabel(here, machines, NOW)).toBeNull();
    expect(namesakeLabel(device('busy', { state: 'online' }), machines, NOW)).toBeNull();
  });

  it('says nothing of a device whose name is its own, a revoked namesake not counting', () => {
    const own = device('own', { name: 'build-box', lastSeenAt: '2026-11-17T20:00:00Z' });
    const alone = device('alone');
    expect(namesakeLabel(own, [own, alone], NOW)).toBeNull();
    expect(namesakeLabel(alone, [alone, device('gone', { state: 'revoked' })], NOW)).toBeNull();
  });
});

describe('devicesIn', () => {
  const machines = [
    machine({ id: 'zeta' }),
    machine({ id: 'here', local: { kind: 'this-computer' } }),
    machine({ id: 'gone', state: 'revoked' }),
    machine({ id: 'cloud', kind: 'ec2', cloud: true, state: 'offline' }),
    machine({ id: 'alpha', state: 'offline' }),
  ];

  it('puts Switch Cloud apart from the other devices, never this computer or a removed one', () => {
    expect(devicesIn(machines, 'cloud').map((m) => m.id)).toEqual(['cloud']);
    expect(devicesIn(machines, 'others').map((m) => m.id)).toEqual(['alpha', 'zeta']);
  });
});
