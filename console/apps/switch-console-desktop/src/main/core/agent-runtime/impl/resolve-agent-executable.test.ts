import type { HostDependencySelection } from '@switch-console/core/deps/runtime';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { IHostDependencyStore } from '@main/core/dependencies/host-dependency-store';

const resolveCommandPathMock = vi.hoisted(() =>
  vi.fn<() => Promise<string | null>>().mockResolvedValue(null)
);

vi.mock('@switch-console/core/deps/runtime', () => ({
  resolveCommandPath: resolveCommandPathMock,
  toPlatform: (p: NodeJS.Platform) =>
    p === 'darwin' ? 'macos' : p === 'win32' ? 'windows' : 'linux',
}));

vi.mock('@main/lib/logger', () => ({
  log: { warn: vi.fn(), error: vi.fn(), info: vi.fn() },
}));

const { resolveAgentExecutable, resolveAgentExecutableWithReason, clearResolvedPathCache } =
  await import('./resolve-agent-executable');

const ctx = {} as never;

function makeStore(selection: HostDependencySelection | null = null): IHostDependencyStore {
  return {
    getSelection: vi.fn().mockResolvedValue(selection),
    setSelection: vi.fn().mockResolvedValue(undefined),
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  clearResolvedPathCache('claude');
  clearResolvedPathCache('codex');
  clearResolvedPathCache('unknown');
});

describe('resolveAgentExecutable', () => {
  describe('kind = path', () => {
    it('returns the stored path when it exists on disk', async () => {
      resolveCommandPathMock.mockResolvedValue('/usr/local/bin/claude');
      const result = await resolveAgentExecutable({
        providerId: 'claude',
        binaryName: 'claude',
        ctx,
        hostDependencyStore: makeStore({ kind: 'path', path: '/usr/local/bin/claude' }),
      });
      expect(result).toBe('/usr/local/bin/claude');
      expect(resolveCommandPathMock).toHaveBeenCalledWith(
        '/usr/local/bin/claude',
        ctx,
        expect.any(String)
      );
    });

    it('falls through to auto-resolution when stored path does not exist', async () => {
      resolveCommandPathMock
        .mockResolvedValueOnce(null) // path check
        .mockResolvedValueOnce('/opt/homebrew/bin/claude'); // auto-resolve

      const result = await resolveAgentExecutable({
        providerId: 'claude',
        binaryName: 'claude',
        ctx,
        hostDependencyStore: makeStore({ kind: 'path', path: '/nonexistent/claude' }),
      });
      expect(result).toBe('/opt/homebrew/bin/claude');
    });

    it('falls through to cachedStatePath when stored path is invalid', async () => {
      resolveCommandPathMock.mockResolvedValue(null);

      const result = await resolveAgentExecutable({
        providerId: 'claude',
        binaryName: 'claude',
        ctx,
        hostDependencyStore: makeStore({ kind: 'path', path: '/nonexistent/claude' }),
        cachedStatePath: '/cached/path/claude',
      });
      expect(result).toBe('/cached/path/claude');
    });
  });

  describe('kind = cli', () => {
    it('returns the stored CLI command without probing', async () => {
      const result = await resolveAgentExecutable({
        providerId: 'claude',
        binaryName: 'claude',
        ctx,
        hostDependencyStore: makeStore({ kind: 'cli', command: 'my-claude' }),
      });
      expect(result).toBe('my-claude');
      expect(resolveCommandPathMock).not.toHaveBeenCalled();
    });
  });

  describe('auto resolution', () => {
    it('returns cachedStatePath when present and no selection', async () => {
      const result = await resolveAgentExecutable({
        providerId: 'claude',
        binaryName: 'claude',
        ctx,
        hostDependencyStore: makeStore(null),
        cachedStatePath: '/cached/claude',
      });
      expect(result).toBe('/cached/claude');
      expect(resolveCommandPathMock).not.toHaveBeenCalled();
    });

    it('resolves via ctx when no cache', async () => {
      resolveCommandPathMock.mockResolvedValue('/resolved/claude');
      const result = await resolveAgentExecutable({
        providerId: 'claude',
        binaryName: 'claude',
        ctx,
        hostDependencyStore: makeStore(null),
      });
      expect(result).toBe('/resolved/claude');
    });

    it('falls back to binaryName when ctx resolution fails', async () => {
      resolveCommandPathMock.mockResolvedValue(null);
      const result = await resolveAgentExecutable({
        providerId: 'claude',
        binaryName: 'claude',
        ctx,
        hostDependencyStore: makeStore(null),
      });
      expect(result).toBe('claude');
    });

    it('falls back to providerId when binaryName is empty and ctx fails', async () => {
      resolveCommandPathMock.mockResolvedValue(null);
      const result = await resolveAgentExecutable({
        providerId: 'claude',
        binaryName: '',
        ctx,
        hostDependencyStore: makeStore(null),
      });
      expect(result).toBe('claude');
    });

    it('caches the resolved path for subsequent calls', async () => {
      resolveCommandPathMock.mockResolvedValue('/cached/codex');
      await resolveAgentExecutable({
        providerId: 'codex',
        binaryName: 'codex',
        ctx,
        hostDependencyStore: makeStore(null),
      });
      resolveCommandPathMock.mockResolvedValue('/new/codex');
      const second = await resolveAgentExecutable({
        providerId: 'codex',
        binaryName: 'codex',
        ctx,
        hostDependencyStore: makeStore(null),
      });
      expect(second).toBe('/cached/codex');
      expect(resolveCommandPathMock).toHaveBeenCalledTimes(1);
    });

    it('re-resolves after clearResolvedPathCache', async () => {
      resolveCommandPathMock.mockResolvedValue('/v1/claude');
      await resolveAgentExecutable({
        providerId: 'claude',
        binaryName: 'claude',
        ctx,
        hostDependencyStore: makeStore(null),
      });
      clearResolvedPathCache('claude');
      resolveCommandPathMock.mockResolvedValue('/v2/claude');
      const second = await resolveAgentExecutable({
        providerId: 'claude',
        binaryName: 'claude',
        ctx,
        hostDependencyStore: makeStore(null),
      });
      expect(second).toBe('/v2/claude');
    });
  });
});

