import { spawn } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { createConnection } from 'node:net';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { afterEach, describe, expect, it } from 'vitest';
import { WebSocket } from 'ws';
import { DEFAULT_PIN_AGENT_ID, LocalAppBroker } from './broker';
import {
  BLENDER_BRIDGE_PLUGIN_VERSION,
  effectiveSafetyClass,
  LOCAL_BROKER_PROTOCOL_VERSION,
  LOCAL_TOOL_CATALOG,
  type LocalBrokerDiscoveryFile,
  validateToolArgs,
} from './protocol';

function waitForEvent<T>(emitter: LocalAppBroker, event: string, timeoutMs = 5_000): Promise<T> {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error(`Timed out waiting for ${event}`)), timeoutMs);
    emitter.once(event, (payload: T) => {
      clearTimeout(timer);
      resolve(payload);
    });
  });
}

async function connectMockBlender(
  port: number,
  token: string,
  instanceId: string,
  projectPath: string,
  onToolCall?: (name: string, args: Record<string, unknown>) => Record<string, unknown>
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
      params?: { name: string; args: Record<string, unknown> };
    };
    if (msg.method === 'tool.call' && msg.id && msg.params) {
      const result = onToolCall
        ? onToolCall(msg.params.name, msg.params.args)
        : { ok: true, data: { echo: msg.params.name, args: msg.params.args } };
      ws.send(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result }));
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
        capabilities: ['viewport_capture', 'undo_transactions'],
      },
    })
  );

  return ws;
}

