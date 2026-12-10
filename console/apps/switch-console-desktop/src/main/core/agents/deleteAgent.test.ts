import type { PluginFs } from '@switch-console/core/agents/plugins';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { agentSettingsRelativePath } from './switch-settings-paths';

function fakeFs(seed: Record<string, string> = {}): PluginFs {
  const files = new Map(Object.entries(seed));
  return {
    read: async (p) => files.get(p) ?? null,
    write: async (p, c) => void files.set(p, c),
    delete: async (p) => void files.delete(p),
    protectSecret: async (p) => files.has(p),
    exists: async (p) => files.has(p),
    list: async () => [...files.keys()],
  };
}

const h = vi.hoisted(() => {
  const removeLocal = vi.fn(async (fs: PluginFs, name: string) => {
    await fs.delete(`.claude/agents/${name}.md`);
  });
  const state: {
    fs: PluginFs;
    repoAgents: object | null;
    agent: Record<string, unknown> | null;
    sessionRows: { id: string }[];
    sshHost: string | null;
  } = {
    fs: fakeFs(),
    repoAgents: { removeLocal },
    agent: null,
    sessionRows: [],
    sshHost: null,
  };
  return {
    state,
    removeLocal,
    removeSwitchCredentials: vi.fn(async () => {}),
    sessionHookEmit: vi.fn(),
    trackEvent: vi.fn(),
    serverKindById: vi.fn(async (serverId: string | null) =>
      serverId === null ? 'unknown' : 'external'
    ),
    discardControllerState: vi.fn(async () => {}),
    deleteRow: vi.fn(async () => {}),
    stopRemoteWatcher: vi.fn(async () => {}),
    deleteLocationIfUnused: vi.fn(async () => {}),
    releaseHostIfUnused: vi.fn(async () => {}),
  };
});

vi.mock('@main/core/locations/store', () => ({
  deleteLocationIfUnused: h.deleteLocationIfUnused,
}));
vi.mock('@main/core/remote-hosts/production-host-reachability', () => ({
  releaseHostIfUnused: h.releaseHostIfUnused,
}));

// Console runs every agent here; none was moved to a managed machine.
vi.mock('@main/core/agent-migration/managed-agents-store', () => ({
  managedRecordFor: vi.fn(async () => null),
  forgetManagedAgent: vi.fn(async () => {}),
  AgentManagedByControllerError: class AgentManagedByControllerError extends Error {},
}));
vi.mock('@main/core/sdk-host/agent-host', () => ({
  discardControllerState: h.discardControllerState,
}));

vi.mock('@main/core/providers/plugin-registry', () => ({
  getPlugin: () => ({ behavior: { repoAgents: h.state.repoAgents } }),
}));
vi.mock('./agent-workdir-fs', () => ({
  resolveWorkdirFsFor: vi.fn(async () => ({ fs: h.state.fs, close: vi.fn() })),
}));
vi.mock('./agent-location', () => ({
  getAgentLocation: vi.fn(async () => ({ id: 'loc', sshHost: h.state.sshHost, dir: '/repo' })),
}));
vi.mock('./getAgentById', () => ({ getAgentById: vi.fn(async () => h.state.agent) }));
vi.mock('./remove-switch-settings', () => ({
  removeSwitchCredentials: h.removeSwitchCredentials,
}));
vi.mock('./agent-events', () => ({ agentEvents: { _emit: vi.fn() } }));
vi.mock('./stop-shared-agent-sessions', () => ({ stopSharedAgentSessions: vi.fn(async () => {}) }));
vi.mock('./remote-watcher', () => ({ stopRemoteWatcher: h.stopRemoteWatcher }));
vi.mock('./connect-remote-agent', () => ({ connectRemoteAgent: vi.fn() }));
vi.mock('@main/core/agent-runtime/impl/remote-sidecar-launcher', () => ({
  killSidecarSession: vi.fn(async () => {}),
}));
vi.mock('@main/core/switch-rooms/auto-session-store', () => ({
  setControllerStopped: vi.fn(async () => {}),
}));
vi.mock('@main/core/switch-rooms/auto-session-watcher', () => ({
  autoSessionWatcher: { stopForAgent: vi.fn() },
}));
vi.mock('@main/core/switch-servers/gateway-client', () => ({
  deleteAgent: vi.fn(),
  // The real class, because the reported failure code is read off it.
  GatewayError: class GatewayError extends Error {
    constructor(
      readonly kind: string,
      message: string,
      readonly status?: number
    ) {
      super(message);
    }
  },
}));
vi.mock('@main/core/workspaces/workspace-session', () => ({
  withWorkspaceSession: vi.fn((_workspaceId: string, fn: (server: { id: string }) => unknown) =>
    fn({ id: 'srv-1' })
  ),
}));
vi.mock('@main/core/view-state/view-state-service', () => ({
  viewStateService: { del: vi.fn(async () => {}) },
}));
vi.mock('../sessions/session-runtime-manager', () => ({
  sessionRuntimeManager: { teardownSession: vi.fn(async () => ({ success: true })) },
}));
vi.mock('@main/lib/logger', () => ({ log: { info: vi.fn(), warn: vi.fn(), error: vi.fn() } }));
vi.mock('@main/db/schema', () => ({ agents: {}, sessions: {} }));
vi.mock('@main/db/client', () => ({
  db: {
    select: () => ({ from: () => ({ where: async () => h.state.sessionRows }) }),
    delete: () => ({ where: h.deleteRow }),
    update: () => ({ set: () => ({ where: async () => undefined }) }),
  },
}));
vi.mock('@main/core/sessions/session-hooks', () => ({
  sessionHooks: { _emit: h.sessionHookEmit },
}));
vi.mock('@main/core/telemetry/telemetry-service', () => ({ trackEvent: h.trackEvent }));
vi.mock('@main/core/switch-servers/server-kind', () => ({ serverKindById: h.serverKindById }));

