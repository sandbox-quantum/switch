import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, mkdtempSync, rmSync, truncateSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { silentLogger } from '../log';
import { dataLayout } from '../paths';
import { deleteAgentFolders } from './agent-removal';

describe('which session folders are a removed agent’s', () => {
  let dir: string;
  let sessions: string;
  const layout = () => dataLayout(join(dir, 'data'));
  const removal = () => ({ layout: layout(), sessionsBase: sessions, log: silentLogger });

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'agent-removal-'));
    sessions = join(dir, 'sessions');
    mkdirSync(sessions, { recursive: true });
    for (const agentId of ['agent-1', 'agent-2']) {
      mkdirSync(layout().agentDir(agentId), { recursive: true });
      mkdirSync(layout().watcherRoot(agentId), { recursive: true });
    }
  });
  afterEach(() => {
    rmSync(dir, { recursive: true, force: true });
  });

  const session = (name: string) => {
    const folder = join(sessions, createHash('sha256').update(name).digest('hex'));
    mkdirSync(folder, { recursive: true });
    return folder;
  };
  const owner = (agentId: string) => ({
    agentId,
    credentialsPath: layout().agentCredentials(agentId),
  });
  /** A session config as written before skills moved out of it, padded to `size` bytes. */
  const legacyConfig = (folder: string, agentId: string, size: number) => {
    const head = JSON.stringify({
      session: { agentId },
      execution: { credentialsPath: owner(agentId).credentialsPath, skills: [] },
      padding: '',
    });
    writeFileSync(
      join(folder, 'config.json'),
      head.replace('""', `"${'\\n'.repeat((size - head.length) / 2)}"`)
    );
  };

  it('finds a session by its owner marker without reading its config', async () => {
    const marked = session('marked');
    writeFileSync(join(marked, 'owner.json'), JSON.stringify(owner('agent-1')));
    // A config no reader could parse: the marker is all that is looked at.
    writeFileSync(join(marked, 'config.json'), '{ not json');
    const result = await deleteAgentFolders(removal(), 'agent-1');
    expect(existsSync(marked)).toBe(false);
    expect(result.failed).toEqual([]);
    expect(existsSync(layout().watcherRoot('agent-1'))).toBe(false);
  });

  it('falls back to the config when the marker is corrupt', async () => {
    const torn = session('torn');
    writeFileSync(join(torn, 'owner.json'), '{"agentId": "agent-1", "cred');
    writeFileSync(
      join(torn, 'config.json'),
      JSON.stringify({ session: { agentId: 'agent-1' }, execution: owner('agent-1') })
    );
    await deleteAgentFolders(removal(), 'agent-1');
    expect(existsSync(torn)).toBe(false);
  });

  it('removes an unmarked session whose config from before is over 8 MiB', async () => {
    const legacy = session('legacy');
    legacyConfig(legacy, 'agent-1', 9 * 1024 * 1024);
    const result = await deleteAgentFolders(removal(), 'agent-1');
    expect(existsSync(legacy)).toBe(false);
    expect(result.failed).toEqual([]);
  });

  it('keeps the agent’s folders while an unmarked session is too large to tell', async () => {
    const huge = session('huge');
    writeFileSync(join(huge, 'config.json'), '');
    truncateSync(join(huge, 'config.json'), 33 * 1024 * 1024);
    const result = await deleteAgentFolders(removal(), 'agent-1');
    expect(existsSync(huge)).toBe(true);
    expect(result.failed).toEqual([
      { path: `sessions/${huge.split(/[\\/]/).at(-1)}`, code: 'owner_unknown' },
    ]);
    // So the agent stays a leftover, and the next sweep looks again.
    expect(existsSync(layout().agentDir('agent-1'))).toBe(true);
    expect(existsSync(layout().watcherRoot('agent-1'))).toBe(true);
  });

  it('leaves a session whose marker names another agent’s credentials', async () => {
    const other = session('other');
    writeFileSync(
      join(other, 'owner.json'),
      JSON.stringify({ agentId: 'agent-1', credentialsPath: owner('agent-2').credentialsPath })
    );
    await deleteAgentFolders(removal(), 'agent-1');
    expect(existsSync(other)).toBe(true);
  });
});
