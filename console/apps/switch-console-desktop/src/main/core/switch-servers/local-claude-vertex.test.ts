import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const warn = vi.hoisted(() => vi.fn());
vi.mock('@main/lib/logger', () => ({ log: { warn, error: vi.fn(), info: vi.fn() } }));

const { localClaudeSettingsPath, localClaudeUsesVertex } = await import('./local-claude-vertex');

let dir: string;
let settings: string;

beforeEach(async () => {
  warn.mockReset();
  dir = await mkdtemp(join(tmpdir(), 'claude-vertex-'));
  settings = join(dir, 'settings.json');
});
afterEach(async () => {
  await rm(dir, { recursive: true, force: true });
});

function withEnvBlock(env: Record<string, unknown>): Promise<void> {
  return writeFile(settings, JSON.stringify({ model: 'opus', env }));
}

describe('whether Claude Code on this computer runs on Vertex AI', () => {
  it('reads CLAUDE_CODE_USE_VERTEX from the login-shell environment', async () => {
    for (const value of ['1', 'true', 'TRUE', 'yes', 'on', ' 1 '])
      expect(await localClaudeUsesVertex({ CLAUDE_CODE_USE_VERTEX: value }, settings)).toBe(true);
    for (const value of ['', '0', 'false', 'no', 'off', 'vertex'])
      expect(await localClaudeUsesVertex({ CLAUDE_CODE_USE_VERTEX: value }, settings)).toBe(false);
    expect(await localClaudeUsesVertex({}, settings)).toBe(false);
    expect(warn).not.toHaveBeenCalled();
  });

  it("reads it from the env block of Claude Code's settings", async () => {
    await withEnvBlock({ CLAUDE_CODE_USE_VERTEX: '1', ANTHROPIC_VERTEX_PROJECT_ID: 'acme-ai' });
    expect(await localClaudeUsesVertex({}, settings)).toBe(true);
    await withEnvBlock({ CLAUDE_CODE_USE_VERTEX: true });
    expect(await localClaudeUsesVertex({}, settings)).toBe(true);
    await withEnvBlock({ CLAUDE_CODE_USE_VERTEX: 1 });
    expect(await localClaudeUsesVertex({}, settings)).toBe(true);
    await withEnvBlock({ CLAUDE_CODE_USE_VERTEX: '0' });
    expect(await localClaudeUsesVertex({}, settings)).toBe(false);
    await withEnvBlock({ CLAUDE_CODE_USE_BEDROCK: '1' });
    expect(await localClaudeUsesVertex({}, settings)).toBe(false);
  });

  it('lets the settings decide over the environment, as Claude Code applies them over it', async () => {
    await withEnvBlock({ CLAUDE_CODE_USE_VERTEX: 'false' });
    expect(await localClaudeUsesVertex({ CLAUDE_CODE_USE_VERTEX: '1' }, settings)).toBe(false);
    await withEnvBlock({ CLAUDE_CODE_USE_VERTEX: '1' });
    expect(await localClaudeUsesVertex({ CLAUDE_CODE_USE_VERTEX: '0' }, settings)).toBe(true);
    await withEnvBlock({});
    expect(await localClaudeUsesVertex({ CLAUDE_CODE_USE_VERTEX: '1' }, settings)).toBe(true);
  });

  it('goes by the environment, with a warning, when the settings are not JSON', async () => {
    await writeFile(settings, '{ "env": { "CLAUDE_CODE_USE_VERTEX": "1" ');
    expect(await localClaudeUsesVertex({}, settings)).toBe(false);
    expect(await localClaudeUsesVertex({ CLAUDE_CODE_USE_VERTEX: '1' }, settings)).toBe(true);
    expect(warn).toHaveBeenCalled();
  });

  it('finds the settings under CLAUDE_CONFIG_DIR when it is set', () => {
    expect(localClaudeSettingsPath({ CLAUDE_CONFIG_DIR: dir })).toBe(settings);
    expect(localClaudeSettingsPath({})).toMatch(/[\\/]\.claude[\\/]settings\.json$/);
  });
});
