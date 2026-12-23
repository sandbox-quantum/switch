import { describe, expect, it } from 'vitest';
import type { ManagementController } from '@main/core/switch-servers/gateway-client';
import type { OwnedMachine } from '@shared/core/managed-agents/managed-agents';
import {
  machineProvider,
  ownedMachines,
  preferredFirst,
  thisComputerReport,
} from './owned-machines';

function controller(patch: Partial<ManagementController> & { id: string }): ManagementController {
  return {
    name: patch.id,
    description: null,
    kind: 'daemon',
    state: 'online',
    lastSeenAt: null,
    revokedAt: null,
    providers: [],
    workspacesDir: null,
    os: null,
    sealingKey: null,
    platform: null,
    version: null,
    browserSignIn: false,
    deliversSecrets: false,
    connection: null,
    release: null,
    releaseWithheld: null,
    report: null,
    createdAt: null,
    ...patch,
  };
}

describe('machineProvider', () => {
  it('is ready only when installed and logged in', () => {
    expect(
      machineProvider({
        provider: 'claude',
        installed: true,
        auth: 'ok',
        problem: null,
        loginHelps: true,
      })
    ).toEqual({
      provider: 'claude',
      ready: true,
      problem: null,
      detail: null,
      loginHelps: true,
    });
  });

  it('keeps the box model login the machine reported the provider runs on', () => {
    expect(
      machineProvider({
        provider: 'goose',
        installed: true,
        auth: 'ok',
        problem: null,
        loginHelps: true,
        boxModelLogin: 'amazon-bedrock',
      }).boxModelLogin
    ).toBe('amazon-bedrock');
  });

  it('keeps what the machine warns of a ready provider, still ready', () => {
    const warning =
      'Signed in to Kiro CLI with the login stored on this device, which Kiro uses instead of the KIRO_API_KEY it was given. Run kiro-cli logout on this device to use the key.';
    expect(
      machineProvider({
        provider: 'kiro',
        installed: true,
        auth: 'ok',
        problem: warning,
        loginHelps: true,
      })
    ).toEqual({ provider: 'kiro', ready: true, problem: null, detail: warning, loginHelps: true });
  });

  it('says nothing more of a ready GA provider than that it is ready, as before', () => {
    expect(
      machineProvider({
        provider: 'claude',
        installed: true,
        auth: 'ok',
        problem: 'The claude login given to this machine is not used.',
        loginHelps: true,
      })
    ).toEqual({ provider: 'claude', ready: true, problem: null, detail: null, loginHelps: true });
  });

  it('says why a provider is not ready', () => {
    const problem = (installed: boolean, auth: 'ok' | 'expired' | 'missing' | 'unknown') =>
      machineProvider({ provider: 'codex', installed, auth, problem: null, loginHelps: true });
    expect(problem(false, 'ok')).toEqual({
      provider: 'codex',
      ready: false,
      problem: 'not installed',
      detail: null,
      loginHelps: true,
    });
    expect(problem(true, 'missing').problem).toBe('not logged in');
    expect(problem(true, 'expired').problem).toBe('login expired');
    expect(problem(true, 'unknown')).toEqual({
      provider: 'codex',
      ready: false,
      problem: 'login not checked yet',
      detail: null,
      loginHelps: true,
    });
  });

  it('says a login the machine could not confirm is not confirmed, not ready, with its reason', () => {
    expect(
      machineProvider({
        provider: 'copilot',
        installed: true,
        auth: 'unconfirmed',
        problem: 'Its token is in the system keychain, which this check can’t read.',
        loginHelps: true,
      })
    ).toEqual({
      provider: 'copilot',
      ready: false,
      problem: 'login not confirmed',
      detail: 'Its token is in the system keychain, which this check can’t read.',
      loginHelps: true,
    });
  });

  it('stops waiting on a login the machine could not check, and says why', () => {
    expect(
      machineProvider({
        provider: 'claude',
        installed: true,
        auth: 'unknown',
        problem: 'Claude Code did not say whether it is signed in. It may be too old.',
        loginHelps: true,
      })
    ).toEqual({
      provider: 'claude',
      ready: false,
      problem: 'login could not be checked',
      detail: 'Claude Code did not say whether it is signed in. It may be too old.',
      loginHelps: true,
    });
  });

  it('passes on that signing in would not make a provider ready', () => {
    expect(
      machineProvider({
        provider: 'codex',
        installed: true,
        auth: 'missing',
        problem: 'An administrator pins where Codex keeps logins.',
        loginHelps: false,
      })
    ).toMatchObject({ ready: false, problem: 'not logged in', loginHelps: false });
  });
});

