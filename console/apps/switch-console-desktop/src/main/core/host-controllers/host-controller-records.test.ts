import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { HostControllerFile } from './host-controller-records';
import type { ConsoleHostRecord, StandardHostRecord } from './host-controller-service';

let dir: string;
const carriedPath = () => join(dir, 'state.json');
const standardPath = () => join(dir, 'standard.json');

const carried: ConsoleHostRecord = {
  kind: 'console',
  sshHost: 'build-box',
  serverId: 'server-1',
  controllerId: 'controller-1',
  workspaceId: 'workspace-1',
  name: 'build-box',
  supervision: 'systemd',
  dataDir: '~/.local/state/switch/agent-controller/console-server-1',
  bundle: '/home/ada/.local/state/switch/sdk-host/agent-controller-aaaa.mjs',
  sharedHost: '/home/ada/.local/state/switch/sdk-host/shared-host-b.mjs',
  node: '/usr/bin/node',
  path: '/usr/bin',
  enrolledAt: '2026-12-18T00:00:00.000Z',
};

const standard: StandardHostRecord = {
  kind: 'standard',
  sshHost: 'build-box',
  serverId: 'server-1',
  controllerId: 'controller-2',
  workspaceId: 'workspace-1',
  name: 'build-box',
  base: '~/.local/state/switch/agent-controller/server-server-1',
  dataDir:
    '/home/ada/.local/state/switch/agent-controller/server-server-1/workspace-controllers/x/workspace-1',
  unit: 'switch-agent-controller-1a2b3c4d',
  node: '/usr/bin/node',
  installedVersion: '0.33.4-dev.1002.ga99bd0c',
  enrolledAt: '2026-12-18T01:00:00.000Z',
};

beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), 'host-records-'));
});

afterEach(() => rmSync(dir, { recursive: true, force: true }));

describe('the host controller records', () => {
  it('keeps a standard install out of state.json, so an older Console never sees it', async () => {
    const records = new HostControllerFile({ carried: carriedPath, standard: standardPath });
    await records.set({ ...carried, sshHost: 'other-box', reason: 'no_npm' });
    await records.set(standard);
    const state = JSON.parse(readFileSync(carriedPath(), 'utf8'));
    expect(state.hosts.map((host: { sshHost: string }) => host.sshHost)).toEqual(['other-box']);
    expect(state.hosts[0]).not.toHaveProperty('kind');
    expect(await records.get('build-box', 'server-1')).toEqual(standard);
    expect(await records.get('other-box', 'server-1')).toEqual({
      ...carried,
      sshHost: 'other-box',
      reason: 'no_npm',
    });
  });

  it('reads a record an older Console wrote, and gives the host to the standard install when both exist', async () => {
    const { kind: _kind, ...older } = carried;
    writeFileSync(carriedPath(), JSON.stringify({ version: 1, hosts: [older] }));
    const records = new HostControllerFile({ carried: carriedPath, standard: standardPath });
    expect(await records.get('build-box', 'server-1')).toEqual(carried);

    await records.set(standard);
    expect(await records.all()).toEqual([standard]);
    expect(await records.leftover('build-box', 'server-1')).toEqual(carried);
    await records.delete('build-box', 'server-1', 'standard');
    expect(await records.get('build-box', 'server-1')).toEqual(carried);
    expect(await records.leftover('build-box', 'server-1')).toBeNull();
  });

  it('lists a failed standard install still being cleaned up apart, so it never hides the host’s controller', async () => {
    const records = new HostControllerFile({ carried: carriedPath, standard: standardPath });
    await records.set(carried);
    await records.set({
      ...standard,
      cleanup: { reason: 'Switch is unreachable', revoked: false, at: '' },
    });
    expect(await records.get('build-box', 'server-1')).toEqual(carried);
    expect(await records.leftover('build-box', 'server-1')).toBeNull();
    expect(await records.pending('build-box')).toEqual([
      { ...standard, cleanup: { reason: 'Switch is unreachable', revoked: false, at: '' } },
    ]);
    await records.delete('build-box', 'server-1', 'standard');
    expect(await records.pending()).toEqual([]);
    expect(await records.get('build-box', 'server-1')).toEqual(carried);
  });

  it('lists a failed set-up of this Console’s own controller only as pending, until it is deleted', async () => {
    const records = new HostControllerFile({ carried: carriedPath, standard: standardPath });
    const failed = { ...carried, cleanup: { reason: 'still online', revoked: false, at: '' } };
    await records.set(failed);
    expect(await records.all()).toEqual([]);
    expect(await records.get('build-box', 'server-1')).toBeNull();
    expect(await records.pending('build-box')).toEqual([failed]);
    await records.delete('build-box', 'server-1', 'console');
    expect(await records.pending()).toEqual([]);
  });

  it('reads a reason a newer Console recorded, keeping it as written, rather than refusing the file', async () => {
    const { kind: _kind, ...stored } = carried;
    writeFileSync(
      carriedPath(),
      JSON.stringify({
        version: 1,
        hosts: [
          { ...stored, reason: 'arm_host' },
          { ...stored, sshHost: 'other-box', reason: 'no_npm' },
        ],
      })
    );
    const records = new HostControllerFile({ carried: carriedPath, standard: standardPath });
    expect(await records.get('build-box', 'server-1')).toMatchObject({ reason: 'arm_host' });
    await records.set({ ...carried, sshHost: 'third-box' });
    const state = JSON.parse(readFileSync(carriedPath(), 'utf8'));
    expect(state.hosts.map((host: { reason?: string }) => host.reason)).toEqual([
      'arm_host',
      'no_npm',
      undefined,
    ]);
  });
});
