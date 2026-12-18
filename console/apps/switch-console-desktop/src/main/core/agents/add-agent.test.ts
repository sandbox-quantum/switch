import {
  agentAvatarUrlForName,
  agentAvatarUrlForNewAgent,
} from '@switch-console/chat-ui/model/agent-avatar';
import type { PluginFs } from '@switch-console/core/agents/plugins';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { agentSettingsRelativePath } from './switch-settings-paths';

const inspectRemoteDir = vi.hoisted(() => vi.fn());
vi.mock('./remote-dir', () => ({ inspectRemoteDir }));

/** In-memory {@link PluginFs} keyed by the exact relative paths the writers use. */
function fakeFs(seed: Record<string, string> = {}): PluginFs {
  const files = new Map<string, string>(Object.entries(seed));
  return {
    read: (p) => Promise.resolve(files.has(p) ? (files.get(p) as string) : null),
    write: (p, c) => {
      files.set(p, c);
      return Promise.resolve();
    },
    delete: (p) => {
      files.delete(p);
      return Promise.resolve();
    },
    protectSecret: (p) => Promise.resolve(files.has(p)),
    exists: (p) => Promise.resolve(files.has(p)),
    list: () => Promise.resolve([...files.keys()]),
  };
}

// `repoAgents` is what `getPlugin` returns — set it to null in a test to
// simulate a provider without repo-agent definitions (e.g. Codex).
const h = vi.hoisted(() => {
  const writeDefinition = vi.fn(async () => {});
  // A faithful-enough stand-in for a repo-agents provider: the config sync
  // renders the definition and writes it through the workdir fs, so the mock
  // has to answer where it goes and what it looks like.
  const repoAgents = {
    writeDefinition,
    definitionPath: (name: string) => `.claude/agents/${name}.md`,
    renderDefinition: (attributes: Record<string, unknown>) =>
      `---\nname: ${String(attributes.name)}\ndescription: ${String(attributes.description)}\n---\n\n${String(
        attributes.instructions || attributes.description
      )}\n`,
    readDefinition: async () => null,
  };
  const state: {
    workdir: PluginFs | null;
    repoAgents: object | null;
    nameTaken: boolean;
  } = {
    workdir: null,
    repoAgents,
    nameTaken: false,
  };
  return {
    state,
    repoAgents,
    writeDefinition,
    agentNameTaken: vi.fn(async () => state.nameTaken),
    ignored: vi.fn(async (_relPath: string) => 'outside-git'),
    registerAgentIdentity: vi.fn(async () => ({
      kind: 'created' as const,
      id: 'sw-1',
      apiKey: 'tok-123',
    })),
    createAgent: vi.fn(async (input: Record<string, unknown>) => ({ ...input })),
    fetchAvatarSettings: vi.fn(async () => ({ thirdPartyAvatarsEnabled: true })),
  };
});