describe('resolveAgentExecutableWithReason on Windows with the official Codex installer', () => {
  const official = 'C:\\Users\\USER\\AppData\\Local\\Programs\\OpenAI\\Codex\\bin\\codex.exe';
  const stalePin = 'C:\\Users\\USER\\.local\\bin\\codex.exe';
  const onDisk = new Set([official]);

  beforeEach(() => {
    resolveCommandPathMock.mockImplementation((async (command: string) =>
      onDisk.has(command) ? command : command === 'codex' ? official : null) as never);
  });

  it('uses the picked codex.exe once it has replaced the pin', async () => {
    const result = await resolveAgentExecutableWithReason({
      providerId: 'codex',
      binaryName: 'codex',
      ctx,
      hostDependencyStore: makeStore({ kind: 'path', path: official }),
    });
    expect(result).toEqual({ path: official, selectionProblem: null });
  });

  it('says the stale pin was passed over when it falls back to PATH', async () => {
    const result = await resolveAgentExecutableWithReason({
      providerId: 'codex',
      binaryName: 'codex',
      ctx,
      hostDependencyStore: makeStore({ kind: 'pinned', realpath: stalePin }),
    });
    expect(result.path).toBe(official);
    expect(result.selectionProblem).toContain(stalePin);
  });

  it('says a path override with no path saved cannot be used', async () => {
    const result = await resolveAgentExecutableWithReason({
      providerId: 'codex',
      binaryName: 'codex',
      ctx,
      hostDependencyStore: makeStore({ kind: 'path', path: '' }),
    });
    expect(result.path).toBe(official);
    expect(result.selectionProblem).toMatch(/no path was saved/);
  });

  it('reports nothing for auto', async () => {
    const result = await resolveAgentExecutableWithReason({
      providerId: 'codex',
      binaryName: 'codex',
      ctx,
      hostDependencyStore: makeStore(null),
    });
    expect(result).toEqual({ path: official, selectionProblem: null });
  });
});

describe('resolveAgentExecutable on an SSH host, from a Windows machine', () => {
  const desktop = process.platform;
  const sshCtx = { exec: vi.fn().mockResolvedValue({ stdout: 'Linux\n', stderr: '' }) };

  beforeEach(() => {
    Object.defineProperty(process, 'platform', { value: 'win32' });
    resolveCommandPathMock.mockResolvedValue('/root/.local/bin/claude');
  });

  afterEach(() => {
    Object.defineProperty(process, 'platform', { value: desktop });
  });

  it.each([
    ['auto resolution', null],
    ['a saved path', { kind: 'path', path: '/root/.local/bin/claude' } as const],
  ])("probes with the host's platform for %s", async (_name, selection) => {
    await resolveAgentExecutable({
      providerId: 'claude',
      binaryName: 'claude',
      ctx: sshCtx as never,
      hostDependencyStore: makeStore(selection),
      connectionId: 'ssh:builder',
    });

    expect(resolveCommandPathMock).toHaveBeenCalledWith(expect.any(String), sshCtx, 'linux');
  });

  it('still probes this machine as Windows', async () => {
    await resolveAgentExecutable({
      providerId: 'claude',
      binaryName: 'claude',
      ctx,
      hostDependencyStore: makeStore(null),
    });

    expect(resolveCommandPathMock).toHaveBeenCalledWith('claude', ctx, 'windows');
  });
});
