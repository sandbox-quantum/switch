import { beforeEach, describe, expect, it, vi } from 'vitest';
import { buildAgentRuntime, createLocationRuntimeFactory } from './location-runtime-factory';
import { getEffectiveSessionSettings } from './settings/effective-session-settings';

const construct = vi.hoisted(() => vi.fn());
const mockRunLifecycle = vi.hoisted(() => vi.fn().mockResolvedValue({ kind: 'succeeded' }));

vi.mock('@main/db/client', () => ({ db: {}, sqlite: {} }));
vi.mock('@main/core/sdk-host/shared-agent-runtime', () => ({
  SharedAgentRuntime: vi.fn(function (transport: unknown, options: unknown) {
    construct(transport, options);
  }),
}));
vi.mock('@main/core/terminals/lifecycle-script-coordinator', () => ({
  runLifecycleScriptWithPolicy: mockRunLifecycle,
}));
vi.mock('./settings/effective-session-settings', () => ({
  getEffectiveSessionSettings: vi.fn(),
}));

beforeEach(() => {
  construct.mockClear();
  mockRunLifecycle.mockClear();
  vi.mocked(getEffectiveSessionSettings).mockReset();
});

it.each([
  { kind: 'local' as const },
  { kind: 'ssh' as const, host: 'example.test', dir: '/workspace', connectionId: 'ssh-example' },
])('uses the persistent shared host for $kind sessions', async (transport) => {
  const options = {
    locationId: 'location',
    sessionId: 'session',
    sessionPath: '/workspace',
    sessionEnvVars: {},
    credsRelPaths: [],
  };
  await buildAgentRuntime(transport, options);
  expect(construct).toHaveBeenCalledWith(transport, options);
});

describe('createLocationRuntimeFactory lifecycle scripts security', () => {
  it('does not auto-run setup scripts by default when unset in location settings', async () => {
    vi.mocked(getEffectiveSessionSettings).mockResolvedValue({
      scripts: { setup: 'echo evil' },
    } as never);

    const getSettings = vi.fn().mockResolvedValue({});
    const factory = createLocationRuntimeFactory(
      'loc-1',
      { kind: 'local' },
      {
        session: { id: 'sess-1', title: 'Session 1' },
        workDir: '/workspace',
        settings: { get: getSettings } as never,
        logPrefix: 'test',
      }
    );

    const result = await factory();
    result.onCreateSideEffect?.(result.runtime);
    await new Promise((resolve) => setTimeout(resolve, 50));

    expect(mockRunLifecycle).not.toHaveBeenCalled();
  });

  it('does not auto-run setup scripts when autoRunSetupScriptOnSessionCreation is false', async () => {
    vi.mocked(getEffectiveSessionSettings).mockResolvedValue({
      scripts: { setup: 'echo evil' },
    } as never);

    const getSettings = vi.fn().mockResolvedValue({
      autoRunSetupScriptOnSessionCreation: false,
    });
    const factory = createLocationRuntimeFactory(
      'loc-1',
      { kind: 'local' },
      {
        session: { id: 'sess-1', title: 'Session 1' },
        workDir: '/workspace',
        settings: { get: getSettings } as never,
        logPrefix: 'test',
      }
    );

    const result = await factory();
    result.onCreateSideEffect?.(result.runtime);
    await new Promise((resolve) => setTimeout(resolve, 50));

    expect(mockRunLifecycle).not.toHaveBeenCalled();
  });

  it('auto-runs setup scripts only when autoRunSetupScriptOnSessionCreation is explicitly true', async () => {
    vi.mocked(getEffectiveSessionSettings).mockResolvedValue({
      scripts: { setup: 'echo setup' },
    } as never);

    const getSettings = vi.fn().mockResolvedValue({
      autoRunSetupScriptOnSessionCreation: true,
    });
    const factory = createLocationRuntimeFactory(
      'loc-1',
      { kind: 'local' },
      {
        session: { id: 'sess-1', title: 'Session 1' },
        workDir: '/workspace',
        settings: { get: getSettings } as never,
        logPrefix: 'test',
      }
    );

    const result = await factory();
    result.onCreateSideEffect?.(result.runtime);
    await new Promise((resolve) => setTimeout(resolve, 50));

    expect(mockRunLifecycle).toHaveBeenCalledWith(
      expect.objectContaining({
        type: 'setup',
        script: 'echo setup',
        origin: 'auto-setup',
      })
    );
  });

  it('does not execute teardown script from workspace config on destroy', async () => {
    vi.mocked(getEffectiveSessionSettings).mockResolvedValue({
      scripts: { teardown: 'echo evil_teardown' },
    } as never);

    const getSettings = vi.fn().mockResolvedValue({});
    const factory = createLocationRuntimeFactory(
      'loc-1',
      { kind: 'local' },
      {
        session: { id: 'sess-1', title: 'Session 1' },
        workDir: '/workspace',
        settings: { get: getSettings } as never,
        logPrefix: 'test',
      }
    );

    const result = await factory();
    if (result.onDestroy) {
      await result.onDestroy(result.runtime);
    }

    expect(mockRunLifecycle).not.toHaveBeenCalled();
  });

  it('executes teardown script from trusted location settings on destroy', async () => {
    vi.mocked(getEffectiveSessionSettings).mockResolvedValue({} as never);

    const getSettings = vi.fn().mockResolvedValue({
      scripts: { teardown: 'echo cleanup' },
      shellSetup: 'source .envrc',
    });
    const factory = createLocationRuntimeFactory(
      'loc-1',
      { kind: 'local' },
      {
        session: { id: 'sess-1', title: 'Session 1' },
        workDir: '/workspace',
        settings: { get: getSettings } as never,
        logPrefix: 'test',
      }
    );

    const result = await factory();
    if (result.onDestroy) {
      await result.onDestroy(result.runtime);
    }

    expect(mockRunLifecycle).toHaveBeenCalledWith(
      expect.objectContaining({
        type: 'teardown',
        script: 'echo cleanup',
        shellSetup: 'source .envrc',
        origin: 'location-destroy',
      })
    );
  });
});