vi.mock('@main/core/providers/plugin-registry', () => ({
  getPlugin: () => ({ behavior: { repoAgents: h.state.repoAgents } }),
}));
vi.mock('./register-agent-identity', () => ({ registerAgentIdentity: h.registerAgentIdentity }));
vi.mock('./createAgent', () => ({ createAgent: h.createAgent }));
vi.mock('./agent-workdir-fs', () => ({
  resolveWorkdirFsFor: vi.fn(async () => ({
    fs: h.state.workdir as PluginFs,
    ignored: h.ignored,
    close: vi.fn(),
  })),
}));
vi.mock('@main/core/switch-servers/servers-store', () => ({
  getServer: vi.fn(async () => mockServer),
}));
vi.mock('@main/core/feature-flags/feature-flags', () => ({
  featureFlagsService: {
    current: vi.fn(async () => ({ flags: {} })),
    anyEnabled: vi.fn(() => false),
  },
}));
vi.mock('@main/core/workspaces/workspace-session', () => ({
  withWorkspaceSession: (_workspaceId: string, fn: (server: unknown) => unknown) => fn(mockServer),
}));
vi.mock('@main/core/switch-servers/gateway-client', () => ({
  fetchAvatarSettings: h.fetchAvatarSettings,
}));
vi.mock('@main/core/locations/store', () => ({
  ensureLocation: vi.fn(async () => ({ id: 'loc-1' })),
  getLocationByHostDir: vi.fn(async () => ({ id: 'loc-1' })),
}));
vi.mock('./agent-name-taken', () => ({ agentNameTaken: h.agentNameTaken }));
vi.mock('@main/core/locations/path-utils', () => ({ checkIsValidDirectory: () => true }));
vi.mock('@main/core/locations/location-manager', () => ({
  locationManager: { openLocation: vi.fn(async () => {}) },
}));
vi.mock('./agent-events', () => ({ agentEvents: { _emit: vi.fn() } }));
vi.mock('@main/core/telemetry/telemetry-service', () => ({
  trackEvent: vi.fn(),
  trackEventAt: vi.fn(),
}));
vi.mock('@main/core/switch-servers/server-kind', () => ({
  serverKindById: vi.fn(async () => 'external'),
}));
vi.mock('@main/lib/logger', () => {
  const log = { info: vi.fn(), warn: vi.fn(), error: vi.fn(), child: () => log };
  return { log };
});
vi.mock('@main/db/client', () => ({
  db: {
    select: () => ({
      from: () => ({
        where: () => ({
          limit: () => Promise.resolve([]),
        }),
      }),
    }),
  },
}));
vi.mock('@main/db/schema', () => ({ agents: { id: 'id', switchAgentId: 'switchAgentId' } }));
vi.mock('drizzle-orm', () => ({ eq: vi.fn() }));
vi.mock('@main/core/workspaces/workspaces-store', () => ({
  requireWorkspaceForServer: vi.fn(async (serverId: string) => ({ id: `ws-${serverId}` })),
}));

const mockServer = vi.hoisted(() => ({ id: 'srv-1', url: 'https://switch.example.com' }));

const { addAgent, checkNewAgent, writeNewAgentConfigFile } = await import('./add-agent');
const { trackEvent, trackEventAt } = await import('@main/core/telemetry/telemetry-service');

/** The `agent_created` a failure reported, once the read of its server has settled. */
async function reportedCreate(): Promise<unknown[]> {
  await vi.waitFor(() => expect(trackEventAt).toHaveBeenCalled());
  return vi.mocked(trackEventAt).mock.calls[0]!;
}

function params(overrides: Record<string, unknown> = {}) {
  return {
    sshHost: null,
    dir: '/repo',
    name: 'codex-agent',
    providerId: 'codex' as const,
    serverId: 'srv-1',
    description: 'Codex running in repo',
    displayName: null,
    iconUrl: null,
    autoApprove: false,
    autoMode: true,
    instructions: '',
    definitionAttributes: {},
    entryPoint: 'unknown' as const,
    ...overrides,
  };
}

function credsOf(fs: PluginFs, slug: string): Promise<Record<string, string>> {
  return fs
    .read(agentSettingsRelativePath(slug))
    .then((raw) => (JSON.parse(raw as string) as { env: Record<string, string> }).env);
}