describe('LocalAppBroker', () => {
  const tempDirs: string[] = [];
  const brokers: LocalAppBroker[] = [];
  const sockets: WebSocket[] = [];

  afterEach(async () => {
    for (const s of sockets.splice(0)) s.terminate();
    for (const b of brokers.splice(0)) await b.stop();
    for (const d of tempDirs.splice(0)) await rm(d, { recursive: true, force: true });
  });

  async function makeBroker(): Promise<{
    broker: LocalAppBroker;
    port: number;
    token: string;
    discoveryFilePath: string;
  }> {
    const root = await mkdtemp(join(tmpdir(), 'switch-local-broker-'));
    tempDirs.push(root);
    const broker = new LocalAppBroker({
      runtimeDir: root,
      artifactsDir: join(root, 'artifacts'),
    });
    brokers.push(broker);
    const started = await broker.start();
    return { broker, ...started };
  }

  it('writes local-broker.json and rejects unauthorized WebSocket clients', async () => {
    const { port, discoveryFilePath } = await makeBroker();
    const disk = JSON.parse(await readFile(discoveryFilePath, 'utf8')) as LocalBrokerDiscoveryFile;
    expect(disk.port).toBe(port);
    expect(disk.protocolVersion).toBe(LOCAL_BROKER_PROTOCOL_VERSION);

    const rejected = await new Promise<boolean>((resolve) => {
      const ws = new WebSocket(`ws://127.0.0.1:${port}/?token=wrong-token`);
      ws.once('unexpected-response', (_req, res) => {
        resolve(res.statusCode === 401);
      });
      ws.once('open', () => {
        ws.close();
        resolve(false);
      });
    });
    expect(rejected).toBe(true);
  });

  it('routes tool calls across multiple instances by project path and explicit pin', async () => {
    const { broker, port, token } = await makeBroker();

    const p1 = waitForEvent(broker, 'instance_connected');
    sockets.push(
      await connectMockBlender(port, token, 'blender-a', '/game/art/sword.blend', () => ({
        ok: true,
        data: { from: 'blender-a' },
      }))
    );
    await p1;

    const p2 = waitForEvent(broker, 'instance_connected');
    sockets.push(
      await connectMockBlender(port, token, 'blender-b', '/other/art/chair.blend', () => ({
        ok: true,
        data: { from: 'blender-b' },
      }))
    );
    await p2;

    expect(broker.listInstances('blender')).toHaveLength(2);

    // Project-path routing hits blender-a
    const resA = await broker.callTool('blender_get_state', {}, { workingDir: '/game/art' });
    expect(resA.ok).toBe(true);
    expect(resA.data).toEqual({ from: 'blender-a' });

    // Ambiguous workspace without pin returns PROJECT_MISMATCH
    const ambiguous = await broker.callTool('blender_get_state', {}, { workingDir: '/unrelated' });
    expect(ambiguous.ok).toBe(false);
    expect(ambiguous.errorCode).toBe('PROJECT_MISMATCH');

    // Pinning blender-b overrides ambiguity
    broker.pinInstance('artist', 'blender', 'blender-b');
    const pinned = await broker.callTool(
      'blender_get_state',
      {},
      { agentId: 'artist', workingDir: '/unrelated' }
    );
    expect(pinned.ok).toBe(true);
    expect(pinned.data).toEqual({ from: 'blender-b' });
  });

  it('enforces modifiable safety_class policy including dynamic destructive escalation', async () => {
    const { broker, port, token } = await makeBroker();

    const ready = waitForEvent(broker, 'instance_connected');
    sockets.push(await connectMockBlender(port, token, 'blender-1', '/game/art/hero.blend'));
    await ready;

    // scene_edit is Auto by default
    const transformRes = await broker.callTool('blender_manage_objects', {
      action: 'transform',
      targets: ['Cube'],
      location: [1, 2, 3],
    });
    expect(transformRes.ok).toBe(true);

    // Same tool with action === 'delete' escalates to destructive (Ask by default)
    const denied = await broker.callTool('blender_manage_objects', {
      action: 'delete',
      targets: ['Cube'],
    });
    expect(denied.ok).toBe(false);
    expect(denied.errorCode).toBe('USER_DENIED');

    // User flips destructive to Auto -> now succeeds without prompt
    broker.policyStore.setGlobalMode('destructive', 'auto');
    const allowed = await broker.callTool('blender_manage_objects', {
      action: 'delete',
      targets: ['Cube'],
    });
    expect(allowed.ok).toBe(true);
  });

  it('exposes split auto and guarded HTTP MCP servers for an agent session', async () => {
    const { broker, port, token } = await makeBroker();
    const ready = waitForEvent(broker, 'instance_connected');
    sockets.push(await connectMockBlender(port, token, 'blender-mcp', '/game/art/crate.blend'));
    await ready;

    const bundle = await broker.createAgentMcpServers({
      agentId: 'blender-artist',
      apps: ['blender'],
      workingDir: '/game/art',
    });

    try {
      expect(Object.keys(bundle.mcpServers).sort()).toEqual([
        'switch_blender',
        'switch_blender_guarded',
      ]);
      expect(bundle.connectorMcpServers).toEqual(['switch_blender_guarded']);

      // Call the auto MCP server directly via JSON-RPC over HTTP
      const autoSpec = bundle.mcpServers.switch_blender!;
      const resp = await fetch(autoSpec.url, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Accept: 'application/json, text/event-stream',
          ...(autoSpec.headers ?? {}),
        },
        body: JSON.stringify({
          jsonrpc: '2.0',
          id: 1,
          method: 'tools/call',
          params: { name: 'blender_get_state', arguments: {} },
        }),
      });
      expect(resp.status).toBe(200);
      const body = (await resp.json()) as {
        result?: { isError?: boolean; structuredContent?: { data?: unknown } };
      };
      expect(body.result?.isError).toBeFalsy();
      expect(body.result?.structuredContent?.data).toEqual({ echo: 'blender_get_state', args: {} });
    } finally {
      await bundle.close();
    }
  });

  it('interoperates end-to-end with the pure-stdlib Python ws_client.py', async () => {
    const { broker, discoveryFilePath } = await makeBroker();
    const here = dirname(fileURLToPath(import.meta.url));
    const wsClientDir = join(here, '..', 'plugins', 'blender-addon', 'switch_blender_bridge');

    const pyScript = `
import os, sys, time
sys.path.insert(0, ${JSON.stringify(wsClientDir)})
from pathlib import Path
from ws_client import BrokerConnectionWorker

def reg():
    return {
        "instanceId": "blender-py-e2e",
        "app": "blender",
        "appVersion": "4.3.2",
        "pluginVersion": "${BLENDER_BRIDGE_PLUGIN_VERSION}",
        "protocolVersion": ${LOCAL_BROKER_PROTOCOL_VERSION},
        "pid": os.getpid(),
        "mode": "headless",
        "projectPath": "/game/art/py_test.blend",
        "projectName": "py_test.blend",
        "capabilities": ["undo_transactions"],
    }

worker = None
def on_call(req_id, params):
    worker.send_tool_result(req_id, {
        "ok": True,
        "data": {"handledByPython": True, "tool": params.get("name")},
    })

worker = BrokerConnectionWorker(
    build_registration=reg,
    on_tool_call=on_call,
    discovery_path=Path(${JSON.stringify(discoveryFilePath)}),
)
worker.start()
time.sleep(10)
`;

    const registered = waitForEvent(broker, 'instance_connected', 5_000);
    const child = spawn('python3', ['-c', pyScript], { stdio: 'pipe' });

    try {
      await registered;
      const result = await broker.callTool('blender_get_state', {});
      expect(result.ok).toBe(true);
      expect(result.data).toEqual({ handledByPython: true, tool: 'blender_get_state' });
    } finally {
      child.kill('SIGTERM');
    }
  });

  it('registers Unreal instances and exposes split switch_unreal MCP servers', async () => {
    const { broker, port, token } = await makeBroker();
    const ready = waitForEvent(broker, 'instance_connected');

    const ws = new WebSocket(`ws://127.0.0.1:${port}/?token=${token}`);
    sockets.push(ws);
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
            result: { ok: true, data: { engine: '5.5', tool: msg.params.name } },
          })
        );
      }
    });
    ws.send(
      JSON.stringify({
        jsonrpc: '2.0',
        method: 'bridge.register',
        params: {
          instanceId: 'unreal-cpp-1',
          app: 'unreal',
          appVersion: '5.5.1',
          pluginVersion: '0.1.0',
          protocolVersion: LOCAL_BROKER_PROTOCOL_VERSION,
          pid: process.pid,
          mode: 'gui',
          projectPath: '/game/MyGame.uproject',
          projectName: 'MyGame.uproject',
          capabilities: ['viewport_capture', 'undo_transactions', 'python_exec'],
        },
      })
    );
    await ready;

    const bundle = await broker.createAgentMcpServers({
      agentId: 'unreal-tech-art',
      apps: ['unreal'],
      workingDir: '/game',
    });
    try {
      expect(Object.keys(bundle.mcpServers).sort()).toEqual([
        'switch_unreal',
        'switch_unreal_guarded',
      ]);
      expect(bundle.connectorMcpServers).toEqual(['switch_unreal_guarded']);

      const stateRes = await broker.callTool('unreal_get_state', {}, { workingDir: '/game' });
      expect(stateRes.ok).toBe(true);
      expect(stateRes.data).toEqual({ engine: '5.5', tool: 'unreal_get_state' });

      const deniedDelete = await broker.callTool('unreal_manage_actors', {
        action: 'delete',
        targets: ['SM_Crate'],
      });
      expect(deniedDelete.ok).toBe(false);
      expect(deniedDelete.errorCode).toBe('USER_DENIED');
    } finally {
      await bundle.close();
    }
  });

  it('does not bypass approval on guarded MCP server when runtimeMode is full-access', async () => {
    const { broker, port, token } = await makeBroker();
    const ready = waitForEvent(broker, 'instance_connected');
    sockets.push(await connectMockBlender(port, token, 'blender-sec', '/game/art/sec.blend'));
    await ready;

    let promptCount = 0;
    const bundle = await broker.createAgentMcpServers({
      agentId: 'fast-agent',
      apps: ['blender'],
      workingDir: '/game/art',
      runtimeMode: 'full-access',
      onApprovalRequired: async () => {
        promptCount += 1;
        return false;
      },
    });

    try {
      const guardedSpec = bundle.mcpServers.switch_blender_guarded!;
      const resp = await fetch(guardedSpec.url, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Accept: 'application/json, text/event-stream',
          ...(guardedSpec.headers ?? {}),
        },
        body: JSON.stringify({
          jsonrpc: '2.0',
          id: 1,
          method: 'tools/call',
          params: { name: 'blender_exec_python', arguments: { code: 'result = 1' } },
        }),
      });
      expect(resp.status).toBe(200);
      const body = (await resp.json()) as {
        result?: { isError?: boolean; structuredContent?: { errorCode?: string } };
      };
      expect(promptCount).toBe(1);
      expect(body.result?.isError).toBe(true);
      expect(body.result?.structuredContent?.errorCode).toBe('USER_DENIED');
    } finally {
      await bundle.close();
    }
  });

  it('does not fail calls on a reconnected socket when the previous socket closes late', async () => {
    const { broker, port, token } = await makeBroker();

    const firstReady = waitForEvent(broker, 'instance_connected');
    const oldSocket = await connectMockBlender(port, token, 'blender-same-id', '/game/a.blend');
    sockets.push(oldSocket);
    await firstReady;

    const holder: { release: (() => void) | null } = { release: null };
    const secondReady = waitForEvent(broker, 'instance_connected');
    const newSocket = new WebSocket(`ws://127.0.0.1:${port}/?token=${token}`);
    sockets.push(newSocket);
    await new Promise<void>((resolve, reject) => {
      newSocket.once('open', () => resolve());
      newSocket.once('error', (err) => reject(err));
    });
    newSocket.on('message', (raw) => {
      const msg = JSON.parse(raw.toString('utf8')) as { id?: string; method?: string };
      if (msg.method === 'tool.call' && msg.id) {
        const reqId = msg.id;
        holder.release = () => {
          newSocket.send(
            JSON.stringify({ jsonrpc: '2.0', id: reqId, result: { ok: true, data: { ok: 'new' } } })
          );
        };
      }
    });
    newSocket.send(
      JSON.stringify({
        jsonrpc: '2.0',
        method: 'bridge.register',
        params: {
          instanceId: 'blender-same-id',
          app: 'blender',
          appVersion: '4.3.2',
          pluginVersion: BLENDER_BRIDGE_PLUGIN_VERSION,
          protocolVersion: LOCAL_BROKER_PROTOCOL_VERSION,
          pid: process.pid,
          mode: 'gui',
          projectPath: '/game/a.blend',
          projectName: 'a.blend',
          capabilities: [],
        },
      })
    );
    await secondReady;

    const callPromise = broker.callTool('blender_get_state', {});
    // Wait a tick for tool.call to reach newSocket
    await new Promise((r) => setTimeout(r, 20));
    // Closing the old socket must NOT fail the in-flight call on newSocket
    oldSocket.close();
    await new Promise((r) => setTimeout(r, 20));
    holder.release?.();

    const result = await callPromise;
    expect(result.ok).toBe(true);
    expect(result.data).toEqual({ ok: 'new' });
  });

  it('rejects schema-invalid tool args before routing or safety classification', async () => {
    const { broker, port, token } = await makeBroker();
    const ready = waitForEvent(broker, 'instance_connected');
    sockets.push(await connectMockBlender(port, token, 'blender-val', '/game/a.blend'));
    await ready;

    const badEnum = await broker.callTool('unreal_manage_actors', { action: 'Delete' });
    expect(badEnum.ok).toBe(false);
    expect(badEnum.errorCode).toBe('INVALID_PARAMS');

    const badMaxLines = await broker.callTool('unreal_read_logs', { maxLines: -1 });
    expect(badMaxLines.ok).toBe(false);
    expect(badMaxLines.errorCode).toBe('INVALID_PARAMS');

    expect(
      validateToolArgs(
        LOCAL_TOOL_CATALOG.get('blender_manage_objects')!.inputSchema as Record<string, unknown>,
        { action: 'reparent', targets: ['Cube'], parent: null }
      )
    ).toBeNull();
  });

  it('escalates code_plugin Fab installs, set_textures, replaceExisting imports, and cased delete', () => {
    expect(
      effectiveSafetyClass(LOCAL_TOOL_CATALOG.get('unreal_manage_actors')!, { action: 'Delete' })
    ).toBe('destructive');
    expect(
      effectiveSafetyClass(LOCAL_TOOL_CATALOG.get('unreal_install_fab_listing')!, {
        listingId: 'l1',
        assetFormat: 'unreal-engine',
        distributionMethod: 'code_plugin',
      })
    ).toBe('exec_code');
    expect(
      effectiveSafetyClass(LOCAL_TOOL_CATALOG.get('unreal_install_fab_listing')!, {
        listingId: 'l1',
        assetFormat: 'unreal-engine',
        distributionMethod: 'CODE_PLUGIN',
      })
    ).toBe('exec_code');
    expect(
      effectiveSafetyClass(LOCAL_TOOL_CATALOG.get('unreal_install_fab_listing')!, {
        listingId: 'l1',
        assetFormat: 'unreal-engine',
        distributionMethod: 'asset_pack',
      })
    ).toBe('file_io');
    expect(
      effectiveSafetyClass(LOCAL_TOOL_CATALOG.get('blender_manage_materials')!, {
        action: 'set_textures',
        materialName: 'M_Test',
      })
    ).toBe('file_io');
    expect(
      effectiveSafetyClass(LOCAL_TOOL_CATALOG.get('unreal_import_asset')!, {
        sourcePath: '/a.fbx',
        destinationPath: '/Game/Props',
        replaceExisting: true,
      })
    ).toBe('destructive');
    expect(
      effectiveSafetyClass(LOCAL_TOOL_CATALOG.get('unreal_import_asset')!, {
        sourcePath: '/a.fbx',
        destinationPath: '/Game/Props',
      })
    ).toBe('file_io');
  });

  it('enforces livePolicy flips on already-provisioned auto servers and passes agentId', async () => {
    const { broker, port, token } = await makeBroker();
    const ready = waitForEvent(broker, 'instance_connected');
    sockets.push(await connectMockBlender(port, token, 'blender-live', '/game/art/live.blend'));
    await ready;

    const prompts: { agentId?: string; toolName: string; safetyClass: string }[] = [];
    const bundle = await broker.createAgentMcpServers({
      agentId: 'artist-1',
      apps: ['blender'],
      workingDir: '/game/art',
      runtimeMode: 'approval-required',
      livePolicy: true,
      onApprovalRequired: async (req) => {
        prompts.push({
          agentId: req.agentId,
          toolName: req.toolName,
          safetyClass: req.safetyClass,
        });
        return false;
      },
    });

    try {
      broker.policyStore.setGlobalMode('scene_edit', 'ask');
      const autoSpec = bundle.mcpServers.switch_blender!;
      const resp = await fetch(autoSpec.url, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Accept: 'application/json, text/event-stream',
          ...(autoSpec.headers ?? {}),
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
      expect(prompts).toEqual([
        { agentId: 'artist-1', toolName: 'blender_manage_objects', safetyClass: 'scene_edit' },
      ]);
      expect(body.result?.isError).toBe(true);
      expect(body.result?.structuredContent?.errorCode).toBe('USER_DENIED');
    } finally {
      await bundle.close();
    }
  });

  it('handles malformed unmasked WebSocket frames without crashing the broker', async () => {
    const socketErrors: string[] = [];
    const root = await mkdtemp(join(tmpdir(), 'switch-local-broker-err-'));
    tempDirs.push(root);
    const broker = new LocalAppBroker({
      runtimeDir: root,
      artifactsDir: join(root, 'artifacts'),
      onSocketError: (err) => socketErrors.push(err.message),
    });
    brokers.push(broker);
    const { port, token } = await broker.start();

    const ready = waitForEvent(broker, 'instance_connected');
    sockets.push(await connectMockBlender(port, token, 'blender-healthy', '/game/healthy.blend'));
    await ready;

    await new Promise<void>((resolve) => {
      const raw = createConnection({ host: '127.0.0.1', port }, () => {
        raw.write(
          `GET /?token=${token} HTTP/1.1\r\n` +
            `Host: 127.0.0.1:${port}\r\n` +
            'Upgrade: websocket\r\n' +
            'Connection: Upgrade\r\n' +
            `Sec-WebSocket-Key: ${randomBytes(16).toString('base64')}\r\n` +
            'Sec-WebSocket-Version: 13\r\n\r\n'
        );
      });
      let upgraded = false;
      raw.on('data', (chunk) => {
        if (!upgraded && chunk.toString('utf8').includes('101')) {
          upgraded = true;
          // Send an unmasked client text frame (RFC 6455 violation -> WS_ERR_EXPECTED_MASK).
          raw.write(Buffer.from([0x81, 0x02, 0x68, 0x69]));
        }
      });
      raw.on('close', () => resolve());
      raw.on('error', () => resolve());
    });

    expect(socketErrors.length).toBeGreaterThanOrEqual(1);
    const res = await broker.callTool('blender_get_state', {});
    expect(res.ok).toBe(true);
  });

  it('uses default pinned instance when multiple instances match no workingDir', async () => {
    const { broker, port, token } = await makeBroker();
    const r1 = waitForEvent(broker, 'instance_connected');
    sockets.push(
      await connectMockBlender(port, token, 'blender-1', '/game/a.blend', () => ({
        ok: true,
        data: { picked: 'blender-1' },
      }))
    );
    await r1;
    const r2 = waitForEvent(broker, 'instance_connected');
    sockets.push(
      await connectMockBlender(port, token, 'blender-2', '/game/b.blend', () => ({
        ok: true,
        data: { picked: 'blender-2' },
      }))
    );
    await r2;

    const unpinned = await broker.callTool('blender_get_state', {});
    expect(unpinned.ok).toBe(false);
    expect(unpinned.errorCode).toBe('PROJECT_MISMATCH');

    broker.pinInstance(DEFAULT_PIN_AGENT_ID, 'blender', 'blender-2');
    const pinned = await broker.callTool('blender_get_state', {});
    expect(pinned.ok).toBe(true);
    expect(pinned.data).toEqual({ picked: 'blender-2' });
  });
});
