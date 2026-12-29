import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { WebSocket } from 'ws';
import {
  BLENDER_BRIDGE_PLUGIN_VERSION,
  LOCAL_BROKER_PROTOCOL_VERSION,
} from '@switch-console/local-apps';

const state = vi.hoisted(() => ({
  userData: '',
  dialogResponses: [] as number[],
  dialogCalls: [] as Electron.MessageBoxOptions[],
}));

vi.mock('electron', () => ({
  app: {
    getPath: (name: string) => {
      if (name === 'userData') return state.userData;
      throw new Error(`Unexpected app.getPath(${name})`);
    },
    getAppPath: () => state.userData,
    isPackaged: false,
  },
  dialog: {
    showMessageBox: vi.fn(async (_winOrOpts: unknown, maybeOpts?: Electron.MessageBoxOptions) => {
      const opts = (maybeOpts ?? _winOrOpts) as Electron.MessageBoxOptions;
      state.dialogCalls.push(opts);
      const response = state.dialogResponses.shift() ?? 1;
      return { response, checkboxChecked: false };
    }),
  },
}));

vi.mock('@main/app/window', () => ({
  getMainWindow: () => null,
}));

vi.mock('@main/lib/logger', () => ({
  log: {
    info: vi.fn(),
    warn: vi.fn(),
    error: vi.fn(),
    debug: vi.fn(),
  },
}));

import { formatApprovalDialogContent, LocalAppsService } from './service';

async function connectMockBlender(
  port: number,
  token: string,
  instanceId: string,
  projectPath: string
): Promise<WebSocket> {
  const ws = new WebSocket(`ws://127.0.0.1:${port}/?token=${token}`);
  await new Promise<void>((resolve, reject) => {
    ws.once('open', () => resolve());
    ws.once('error', (err) => reject(err));
  });
  ws.on('message', (raw) => {
    const msg = JSON.parse(raw.toString('utf8')) as {
      id?: string;
      method?: string;
      params?: { name: string };
    };
    if (msg.method === 'tool.call' && msg.id && msg.params) {
      ws.send(
        JSON.stringify({
          jsonrpc: '2.0',
          id: msg.id,
          result: { ok: true, data: { tool: msg.params.name } },
        })
      );
    }
  });
  ws.send(
    JSON.stringify({
      jsonrpc: '2.0',
      method: 'bridge.register',
      params: {
        instanceId,
        app: 'blender',
        appVersion: '4.3.2',
        pluginVersion: BLENDER_BRIDGE_PLUGIN_VERSION,
        protocolVersion: LOCAL_BROKER_PROTOCOL_VERSION,
        pid: process.pid,
        mode: 'gui',
        projectPath,
        projectName: projectPath.split('/').pop() ?? null,
        capabilities: ['undo_transactions'],
      },
    })
  );
  return ws;
}

