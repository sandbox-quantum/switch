import {
  lstat,
  mkdir,
  mkdtemp,
  readdir,
  readFile,
  realpath,
  rm,
  symlink,
  writeFile,
} from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { codexHomeNotAbsolute } from '../codex/home';
import { PROVIDER_RUNTIMES, providerRuntime } from '../providers/registry';
import {
  executionEnvironment,
  prepareSharedConfig,
  sessionAgentSkills,
  readSharedCredentials,
  sessionServiceGrants,
  servicesUnavailableNotice,
  sharedConfigSchema,
} from './shared-config';
import { pieceOf, SKILL_PIECES_DIR, writePiece } from './skill-pieces';

// Whether each CLI's help names the option it would be given (`cliHasFlag`).
let cliHasTheFlag = true;
const cliAsked: string[][] = [];
vi.mock('../cli-flag', () => ({
  cliHasFlag: async (binaryPath: string, args: string[]) => {
    cliAsked.push([binaryPath, ...args]);
    return cliHasTheFlag;
  },
  cliVersionAtLeast: async () => cliHasTheFlag,
  // A DeepSeek Harness version Switch verifies.
  cliRun: async () => (cliHasTheFlag ? { stdout: '0.2.2-rc.5\n', stderr: '', ok: true } : null),
}));

const NO_SERVICES = { grants: [], unavailable: null };
const NO_REDACTIONS = () => {};

afterEach(() => vi.unstubAllEnvs());

it.skipIf(process.platform === 'win32')(
  'preserves host and configured environment, and what shell setup makes of them',
  async () => {
    vi.stubEnv('SDK_CUSTOM_HOST_VALUE', 'from-host');
    vi.stubEnv('SDK_UNLISTED_VALUE', 'must-not-inherit');
    vi.stubEnv('SWITCH_API_TOKEN', 'discard-inherited-identity');
    const env = await executionEnvironment(
      process.cwd(),
      { SDK_CONFIGURED: 'configured' },
      'echo setup-output; export PATH="/opt/sdk-setup/bin:$PATH" SDK_CONFIGURED="$SDK_CONFIGURED-from-setup"',
      ['SDK_CUSTOM_HOST_VALUE', 'PATH', 'HOME', 'SHELL']
    );
    expect(env.SDK_UNLISTED_VALUE).toBeUndefined();
    expect(env.SDK_CUSTOM_HOST_VALUE).toBe('from-host');
    expect(env.PATH?.startsWith('/opt/sdk-setup/bin:')).toBe(true);
    expect(env.SDK_CONFIGURED).toBe('configured-from-setup');
    expect(env.SWITCH_API_TOKEN).toBeUndefined();
  }
);

it.skipIf(process.platform === 'win32')(
  'leaves behind what shell setup or the login profile adds beyond the inherited variables',
  async () => {
    const home = await mkdtemp(join(tmpdir(), 'shared-config-home-'));
    try {
      await writeFile(
        join(home, '.profile'),
        'export FROM_LOGIN_PROFILE=profile-value SWITCH_AGENT_ID=from-profile\n'
      );
      vi.stubEnv('HOME', home);
      vi.stubEnv('SHELL', '/bin/sh');
      const env = await executionEnvironment(
        home,
        {},
        'export FROM_SETUP=setup-value NODE_OPTIONS=--no-warnings',
        ['PATH', 'HOME', 'SHELL']
      );
      expect(env.HOME).toBe(home);
      expect(env.FROM_SETUP).toBeUndefined();
      expect(env.NODE_OPTIONS).toBeUndefined();
      expect(env.FROM_LOGIN_PROFILE).toBeUndefined();
      expect(env.SWITCH_AGENT_ID).toBeUndefined();
    } finally {
      await rm(home, { recursive: true, force: true });
    }
  }
);

it('fails before provider startup if shell setup fails', async () => {
  await expect(executionEnvironment(process.cwd(), {}, 'false', [])).rejects.toThrow();
});

it.runIf(process.platform === 'win32')('refuses shell setup on Windows, saying why', async () => {
  await expect(executionEnvironment(process.cwd(), {}, 'echo hi', [])).rejects.toThrow(
    /POSIX shell snippet/
  );
});

it('inherits Path whatever its case on Windows', async () => {
  const platform = process.platform;
  Object.defineProperty(process, 'platform', { value: 'win32', configurable: true });
  vi.stubEnv('Path', 'C:\\Windows\\System32');
  try {
    const env = await executionEnvironment(process.cwd(), {}, undefined, ['PATH']);
    // Windows has one variable whatever its case; the key is the case it was first set in.
    const key = Object.keys(env).find(
      (name) => name.toUpperCase() === 'PATH' && env[name] === 'C:\\Windows\\System32'
    );
    expect(key).toBeDefined();
  } finally {
    Object.defineProperty(process, 'platform', { value: platform, configurable: true });
  }
});

