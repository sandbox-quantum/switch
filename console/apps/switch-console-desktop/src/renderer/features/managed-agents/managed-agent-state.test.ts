import { describe, expect, it } from 'vitest';
import type { CloudMachine } from '@shared/core/cloud-agents/cloud-agents';
import type { ManagedAgentView, OwnedMachine } from '@shared/core/managed-agents/managed-agents';
import {
  agentMachineRest,
  disconnectedLast,
  machineProblem,
  machineTone,
  machineWorkspaceFor,
  managedAgentState,
} from './managed-agent-state';

const AGENT: ManagedAgentView = {
  serverId: 'server-1',
  workspaceId: 'workspace-1',
  agentId: 'agent-1',
  name: 'pm-agent',
  displayName: null,
  iconUrl: null,
  description: '',
  machine: { id: 'controller-1', name: 'laptop', kind: 'console', state: 'online' },
  desiredState: 'running',
  revision: 1,
  definition: {
    provider: 'claude',
    model: null,
    advancedConfig: {},
    instructions: '',
    autoApprove: false,
    autoMode: false,
    directory: null,
    isolation: 'shared',
  },
  status: { process: 'running', attached: true, reason: null, detail: null, directory: null },
};

describe('managedAgentState', () => {
  it('is running once its machine says it runs and is connected', () => {
    expect(managedAgentState(AGENT, null)).toEqual({ label: 'Running', tone: 'ok', detail: null });
  });

  it('is connecting while it runs but has not connected to Switch', () => {
    expect(
      managedAgentState({ ...AGENT, status: { ...AGENT.status!, attached: false } }, null).label
    ).toBe('Connecting');
  });

  it('is starting before its machine reports it', () => {
    expect(managedAgentState({ ...AGENT, status: null }, null).label).toBe('Starting');
  });

  it('says why it failed, in its machine’s words', () => {
    expect(
      managedAgentState(
        {
          ...AGENT,
          status: {
            process: 'failed',
            attached: false,
            reason: 'crash_loop',
            detail: 'Exited 1',
            directory: null,
          },
        },
        null
      )
    ).toEqual({ label: 'Failed', tone: 'problem', detail: 'Exited 1' });
  });

  it('is stopping until its machine stops it, then stopped', () => {
    expect(managedAgentState({ ...AGENT, desiredState: 'stopped' }, null).label).toBe('Stopping');
    expect(managedAgentState({ ...AGENT, desiredState: 'stopped', status: null }, null).label).toBe(
      'Stopped'
    );
  });

  it('says its machine is offline or gone rather than guessing at the agent', () => {
    expect(
      managedAgentState({ ...AGENT, machine: { ...AGENT.machine!, state: 'unknown' } }, null).label
    ).toBe('Machine offline');
    expect(
      managedAgentState({ ...AGENT, machine: { ...AGENT.machine!, state: 'revoked' } }, null).label
    ).toBe('Machine removed');
    expect(managedAgentState({ ...AGENT, machine: null }, null).label).toBe('No machine');
  });
});

const LAPTOP: OwnedMachine = {
  ...AGENT.machine!,
  local: { kind: 'this-computer' },
  providers: [{ provider: 'claude', ready: true, problem: null, detail: null, loginHelps: true }],
  acceptsLogins: false,
  browserSignIn: false,
  cloud: false,
  workspacesDir: null,
  os: null,
  lastSeenAt: null,
};

describe('machineWorkspaceFor', () => {
  it('joins the machine’s workspaces folder and the agent’s name', () => {
    expect(machineWorkspaceFor({ ...LAPTOP, workspacesDir: '/srv/ws/' }, 'pm-agent')).toBe(
      '/srv/ws/pm-agent'
    );
    expect(machineWorkspaceFor({ ...LAPTOP, workspacesDir: 'C:\\ws' }, 'pm-agent')).toBe(
      'C:\\ws\\pm-agent'
    );
  });

  it('is null without a folder or a name', () => {
    expect(machineWorkspaceFor(LAPTOP, 'pm-agent')).toBeNull();
    expect(machineWorkspaceFor({ ...LAPTOP, workspacesDir: '/srv/ws' }, ' ')).toBeNull();
  });
});

