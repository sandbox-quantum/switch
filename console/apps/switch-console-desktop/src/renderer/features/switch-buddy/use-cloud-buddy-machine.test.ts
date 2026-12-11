import { describe, expect, it, vi } from 'vitest';
import { ensurePollDelay } from '@renderer/features/locations/components/add-agent-modal/cloud-wait';
import type { CloudMachine } from '@shared/core/cloud-agents/cloud-agents';
import type { OwnedMachine } from '@shared/core/managed-agents/managed-agents';
import { RpcError } from '@shared/lib/ipc/rpc-error';
import { cloudBuddyMachine, NO_WORKSPACE_LINE, needsWaking } from './use-cloud-buddy-machine';

vi.mock('@renderer/lib/ipc', () => ({ rpc: {}, events: { on: () => () => {} } }));

const NOW = Date.parse('2026-12-05T12:00:00Z');

function claimed(overrides: Partial<CloudMachine> = {}): CloudMachine {
  return {
    machine_id: 'cm-1',
    state: 'ready',
    desired_state: 'running',
    stop_reason: null,
    stopped_by_admin: false,
    sleeping: false,
    revision: 3,
    instance_type: null,
    error: null,
    error_code: null,
    retain_until: null,
    heartbeat_at: null,
    disk: null,
    memory: null,
    agents: [],
    controller_id: 'ctl-1',
    backend: 'box',
    start: null,
    ...overrides,
  };
}

function controller(state: OwnedMachine['state']): OwnedMachine {
  return {
    id: 'ctl-1',
    name: 'Switch Cloud',
    kind: 'ec2',
    state,
    providers: [],
    acceptsLogins: true,
    browserSignIn: true,
    cloud: true,
    workspacesDir: null,
    os: 'linux',
    lastSeenAt: null,
    local: null,
  };
}

const base = { claimError: null, wakeError: null, machines: [], now: NOW };

describe('cloudBuddyMachine', () => {
  it('is ready once the box’s controller is online', () => {
    const machine = controller('online');
    expect(cloudBuddyMachine({ ...base, claimed: claimed(), machines: [machine] })).toEqual({
      kind: 'ready',
      machine,
    });
  });

  it('says how far the box is while it gets ready, in plain words', () => {
    expect(cloudBuddyMachine({ ...base, claimed: undefined })).toEqual({
      kind: 'starting',
      line: 'Asking for your cloud box…',
    });
    expect(
      cloudBuddyMachine({
        ...base,
        claimed: claimed({ state: 'provisioning', controller_id: null }),
      })
    ).toEqual({ kind: 'starting', line: 'Getting your cloud box ready…' });
    expect(
      cloudBuddyMachine({ ...base, claimed: claimed(), machines: [controller('offline')] })
    ).toEqual({ kind: 'starting', line: 'Waiting for your cloud box to come online…' });
  });

  it('wakes a box that is asleep or that its owner stopped, but not one an administrator stopped', () => {
    expect(needsWaking(claimed({ sleeping: true }))).toBe(true);
    expect(needsWaking(claimed({ desired_state: 'stopped' }))).toBe(true);
    expect(needsWaking(claimed({ desired_state: 'stopped', stopped_by_admin: true }))).toBe(false);
    expect(
      cloudBuddyMachine({
        ...base,
        claimed: claimed({ desired_state: 'stopped', state: 'stopped' }),
      })
    ).toEqual({ kind: 'starting', line: 'Starting your cloud box again…' });
  });

  it('fails loud, and retryable, when the box is in error or could not be woken', () => {
    expect(
      cloudBuddyMachine({ ...base, claimed: claimed({ state: 'error', error: 'Out of room.' }) })
    ).toEqual({ kind: 'failed', error: 'Out of room.', retryable: true });
    expect(
      cloudBuddyMachine({
        ...base,
        claimed: claimed({ desired_state: 'stopped' }),
        wakeError: new Error('refused'),
      })
    ).toMatchObject({ kind: 'failed', retryable: true });
  });

  it('cannot retry a box an administrator stopped', () => {
    expect(
      cloudBuddyMachine({ ...base, claimed: claimed({ stopped_by_admin: true }) })
    ).toMatchObject({ kind: 'failed', retryable: false });
  });

  it('says a claim that failed, and the box limit as a limit', () => {
    expect(
      cloudBuddyMachine({ ...base, claimed: undefined, claimError: new Error('network down') })
    ).toMatchObject({ kind: 'failed', retryable: true });
    const full = new RpcError({
      __switchConsoleRpcError: true,
      code: 'CloudBoxesFullError',
      message: 'You have reached your cloud box limit.',
      data: { max: 2 },
    });
    expect(cloudBuddyMachine({ ...base, claimed: undefined, claimError: full })).toMatchObject({
      kind: 'full',
      notice: { title: 'You’ve reached your cloud box limit' },
    });
  });
});

describe('a claim refused for an account in no workspace', () => {
  const noWorkspace = new RpcError({
    __switchConsoleRpcError: true,
    code: 'CloudMachineNeedsWorkspaceError',
    message: 'A cloud machine is started in a workspace, and this account is in none on X yet.',
  });

  it('is said plainly, with Try again, which asks the server once more', () => {
    expect(cloudBuddyMachine({ ...base, claimed: undefined, claimError: noWorkspace })).toEqual({
      kind: 'failed',
      error: NO_WORKSPACE_LINE,
      retryable: true,
    });
  });

  it('is not asked again by itself, since main asked the server before refusing', () => {
    expect(ensurePollDelay({ hasData: false, error: noWorkspace, failuresInARow: 1 })).toBe(false);
    expect(ensurePollDelay({ hasData: false, error: noWorkspace, failuresInARow: 5 })).toBe(false);
  });
});