it('never inherits Switch or Electron variables whatever their case on Windows', async () => {
  const platform = process.platform;
  Object.defineProperty(process, 'platform', { value: 'win32', configurable: true });
  vi.stubEnv('switch_api_token', 'secret-token');
  vi.stubEnv('SWITCH_API_ENDPOINT', 'https://switch.test');
  vi.stubEnv('Switch_Agent_Id', 'agent-id');
  vi.stubEnv('electron_run_as_node', '1');
  vi.stubEnv('ELECTRON_NO_ATTACH_CONSOLE', '1');
  vi.stubEnv('Electron_Custom', 'custom');
  vi.stubEnv('Path', 'C:\\Windows\\System32');
  try {
    const env = await executionEnvironment(process.cwd(), {}, undefined, [
      'PATH',
      'switch_api_token',
      'SWITCH_API_ENDPOINT',
      'Switch_Agent_Id',
      'electron_run_as_node',
      'ELECTRON_NO_ATTACH_CONSOLE',
      'Electron_Custom',
    ]);
    expect(env.switch_api_token).toBeUndefined();
    expect(env.SWITCH_API_TOKEN).toBeUndefined();
    expect(env.SWITCH_API_ENDPOINT).toBeUndefined();
    expect(env.Switch_Agent_Id).toBeUndefined();
    expect(env.SWITCH_AGENT_ID).toBeUndefined();
    expect(env.electron_run_as_node).toBeUndefined();
    expect(env.ELECTRON_RUN_AS_NODE).toBeUndefined();
    expect(env.ELECTRON_NO_ATTACH_CONSOLE).toBeUndefined();
    expect(env.Electron_Custom).toBeUndefined();
    expect(env.ELECTRON_CUSTOM).toBeUndefined();
    const key = Object.keys(env).find(
      (name) => name.toUpperCase() === 'PATH' && env[name] === 'C:\\Windows\\System32'
    );
    expect(key).toBeDefined();
  } finally {
    Object.defineProperty(process, 'platform', { value: platform, configurable: true });
  }
});