describe('addAgent', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.state.nameTaken = false;
    h.state.repoAgents = h.repoAgents;
    h.state.workdir = fakeFs();
    h.registerAgentIdentity.mockResolvedValue({ kind: 'created', id: 'sw-1', apiKey: 'tok-123' });
    h.fetchAvatarSettings.mockResolvedValue({ thirdPartyAvatarsEnabled: true });
    // `clearAllMocks` resets call records but not implementations: without a
    // default, whichever test last set one decides the answer for the rest.
    inspectRemoteDir.mockResolvedValue({ dir: '/repo', status: 'directory' });
    h.ignored.mockResolvedValue('outside-git');
  });

  it('refuses a remote directory whose parent is missing, before minting (CHOO-1416)', async () => {
    inspectRemoteDir.mockResolvedValue({ dir: '/home/u/agents/deploy', status: 'missing' });

    const result = await addAgent(params({ sshHost: 'vm-1', dir: '/home/u/agents/deploy' }));

    expect(result.kind).toBe('directory-unusable');
    expect(h.registerAgentIdentity).not.toHaveBeenCalled();
  });

  it('never inspects the remote directory for a local add', async () => {
    await addAgent(params());
    expect(inspectRemoteDir).not.toHaveBeenCalled();
  });

  it('refuses a relative remote directory without probing the host', async () => {
    const result = await addAgent(params({ sshHost: 'vm-1', dir: 'agents/deploy' }));

    expect(result).toMatchObject({
      kind: 'directory-unusable',
      inspection: { status: 'relative' },
    });
    expect(h.registerAgentIdentity).not.toHaveBeenCalled();
  });

  it('settles on a canonical remote path before anything keys off it', async () => {
    await addAgent(params({ sshHost: 'vm-1', dir: '/home/u/./x/../agents/deploy/' }));

    expect(inspectRemoteDir).toHaveBeenCalledWith('vm-1', '/home/u/agents/deploy');
    expect(h.registerAgentIdentity).toHaveBeenCalledWith(
      expect.anything(),
      expect.objectContaining({ repoDir: '/home/u/agents/deploy' })
    );
  });

  it('writes name-keyed credentials for a provider with no repo-agent definitions', async () => {
    // Codex has no `repoAgents` behavior. Before the credential write became
    // unconditional it got no credentials on disk at all, so its sessions
    // authenticated to Switch as whatever was in settings.local.json.
    h.state.repoAgents = null;
    const fs = h.state.workdir as PluginFs;

    const result = await addAgent(params());

    expect(result.kind).toBe('created');
    expect(await credsOf(fs, 'codex-agent')).toEqual({
      SWITCH_API_ENDPOINT: 'https://switch.example.com',
      SWITCH_API_TOKEN: 'tok-123',
      SWITCH_AGENT_ID: 'sw-1',
    });
    expect(await fs.read('.claude/agents/codex-agent.md')).toBeNull();
  });

  it('writes credentials and a config file, and no provider definition', async () => {
    const fs = h.state.workdir as PluginFs;

    await addAgent(params({ providerId: 'claude', name: 'cc-agent' }));

    expect((await credsOf(fs, 'cc-agent')).SWITCH_API_TOKEN).toBe('tok-123');
    const config = JSON.parse((await fs.read('.switch/config/cc-agent.json')) ?? '{}');
    expect(config.description).toBe('Codex running in repo');
    // Launch builds the definition from the config file; nothing reads this.
    expect(await fs.read('.claude/agents/cc-agent.md')).toBeNull();
  });

  it('records the agent’s instructions in its committed config file', async () => {
    const fs = h.state.workdir as PluginFs;

    await addAgent(params({ providerId: 'claude', name: 'cc-agent', instructions: 'Be careful.' }));

    const config = JSON.parse((await fs.read('.switch/config/cc-agent.json')) ?? '{}');
    expect(config.instructions).toBe('Be careful.');
  });

  it('starts from what it was created with, whatever an earlier agent left behind', async () => {
    // A leftover definition under the same name used to be taken as a hand
    // edit, replacing everything typed into the form.
    const fs = h.state.workdir as PluginFs;
    await fs.write(
      '.claude/agents/cc-agent.md',
      '---\nname: cc-agent\ndescription: Old\n---\n\nOld instructions.\n'
    );

    await addAgent(params({ providerId: 'claude', name: 'cc-agent', instructions: 'New.' }));

    const config = JSON.parse((await fs.read('.switch/config/cc-agent.json')) ?? '{}');
    expect(config.instructions).toBe('New.');
    expect(config.description).toBe('Codex running in repo');
  });

  it('git-ignores the credentials directory so the token never enters VCS', async () => {
    const fs = h.state.workdir as PluginFs;
    await addAgent(params());
    expect(await fs.read('.switch/agents/.gitignore')).toBe('*\n');
  });

  it('refuses, before minting, a directory whose repository tracks the credentials file', async () => {
    h.state.workdir = fakeFs({ '.switch/agents/.gitignore': '# keep\n' });
    h.ignored.mockResolvedValue('not-ignored');

    const result = await addAgent(params());

    expect(result).toEqual({
      kind: 'error',
      message: expect.stringContaining('git rm --cached .switch/agents/codex-agent.json'),
    });
    expect(h.ignored).toHaveBeenCalledWith('.switch/agents/codex-agent.json');
    expect(h.registerAgentIdentity).not.toHaveBeenCalled();
    expect(await h.state.workdir.read('.switch/agents/codex-agent.json')).toBeNull();
    // Console's own gitignore went in ahead of asking, as it would for the token.
    expect(await h.state.workdir.read('.switch/agents/.gitignore')).toBe('*\n');
  });

  it('registers under the gateway known-agent type derived from the provider', async () => {
    await addAgent(params());
    expect(h.registerAgentIdentity).toHaveBeenCalledWith(
      expect.anything(),
      expect.objectContaining({ name: 'codex-agent', agentType: 'codex' })
    );

    await addAgent(params({ providerId: 'claude', name: 'cc-agent' }));
    expect(h.registerAgentIdentity).toHaveBeenLastCalledWith(
      expect.anything(),
      expect.objectContaining({ agentType: 'claude-code' })
    );
  });

  describe('the icon a server that disables third-party avatars is sent', () => {
    beforeEach(() => {
      h.fetchAvatarSettings.mockResolvedValue({ thirdPartyAvatarsEnabled: false });
    });

    it('registers with no icon when nothing was chosen, rather than the name-generated one', async () => {
      await addAgent(params({ iconUrl: null }));
      expect(h.registerAgentIdentity).toHaveBeenCalledWith(
        expect.anything(),
        expect.objectContaining({ iconUrl: null })
      );
    });

    it('strips a third-party icon URL that was already chosen', async () => {
      // The new-agent form opens on a random DiceBear avatar before the server
      // is known; this is the backstop for whatever it sends regardless.
      await addAgent(params({ iconUrl: agentAvatarUrlForName('codex-agent') }));
      expect(h.registerAgentIdentity).toHaveBeenCalledWith(
        expect.anything(),
        expect.objectContaining({ iconUrl: null })
      );
    });

    it('keeps a custom, non-third-party icon URL', async () => {
      await addAgent(params({ iconUrl: 'https://example.com/avatar.png' }));
      expect(h.registerAgentIdentity).toHaveBeenCalledWith(
        expect.anything(),
        expect.objectContaining({ iconUrl: 'https://example.com/avatar.png' })
      );
    });
  });

  describe('a server whose avatar setting cannot be read', () => {
    beforeEach(() => {
      h.fetchAvatarSettings.mockRejectedValue(new Error('avatar settings unavailable'));
    });

    it('still creates the agent, with no generated icon', async () => {
      const result = await addAgent(params({ iconUrl: null }));
      expect(result.kind).toBe('created');
      expect(h.registerAgentIdentity).toHaveBeenCalledWith(
        expect.anything(),
        expect.objectContaining({ iconUrl: null })
      );
    });

    it('keeps a custom, non-third-party icon', async () => {
      await addAgent(params({ iconUrl: 'https://example.com/avatar.png' }));
      expect(h.registerAgentIdentity).toHaveBeenCalledWith(
        expect.anything(),
        expect.objectContaining({ iconUrl: 'https://example.com/avatar.png' })
      );
    });
  });

  it('falls back to the new-agent avatar when nothing was chosen and the server allows it', async () => {
    await addAgent(params({ iconUrl: null }));
    expect(h.registerAgentIdentity).toHaveBeenCalledWith(
      expect.anything(),
      expect.objectContaining({ iconUrl: agentAvatarUrlForNewAgent('codex-agent') })
    );
  });

  it('never registers a new agent with its name in the icon URL', async () => {
    await addAgent(params({ iconUrl: null }));
    expect(h.registerAgentIdentity).toHaveBeenCalledWith(
      expect.anything(),
      expect.objectContaining({ iconUrl: expect.not.stringContaining('codex-agent') })
    );
  });

  it('creates the row with the permission settings the form chose', async () => {
    await addAgent(params({ autoApprove: true, autoMode: false }));

    expect(h.createAgent).toHaveBeenCalledWith(
      expect.objectContaining({ autoApprove: true, autoMode: false })
    );
  });

  it('writes nothing to the workdir when registration fails', async () => {
    h.registerAgentIdentity.mockResolvedValue({ kind: 'name-conflict' } as never);
    const fs = h.state.workdir as PluginFs;

    expect((await addAgent(params())).kind).toBe('name-conflict');
    expect(await fs.read(agentSettingsRelativePath('codex-agent'))).toBeNull();
    expect(h.createAgent).not.toHaveBeenCalled();
  });

  it('refuses a name another Switch Console install already provisioned here, without minting an identity', async () => {
    // A second install has its own database, so `agentNameTaken` cannot see its
    // agent; the credentials file it left in the directory is the only trace.
    // Refusing after registration would be too late — this agent's token is
    // returned once, so it would already be lost (CHOO-1960).
    const theirs = JSON.stringify({
      env: {
        SWITCH_API_ENDPOINT: 'https://their-switch.example.com',
        SWITCH_API_TOKEN: 'their-token',
        SWITCH_AGENT_ID: 'their-agent',
      },
    });
    h.state.workdir = fakeFs({ [agentSettingsRelativePath('codex-agent')]: theirs });

    const result = await addAgent(params());

    expect(result).toEqual({
      kind: 'credentials-conflict',
      endpoint: 'https://their-switch.example.com',
    });
    expect(h.registerAgentIdentity).not.toHaveBeenCalled();
    expect(h.createAgent).not.toHaveBeenCalled();
    expect(await (h.state.workdir as PluginFs).read(agentSettingsRelativePath('codex-agent'))).toBe(
      theirs
    );
  });

  it('refuses when same-server credentials exist but the agent is unknown to this install (CHOO-2560)', async () => {
    // A colleague's Console provisioned this agent on the same Switch server.
    // The credentials file carries the same endpoint, but its agent id is not
    // in this install's database (the mock returns []). Minting over it would
    // destroy their token.
    const colleague = JSON.stringify({
      env: {
        SWITCH_API_ENDPOINT: 'https://switch.example.com',
        SWITCH_API_TOKEN: 'colleague-token',
        SWITCH_AGENT_ID: 'colleague-agent',
      },
    });
    h.state.workdir = fakeFs({ [agentSettingsRelativePath('codex-agent')]: colleague });

    const result = await addAgent(params());

    expect(result).toEqual({ kind: 'already-configured' });
    expect(h.registerAgentIdentity).not.toHaveBeenCalled();
    expect(h.createAgent).not.toHaveBeenCalled();
    // The colleague's file is intact.
    expect(await (h.state.workdir as PluginFs).read(agentSettingsRelativePath('codex-agent'))).toBe(
      colleague
    );
  });

  it('refuses a name already taken in the location, without minting an identity', async () => {
    // The gateway's 409 is scoped to the Switch server, so it cannot see a name
    // that is free there and taken in this directory — where both agents would
    // then share one `.switch/agents/<name>.json`.
    h.state.nameTaken = true;

    expect((await addAgent(params())).kind).toBe('name-conflict');
    expect(h.registerAgentIdentity).not.toHaveBeenCalled();
    expect(h.createAgent).not.toHaveBeenCalled();
  });

  it.each([
    ['../../evil-agent'],
    ['../../../../tmp/evil'],
    ['../../package'],
    ['../package'],
    ['..\\..\\win_escaped'],
    ['/etc/passwd'],
    ['foo/bar'],
    ['foo\\bar'],
    ['..'],
    ['.'],
    ['a..b'],
    [''],
    ['   '],
    ['-starts-with-dash'],
    ['_starts-with-underscore'],
    ['.starts-with-dot'],
    ['UpperCaseAgent'],
    ['invalid char!'],
    ['null\0byte'],
  ])(
    'rejects path traversal and invalid name %s before probing, minting, or writing',
    async (name) => {
      const fs = h.state.workdir as PluginFs;

      const checked = await checkNewAgent(params({ name }));
      expect(checked).toEqual({
        kind: 'invalid-name',
        message: `The name ${name} is not a valid agent name.`,
      });

      const result = await addAgent(params({ name }));
      expect(result).toEqual({
        kind: 'invalid-name',
        message: `The name ${name} is not a valid agent name.`,
      });
      expect(h.agentNameTaken).not.toHaveBeenCalled();
      expect(h.registerAgentIdentity).not.toHaveBeenCalled();
      expect(h.createAgent).not.toHaveBeenCalled();
      expect(await fs.list('')).toEqual([]);

      await expect(writeNewAgentConfigFile(fs, params({ name }))).rejects.toThrow(
        `The name ${name} is not a valid agent name.`
      );
      expect(await fs.list('')).toEqual([]);
    }
  );

  describe('what it reports', () => {
    beforeEach(() => {
      vi.mocked(trackEvent).mockClear();
      vi.mocked(trackEventAt).mockClear();
    });

    it('reports a creation that failed, with the reason as a code', async () => {
      // The success is reported from the `agent:created` hook, which by
      // definition never fires here — so without this the entire failure
      // population is missing rather than merely unexplained.
      h.registerAgentIdentity.mockResolvedValue({ kind: 'unauthenticated' } as never);

      await addAgent(params({ entryPoint: 'command_palette' }));

      expect(await reportedCreate()).toEqual([
        'agent_created',
        {
          agent_type: 'codex',
          location: 'local',
          outcome: 'failure',
          failure_reason: 'unauthenticated',
          entry_point: 'command_palette',
          server_kind: 'external',
        },
        expect.any(Number),
        { serverId: 'srv-1' },
      ]);
    });

    it('reports a refusal that happens before anything is minted', async () => {
      h.state.nameTaken = true;

      await addAgent(params({ entryPoint: 'sidebar' }));

      expect((await reportedCreate())[1]).toMatchObject({
        outcome: 'failure',
        failure_reason: 'name_conflict',
      });
    });

    it('describes a remote failure as remote, from what was asked for', async () => {
      // There is no row to read the location from — the agent was never
      // created. The parameters are the only account of what was attempted.
      h.registerAgentIdentity.mockResolvedValue({ kind: 'unauthenticated' } as never);

      await addAgent(params({ sshHost: 'build-box', entryPoint: 'server_page' }));

      // `failure_reason` too: `location: 'remote'` alone is also what a preflight
      // refusal reports, so asserting it by itself would pass without ever
      // reaching `registerAgentIdentity`.
      expect((await reportedCreate())[1]).toMatchObject({
        location: 'remote',
        failure_reason: 'unauthenticated',
      });
    });

    it('reports a failure that arrives as a throw, after the identity was minted', async () => {
      // The worst case this function has: the identity exists on the gateway and
      // nothing here points at it. Without this, the one population that leaves
      // an orphan behind is the one nothing counts.
      h.createAgent.mockRejectedValueOnce(new Error('UNIQUE constraint failed'));

      await expect(addAgent(params({ entryPoint: 'agent_page' }))).rejects.toThrow(
        'UNIQUE constraint failed'
      );

      expect((await reportedCreate())[1]).toEqual({
        agent_type: 'codex',
        location: 'local',
        outcome: 'failure',
        failure_reason: 'error',
        entry_point: 'agent_page',
        server_kind: 'external',
      });
    });

    it('reports a throw once, and never its message', async () => {
      h.registerAgentIdentity.mockRejectedValueOnce(
        new Error('/Users/someone/secret-project could not be registered')
      );

      await expect(addAgent(params())).rejects.toThrow();

      await reportedCreate();
      expect(vi.mocked(trackEventAt).mock.calls).toHaveLength(1);
      expect(JSON.stringify(vi.mocked(trackEventAt).mock.calls)).not.toContain('secret-project');
    });

    it('reports nothing itself when the agent is created', async () => {
      // Reporting here as well as from the hook would double-count every
      // successful creation.
      await addAgent(params());

      expect(trackEvent).not.toHaveBeenCalled();
      expect(trackEventAt).not.toHaveBeenCalled();
    });

    it('never puts the failure message in the payload', async () => {
      h.registerAgentIdentity.mockResolvedValue({
        kind: 'error',
        message: '/Users/someone/secret-project is not writable',
      } as never);

      await addAgent(params());

      expect(JSON.stringify(vi.mocked(trackEvent).mock.calls)).not.toContain('secret-project');
    });
  });
});
