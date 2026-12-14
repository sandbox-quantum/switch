import { existsSync } from 'node:fs';
import { mkdtemp, mkdir, readFile, realpath, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { expect, it, vi } from 'vitest';
import { stopProvidersOnTermination } from '../provider-process';
import { buildConfigFile } from './config';
import { managedSkillsPermissionRules, prepareOpencodeHome, removeOpencodeHome } from './home';

it('preserves native JSONC configuration, skills, MCP, paths and credentials', async () => {
  const root = await mkdtemp(join(tmpdir(), 'opencode-home-test-'));
  const source = join(root, '.config/opencode');
  let prepared: string | null = null;
  try {
    await mkdir(join(source, 'skills/user-skill'), { recursive: true });
    await writeFile(join(source, 'skills/user-skill/SKILL.md'), 'User-owned skill');
    await mkdir(join(source, 'skills/switch'), { recursive: true });
    await writeFile(join(source, 'skills/switch/SKILL.md'), 'Stale Switch skill');
    const original =
      '{ // Native settings\n "model": "example/model", "mcp": { "user": { "type": "local", "command": ["node", "server.js"] } }, "permission": { "bash": "deny" }, "instructions": ["instructions.md"], "plugin": ["./plugin.js"], }';
    await writeFile(join(source, 'opencode.jsonc'), original);
    await writeFile(join(root, 'auth-sentinel'), 'unchanged');
    prepared = await prepareOpencodeHome(
      buildConfigFile(
        'approval-required',
        {
          switch: { transport: 'stdio', command: 'node', args: ['managed.mjs'] },
        },
        ['switch']
      ),
      [{ name: 'managed', content: 'Managed skill' }],
      { HOME: root }
    );
    const result = JSON.parse(await readFile(join(prepared, 'opencode/opencode.json'), 'utf8'));
    expect(result.model).toBe('example/model');
    expect(Object.keys(result.mcp).sort()).toEqual(['switch', 'user']);
    expect(result.permission.bash).toBe('deny');
    expect(result.instructions).toEqual([join(source, 'instructions.md')]);
    expect(result.plugin).toEqual([join(source, 'plugin.js')]);
    expect(await realpath(join(prepared, 'opencode/skills/user-skill'))).toBe(
      await realpath(join(source, 'skills/user-skill'))
    );
    await expect(readFile(join(prepared, 'opencode/skills/switch/SKILL.md'))).rejects.toThrow();
    expect(await readFile(join(source, 'opencode.jsonc'), 'utf8')).toBe(original);
    expect(await readFile(join(root, 'auth-sentinel'), 'utf8')).toBe('unchanged');
    expect(await readFile(join(result.skills.paths[0], 'managed/SKILL.md'), 'utf8')).toBe(
      'Managed skill'
    );
    const skillRoot = join(prepared, 'managed-skills');
    expect(result.permission.external_directory).toEqual({
      '*': 'ask',
      [skillRoot]: 'allow',
      [`${skillRoot}/*`]: 'allow',
      [`${skillRoot}/**`]: 'allow',
    });
    expect(managedSkillsPermissionRules(prepared)).toEqual([
      { permission: 'external_directory', pattern: skillRoot, action: 'allow' },
      { permission: 'external_directory', pattern: `${skillRoot}/*`, action: 'allow' },
      { permission: 'external_directory', pattern: `${skillRoot}/**`, action: 'allow' },
    ]);
  } finally {
    if (prepared) await removeOpencodeHome(prepared);
    await rm(root, { recursive: true, force: true });
  }
});

it.skipIf(process.platform === 'win32')(
  'removes the switch-opencode-* temp folder when a termination signal ends the process',
  async () => {
    const signals = ['SIGTERM', 'SIGINT', 'SIGHUP'] as const;
    const before = new Map(signals.map((s) => [s, new Set(process.listeners(s))]));
    const root = await mkdtemp(join(tmpdir(), 'opencode-home-term-'));
    const raised = vi.spyOn(process, 'kill').mockImplementation(() => true);
    let prepared: string | null = null;
    try {
      stopProvidersOnTermination();
      prepared = await prepareOpencodeHome(buildConfigFile('approval-required', {}, []), [], {
        HOME: root,
      });
      expect(existsSync(prepared)).toBe(true);

      process.emit('SIGTERM');

      expect(existsSync(prepared)).toBe(false);
      expect(raised.mock.calls).toEqual([[process.pid, 'SIGTERM']]);
    } finally {
      raised.mockRestore();
      for (const signal of signals) {
        const existing = before.get(signal)!;
        for (const listener of process.listeners(signal))
          if (!existing.has(listener)) process.off(signal, listener as NodeJS.SignalsListener);
      }
      if (prepared) await removeOpencodeHome(prepared);
      await rm(root, { recursive: true, force: true });
    }
  }
);
