import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { requireOpenCodeLogin } from './start-failure';

let data: string;

beforeEach(async () => {
  data = await mkdtemp(join(tmpdir(), 'opencode-login-'));
});

afterEach(async () => {
  await rm(data, { recursive: true, force: true });
});

describe('an OpenCode session on a box', () => {
  it('starts on a login the gateway fronts, or one written to its data folder', async () => {
    await expect(requireOpenCodeLogin({ OPENCODE_AUTH_CONTENT: '{}' })).resolves.toBeUndefined();
    await mkdir(join(data, 'opencode'), { recursive: true });
    await writeFile(join(data, 'opencode', 'auth.json'), '{}');
    await expect(requireOpenCodeLogin({ XDG_DATA_HOME: data })).resolves.toBeUndefined();
  });

  it('refuses to start with no login, as not signed in', async () => {
    await expect(requireOpenCodeLogin({})).rejects.toMatchObject({ name: 'NotSignedInError' });
    await expect(requireOpenCodeLogin({ XDG_DATA_HOME: data })).rejects.toMatchObject({
      name: 'NotSignedInError',
    });
  });
});