const { deleteAgent, pruneAgent } = await import('./deleteAgent');
const { getAgentLocation } = await import('./agent-location');
const { stopRemoteWatcher } = await import('./remote-watcher');
const { autoSessionWatcher } = await import('@main/core/switch-rooms/auto-session-watcher');
const { stopSharedAgentSessions } = await import('./stop-shared-agent-sessions');
const { deleteAgent: gatewayDeleteAgent, GatewayError } =
  await import('@main/core/switch-servers/gateway-client');
const { forgetManagedAgent } = await import('@main/core/agent-migration/managed-agents-store');
const { withWorkspaceSession } = await import('@main/core/workspaces/workspace-session');

const CREDS = JSON.stringify({
  env: { SWITCH_API_ENDPOINT: 'https://s', SWITCH_API_TOKEN: 'tok-123', SWITCH_AGENT_ID: 'sw-1' },
});

describe('deleteAgent', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.state.repoAgents = { removeLocal: h.removeLocal };
    h.state.agent = { id: 'agent-1', name: 'cc-agent', providerId: 'claude', locationId: 'loc' };
    h.state.sessionRows = [];
    h.state.sshHost = null;
  });

  it('releases the location and its host once the agent row is gone', async () => {
    h.state.sshHost = 'example-host';
    h.deleteRow.mockImplementationOnce(async () => {
      expect(h.deleteLocationIfUnused).not.toHaveBeenCalled();
    });

    await deleteAgent('agent-1', {
      deleteInSwitch: false,
      removeProvisionedFiles: false,
      trigger: 'user',
    });

    expect(h.deleteLocationIfUnused).toHaveBeenCalledWith('loc');
    expect(h.releaseHostIfUnused).toHaveBeenCalledWith('example-host');
  });

  it('does not report the delete as failed when releasing the location fails', async () => {
    h.deleteLocationIfUnused.mockRejectedValueOnce(new Error('db busy'));

    await deleteAgent('agent-1', {
      deleteInSwitch: false,
      removeProvisionedFiles: false,
      trigger: 'user',
    });

    expect(h.trackEvent).toHaveBeenCalledWith(
      'agent_removed',
      expect.objectContaining({ outcome: 'success' }),
      { serverId: null }
    );
  });

  it('removes the per-agent credentials for a provider with no repo-agent definitions', async () => {
    // The write is unconditional for every provider, so the teardown must be too:
    // a provider without `removeLocal` would otherwise leave a live token on disk
    // with no UI path left to revoke it.
    h.state.repoAgents = null;
    h.state.agent = { id: 'agent-1', name: 'codex-agent', providerId: 'codex', locationId: 'loc' };
    const fs = fakeFs({ [agentSettingsRelativePath('codex-agent')]: CREDS });
    h.state.fs = fs;

    await deleteAgent('agent-1', {
      deleteInSwitch: false,
      removeProvisionedFiles: true,
      trigger: 'user',
    });

    expect(await fs.exists(agentSettingsRelativePath('codex-agent'))).toBe(false);
  });

  it('strips the shared settings file only of this agent’s own credentials', async () => {
    h.state.agent = {
      id: 'agent-1',
      name: 'cc-agent',
      providerId: 'claude-code',
      locationId: 'loc',
      switchAgentId: 'sw-1',
    };
    h.state.fs = fakeFs({});

    await deleteAgent('agent-1', {
      deleteInSwitch: false,
      removeProvisionedFiles: true,
      trigger: 'user',
    });

    expect(h.removeSwitchCredentials).toHaveBeenCalledWith(expect.anything(), 'sw-1');
  });

  it('removes both the credentials and the definition for a repo-agents provider', async () => {
    const fs = fakeFs({
      [agentSettingsRelativePath('cc-agent')]: CREDS,
      '.claude/agents/cc-agent.md': '# cc-agent',
    });
    h.state.fs = fs;

    await deleteAgent('agent-1', {
      deleteInSwitch: false,
      removeProvisionedFiles: true,
      trigger: 'user',
    });

    expect(await fs.exists(agentSettingsRelativePath('cc-agent'))).toBe(false);
    expect(await fs.exists('.claude/agents/cc-agent.md')).toBe(false);
  });

  it('leaves the working directory untouched on a plain remove (CHOO-2560)', async () => {
    // An agent loaded from a shared host has credentials another install owns;
    // a remove without removeProvisionedFiles must not reach into the directory.
    h.state.agent = { id: 'agent-1', name: 'cc-agent', providerId: 'claude', locationId: 'loc' };
    const fs = fakeFs({
      [agentSettingsRelativePath('cc-agent')]: CREDS,
      '.claude/agents/cc-agent.md': '# cc-agent',
    });
    h.state.fs = fs;

    await deleteAgent('agent-1', {
      deleteInSwitch: false,
      removeProvisionedFiles: false,
      trigger: 'user',
    });

    expect(await fs.exists(agentSettingsRelativePath('cc-agent'))).toBe(true);
    expect(await fs.exists('.claude/agents/cc-agent.md')).toBe(true);
    expect(h.removeLocal).not.toHaveBeenCalled();
    expect(h.removeSwitchCredentials).not.toHaveBeenCalled();
  });

  it('leaves a sibling agent sharing the directory untouched', async () => {
    const fs = fakeFs({
      [agentSettingsRelativePath('cc-agent')]: CREDS,
      [agentSettingsRelativePath('cc-sibling')]: CREDS,
    });
    h.state.fs = fs;

    await deleteAgent('agent-1', {
      deleteInSwitch: false,
      removeProvisionedFiles: true,
      trigger: 'user',
    });

    expect(await fs.exists(agentSettingsRelativePath('cc-sibling'))).toBe(true);
  });

  describe('the auto-session watcher', () => {
    it('leaves a remote agent’s watcher running on a plain remove', async () => {
      // It serves every Console using the agent, and the removal dialog
      // promises the sidecar is untouched unless asked.
      vi.mocked(getAgentLocation).mockResolvedValueOnce({ sshHost: 'vm-1', dir: '/repo' } as never);

      await deleteAgent('agent-1', {
        deleteInSwitch: false,
        removeProvisionedFiles: false,
        trigger: 'user',
      });

      expect(stopRemoteWatcher).not.toHaveBeenCalled();
      expect(autoSessionWatcher.stopForAgent).not.toHaveBeenCalled();
    });

    it('stops a remote agent’s watcher when the agent is terminated', async () => {
      vi.mocked(getAgentLocation).mockResolvedValueOnce({ sshHost: 'vm-1', dir: '/repo' } as never);

      await deleteAgent('agent-1', {
        deleteInSwitch: false,
        removeProvisionedFiles: true,
        trigger: 'user',
      });

      expect(stopRemoteWatcher).toHaveBeenCalledExactlyOnceWith('agent-1');
    });

    it('removes a remote agent from its host when it is deleted in Switch', async () => {
      h.state.sshHost = 'vm-1';
      h.state.agent = {
        id: 'agent-1',
        name: 'cc-agent',
        providerId: 'claude',
        locationId: 'loc',
        serverId: 'srv-1',
        workspaceId: 'ws-1',
        switchAgentId: 'sw-1',
      };
      const fs = fakeFs({
        [agentSettingsRelativePath('cc-agent')]: CREDS,
        '.claude/agents/cc-agent.md': '# cc-agent',
      });
      h.state.fs = fs;

      await deleteAgent('agent-1', {
        deleteInSwitch: true,
        removeProvisionedFiles: false,
        trigger: 'user',
      });

      expect(gatewayDeleteAgent).toHaveBeenCalledOnce();
      expect(stopRemoteWatcher).toHaveBeenCalledExactlyOnceWith('agent-1');
      expect(stopSharedAgentSessions).toHaveBeenCalledOnce();
      expect(await fs.exists(agentSettingsRelativePath('cc-agent'))).toBe(false);
      expect(await fs.exists('.claude/agents/cc-agent.md')).toBe(false);
    });

    it('stops a local agent’s watcher, which is this Console’s own child, on any remove', async () => {
      await deleteAgent('agent-1', {
        deleteInSwitch: false,
        removeProvisionedFiles: false,
        trigger: 'user',
      });

      expect(autoSessionWatcher.stopForAgent).toHaveBeenCalledWith('agent-1');
      expect(stopRemoteWatcher).not.toHaveBeenCalled();
    });
  });

  it('discards the controller state a local agent would otherwise leave behind', async () => {
    await deleteAgent('agent-1', {
      deleteInSwitch: false,
      removeProvisionedFiles: false,
      trigger: 'user',
    });

    expect(h.discardControllerState).toHaveBeenCalledWith('agent-1');
  });

  it('keeps the agent when its controller state cannot be discarded', async () => {
    // Deleting the row over a controller that is still running loses the only id
    // that could stop it later, and reports an agent as gone while it answers as
    // itself. The row is what makes a retry possible, so it stays.
    h.discardControllerState.mockRejectedValueOnce(new Error('Host unreachable'));

    await expect(
      deleteAgent('agent-1', {
        deleteInSwitch: false,
        removeProvisionedFiles: false,
        trigger: 'user',
      })
    ).rejects.toThrow('Host unreachable');

    expect(h.deleteRow).not.toHaveBeenCalled();
    expect(h.trackEvent).toHaveBeenCalledWith(
      'agent_removed',
      expect.objectContaining({ outcome: 'failure' }),
      { serverId: null }
    );
  });

  it('leaves a remote controller alone on a plain remove', async () => {
    // Controller identity is deterministic, so the one on the host may have been
    // started by another install and won the connection. A plain remove is this
    // Console forgetting the agent, which the confirmation says in as many words.
    h.state.sshHost = 'host';

    await deleteAgent('agent-1', {
      deleteInSwitch: false,
      removeProvisionedFiles: false,
      trigger: 'user',
    });

    expect(h.stopRemoteWatcher).not.toHaveBeenCalled();
    expect(h.discardControllerState).not.toHaveBeenCalled();
    expect(h.deleteRow).toHaveBeenCalledTimes(1);
  });

  it('stops a remote controller and discards its state on a full cleanup', async () => {
    h.state.sshHost = 'host';

    await deleteAgent('agent-1', {
      deleteInSwitch: false,
      removeProvisionedFiles: true,
      trigger: 'user',
    });

    expect(h.stopRemoteWatcher).toHaveBeenCalledWith('agent-1');
    // Stopping is a round trip to the host, so the teardown makes it once.
    expect(h.stopRemoteWatcher).toHaveBeenCalledTimes(1);
    expect(h.discardControllerState).toHaveBeenCalledWith('agent-1');
  });

  it('keeps a remote agent whose controller could not be stopped during a full cleanup', async () => {
    // Asked for the host to be cleaned up and it was not: the controller is
    // still connected as an agent the row would say is gone, and deleting the
    // row loses the only id that could stop it later.
    h.state.sshHost = 'host';
    h.stopRemoteWatcher.mockRejectedValue(new Error('Host unreachable'));

    await expect(
      deleteAgent('agent-1', {
        deleteInSwitch: false,
        removeProvisionedFiles: true,
        trigger: 'user',
      })
    ).rejects.toThrow('Host unreachable');

    expect(h.deleteRow).not.toHaveBeenCalled();
  });

  describe('what it reports', () => {
    it('describes the agent that was removed, from the row before it goes', async () => {
      await deleteAgent('agent-1', {
        deleteInSwitch: false,
        removeProvisionedFiles: false,
        trigger: 'user',
      });

      expect(h.trackEvent).toHaveBeenCalledWith(
        'agent_removed',
        {
          agent_type: 'claude',
          location: 'local',
          delete_in_switch: false,
          trigger: 'user',
          outcome: 'success',
          failure_reason: 'none',
          server_kind: 'unknown',
        },
        { serverId: null }
      );
    });

    it('says which kind of server the agent was on, and sends it under that server’s person', async () => {
      h.state.agent = {
        id: 'agent-1',
        name: 'cc-agent',
        providerId: 'claude',
        locationId: 'loc',
        serverId: 'srv-1',
      };

      await deleteAgent('agent-1', {
        deleteInSwitch: false,
        removeProvisionedFiles: false,
        trigger: 'user',
      });

      expect(h.trackEvent).toHaveBeenCalledWith(
        'agent_removed',
        expect.objectContaining({ server_kind: 'external' }),
        { serverId: 'srv-1' }
      );
    });

    it('separates a server teardown from a person removing an agent', async () => {
      // Wiping a managed server deletes every agent on it through this same
      // function; without the distinction one click looks like an exodus.
      await deleteAgent('agent-1', {
        deleteInSwitch: false,
        removeProvisionedFiles: false,
        trigger: 'server_teardown',
      });

      expect(h.trackEvent).toHaveBeenCalledWith(
        'agent_removed',
        expect.objectContaining({ trigger: 'server_teardown' }),
        { serverId: null }
      );
    });

    it('reports an agent its server no longer has as pruned, with why, never as removed', async () => {
      // The pass that keeps this app in step with Switch removes these with
      // nobody at the keyboard. Filed as a removal, it read as people giving up
      // on their agents, under a teardown that never happened.
      await pruneAgent('agent-1', 'gone_from_server');

      expect(h.trackEvent.mock.calls).toEqual([
        [
          'agent_pruned',
          {
            agent_type: 'claude',
            location: 'local',
            cause: 'gone_from_server',
            outcome: 'success',
          },
        ],
      ]);
      expect(h.deleteRow).toHaveBeenCalled();
      expect(gatewayDeleteAgent).not.toHaveBeenCalled();
    });

    it('reports a prune that failed, and hands the failure back', async () => {
      h.deleteRow.mockRejectedValueOnce(new Error('database is locked'));

      await expect(pruneAgent('agent-1', 'managed_agent_deleted')).rejects.toThrow('locked');

      expect(h.trackEvent).toHaveBeenCalledWith('agent_pruned', {
        agent_type: 'claude',
        location: 'local',
        cause: 'managed_agent_deleted',
        outcome: 'failure',
      });
    });

    it('announces the sessions that went with it, which the database removes silently', async () => {
      // The rows go by a foreign key, so nothing else says they ended — and
      // every one of them reported starting.
      h.state.sessionRows = [{ id: 's-1' }, { id: 's-2' }];

      await deleteAgent('agent-1', {
        deleteInSwitch: false,
        removeProvisionedFiles: false,
        trigger: 'user',
      });

      expect(h.sessionHookEmit).toHaveBeenCalledWith('session:deleted', 's-1', 'person');
      expect(h.sessionHookEmit).toHaveBeenCalledWith('session:deleted', 's-2', 'person');
    });

    it('says the sessions a prune took went by nobody doing anything', async () => {
      h.state.sessionRows = [{ id: 's-1' }];

      await pruneAgent('agent-1', 'gone_from_server');

      expect(h.sessionHookEmit).toHaveBeenCalledWith('session:deleted', 's-1', 'app');
    });

    it('reports the removal as failed, with a code, when the gateway refuses', async () => {
      const { deleteAgent: gatewayDeleteAgent } =
        await import('@main/core/switch-servers/gateway-client');
      vi.mocked(gatewayDeleteAgent).mockRejectedValue(new Error('boom'));
      h.state.agent = {
        id: 'agent-1',
        name: 'cc-agent',
        providerId: 'claude',
        locationId: 'loc',
        serverId: 'srv-1',
        workspaceId: 'ws-1',
        switchAgentId: 'sw-1',
      };

      await expect(
        deleteAgent('agent-1', {
          deleteInSwitch: true,
          removeProvisionedFiles: false,
          trigger: 'user',
        })
      ).rejects.toThrow();

      expect(h.trackEvent).toHaveBeenCalledWith(
        'agent_removed',
        expect.objectContaining({ outcome: 'failure', failure_reason: 'error' }),
        { serverId: 'srv-1' }
      );
    });

    it('reports an agent with no identity to delete as exactly that', async () => {
      h.state.agent = {
        id: 'agent-1',
        name: 'cc-agent',
        providerId: 'claude',
        locationId: 'loc',
        serverId: null,
        workspaceId: null,
        switchAgentId: null,
      };

      await expect(
        deleteAgent('agent-1', {
          deleteInSwitch: true,
          removeProvisionedFiles: false,
          trigger: 'user',
        })
      ).rejects.toThrow();

      expect(h.trackEvent).toHaveBeenCalledWith(
        'agent_removed',
        expect.objectContaining({ failure_reason: 'not_linked_to_switch' }),
        { serverId: null }
      );
    });
  });
  describe('deleting in Switch', () => {
    // An early agent: linked to Switch, its credentials still in the legacy
    // `.claude/switch-subagents/` file.
    const legacyAgent = {
      id: 'agent-1',
      name: 'cc-agent',
      providerId: 'claude',
      locationId: 'loc',
      workspaceId: 'ws-1',
      switchAgentId: 'sw-1',
    };
    const full = { deleteInSwitch: true, removeProvisionedFiles: true, trigger: 'user' } as const;

    beforeEach(() => {
      h.state.agent = legacyAgent;
      h.state.fs = fakeFs({ '.claude/switch-subagents/cc-agent.settings.json': CREDS });
      h.state.repoAgents = {
        removeLocal: async (fs: PluginFs, name: string) =>
          fs.delete(`.claude/switch-subagents/${name}.settings.json`),
      };
    });

    it('removes a legacy agent for good: its row, managed record and credentials', async () => {
      vi.mocked(gatewayDeleteAgent).mockResolvedValue(undefined);
      await deleteAgent('agent-1', full);

      expect(gatewayDeleteAgent).toHaveBeenCalledWith({ id: 'srv-1' }, 'sw-1');
      expect(h.deleteRow).toHaveBeenCalledTimes(1);
      expect(forgetManagedAgent).toHaveBeenCalledWith('agent-1');
      expect(await h.state.fs.exists('.claude/switch-subagents/cc-agent.settings.json')).toBe(
        false
      );
    });

    it('still removes the agent here when its Switch identity is already gone', async () => {
      vi.mocked(gatewayDeleteAgent).mockRejectedValue(
        new GatewayError('http', '404 Not Found', 404)
      );
      await deleteAgent('agent-1', full);

      expect(h.deleteRow).toHaveBeenCalledTimes(1);
      expect(await h.state.fs.exists('.claude/switch-subagents/cc-agent.settings.json')).toBe(
        false
      );
    });

    it('does not take a 404 from reaching the workspace for the agent being gone', async () => {
      vi.mocked(withWorkspaceSession).mockRejectedValueOnce(
        new GatewayError('http', '404 Not Found', 404)
      );
      await expect(deleteAgent('agent-1', full)).rejects.toThrow('404');

      expect(gatewayDeleteAgent).not.toHaveBeenCalled();
      expect(autoSessionWatcher.stopForAgent).not.toHaveBeenCalled();
      expect(h.deleteRow).not.toHaveBeenCalled();
      expect(await h.state.fs.exists('.claude/switch-subagents/cc-agent.settings.json')).toBe(true);
    });

    it('surfaces any other refusal and leaves the agent, and its controller, untouched', async () => {
      vi.mocked(gatewayDeleteAgent).mockRejectedValue(
        new GatewayError('http', '500 Internal Server Error', 500)
      );
      await expect(deleteAgent('agent-1', full)).rejects.toThrow('500');

      expect(autoSessionWatcher.stopForAgent).not.toHaveBeenCalled();
      expect(stopSharedAgentSessions).not.toHaveBeenCalled();
      expect(h.discardControllerState).not.toHaveBeenCalled();
      expect(h.deleteRow).not.toHaveBeenCalled();
      expect(await h.state.fs.exists('.claude/switch-subagents/cc-agent.settings.json')).toBe(true);
    });
  });
});