describe('ownedMachines', () => {
  it('lists every machine but the revoked ones, and says which are this computer or an SSH host', () => {
    const machines = ownedMachines(
      [
        controller({
          id: 'laptop',
          kind: 'console',
          providers: [
            { provider: 'claude', installed: true, auth: 'ok', problem: null, loginHelps: true },
          ],
          workspacesDir: '/data/workspaces',
          os: null,
        }),
        controller({ id: 'box', state: 'unknown' }),
        controller({
          id: 'cloud-vm',
          sealingKey: { key: 'a2V5', keyId: 'id' },
          browserSignIn: true,
        }),
        controller({ id: 'gone', state: 'revoked' }),
      ],
      { thisComputer: 'laptop', sshHosts: [{ controllerId: 'box', sshHost: 'devbox' }] }
    );
    expect(machines).toEqual([
      {
        id: 'laptop',
        name: 'laptop',
        kind: 'console',
        state: 'online',
        providers: [
          { provider: 'claude', ready: true, problem: null, detail: null, loginHelps: true },
        ],
        workspacesDir: '/data/workspaces',
        os: null,
        lastSeenAt: null,
        local: { kind: 'this-computer' },
        acceptsLogins: false,
        browserSignIn: false,
        cloud: false,
      },
      {
        id: 'box',
        name: 'box',
        kind: 'daemon',
        state: 'unknown',
        providers: [],
        workspacesDir: null,
        os: null,
        lastSeenAt: null,
        local: { kind: 'ssh-host', sshHost: 'devbox' },
        acceptsLogins: false,
        browserSignIn: false,
        cloud: false,
      },
      {
        id: 'cloud-vm',
        name: 'cloud-vm',
        kind: 'daemon',
        state: 'online',
        providers: [],
        workspacesDir: null,
        os: null,
        lastSeenAt: null,
        local: null,
        acceptsLogins: true,
        browserSignIn: true,
        cloud: false,
      },
    ]);
  });

  it('offers this computer a login once its controller registered the key Console keeps for it', () => {
    const [laptop] = ownedMachines(
      [controller({ id: 'laptop', kind: 'console', sealingKey: { key: 'a2V5', keyId: 'id' } })],
      { thisComputer: 'laptop', sshHosts: [], thisComputerKeyed: true }
    );
    expect(laptop?.acceptsLogins).toBe(true);
    const [fresh] = ownedMachines([controller({ id: 'laptop', kind: 'console' })], {
      thisComputer: 'laptop',
      sshHosts: [],
    });
    expect(fresh?.acceptsLogins).toBe(false);
  });

  it('without a key Console keeps for this computer (additional_agent_providers off), offers it no login, whatever key Switch reports', () => {
    const [laptop] = ownedMachines(
      [controller({ id: 'laptop', kind: 'console', sealingKey: { key: 'a2V5', keyId: 'id' } })],
      { thisComputer: 'laptop', sshHosts: [] }
    );
    expect(laptop?.acceptsLogins).toBe(false);
  });

  it('marks the owner’s Switch Cloud machine', () => {
    const [cloud] = ownedMachines([controller({ id: 'ec2', kind: 'ec2' })], {
      thisComputer: null,
      sshHosts: [],
    });
    expect(cloud?.cloud).toBe(true);
  });

  it('says a box takes model logins only where the server says so', () => {
    const local = { thisComputer: null, sshHosts: [] };
    const [box, other, older] = ownedMachines(
      [
        controller({ id: 'box', kind: 'ec2', modelLogins: true }),
        controller({ id: 'other', kind: 'ec2', modelLogins: false }),
        controller({ id: 'older', kind: 'ec2', modelLogins: null }),
      ],
      local
    );
    expect(box!.modelLogins).toBe(true);
    expect(other!.modelLogins).toBe(false);
    expect(older!.modelLogins).toBeUndefined();
  });

  it('says a box runs Antigravity on Vertex AI only where the server says so', () => {
    const local = { thisComputer: null, sshHosts: [] };
    const [box, other, older] = ownedMachines(
      [
        controller({ id: 'box', kind: 'ec2', antigravityVertex: true }),
        controller({ id: 'other', kind: 'ec2', antigravityVertex: false }),
        controller({ id: 'older', kind: 'ec2', antigravityVertex: null }),
      ],
      local
    );
    expect(box!.antigravityVertex).toBe(true);
    expect(other!.antigravityVertex).toBe(false);
    expect(older!.antigravityVertex).toBeUndefined();
  });

  it('shows the cloud machine as Switch Cloud, whatever an older server named it', () => {
    const [cloud] = ownedMachines([controller({ id: 'ec2', kind: 'ec2', name: 'Switch cloud' })], {
      thisComputer: null,
      sshHosts: [],
    });
    expect(cloud?.name).toBe('Switch Cloud');
  });
});

describe('thisComputerReport', () => {
  const claude = { provider: 'claude', ready: true, problem: null, detail: null, loginHelps: true };
  function machine(patch: Partial<OwnedMachine>): OwnedMachine {
    return {
      id: 'mac',
      name: 'mac',
      kind: 'daemon',
      state: 'online',
      providers: [claude],
      acceptsLogins: false,
      browserSignIn: false,
      cloud: false,
      workspacesDir: null,
      os: null,
      lastSeenAt: null,
      local: { kind: 'this-computer' },
      ...patch,
    };
  }

  it('takes what this computer reported to the first server that has a report', async () => {
    const machines: Record<string, OwnedMachine[] | null> = {
      'no-management': null,
      'not-reported': [machine({ providers: [] })],
      reported: [machine({ id: 'other', local: null }), machine({})],
    };
    expect(
      await thisComputerReport(Object.keys(machines), (id) => Promise.resolve(machines[id]!))
    ).toEqual({ serverId: 'reported', providers: [claude] });
  });

  it('skips a server it cannot ask, and an offline report that may be stale', async () => {
    const report = await thisComputerReport(['down', 'offline'], (id) =>
      id === 'down'
        ? Promise.reject(new Error('signed out'))
        : Promise.resolve([machine({ state: 'offline' })])
    );
    expect(report).toBeNull();
  });

  it('is null when this computer runs no controller', async () => {
    expect(await thisComputerReport([], () => Promise.resolve([machine({})]))).toBeNull();
  });
});

describe('preferredFirst', () => {
  it('asks the server Console is on first, then the rest in order', () => {
    expect(preferredFirst(['a', 'b', 'c'], 'b')).toEqual(['b', 'a', 'c']);
    expect(preferredFirst(['a', 'b'], 'elsewhere')).toEqual(['a', 'b']);
    expect(preferredFirst(['a', 'b'], null)).toEqual(['a', 'b']);
  });
});