describe('LocalAppsService', () => {
  let tempDir: string;
  const services: LocalAppsService[] = [];
  const sockets: WebSocket[] = [];

  beforeEach(async () => {
    tempDir = await mkdtemp(join(tmpdir(), 'switch-local-apps-service-'));
    state.userData = tempDir;
    state.dialogResponses = [];
    state.dialogCalls = [];
  });

  afterEach(async () => {
    for (const s of sockets.splice(0)) s.terminate();
    for (const svc of services.splice(0)) await svc.stop();
    await rm(tempDir, { recursive: true, force: true });
  });

  it('provisions session bundles with livePolicy and closes replaced/released bundles', async () => {
    const svc = new LocalAppsService();
    services.push(svc);
    await svc.start();

    const broker = svc.getBroker();
    const status = broker.getStatus();
    const discovery = JSON.parse(await readFile(status.discoveryFilePath, 'utf8')) as {
      port: number;
      token: string;
    };
    const connected = new Promise<void>((resolve) =>
      broker.once('instance_connected', () => resolve())
    );
    sockets.push(await connectMockBlender(discovery.port, discovery.token, 'b-1', '/proj/a.blend'));
    await connected;

    const first = await svc.provisionSessionMcpServers({
      sessionId: 'watcher-agent-1',
      agentId: 'agent-1',
      workingDir: '/proj',
      runtimeMode: 'approval-required',
      apps: ['blender'],
    });
    const firstUrl = first.mcpServers.switch_blender!.url;
    const firstHeaders = first.mcpServers.switch_blender!.headers!;

    // Flip scene_edit from default auto -> ask AFTER provisioning.
    await svc.setGlobalMode('scene_edit', 'ask');
    state.dialogResponses.push(1); // Deny

    const resp = await fetch(firstUrl, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'application/json, text/event-stream',
        ...firstHeaders,
      },
      body: JSON.stringify({
        jsonrpc: '2.0',
        id: 1,
        method: 'tools/call',
        params: {
          name: 'blender_manage_objects',
          arguments: { action: 'create_primitive', primitive: 'cube' },
        },
      }),
    });
    expect(resp.status).toBe(200);
    const body = (await resp.json()) as {
      result?: { isError?: boolean; structuredContent?: { errorCode?: string } };
    };
    expect(body.result?.isError).toBe(true);
    expect(body.result?.structuredContent?.errorCode).toBe('USER_DENIED');
    // Blocking Electron modal approvals are removed so unattended hosts never deadlock.
    expect(state.dialogCalls).toHaveLength(0);

    // Releasing closes the server so subsequent calls fail.
    await svc.releaseSessionMcpServers('watcher-agent-1');
    await expect(
      fetch(firstUrl, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...firstHeaders },
        body: '{}',
      })
    ).rejects.toThrow();
  });

  it('publishes managed discovery with neverPreApprove and closes replaced bundles', async () => {
    const svc = new LocalAppsService();
    services.push(svc);
    await svc.start();

    const broker = svc.getBroker();
    const discoveryPath = join(tempDir, 'agent-controller', 'local-apps-mcp.json');
    const brokerDisc = JSON.parse(await readFile(broker.getStatus().discoveryFilePath, 'utf8')) as {
      port: number;
      token: string;
    };
    const connected = new Promise<void>((resolve) =>
      broker.once('instance_connected', () => resolve())
    );
    sockets.push(
      await connectMockBlender(brokerDisc.port, brokerDisc.token, 'b-mgr', '/proj/m.blend')
    );
    await connected;

    await svc.configureAgentLocalApps('agent-mgr', [{ app: 'blender' }]);
    const first = JSON.parse(await readFile(discoveryPath, 'utf8')) as {
      agents: Record<
        string,
        { mcpServers: Record<string, { url: string; headers: Record<string, string> }> }
      >;
    };
    const oldGuarded = first.agents['agent-mgr']!.mcpServers.switch_blender_guarded!;

    // Guarded call must prompt even on managed bundle (neverPreApprove: true).
    state.dialogResponses.push(1); // Deny
    const deniedResp = await fetch(oldGuarded.url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'application/json, text/event-stream',
        ...oldGuarded.headers,
      },
      body: JSON.stringify({
        jsonrpc: '2.0',
        id: 1,
        method: 'tools/call',
        params: { name: 'blender_exec_python', arguments: { code: 'result = 42' } },
      }),
    });
    const deniedBody = (await deniedResp.json()) as {
      result?: { isError?: boolean; structuredContent?: { errorCode?: string } };
    };
    expect(deniedBody.result?.isError).toBe(true);
    expect(deniedBody.result?.structuredContent?.errorCode).toBe('USER_DENIED');

    // Policy update replaces and closes the old bundle.
    await svc.setAgentOverride('agent-mgr', 'file_io', 'auto');
    await expect(
      fetch(oldGuarded.url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...oldGuarded.headers },
        body: '{}',
      })
    ).rejects.toThrow();
  });

  it('persists pinned instances across service restarts and notifies watcher refresh hook', async () => {
    const refreshEvents: { agentIds?: readonly string[] }[] = [];
    const svc1 = new LocalAppsService();
    svc1.setOnLocalWatchersNeedRefresh((reason) => {
      refreshEvents.push(reason);
    });
    services.push(svc1);
    await svc1.start();
    await svc1.pinInstance('__default__', 'blender', 'blender-pinned-id');
    await svc1.configureAgentLocalApps('agent-x', [{ app: 'blender' }]);
    await svc1.stop();

    expect(refreshEvents.length).toBeGreaterThanOrEqual(3);
    expect(refreshEvents.some((e) => e.agentIds?.includes('agent-x'))).toBe(true);

    const svc2 = new LocalAppsService();
    services.push(svc2);
    await svc2.start();
    expect(svc2.listPins()).toEqual([
      { agentId: '__default__', app: 'blender', instanceId: 'blender-pinned-id' },
    ]);
  });

  it('formats approval dialog with unescaped code, agent name, and truncation count', () => {
    const longCode = `line1()\nline2()\n${'x'.repeat(250)}`;
    const formatted = formatApprovalDialogContent(
      {
        agentId: 'artist-bot',
        toolName: 'blender_exec_python',
        safetyClass: 'exec_code',
        args: { code: longCode, undoLabel: 'Test step' },
        instance: { app: 'blender', projectName: 'hero.blend', projectPath: '/art/hero.blend' },
      },
      { maxDetailChars: 120 }
    );
    expect(formatted.message).toContain('@artist-bot');
    expect(formatted.detail).toContain('Agent: artist-bot');
    expect(formatted.detail).toContain('line1()\nline2()');
    expect(formatted.truncated).toBe(true);
    expect(formatted.omittedChars).toBeGreaterThan(0);
    expect(formatted.detail).toContain(`${formatted.omittedChars} more characters hidden`);
    expect(formatted.fullDetail).toContain(longCode);
  });
});