describe('machineProblem', () => {
  it('finds nothing wrong with an agent running on an answering machine', () => {
    expect(machineProblem(AGENT, LAPTOP, null)).toBeNull();
    expect(machineTone(AGENT, LAPTOP, null)).toBe('ok');
  });

  it('says the machine stopped answering', () => {
    const offline = { ...AGENT, machine: { ...AGENT.machine!, state: 'unknown' as const } };
    expect(machineProblem(offline, LAPTOP, null)).toBe(
      'laptop stopped answering. The agent resumes when it reconnects.'
    );
    expect(machineTone(offline, LAPTOP, null)).toBe('problem');
  });

  it('gives the agent’s failure in its machine’s words', () => {
    const failed = {
      ...AGENT,
      status: {
        process: 'failed',
        attached: false,
        reason: 'crash_loop',
        detail: 'Exited 1',
        directory: null,
      },
    };
    expect(machineProblem(failed, LAPTOP, null)).toBe('Exited 1');
  });

  it('says the provider is not ready there', () => {
    expect(
      machineProblem(
        AGENT,
        {
          ...LAPTOP,
          providers: [
            {
              provider: 'claude',
              ready: false,
              problem: 'not logged in',
              detail: null,
              loginHelps: true,
            },
          ],
        },
        null
      )
    ).toBe('Claude Code is not ready on laptop: not logged in.');
  });

  it('says what the machine said about a provider that is not ready', () => {
    expect(
      machineProblem(
        AGENT,
        {
          ...LAPTOP,
          providers: [
            {
              provider: 'claude',
              ready: false,
              problem: 'not logged in',
              detail: 'Its login is in the OS keyring.',
              loginHelps: true,
            },
          ],
        },
        null
      )
    ).toBe('Claude Code is not ready on laptop: not logged in. Its login is in the OS keyring.');
  });

  it('is quiet, not alarming, while the agent is stopped', () => {
    const stopped = { ...AGENT, desiredState: 'stopped' as const, status: null };
    expect(machineProblem(stopped, LAPTOP, null)).toBeNull();
    expect(machineTone(stopped, LAPTOP, null)).toBe('idle');
  });
});

const CLOUD_AGENT: ManagedAgentView = {
  ...AGENT,
  machine: { id: 'controller-cloud', name: 'cloud-box', kind: 'ec2', state: 'offline' },
  status: null,
};

const ASLEEP: CloudMachine = {
  machine_id: 'machine-1',
  state: 'stopped',
  desired_state: 'stopped',
  stop_reason: 'idle',
  stopped_by_admin: false,
  sleeping: true,
  revision: 1,
  instance_type: null,
  error: null,
  error_code: null,
  retain_until: null,
  heartbeat_at: null,
  disk: null,
  memory: null,
  agents: [],
  controller_id: 'controller-cloud',
};

const NOW = Date.parse('2026-01-15T00:00:00Z');

describe('a Switch Cloud machine at rest', () => {
  it('finds the machine resting behind an offline cloud controller', () => {
    expect(agentMachineRest(CLOUD_AGENT.machine, [ASLEEP], NOW)).toBe('asleep');
    expect(
      agentMachineRest(
        CLOUD_AGENT.machine,
        [
          {
            ...ASLEEP,
            backend: 'box',
            desired_state: 'running',
            sleeping: false,
            state: 'provisioning',
          },
        ],
        NOW
      )
    ).toBe('waking');
  });

  it('finds no rest for a machine in trouble, connected, not in the cloud or not listed', () => {
    expect(
      agentMachineRest(CLOUD_AGENT.machine, [{ ...ASLEEP, state: 'error', error_code: 'x' }], NOW)
    ).toBeNull();
    expect(
      agentMachineRest({ ...CLOUD_AGENT.machine!, state: 'online' }, [ASLEEP], NOW)
    ).toBeNull();
    expect(
      agentMachineRest({ ...CLOUD_AGENT.machine!, kind: 'console' }, [ASLEEP], NOW)
    ).toBeNull();
    expect(agentMachineRest(CLOUD_AGENT.machine, [], NOW)).toBeNull();
    expect(agentMachineRest(CLOUD_AGENT.machine, null, NOW)).toBeNull();
  });

  it('says an agent on a sleeping machine is asleep, not that its machine is offline', () => {
    expect(managedAgentState(CLOUD_AGENT, 'asleep')).toEqual({
      label: 'Asleep',
      tone: 'idle',
      detail: 'wakes on the next message',
    });
    expect(managedAgentState(CLOUD_AGENT, 'waking')).toEqual({
      label: 'Waking up',
      tone: 'busy',
      detail: null,
    });
    expect(managedAgentState(CLOUD_AGENT, null)).toEqual({
      label: 'Machine offline',
      tone: 'problem',
      detail: null,
    });
  });

  it('is no problem, and greys the machine’s dot', () => {
    expect(machineProblem(CLOUD_AGENT, null, 'asleep')).toBeNull();
    expect(machineTone(CLOUD_AGENT, null, 'asleep')).toBe('idle');
    expect(machineTone(CLOUD_AGENT, null, 'stopped')).toBe('idle');
    expect(machineTone(CLOUD_AGENT, null, null)).toBe('problem');
  });
});

describe('disconnectedLast', () => {
  const online = { ...AGENT, agentId: 'online' };
  const asleep = { ...CLOUD_AGENT, agentId: 'asleep' };
  const broken = { ...CLOUD_AGENT, agentId: 'broken' };
  const placedNowhere = { ...AGENT, agentId: 'nowhere', machine: null };
  const offline = {
    ...AGENT,
    agentId: 'offline',
    machine: { ...AGENT.machine!, state: 'offline' as const },
  };

  it('keeps an agent on a sleeping cloud machine above the ones that cannot run', () => {
    const restOf = (machine: ManagedAgentView['machine']) =>
      machine === asleep.machine ? ('asleep' as const) : null;
    const agents = [
      placedNowhere,
      asleep,
      offline,
      online,
      { ...broken, machine: { ...CLOUD_AGENT.machine! } },
    ];
    expect(disconnectedLast(agents, restOf).map((agent) => agent.agentId)).toEqual([
      'online',
      'asleep',
      'nowhere',
      'offline',
      'broken',
    ]);
  });
});