it('gives the provider the host’s own MCP server and no Switch identity', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-config-test-'));
  try {
    const credentialsPath = join(root, 'credentials.json');
    await writeFile(
      credentialsPath,
      JSON.stringify({
        env: {
          SWITCH_API_ENDPOINT: 'https://switch.test',
          SWITCH_API_TOKEN: 'agent-token',
          SWITCH_AGENT_ID: 'agent',
        },
      })
    );
    const config = sharedConfigSchema.parse({
      session: {
        sessionId: 'session',
        agentId: 'agent',
        hostId: 'host',
        epoch: 'epoch',
        provider: 'claude',
        status: 'starting',
        connectivity: 'online',
        pendingRequestIds: [],
        capabilities: {
          input: 'queue',
          approvals: true,
          questions: true,
          interrupt: true,
          reset: false,
          compact: false,
          modelChange: false,
          attachmentMimeTypes: [],
        },
      },
      start: {
        provider: 'claude',
        input: {
          sessionId: 'session',
          cwd: root,
          runtimeMode: 'approval-required',
          env: { CONFIGURED: 'yes' },
          mcpServers: {},
        },
      },
      roomConnection: { connectionId: 'controller' },
      execution: { credentialsPath, inheritEnv: [], codexConfig: '', skill: '', context: '' },
    });
    const runtime = {
      transport: 'http' as const,
      url: 'http://127.0.0.1:4321/mcp',
      headers: { Authorization: 'Bearer per-session' },
    };
    const prepared = await prepareSharedConfig(
      root,
      config,
      runtime,
      NO_SERVICES,
      null,
      {},
      NO_REDACTIONS,
      {}
    );
    expect(prepared.input.mcpServers).toEqual({ switch: runtime });
    expect(prepared.input.env).toEqual({ CONFIGURED: 'yes' });
    // The host itself still reports to Switch as the agent.
    expect(prepared).toMatchObject({ agentApiUrl: 'https://switch.test', token: 'agent-token' });
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

it('reads the controller that opens secrets over the hub, and a file without one as before', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-config-test-'));
  try {
    const credentialsPath = join(root, 'credentials.json');
    const config = {
      session: { agentId: 'agent' },
      execution: { credentialsPath },
    } as unknown as Parameters<typeof readSharedCredentials>[0];
    const env = {
      SWITCH_API_ENDPOINT: 'http://127.0.0.1:4321',
      SWITCH_API_TOKEN: 'swlr_placeholder',
      SWITCH_AGENT_ID: 'agent',
      SWITCH_AGENT_HUB: 'ws://127.0.0.1:4321/hub',
    };
    await writeFile(
      credentialsPath,
      JSON.stringify({ env: { ...env, SWITCH_CONTROLLER_ID: 'controller-1' } })
    );
    expect((await readSharedCredentials(config)).SWITCH_CONTROLLER_ID).toBe('controller-1');
    await writeFile(credentialsPath, JSON.stringify({ env }));
    expect(await readSharedCredentials(config)).toEqual(env);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

/** A Codex session's launch spec, taking its Codex home from `CODEX_HOME`. */
describe("a session's secrets as environment variables", () => {
  it('override a variable the agent configured', async () => {
    const root = await mkdtemp(join(tmpdir(), 'shared-config-test-'));
    try {
      const config = await codexHostConfig(root);
      config.start.input.env.EXAMPLE_API_KEY = 'configured-value';
      const prepared = await prepareSharedConfig(
        root,
        config,
        CODEX_RUNTIME,
        NO_SERVICES,
        null,
        {},
        NO_REDACTIONS,
        { EXAMPLE_API_KEY: 'example-secret-value' }
      );
      expect(prepared.input.env).toMatchObject({
        CONFIGURED: 'yes',
        EXAMPLE_API_KEY: 'example-secret-value',
      });
    } finally {
      await rm(root, { recursive: true, force: true });
    }
  });

  it.each([
    ['SWITCH_API_TOKEN', [], /reserved for Switch/],
    ['PATH', [], /reserved for Switch/],
    ['EXAMPLE_INHERITED', ['example_inherited'], /inherited from the host/],
  ])('never replace %s, which Switch or the host sets', async (name, inheritEnv, says) => {
    const root = await mkdtemp(join(tmpdir(), 'shared-config-test-'));
    try {
      const config = await codexHostConfig(root);
      config.execution!.inheritEnv = inheritEnv;
      await expect(
        prepareSharedConfig(root, config, CODEX_RUNTIME, NO_SERVICES, null, {}, NO_REDACTIONS, {
          [name]: 'example-secret-value',
        })
      ).rejects.toThrow(says);
    } finally {
      await rm(root, { recursive: true, force: true });
    }
  });
});

async function codexHostConfig(root: string) {
  const credentialsPath = join(root, 'credentials.json');
  await writeFile(
    credentialsPath,
    JSON.stringify({
      env: {
        SWITCH_API_ENDPOINT: 'https://switch.test',
        SWITCH_API_TOKEN: 'agent-token',
        SWITCH_AGENT_ID: 'agent',
      },
    })
  );
  return sharedConfigSchema.parse({
    session: {
      sessionId: 'session',
      agentId: 'agent',
      hostId: 'host',
      epoch: 'epoch',
      provider: 'codex',
      status: 'starting',
      connectivity: 'online',
      pendingRequestIds: [],
      capabilities: {
        input: 'queue',
        approvals: true,
        questions: true,
        interrupt: true,
        reset: false,
        compact: false,
        modelChange: false,
        attachmentMimeTypes: [],
      },
    },
    start: {
      provider: 'codex',
      input: {
        sessionId: 'session',
        cwd: root,
        runtimeMode: 'approval-required',
        env: { CONFIGURED: 'yes', CODEX_HOME: join(root, 'codex-source') },
        mcpServers: {},
      },
    },
    roomConnection: { connectionId: 'controller' },
    execution: {
      credentialsPath,
      inheritEnv: [],
      codexConfig: '',
      skill: '',
      context: 'Switch skill text',
    },
  });
}

const CODEX_RUNTIME = {
  transport: 'http' as const,
  url: 'http://127.0.0.1:4321/mcp',
  headers: { Authorization: 'Bearer per-session' },
};

it('gives Codex the Switch skill as instructions, like the other providers', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-config-test-'));
  try {
    const config = await codexHostConfig(root);
    const prepared = await prepareSharedConfig(
      root,
      config,
      CODEX_RUNTIME,
      NO_SERVICES,
      null,
      {},
      NO_REDACTIONS,
      {}
    );
    expect(prepared.input.systemContext).toBe('Switch skill text');
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

it('replaces a link planted at provider-home before Codex writes its session home', async () => {
  const root = await realpath(await mkdtemp(join(tmpdir(), 'shared-config-test-')));
  const elsewhere = await mkdtemp(join(tmpdir(), 'shared-config-elsewhere-'));
  try {
    await symlink(elsewhere, join(root, 'provider-home'));
    const prepared = await prepareSharedConfig(
      root,
      await codexHostConfig(root),
      CODEX_RUNTIME,
      NO_SERVICES,
      null,
      {},
      NO_REDACTIONS,
      {}
    );
    expect(prepared.input.env.CODEX_HOME!.startsWith(join(root, 'provider-home'))).toBe(true);
    expect((await lstat(join(root, 'provider-home'))).isDirectory()).toBe(true);
    expect(await readdir(elsewhere)).toEqual([]);
  } finally {
    await rm(root, { recursive: true, force: true });
    await rm(elsewhere, { recursive: true, force: true });
  }
});

it('refuses to start a Codex session whose CODEX_HOME is relative', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-config-test-'));
  try {
    const config = await codexHostConfig(root);
    config.start.input.env.CODEX_HOME = 'codex-source';
    await expect(
      prepareSharedConfig(root, config, CODEX_RUNTIME, NO_SERVICES, null, {}, NO_REDACTIONS, {})
    ).rejects.toThrow(codexHomeNotAbsolute('codex-source'));
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

it('hands a Codex session the keyring login of a home with no auth.json, with only what reading it needs', async () => {
  vi.stubEnv('DBUS_SESSION_BUS_ADDRESS', 'unix:path=/run/user/1000/bus');
  vi.stubEnv('XDG_RUNTIME_DIR', '/run/user/1000');
  const root = await mkdtemp(join(tmpdir(), 'shared-config-test-'));
  try {
    const source = join(root, 'codex-source');
    const config = await codexHostConfig(root);
    Object.assign(config.start.input.env, { PATH: '/usr/bin', OPENAI_API_KEY: 'session-only' });
    const redact = vi.fn();
    const keyring = await prepareSharedConfig(
      root,
      config,
      CODEX_RUNTIME,
      NO_SERVICES,
      null,
      {},
      redact,
      {}
    );
    const login = keyring.input.codexKeyringLogin;
    expect(login?.home).toBe(source);
    expect(login?.env).toEqual({
      PATH: '/usr/bin',
      DBUS_SESSION_BUS_ADDRESS: 'unix:path=/run/user/1000/bus',
      XDG_RUNTIME_DIR: '/run/user/1000',
    });
    login?.redact('fixture-secret');
    expect(redact).toHaveBeenCalledWith('fixture-secret');
    expect(keyring.input.env.CODEX_HOME).not.toBe(source);
    expect(keyring.input.env.DBUS_SESSION_BUS_ADDRESS).toBeUndefined();

    await mkdir(source, { recursive: true });
    await writeFile(join(source, 'auth.json'), '{"fixture":"login"}');
    const file = await prepareSharedConfig(
      root,
      await codexHostConfig(root),
      CODEX_RUNTIME,
      NO_SERVICES,
      null,
      {},
      NO_REDACTIONS,
      {}
    );
    expect(file.input.codexKeyringLogin).toBeUndefined();
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

describe('agent definitions in the launch spec', () => {
  const base = (input: Record<string, unknown>, execution: Record<string, unknown> = {}) => ({
    session: {
      sessionId: 'session',
      agentId: 'agent',
      hostId: 'host',
      epoch: 'epoch',
      provider: 'claude',
      status: 'starting',
      connectivity: 'online',
      pendingRequestIds: [],
      capabilities: {
        input: 'queue',
        approvals: true,
        questions: true,
        interrupt: true,
        reset: false,
        compact: false,
        modelChange: false,
        attachmentMimeTypes: [],
      },
    },
    start: {
      provider: 'claude',
      input: {
        sessionId: 'session',
        cwd: '/repo',
        runtimeMode: 'approval-required',
        env: {},
        mcpServers: {},
        ...input,
      },
    },
    execution: {
      credentialsPath: '/repo/.switch/agents/reviewer.json',
      inheritEnv: [],
      codexConfig: '',
      skill: '',
      context: '',
      ...execution,
    },
  });

  it('carries a definition handed over directly', () => {
    const config = sharedConfigSchema.parse(
      base({
        agentName: 'reviewer',
        agentDefinition: { description: 'Reviews diffs', prompt: 'Be careful.', maxTurns: 3 },
      })
    );
    expect(config.start.input.agentDefinition).toEqual({
      description: 'Reviews diffs',
      prompt: 'Be careful.',
      maxTurns: 3,
    });
  });

  it('carries the settings the provider’s adapter applies, for the agent and for a room of its own', () => {
    const config = sharedConfigSchema.parse({
      ...base({ settings: { effort: 'high', sandbox: 'true' } }),
      rooms: {
        room: { settings: { effort: 'low' }, codexConfig: '', skill: '', context: '' },
      },
    });
    expect(config.start.input.settings).toEqual({ effort: 'high', sandbox: 'true' });
    expect(config.rooms?.room?.settings).toEqual({ effort: 'low' });
    expect(() => sharedConfigSchema.parse(base({ settings: { sandbox: true } }))).toThrow();
  });

  it('still reads a session saved by a Console that named a definition file', () => {
    // Sessions relaunch from the spec they were saved with, so the old shape has
    // to keep parsing after the host is upgraded.
    const config = sharedConfigSchema.parse(
      base({}, { agentDefinition: { name: 'reviewer', path: '.claude/agents/reviewer.md' } })
    );
    expect(config.execution?.agentDefinition).toEqual({
      name: 'reviewer',
      path: '.claude/agents/reviewer.md',
    });
  });

  it('rejects a definition field the SDK would not understand', () => {
    expect(() =>
      sharedConfigSchema.parse(
        base({
          agentName: 'reviewer',
          agentDefinition: { description: 'd', prompt: 'p', color: 'blue' },
        })
      )
    ).toThrow();
  });
});

/** The providers that load the session skills folder natively (`nativeSkillsDir`). */
const NATIVE_SKILLS_DIR = PROVIDER_RUNTIMES.filter((runtime) => runtime.nativeSkillsDir).map(
  (runtime) => runtime.id
);

describe('the skills of the agent’s service grants', () => {
  const GITHUB_SKILL = {
    name: 'github',
    content: '---\nname: github\ndescription: d\n---\n\n# GitHub\n\nUse gh.\n',
  };
  // As the session writes it: under a name of Switch's own (`connectionSkill`).
  const GITHUB_SKILL_FILE =
    '---\nname: switch-github\ndescription: d\n---\n\n# GitHub\n\nUse gh.\n';
  const GITHUB_GRANT = {
    service: 'github',
    access: 'read' as const,
    tool_mode: 'allow' as const,
    tools: [],
    listed_tools: null,
    vendor_read_only: false,
    withheld_tools: [],
    resources: {},
    skill: GITHUB_SKILL,
    mcp_servers: [],
    cli_tools: [],
  };
  const runtime = {
    transport: 'http' as const,
    url: 'http://127.0.0.1:4321/mcp',
    headers: { Authorization: 'Bearer per-session' },
  };

  async function configFor(root: string, provider: string) {
    const credentialsPath = join(root, 'credentials.json');
    await writeFile(
      credentialsPath,
      JSON.stringify({
        env: {
          SWITCH_API_ENDPOINT: 'https://switch.test',
          SWITCH_API_TOKEN: 'agent-token',
          SWITCH_AGENT_ID: 'agent',
        },
      })
    );
    return sharedConfigSchema.parse({
      session: {
        sessionId: 'session',
        agentId: 'agent',
        hostId: 'host',
        epoch: 'epoch',
        provider,
        status: 'starting',
        connectivity: 'online',
        pendingRequestIds: [],
        capabilities: {
          input: 'queue',
          approvals: true,
          questions: true,
          interrupt: true,
          reset: false,
          compact: false,
          modelChange: false,
          attachmentMimeTypes: [],
        },
      },
      start: {
        provider,
        input: {
          sessionId: 'session',
          cwd: root,
          runtimeMode: 'approval-required',
          env: {},
          mcpServers: {},
        },
      },
      roomConnection: { connectionId: 'controller' },
      execution: {
        credentialsPath,
        inheritEnv: [],
        codexConfig: '',
        skill: '',
        context: 'Switch skill text',
      },
    });
  }

  afterEach(() => vi.unstubAllGlobals());

  it('are written as skill files for every provider, not pasted into the context', async () => {
    const root = await mkdtemp(join(tmpdir(), 'shared-config-test-'));
    const grants = { grants: [GITHUB_GRANT], unavailable: null };
    try {
      const claude = await prepareSharedConfig(
        root,
        await configFor(root, 'claude'),
        runtime,
        grants,
        null,
        {},
        NO_REDACTIONS,
        {}
      );
      expect(claude.input.systemContext).toBe('Switch skill text');
      const [pluginDir] = claude.input.pluginDirs ?? [];
      expect(await readFile(join(pluginDir!, 'skills', 'switch-github', 'SKILL.md'), 'utf8')).toBe(
        GITHUB_SKILL_FILE
      );
      const codex = await prepareSharedConfig(
        root,
        await codexHostConfig(root),
        runtime,
        grants,
        null,
        {},
        NO_REDACTIONS,
        {}
      );
      expect(codex.input.systemContext).toBe('Switch skill text');
      expect(
        await readFile(
          join(codex.input.env.CODEX_HOME!, 'skills', 'switch-github', 'SKILL.md'),
          'utf8'
        )
      ).toBe(GITHUB_SKILL_FILE);
      const opencode = await prepareSharedConfig(
        root,
        await configFor(root, 'opencode'),
        runtime,
        grants,
        null,
        {},
        NO_REDACTIONS,
        {}
      );
      expect(opencode.input.systemContext).toBe('Switch skill text');
      // A provider with no skills folder of its own gets one of the session's,
      // and the context says where each skill is.
      const cursor = await prepareSharedConfig(
        root,
        await configFor(root, 'cursor'),
        runtime,
        grants,
        null,
        {},
        NO_REDACTIONS,
        {}
      );
      const skillFile = join(cursor.input.skillsDir!, 'switch-github', 'SKILL.md');
      expect(await readFile(skillFile, 'utf8')).toBe(GITHUB_SKILL_FILE);
      expect(cursor.input.systemContext).toContain(`(\`${skillFile}\`)`);
      expect(cursor.input.systemContext).not.toContain('Use gh.');
      // One that loads that folder as its own skills gets it with no index.
      expect(NATIVE_SKILLS_DIR).toContain('pi');
      expect(
        NATIVE_SKILLS_DIR.filter((id) => providerRuntime(id).nativeSkillsLiveChecked).sort()
      ).toEqual(['antigravity', 'copilot', 'deepseek-harness', 'pi']);
      for (const provider of NATIVE_SKILLS_DIR) {
        const native = await prepareSharedConfig(
          root,
          await configFor(root, provider),
          runtime,
          grants,
          null,
          {},
          NO_REDACTIONS,
          {}
        );
        expect(native.input.skillsDir!.startsWith(cursor.input.skillsDir!), provider).toBe(true);
        expect(
          await readFile(join(native.input.skillsDir!, 'switch-github', 'SKILL.md'), 'utf8'),
          provider
        ).toBe(GITHUB_SKILL_FILE);
        expect(native.input.nativeSkillsDir, provider).toBe(true);
        // The list comes too until native delivery is seen working live.
        if (providerRuntime(provider).nativeSkillsLiveChecked)
          expect(native.input.systemContext, provider).toBe('Switch skill text');
        else expect(native.input.systemContext, provider).toContain('Available Switch skills');
      }
      // An older Pi, without `--skill`, is given the list and no flag.
      cliHasTheFlag = false;
      const olderPi = await prepareSharedConfig(
        root,
        await configFor(root, 'pi'),
        runtime,
        grants,
        null,
        {},
        NO_REDACTIONS,
        {}
      );
      cliHasTheFlag = true;
      expect(olderPi.input.nativeSkillsDir).toBeUndefined();
      // With no binary of its own, Antigravity's check asks the `agy` its launch runs.
      expect(cliAsked).toContainEqual(['agy', 'acp', '--help']);
      expect(olderPi.input.systemContext).toContain('Available Switch skills');
      // Without a service endpoint nothing is set up for GitHub.
      expect(claude.input.env.SWITCH_SERVICE_ENDPOINT).toBeUndefined();
      expect(claude.input.env.GIT_CONFIG_PARAMETERS).toBeUndefined();
    } finally {
      await rm(root, { recursive: true, force: true });
    }
  });

  it('follow one rule for same-name skills: the repository’s first, then Switch’s, never a connection’s replaced', async () => {
    const root = await mkdtemp(join(tmpdir(), 'shared-config-test-'));
    try {
      // The agent starts in a subfolder of a repository with skills of its own.
      const repo = join(root, 'repo');
      const cwd = join(repo, 'packages', 'app');
      await mkdir(join(repo, '.git'), { recursive: true });
      await mkdir(cwd, { recursive: true });
      for (const name of ['deploy', 'github']) {
        await mkdir(join(repo, '.claude', 'skills', name), { recursive: true });
        await writeFile(join(repo, '.claude', 'skills', name, 'SKILL.md'), '# Ours');
      }
      const home = join(root, 'home');
      await mkdir(join(home, '.claude', 'skills', 'notes'), { recursive: true });
      await writeFile(join(home, '.claude', 'skills', 'notes', 'SKILL.md'), '# Mine');
      // What an interrupted removal of an earlier plugin left behind.
      const leftover = join(root, 'provider-home', 'claude-skills-plugin', '.switch-removing-old');
      await mkdir(leftover, { recursive: true });
      const config = await configFor(root, 'claude');
      config.start.input.cwd = cwd;
      config.start.input.env.HOME = home;
      config.execution!.skills = [
        { name: 'deploy', content: '# Attached deploy' },
        { name: 'notes', content: '# Attached notes' },
      ];
      const claude = await prepareSharedConfig(
        root,
        config,
        runtime,
        { grants: [GITHUB_GRANT], unavailable: null },
        null,
        {},
        NO_REDACTIONS,
        {}
      );
      const skills = join(claude.input.pluginDirs![0]!, 'skills');
      expect((await readdir(skills)).sort()).toEqual(['notes', 'switch-github']);
      expect(claude.input.systemContext).toContain(
        `This repository has its own skill deploy (\`${join(repo, '.claude', 'skills', 'deploy', 'SKILL.md')}\`), so the Switch skill deploy isn't loaded.`
      );
      expect(claude.input.systemContext).toContain("Use Switch's, `switch-skills:notes`.");
      expect(claude.input.systemContext).not.toContain(home);
      expect(claude.input.systemContext).not.toContain('skill github');
      await expect(lstat(leftover)).rejects.toThrow();
    } finally {
      await rm(root, { recursive: true, force: true });
    }
  });

  it('name as installed only the skills the session has as files', async () => {
    const root = await mkdtemp(join(tmpdir(), 'shared-config-test-'));
    try {
      const repo = join(root, 'repo');
      await mkdir(join(repo, '.git'), { recursive: true });
      await mkdir(join(repo, '.claude', 'skills', 'deploy'), { recursive: true });
      await writeFile(join(repo, '.claude', 'skills', 'deploy', 'SKILL.md'), '# Ours');
      const dow = pieceOf({ name: 'dow', content: '# Dow' });
      const deploy = pieceOf({ name: 'deploy', content: '# Attached deploy' });
      const thanks = pieceOf({ name: 'thanks', content: '# Thanks' });
      // dow and deploy are on disk; thanks' fetch failed, so it never was.
      await writePiece(join(root, SKILL_PIECES_DIR), dow);
      await writePiece(join(root, SKILL_PIECES_DIR), deploy);
      for (const provider of ['claude', 'opencode'] as const) {
        const config = await configFor(root, provider);
        config.start.input.cwd = repo;
        delete config.execution!.skills;
        config.execution!.skillRefs = [dow, deploy, thanks].map(({ name, digest }) => ({
          name,
          digest,
        }));
        const prepared = await prepareSharedConfig(
          root,
          config,
          runtime,
          { grants: [GITHUB_GRANT], unavailable: null },
          null,
          {},
          NO_REDACTIONS,
          {}
        );
        // The repository's deploy outranks the attached one, for OpenCode as
        // its adapter writes them as for the others.
        expect(prepared.installedSkills).toEqual(['dow']);
        // And OpenCode's adapter is handed what the session has (its
        // skillRefs), never nothing.
        expect(
          (await sessionAgentSkills(root, config.execution!)).map((skill) => skill.name)
        ).toEqual(['dow', 'deploy']);
      }
    } finally {
      await rm(root, { recursive: true, force: true });
    }
  });

  it('give the CLI each granted vendor’s server under its own name, beside Switch’s', async () => {
    const root = await mkdtemp(join(tmpdir(), 'shared-config-test-'));
    const vendor = {
      transport: 'http' as const,
      url: 'http://127.0.0.1:4322/mcp',
      headers: { Authorization: 'Bearer per-session-vendor' },
    };
    try {
      const prepared = await prepareSharedConfig(
        root,
        await configFor(root, 'claude'),
        runtime,
        NO_SERVICES,
        null,
        { example: vendor },
        NO_REDACTIONS,
        {}
      );
      expect(prepared.input.mcpServers).toEqual({ example: vendor, switch: runtime });
      await expect(
        prepareSharedConfig(
          root,
          await configFor(root, 'claude'),
          runtime,
          NO_SERVICES,
          null,
          {
            switch: vendor,
          },
          NO_REDACTIONS,
          {}
        )
      ).rejects.toThrow('which is taken');
    } finally {
      await rm(root, { recursive: true, force: true });
    }
  });

  it('name the granted vendors, MCP and CLI alike, as the connectors, never Switch', async () => {
    const root = await mkdtemp(join(tmpdir(), 'shared-config-test-'));
    const served = (port: number) => ({
      transport: 'http' as const,
      url: `http://127.0.0.1:${port}/mcp`,
    });
    try {
      const prepared = await prepareSharedConfig(
        root,
        await configFor(root, 'claude'),
        runtime,
        NO_SERVICES,
        null,
        // A vendor MCP server and a vendor CLI, both served on loopback.
        { atlassian: served(4400), 'google-workspace': served(4401) },
        NO_REDACTIONS,
        {}
      );
      expect(prepared.input.connectorMcpServers.sort()).toEqual(['atlassian', 'google-workspace']);
      expect(prepared.input.connectorMcpServers).not.toContain('switch');
      expect(Object.keys(prepared.input.mcpServers).sort()).toEqual([
        'atlassian',
        'google-workspace',
        'switch',
      ]);
      const none = await prepareSharedConfig(
        root,
        await configFor(root, 'claude'),
        runtime,
        NO_SERVICES,
        null,
        {},
        NO_REDACTIONS,
        {}
      );
      expect(none.input.connectorMcpServers).toEqual([]);
    } finally {
      await rm(root, { recursive: true, force: true });
    }
  });

  it('tell the session when they could not be loaded', async () => {
    const root = await mkdtemp(join(tmpdir(), 'shared-config-test-'));
    try {
      for (const provider of ['claude', 'opencode'] as const) {
        const prepared = await prepareSharedConfig(
          root,
          await configFor(root, provider),
          runtime,
          { grants: [], unavailable: 'Switch refused (HTTP 503).' },
          null,
          {},
          NO_REDACTIONS,
          {}
        );
        expect(prepared.input.systemContext).toBe(
          `Switch skill text\n\n${servicesUnavailableNotice('Switch refused (HTTP 503).')}`
        );
      }
      expect(servicesUnavailableNotice('Switch refused (HTTP 503).')).toContain(
        'could not load the services granted to this agent'
      );
    } finally {
      await rm(root, { recursive: true, force: true });
    }
  });

  it('set up the (refusing) GitHub helpers when they could not be loaded', async () => {
    const root = await mkdtemp(join(tmpdir(), 'shared-config-test-'));
    try {
      const prepared = await prepareSharedConfig(
        root,
        await configFor(root, 'claude'),
        runtime,
        { grants: [], unavailable: 'Switch refused (HTTP 503).' },
        {
          endpoint: { url: 'http://127.0.0.1:5555', token: 'per-session-bearer' },
          execPath: '/usr/bin/node',
          entrypoint: '/opt/switch/shared-host.mjs',
        },
        {},
        NO_REDACTIONS,
        {}
      );
      // Git and gh ask the endpoint, which refuses, rather than this machine's sign-in.
      expect(prepared.input.env.SWITCH_SERVICE_ENDPOINT).toBe('http://127.0.0.1:5555');
      expect(prepared.input.env.GIT_CONFIG_PARAMETERS).toContain(
        'credential.https://github.com.helper=!'
      );
      expect(await readFile(join(root, 'bin', 'gh'), 'utf8')).toContain('--github-cli');
    } finally {
      await rm(root, { recursive: true, force: true });
    }
  });

  it.skipIf(process.platform === 'win32')(
    'set up GitHub for a session with a service endpoint and a GitHub grant',
    async () => {
      const root = await mkdtemp(join(tmpdir(), 'shared-config-test-'));
      // The machine's own helper, which follows Switch's for when it gives no token.
      await writeFile(join(root, '.gitconfig'), '[credential]\n\thelper = machine-own\n');
      vi.stubEnv('HOME', root);
      vi.stubEnv('GIT_CONFIG_NOSYSTEM', '1');
      vi.stubEnv('GIT_CONFIG_GLOBAL', join(root, '.gitconfig'));
      try {
        const prepared = await prepareSharedConfig(
          root,
          await configFor(root, 'claude'),
          runtime,
          { grants: [GITHUB_GRANT], unavailable: null },
          {
            endpoint: { url: 'http://127.0.0.1:5555', token: 'per-session-bearer' },
            execPath: '/usr/bin/node',
            entrypoint: '/opt/switch/shared-host.mjs',
          },
          {},
          NO_REDACTIONS,
          {}
        );
        const env = prepared.input.env;
        expect(env.SWITCH_SERVICE_ENDPOINT).toBe('http://127.0.0.1:5555');
        expect(env.SWITCH_SERVICE_BEARER).toBe('per-session-bearer');
        expect(env.GIT_CONFIG_PARAMETERS).toContain(
          "/opt/switch/shared-host.mjs'\\'' --git-credential"
        );
        expect(env.GIT_CONFIG_PARAMETERS).toContain(
          "'credential.https://github.com.useHttpPath=true'"
        );
        expect(JSON.parse(env.SWITCH_GITHUB_FALLBACK ?? '{}')).toEqual({
          helpers: ['machine-own'],
          wrapper: join(root, 'bin'),
        });
        expect(env.PATH?.split(':')[0]).toBe(join(root, 'bin'));
        // For a login shell's profile to put back what its own PATH drops.
        expect(env.SWITCH_SESSION_PATH).toBe(env.PATH);
        expect(await readFile(join(root, 'bin', 'gh'), 'utf8')).toContain('--github-cli');
        // The helpers ask for GitHub's token; none is in the session's environment.
        expect(env.GH_TOKEN).toBeUndefined();
      } finally {
        vi.unstubAllEnvs();
        await rm(root, { recursive: true, force: true });
      }
    }
  );

  it('are read as the session starts, and a session starts without them when they cannot be', async () => {
    const root = await mkdtemp(join(tmpdir(), 'shared-config-test-'));
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    try {
      const config = await configFor(root, 'claude');
      const fetchMock = vi.fn<typeof fetch>(
        async () =>
          new Response(
            JSON.stringify({
              grants: [GITHUB_GRANT],
            })
          )
      );
      vi.stubGlobal('fetch', fetchMock);
      expect(await sessionServiceGrants(config)).toEqual({
        grants: [GITHUB_GRANT],
        unavailable: null,
      });
      expect(String(fetchMock.mock.calls[0][0])).toBe(
        'https://switch.test/agents/agent/service-grants'
      );

      vi.stubGlobal(
        'fetch',
        vi.fn<typeof fetch>(async () => new Response('{}', { status: 503 }))
      );
      expect(await sessionServiceGrants(config)).toEqual({
        grants: [],
        unavailable:
          "Couldn't reach the Switch server at https://switch.test to read this agent's service grants (HTTP 503 from something between this machine and Switch).",
      });
      expect(warn).toHaveBeenCalledWith(
        expect.stringContaining(
          "starts without its agent's service grants: Couldn't reach the Switch server at https://switch.test"
        )
      );

      vi.stubGlobal(
        'fetch',
        vi.fn<typeof fetch>(
          async () =>
            new Response(
              JSON.stringify({
                error: { code: 'forbidden', message: 'Not this agent.', retryable: false },
              }),
              { status: 403 }
            )
        )
      );
      const refused = await sessionServiceGrants(config);
      expect(refused.unavailable).toMatch(
        /^Switch refused this agent's service grants \(HTTP 403, forbidden:/
      );
    } finally {
      warn.mockRestore();
      await rm(root, { recursive: true, force: true });
    }
  });
});

describe('a session on a CLI that updates itself', () => {
  const runtime = {
    transport: 'http' as const,
    url: 'http://127.0.0.1:4321/mcp',
    headers: { Authorization: 'Bearer per-session' },
  };

  async function configFor(root: string, provider: string, env: Record<string, string>) {
    const credentialsPath = join(root, 'credentials.json');
    await writeFile(
      credentialsPath,
      JSON.stringify({
        env: {
          SWITCH_API_ENDPOINT: 'https://switch.test',
          SWITCH_API_TOKEN: 'agent-token',
          SWITCH_AGENT_ID: 'agent',
        },
      })
    );
    return sharedConfigSchema.parse({
      session: {
        sessionId: 'session',
        agentId: 'agent',
        hostId: 'host',
        epoch: 'epoch',
        provider,
        status: 'starting',
        connectivity: 'online',
        pendingRequestIds: [],
        capabilities: {
          input: 'queue',
          approvals: true,
          questions: true,
          interrupt: true,
          reset: false,
          compact: false,
          modelChange: false,
          attachmentMimeTypes: [],
        },
      },
      start: {
        provider,
        input: {
          sessionId: 'session',
          cwd: root,
          runtimeMode: 'approval-required',
          env,
          mcpServers: {},
        },
      },
      roomConnection: { connectionId: 'controller' },
      execution: { credentialsPath, inheritEnv: [], codexConfig: '', skill: '', context: '' },
    });
  }

  it.each([
    ['copilot', { COPILOT_AUTO_UPDATE: 'false' }],
    ['pi', { PI_SKIP_VERSION_CHECK: '1' }],
    ['droid', { FACTORY_DROID_AUTO_UPDATE_ENABLED: 'false' }],
    ['qwen', { QWEN_CODE_SKIP_UPDATE_CHECK_ONCE: 'true' }],
    ['cline', { CLINE_NO_AUTO_UPDATE: '1' }],
    ['junie', { JUNIE_SKIP_UPDATE_CHECK: '1' }],
    ['mistral-vibe', { VIBE_ENABLE_UPDATE_CHECKS: 'false', VIBE_ENABLE_AUTO_UPDATE: 'false' }],
    ['kiro', { KIRO_NO_AUTO_UPDATE: '1' }],
  ])('starts %s with its own updating turned off', async (provider, expected) => {
    const root = await mkdtemp(join(tmpdir(), 'shared-config-test-'));
    try {
      const prepared = await prepareSharedConfig(
        root,
        await configFor(root, provider, { CONFIGURED: 'yes' }),
        runtime,
        NO_SERVICES,
        null,
        {},
        NO_REDACTIONS,
        {}
      );
      expect(prepared.input.env).toEqual({ CONFIGURED: 'yes', ...expected });
    } finally {
      await rm(root, { recursive: true, force: true });
    }
  });

  it('keeps it off when the agent’s own environment turns it back on', async () => {
    const root = await mkdtemp(join(tmpdir(), 'shared-config-test-'));
    try {
      const prepared = await prepareSharedConfig(
        root,
        await configFor(root, 'droid', { FACTORY_DROID_AUTO_UPDATE_ENABLED: 'true' }),
        runtime,
        NO_SERVICES,
        null,
        {},
        NO_REDACTIONS,
        {}
      );
      expect(prepared.input.env.FACTORY_DROID_AUTO_UPDATE_ENABLED).toBe('false');
    } finally {
      await rm(root, { recursive: true, force: true });
    }
  });

  it.each(['goose', 'deepseek-harness'])(
    'adds nothing for %s, which never updates itself',
    async (provider) => {
      const root = await mkdtemp(join(tmpdir(), 'shared-config-test-'));
      try {
        const prepared = await prepareSharedConfig(
          root,
          await configFor(root, provider, { CONFIGURED: 'yes' }),
          runtime,
          NO_SERVICES,
          null,
          {},
          NO_REDACTIONS,
          {}
        );
        expect(prepared.input.env).toEqual({ CONFIGURED: 'yes' });
      } finally {
        await rm(root, { recursive: true, force: true });
      }
    }
  );
});
