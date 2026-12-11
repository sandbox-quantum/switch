import type { PluginFs } from '@switch-console/core/agents/plugins';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { removeLoadableAgentConfig } from './remove-loadable-agent-config';

const h = vi.hoisted(() => {
  const state: {
    workdir: PluginFs | null;
    closed: boolean;
  } = {
    workdir: null,
    closed: false,
  };
  return {
    state,
    info: vi.fn(),
    warn: vi.fn(),
  };
});

function fakeFs(seed: Record<string, string> = {}): PluginFs & { files: Map<string, string> } {
  const files = new Map<string, string>(Object.entries(seed));
  return {
    files,
    read: (p: string) => Promise.resolve(files.get(p) ?? null),
    write: (p: string, c: string) => {
      files.set(p, c);
      return Promise.resolve();
    },
    delete: (p: string) => {
      files.delete(p);
      return Promise.resolve();
    },
    protectSecret: (p: string) => Promise.resolve(files.has(p)),
    exists: (p: string) => Promise.resolve(files.has(p)),
    list: () => Promise.resolve([]),
  };
}

vi.mock('./agent-workdir-fs', () => ({
  resolveWorkdirFsFor: vi.fn(async () => ({
    fs: h.state.workdir as PluginFs,
    homeFs: null,
    close: () => {
      h.state.closed = true;
    },
  })),
}));

vi.mock('@main/lib/logger', () => ({
  log: {
    info: h.info,
    warn: h.warn,
    error: vi.fn(),
  },
}));

describe('removeLoadableAgentConfig', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.state.closed = false;
    h.state.workdir = fakeFs({
      '.switch/agents/my-agent.json': JSON.stringify({ env: { SWITCH_AGENT_ID: 'agent-1' } }),
      'package.json': JSON.stringify({ name: 'my-project' }),
    });
  });

  it('deletes an existing agent config file and closes context', async () => {
    const result = await removeLoadableAgentConfig({
      sshHost: null,
      dir: '/path/to/project',
      name: 'my-agent',
    });

    expect(result).toEqual({ removed: true });
    const fs = h.state.workdir as ReturnType<typeof fakeFs>;
    expect(fs.files.has('.switch/agents/my-agent.json')).toBe(false);
    expect(fs.files.has('package.json')).toBe(true);
    expect(h.state.closed).toBe(true);
    expect(h.info).toHaveBeenCalledWith('removeLoadableAgentConfig: deleted agent config', {
      sshHost: null,
      dir: '/path/to/project',
      name: 'my-agent',
    });
  });

  it('returns not-found when the agent config file does not exist', async () => {
    const result = await removeLoadableAgentConfig({
      sshHost: null,
      dir: '/path/to/project',
      name: 'non-existent',
    });

    expect(result).toEqual({ removed: false, reason: 'not-found' });
    expect(h.state.closed).toBe(true);
  });

  it.each([
    ['../../package'],
    ['../package'],
    ['/etc/passwd'],
    ['foo/bar'],
    ['foo\\bar'],
    ['..'],
    ['.'],
    ['a..b'],
    [''],
    ['   '],
    ['my-agent/extra'],
    ['-starts-with-dash'],
    ['_starts-with-underscore'],
    ['.starts-with-dot'],
    ['UpperCaseAgent'],
    ['invalid char!'],
    ['null\0byte'],
  ])('rejects path traversal and invalid name %s without deleting files', async (name) => {
    const result = await removeLoadableAgentConfig({
      sshHost: null,
      dir: '/path/to/project',
      name,
    });

    expect(result).toEqual({ removed: false, reason: 'not-found' });
    const fs = h.state.workdir as ReturnType<typeof fakeFs>;
    expect(fs.files.has('package.json')).toBe(true);
    expect(fs.files.has('.switch/agents/my-agent.json')).toBe(true);
  });
});
