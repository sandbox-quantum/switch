import { randomUUID } from 'node:crypto';
import { readFile, rename, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import type { SharedHostConfig } from './shared-config';

/**
 * Each session folder's owner marker: whose session it is, in a file small
 * enough to read whatever the size of its `config.json`, so removing an agent
 * finds its sessions without reading their configurations.
 */
export const SESSION_OWNER_FILE = 'owner.json';

/** Writes a session folder's owner marker, unless it already says the same. */
export async function writeSessionOwner(root: string, config: SharedHostConfig): Promise<void> {
  if (!config.execution) return;
  const body = JSON.stringify({
    agentId: config.session.agentId,
    credentialsPath: config.execution.credentialsPath,
  });
  const path = join(root, SESSION_OWNER_FILE);
  const current = await readFile(path, 'utf8').catch(() => null);
  if (current === body) return;
  const temporary = `${path}.${randomUUID()}`;
  await writeFile(temporary, body, { mode: 0o600, flag: 'wx' });
  await rename(temporary, path);
}
