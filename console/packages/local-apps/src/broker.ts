import { randomBytes, randomUUID, timingSafeEqual } from 'node:crypto';
import { EventEmitter } from 'node:events';
import { mkdir, rename, rm, writeFile } from 'node:fs/promises';
import type { IncomingMessage } from 'node:http';
import { dirname, join, resolve } from 'node:path';
import {
  type HttpMcpServer,
  serveMcpOverHttp,
  type ToolResult,
} from '@sandboxaq/switch-agent-runtime/hosted';
import type { HttpMcpServerSpec, RuntimeMode } from '@switch-console/agent-providers';
import { type WebSocket, WebSocketServer } from 'ws';
import { InstanceLeaseManager, type LeaseQueueUpdate } from './lease';
import {
  LocalAppsPolicyStore,
  partitionToolsByPolicy,
  type SafetyClassPolicy,
  validateToolPathArgs,
} from './policy';
import {
  BLENDER_BRIDGE_PLUGIN_VERSION,
  BLENDER_TOOL_SPECS,
  type BridgeRegistration,
  type BridgeStateChanged,
  type BridgeToolCallParams,
  type BridgeToolProgress,
  type BridgeToolResult,
  type ConnectedLocalAppInstance,
  effectiveSafetyClass,
  LOCAL_BROKER_PROTOCOL_VERSION,
  LOCAL_TOOL_CATALOG,
  type LocalAppKind,
  type LocalBrokerDiscoveryFile,
  type LocalToolSpec,
  type SafetyClass,
  UNREAL_BRIDGE_PLUGIN_VERSION,
  UNREAL_TOOL_SPECS,
  validateToolArgs,
} from './protocol';

const DEFAULT_TOOL_TIMEOUT_MS = 30_000;
export const DEFAULT_PIN_AGENT_ID = '__default__';

interface PendingRequest {
  instanceId: string;
  socket: WebSocket;
  toolName: string;
  resolve: (result: BridgeToolResult) => void;
  timer: ReturnType<typeof setTimeout>;
  onProgress?: (progress: BridgeToolProgress) => void;
}

interface LiveConnection {
  socket: WebSocket;
  instance: ConnectedLocalAppInstance;
}

export interface LocalAppBrokerOptions {
  /** Directory where `local-broker.json` is written (typically Console userData). */
  runtimeDir: string;
  /** Directory where viewport screenshots and preview renders are stored. */
  artifactsDir: string;
  /** Policy store controlling which safety classes run in auto-mode vs ask-mode. */
  policyStore?: LocalAppsPolicyStore;
  /** When true, always apply the `remote` safety policy profile (unattended GPU host). */
  unattended?: boolean;
  /** Configured project/workspace roots allowed for path-bearing tool arguments. */
  allowedRoots?: string[];
  /** Optional hook notified when a bridge WebSocket emits an error before closing. */
  onSocketError?: (error: Error) => void;
}

export interface ToolCallContext {
  agentId?: string;
  workingDir?: string;
  /** The person who requested the turn (for undo attribution & remote policy selection). */
  requester?: string;
  /** True when the caller is remote (not the host machine's local owner). */
  remoteCaller?: boolean;
  /** Turn identifier used for per-instance turn leasing and `<workingDir>/.switch-inbox/<turnId>/`. */
  turnId?: string;
  /** Optional callback notified when this turn waits in the per-instance lease queue. */
  onQueueUpdate?: (update: LeaseQueueUpdate) => void;
  /** Optional policy snapshot captured when a session started. */
  policyOverride?: SafetyClassPolicy;
  /** True only when the provider itself is guaranteed to have prompted the user. */
  approved?: boolean;
  /** Optional interactive approval hook for dynamic safety escalations (e.g. delete action). */
  onApprovalRequired?: (req: {
    agentId?: string;
    toolName: string;
    safetyClass: SafetyClass;
    args: Record<string, unknown>;
    instance: ConnectedLocalAppInstance;
  }) => Promise<boolean>;
  onProgress?: (progress: BridgeToolProgress) => void;
}

export interface AgentMcpBundle {
  mcpServers: Record<string, HttpMcpServerSpec>;
  connectorMcpServers: string[];
  close: () => Promise<void>;
}

function tokenEquals(provided: string | null, expected: string): boolean {
  if (!provided) return false;
  const a = Buffer.from(provided, 'utf8');
  const b = Buffer.from(expected, 'utf8');
  if (a.length !== b.length) return false;
  return timingSafeEqual(a, b);
}

function extractRequestToken(req: IncomingMessage): string | null {
  const auth = req.headers.authorization;
  if (typeof auth === 'string' && auth.startsWith('Bearer ')) {
    return auth.slice('Bearer '.length).trim();
  }
  try {
    const parsed = new URL(req.url ?? '/', 'http://127.0.0.1');
    return parsed.searchParams.get('token');
  } catch {
    return null;
  }
}

function isPathInside(candidatePath: string, rootDir: string): boolean {
  const resolvedCandidate = resolve(candidatePath);
  const resolvedRoot = resolve(rootDir);
  if (resolvedCandidate === resolvedRoot) return true;
  const prefix =
    resolvedRoot.endsWith('/') || resolvedRoot.endsWith('\\')
      ? resolvedRoot
      : `${resolvedRoot}${resolvedRoot.includes('\\') ? '\\' : '/'}`;
  return resolvedCandidate.startsWith(prefix);
}

function expectedPluginVersion(app: LocalAppKind): string {
  switch (app) {
    case 'blender':
      return BLENDER_BRIDGE_PLUGIN_VERSION;
    case 'unreal':
      return UNREAL_BRIDGE_PLUGIN_VERSION;
  }
}

function formatBridgeResultForMcp(toolName: string, result: BridgeToolResult): ToolResult {
  if (!result.ok) {
    const code = result.errorCode ?? 'EXECUTION_ERROR';
    const message = result.errorMessage ?? `${toolName} failed.`;
    const parts = [`[${code}] ${message}`];
    if (result.logs?.trim()) {
      parts.push(`\nLogs:\n${result.logs.trim()}`);
    }
    return {
      isError: true,
      content: [{ type: 'text', text: parts.join('\n') }],
      structuredContent: result as unknown as Record<string, unknown>,
    };
  }

  const summary = {
    data: result.data ?? null,
    ...(result.undoLabel ? { undoLabel: result.undoLabel } : {}),
    ...(result.warnings && result.warnings.length > 0 ? { warnings: result.warnings } : {}),
    ...(result.artifacts && result.artifacts.length > 0 ? { artifacts: result.artifacts } : {}),
    ...(result.logs?.trim() ? { logs: result.logs.trim() } : {}),
  };

  return {
    content: [{ type: 'text', text: JSON.stringify(summary, null, 2) }],
    structuredContent: summary,
  };
}

export class LocalAppBroker extends EventEmitter {
  private readonly runtimeDir: string;
  private readonly artifactsDir: string;
  private readonly unattended: boolean;
  private readonly allowedRoots: string[];
  private readonly onSocketError?: (error: Error) => void;
  readonly policyStore: LocalAppsPolicyStore;
  readonly leases = new InstanceLeaseManager();

  private wss: WebSocketServer | null = null;
  private token: string | null = null;
  private port: number | null = null;
  private discoveryFilePath: string;
  private readonly connections = new Map<string, LiveConnection>();
  private readonly socketToInstanceId = new Map<WebSocket, string>();
  private readonly pendingRequests = new Map<string, PendingRequest>();
  private readonly pinnedInstances = new Map<string, string>();
  private readonly busyInstances = new Set<string>();
  private readonly activeMcpServers = new Set<HttpMcpServer>();

  constructor(options: LocalAppBrokerOptions) {
    super();
    this.runtimeDir = options.runtimeDir;
    this.artifactsDir = options.artifactsDir;
    this.unattended = options.unattended ?? false;
    this.allowedRoots = options.allowedRoots ? [...options.allowedRoots] : [];
    this.onSocketError = options.onSocketError;
    this.policyStore = options.policyStore ?? new LocalAppsPolicyStore();
    this.discoveryFilePath = join(this.runtimeDir, 'local-broker.json');
  }

  getDiscoveryFilePath(): string {
    return this.discoveryFilePath;
  }

  getStatus(): {
    running: boolean;
    port: number | null;
    discoveryFilePath: string;
    instanceCount: number;
  } {
    return {
      running: this.wss !== null,
      port: this.port,
      discoveryFilePath: this.discoveryFilePath,
      instanceCount: this.connections.size,
    };
  }

  async start(): Promise<{ port: number; token: string; discoveryFilePath: string }> {
    if (this.wss && this.port !== null && this.token !== null) {
      return { port: this.port, token: this.token, discoveryFilePath: this.discoveryFilePath };
    }

    await mkdir(this.runtimeDir, { recursive: true });
    await mkdir(this.artifactsDir, { recursive: true });

    const token = randomBytes(32).toString('hex');
    const wss = new WebSocketServer({
      host: '127.0.0.1',
      port: 0,
      autoPong: false,
      verifyClient: (info, done) => {
        const provided = extractRequestToken(info.req);
        if (!tokenEquals(provided, token)) {
          done(false, 401, 'Unauthorized');
          return;
        }
        done(true);
      },
    });

    await new Promise<void>((resolveReady, rejectReady) => {
      wss.once('listening', () => resolveReady());
      wss.once('error', (err) => rejectReady(err));
    });

    const address = wss.address();
    if (!address || typeof address === 'string') {
      wss.close();
      throw new Error('LocalAppBroker failed to bind a TCP loopback port.');
    }

    this.wss = wss;
    this.token = token;
    this.port = address.port;

    wss.on('connection', (socket) => this.handleSocket(socket));

    const discovery: LocalBrokerDiscoveryFile = {
      protocolVersion: LOCAL_BROKER_PROTOCOL_VERSION,
      port: address.port,
      token,
      pid: process.pid,
      startedAt: new Date().toISOString(),
    };
    const tmpPath = `${this.discoveryFilePath}.${process.pid}.tmp`;
    await writeFile(tmpPath, JSON.stringify(discovery, null, 2), { mode: 0o600 });
    await rename(tmpPath, this.discoveryFilePath);

    return { port: address.port, token, discoveryFilePath: this.discoveryFilePath };
  }

  async stop(): Promise<void> {
    for (const mcpServer of this.activeMcpServers) {
      await mcpServer.close().catch(() => undefined);
    }
    this.activeMcpServers.clear();

    for (const [reqId, pending] of this.pendingRequests) {
      clearTimeout(pending.timer);
      pending.resolve({
        ok: false,
        errorCode: 'NO_ACTIVE_INSTANCE',
        errorMessage: 'LocalAppBroker stopped while tool call was in flight.',
      });
      this.pendingRequests.delete(reqId);
    }

    for (const { socket } of this.connections.values()) {
      socket.terminate();
    }
    this.connections.clear();
    this.socketToInstanceId.clear();
    this.busyInstances.clear();
    this.leases.dispose();

    if (this.wss) {
      const server = this.wss;
      this.wss = null;
      await new Promise<void>((resolveClose) => server.close(() => resolveClose()));
    }

    this.port = null;
    this.token = null;
    await rm(this.discoveryFilePath, { force: true }).catch(() => undefined);
  }

  listInstances(app?: LocalAppKind): ConnectedLocalAppInstance[] {
    const all = Array.from(this.connections.values(), (c) => ({ ...c.instance }));
    return app ? all.filter((i) => i.app === app) : all;
  }

  /** Toggle workstation Busy / Read-only mode for a GUI instance so remote mutating calls receive EDITOR_BUSY. */
  setInstanceBusy(instanceId: string, busy: boolean): void {
    if (busy) {
      this.busyInstances.add(instanceId);
    } else {
      this.busyInstances.delete(instanceId);
    }
  }

  isInstanceBusy(instanceId: string): boolean {
    return this.busyInstances.has(instanceId);
  }

  pinInstance(agentId: string, app: LocalAppKind, instanceId: string | null): void {
    const key = `${agentId}:${app}`;
    if (instanceId === null) {
      this.pinnedInstances.delete(key);
    } else {
      this.pinnedInstances.set(key, instanceId);
    }
  }

  listPinnedInstances(): { agentId: string; app: LocalAppKind; instanceId: string }[] {
    const out: { agentId: string; app: LocalAppKind; instanceId: string }[] = [];
    for (const [key, instanceId] of this.pinnedInstances.entries()) {
      const idx = key.lastIndexOf(':');
      if (idx <= 0) continue;
      const agentId = key.slice(0, idx);
      const app = key.slice(idx + 1) as LocalAppKind;
      if (app === 'blender' || app === 'unreal') {
        out.push({ agentId, app, instanceId });
      }
    }
    return out;
  }

  loadPinnedInstances(
    pins: readonly { agentId: string; app: LocalAppKind; instanceId: string }[]
  ): void {
    this.pinnedInstances.clear();
    for (const pin of pins) {
      this.pinnedInstances.set(`${pin.agentId}:${pin.app}`, pin.instanceId);
    }
  }

  resolveInstance(
    app: LocalAppKind,
    opts?: { agentId?: string; workingDir?: string }
  ):
    | { ok: true; connection: LiveConnection }
    | { ok: false; errorCode: 'NO_ACTIVE_INSTANCE' | 'PROJECT_MISMATCH'; errorMessage: string } {
    const candidates = Array.from(this.connections.values()).filter((c) => c.instance.app === app);
    if (candidates.length === 0) {
      return {
        ok: false,
        errorCode: 'NO_ACTIVE_INSTANCE',
        errorMessage: `No running ${app} instance is connected to Switch Console. Open ${app} with the Switch bridge plugin enabled.`,
      };
    }

    if (opts?.agentId) {
      const pinnedId = this.pinnedInstances.get(`${opts.agentId}:${app}`);
      if (pinnedId) {
        const pinned = candidates.find((c) => c.instance.instanceId === pinnedId);
        if (pinned) return { ok: true, connection: pinned };
      }
    }

    const defaultPinnedId = this.pinnedInstances.get(`${DEFAULT_PIN_AGENT_ID}:${app}`);
    if (defaultPinnedId) {
      const defaultPinned = candidates.find((c) => c.instance.instanceId === defaultPinnedId);
      if (defaultPinned) return { ok: true, connection: defaultPinned };
    }

    if (opts?.workingDir) {
      const matched = candidates.filter(
        (c) => c.instance.projectPath && isPathInside(c.instance.projectPath, opts.workingDir!)
      );
      if (matched.length === 1) {
        return { ok: true, connection: matched[0]! };
      }
    }

    if (candidates.length === 1) {
      return { ok: true, connection: candidates[0]! };
    }

    const summary = candidates
      .map((c) => `${c.instance.instanceId} (${c.instance.projectPath ?? 'unsaved'})`)
      .join(', ');
    return {
      ok: false,
      errorCode: 'PROJECT_MISMATCH',
      errorMessage: `Multiple ${app} instances are connected (${summary}) and none uniquely matched the agent workspace. Pin an instance in Switch Console.`,
    };
  }

  async callTool(
    toolName: string,
    args: Record<string, unknown>,
    context: ToolCallContext = {}
  ): Promise<BridgeToolResult> {
    const spec = LOCAL_TOOL_CATALOG.get(toolName);
    if (!spec) {
      return {
        ok: false,
        errorCode: 'INVALID_PARAMS',
        errorMessage: `Unknown local app tool: ${toolName}`,
      };
    }

    const validationError = validateToolArgs(spec.inputSchema as Record<string, unknown>, args);
    if (validationError) {
      return {
        ok: false,
        errorCode: 'INVALID_PARAMS',
        errorMessage: validationError,
      };
    }

    const resolved = this.resolveInstance(spec.app, {
      agentId: context.agentId,
      workingDir: context.workingDir,
    });
    if (!resolved.ok) {
      return {
        ok: false,
        errorCode: resolved.errorCode,
        errorMessage: resolved.errorMessage,
      };
    }

    const { connection } = resolved;
    const safetyClass = effectiveSafetyClass(spec, args);
    const isRemote = Boolean(context.remoteCaller || this.unattended);
    const policy =
      context.policyOverride ??
      this.policyStore.resolve(spec.app, context.agentId, {
        remote: isRemote,
        unattended: this.unattended,
      });

    if (policy[safetyClass] === 'deny') {
      return {
        ok: false,
        errorCode: 'USER_DENIED',
        errorMessage: `${toolName} is denied by policy (safety class: ${safetyClass}).`,
      };
    }

    if (
      isRemote &&
      this.busyInstances.has(connection.instance.instanceId) &&
      safetyClass !== 'read'
    ) {
      return {
        ok: false,
        errorCode: 'EDITOR_BUSY',
        errorMessage: `${spec.app} instance "${connection.instance.instanceId}" is marked Busy / Read-only by the workstation owner.`,
      };
    }

    const configuredRoots = this.allowedRoots;
    if (configuredRoots.length > 0 || isRemote) {
      const effectiveRoots = [...configuredRoots];
      if (connection.instance.projectPath) {
        effectiveRoots.push(dirname(connection.instance.projectPath));
      }
      if (context.workingDir) {
        effectiveRoots.push(
          context.turnId
            ? join(context.workingDir, '.switch-inbox', context.turnId)
            : join(context.workingDir, '.switch-inbox')
        );
      }
      const jailCheck = validateToolPathArgs(
        args,
        effectiveRoots,
        context.workingDir ??
          (connection.instance.projectPath ? dirname(connection.instance.projectPath) : undefined)
      );
      if (!jailCheck.ok) {
        return {
          ok: false,
          errorCode: 'INVALID_PARAMS',
          errorMessage: `Path jail rejected "${jailCheck.field}": ${jailCheck.reason}`,
        };
      }
    }

    if (policy[safetyClass] === 'ask' && !context.approved) {
      if (context.onApprovalRequired) {
        const granted = await context.onApprovalRequired({
          agentId: context.agentId,
          toolName,
          safetyClass,
          args,
          instance: { ...connection.instance },
        });
        if (!granted) {
          return {
            ok: false,
            errorCode: 'USER_DENIED',
            errorMessage: `User denied ${toolName} (safety class: ${safetyClass}).`,
          };
        }
      } else {
        return {
          ok: false,
          errorCode: 'USER_DENIED',
          errorMessage: `${toolName} requires approval because safety class "${safetyClass}" is set to Ask.`,
        };
      }
    }

    const requestId = `req-${randomUUID().slice(0, 8)}`;
    const isMutating = safetyClass !== 'read' && safetyClass !== 'visual';
    const leaseHandle = isMutating
      ? await this.leases.acquire(connection.instance.instanceId, {
          turnId: context.turnId ?? requestId,
          holderLabel: context.requester ?? context.agentId ?? 'agent',
          onQueueUpdate: context.onQueueUpdate,
        })
      : null;
    const releaseSingleCallLease = () => {
      if (leaseHandle && !context.turnId) {
        leaseHandle.release();
      }
    };

    const timeoutMs = spec.defaultTimeoutMs ?? DEFAULT_TOOL_TIMEOUT_MS;
    const artifactDir = safetyClass === 'visual' ? join(this.artifactsDir, requestId) : undefined;
    if (artifactDir) {
      await mkdir(artifactDir, { recursive: true });
    }

    const actorLabel = context.agentId
      ? context.requester
        ? ` (@${context.agentId} for @${context.requester})`
        : ` (@${context.agentId})`
      : context.requester
        ? ` (for @${context.requester})`
        : '';
    const undoLabel =
      safetyClass === 'scene_edit' || safetyClass === 'destructive' || safetyClass === 'exec_code'
        ? `Switch${actorLabel}: ${toolName}`
        : undefined;

    const params: BridgeToolCallParams = {
      name: toolName,
      args,
      ...(undoLabel ? { undoLabel } : {}),
      ...(artifactDir ? { artifactDir } : {}),
      ...(context.workingDir ? { workingDir: context.workingDir } : {}),
      timeoutMs,
    };

    return new Promise<BridgeToolResult>((resolveResult) => {
      const finish = (result: BridgeToolResult) => {
        releaseSingleCallLease();
        resolveResult(result);
      };
      const timer = setTimeout(() => {
        this.pendingRequests.delete(requestId);
        finish({
          ok: false,
          errorCode: 'MAIN_THREAD_TIMEOUT',
          errorMessage: `${toolName} timed out after ${timeoutMs}ms waiting for ${spec.app}.`,
        });
      }, timeoutMs);

      this.pendingRequests.set(requestId, {
        instanceId: connection.instance.instanceId,
        socket: connection.socket,
        toolName,
        resolve: finish,
        timer,
        onProgress: context.onProgress,
      });

      const payload = JSON.stringify({
        jsonrpc: '2.0',
        id: requestId,
        method: 'tool.call',
        params,
      });

      connection.socket.send(payload, (err) => {
        if (err) {
          clearTimeout(timer);
          this.pendingRequests.delete(requestId);
          finish({
            ok: false,
            errorCode: 'NO_ACTIVE_INSTANCE',
            errorMessage: `Failed to send ${toolName} to ${spec.app}: ${err.message}`,
          });
        }
      });
    });
  }

  /**
   * Create scoped HTTP MCP servers for one agent session.
   *
   * Tools whose `safety_class` is set to `auto` are served on `<app>` (not in
   * `connectorMcpServers`, so providers auto-approve them). Tools whose
   * `safety_class` is set to `ask` are served on `<app>_guarded` (listed in
   * `connectorMcpServers`, so providers surface their native approval card).
   *
   * Guarded calls are only treated as provider-approved when `runtimeMode` is
   * `approval-required`; in `full-access`, `auto`, or `auto-accept-edits`
   * modes the broker enforces `onApprovalRequired` itself so `Ask` categories
   * can never be bypassed.
   */
  async createAgentMcpServers(options: {
    agentId: string;
    apps: readonly LocalAppKind[];
    workingDir?: string;
    runtimeMode?: RuntimeMode;
    /** When true, guarded tools are never treated as provider-approved (used for shared managed bundles). */
    neverPreApprove?: boolean;
    /** When true, every tool call reads the live policy from policyStore instead of a start-time snapshot. */
    livePolicy?: boolean;
    /** Optional supplier returning active turn/requester context for each MCP tool call. */
    getTurnContext?: () =>
      | { turnId?: string; requester?: string; remoteCaller?: boolean }
      | undefined;
    onApprovalRequired?: ToolCallContext['onApprovalRequired'];
  }): Promise<AgentMcpBundle> {
    const mcpServers: Record<string, HttpMcpServerSpec> = {};
    const connectorMcpServers: string[] = [];
    const createdServers: HttpMcpServer[] = [];
    const providerEnforcesApproval =
      !options.neverPreApprove &&
      (options.runtimeMode ?? 'approval-required') === 'approval-required';

    const spawnToolServer = async (
      serverName: string,
      tools: readonly LocalToolSpec[],
      guarded: boolean,
      policySnapshot: SafetyClassPolicy
    ): Promise<void> => {
      if (tools.length === 0) return;
      const bearer = randomBytes(32).toString('hex');
      const allowedNames = new Set(tools.map((t) => t.name));

      const server = await serveMcpOverHttp(bearer, {
        listTools: async () =>
          tools.map((t) => ({
            name: t.name,
            description: t.description,
            inputSchema: t.inputSchema,
          })),
        callTool: async (name, rawArgs) => {
          if (!allowedNames.has(name)) {
            return {
              isError: true,
              content: [{ type: 'text', text: `Tool ${name} is not exposed on ${serverName}.` }],
            };
          }
          const turnCtx = options.getTurnContext?.();
          const result = await this.callTool(name, rawArgs, {
            agentId: options.agentId,
            workingDir: options.workingDir,
            ...(turnCtx?.turnId ? { turnId: turnCtx.turnId } : {}),
            ...(turnCtx?.requester ? { requester: turnCtx.requester } : {}),
            ...(turnCtx?.remoteCaller !== undefined ? { remoteCaller: turnCtx.remoteCaller } : {}),
            ...(options.livePolicy ? {} : { policyOverride: policySnapshot }),
            approved: guarded && providerEnforcesApproval,
            onApprovalRequired: options.onApprovalRequired,
          });
          return formatBridgeResultForMcp(name, result);
        },
      });

      createdServers.push(server);
      this.activeMcpServers.add(server);
      mcpServers[serverName] = {
        transport: 'http',
        url: server.url,
        headers: { Authorization: `Bearer ${bearer}` },
      };
      if (guarded) {
        connectorMcpServers.push(serverName);
      }
    };

    for (const app of options.apps) {
      const appTools = app === 'blender' ? BLENDER_TOOL_SPECS : UNREAL_TOOL_SPECS;
      const policySnapshot = this.policyStore.resolve(app, options.agentId, {
        unattended: this.unattended,
      });
      const { autoTools, guardedTools } = partitionToolsByPolicy(appTools, policySnapshot);

      await spawnToolServer(`switch_${app}`, autoTools, false, policySnapshot);
      await spawnToolServer(`switch_${app}_guarded`, guardedTools, true, policySnapshot);
    }

    return {
      mcpServers,
      connectorMcpServers,
      close: async () => {
        for (const s of createdServers) {
          this.activeMcpServers.delete(s);
          await s.close().catch(() => undefined);
        }
      },
    };
  }

  private handleSocket(socket: WebSocket): void {
    socket.on('error', (error) => {
      this.onSocketError?.(error);
      socket.terminate();
    });

    socket.on('message', (raw) => {
      let msg: Record<string, unknown>;
      try {
        msg = JSON.parse(raw.toString('utf8')) as Record<string, unknown>;
      } catch {
        return;
      }

      if (typeof msg.method === 'string') {
        this.handleNotification(socket, msg.method, (msg.params ?? {}) as Record<string, unknown>);
        return;
      }

      if (typeof msg.id === 'string' && this.pendingRequests.has(msg.id)) {
        this.handleResponse(socket, msg.id, msg);
      }
    });

    socket.on('close', () => {
      const instanceId = this.socketToInstanceId.get(socket);
      this.socketToInstanceId.delete(socket);

      if (instanceId) {
        const existing = this.connections.get(instanceId);
        if (existing && existing.socket === socket) {
          this.connections.delete(instanceId);
          this.busyInstances.delete(instanceId);
          this.leases.releaseAllForInstance(instanceId);
          this.emit('instance_disconnected', existing.instance);
        }
      }

      for (const [reqId, pending] of this.pendingRequests) {
        if (pending.socket === socket) {
          clearTimeout(pending.timer);
          this.pendingRequests.delete(reqId);
          pending.resolve({
            ok: false,
            errorCode: 'NO_ACTIVE_INSTANCE',
            errorMessage: `Local app instance ${pending.instanceId} disconnected during ${pending.toolName}.`,
          });
        }
      }
    });
  }

  private handleNotification(
    socket: WebSocket,
    method: string,
    params: Record<string, unknown>
  ): void {
    if (method === 'bridge.register') {
      const reg = params as unknown as BridgeRegistration;
      if (!reg.instanceId || !reg.app) return;

      const instance: ConnectedLocalAppInstance = {
        ...reg,
        connectedAt: new Date().toISOString(),
        busy: false,
        dirty: false,
        pluginOutdated:
          reg.protocolVersion !== LOCAL_BROKER_PROTOCOL_VERSION ||
          reg.pluginVersion !== expectedPluginVersion(reg.app),
      };

      this.connections.set(reg.instanceId, { socket, instance });
      this.socketToInstanceId.set(socket, reg.instanceId);
      this.emit('instance_connected', { ...instance });
      return;
    }

    if (method === 'bridge.state_changed') {
      const update = params as unknown as BridgeStateChanged;
      const live = this.connections.get(update.instanceId);
      if (!live) return;

      if (update.projectPath !== undefined) live.instance.projectPath = update.projectPath;
      if (update.projectName !== undefined) live.instance.projectName = update.projectName;
      if (typeof update.busy === 'boolean') live.instance.busy = update.busy;
      if (typeof update.dirty === 'boolean') live.instance.dirty = update.dirty;
      this.emit('instance_updated', { ...live.instance });
      return;
    }

    if (method === 'tool.progress') {
      const progress = params as unknown as BridgeToolProgress;
      const pending = this.pendingRequests.get(progress.requestId);
      if (pending?.onProgress) {
        pending.onProgress(progress);
      }
    }
  }

  private handleResponse(socket: WebSocket, requestId: string, msg: Record<string, unknown>): void {
    const pending = this.pendingRequests.get(requestId);
    if (!pending || pending.socket !== socket) return;

    clearTimeout(pending.timer);
    this.pendingRequests.delete(requestId);

    if (msg.error && typeof msg.error === 'object') {
      const errObj = msg.error as { message?: string };
      pending.resolve({
        ok: false,
        errorCode: 'EXECUTION_ERROR',
        errorMessage: errObj.message ?? 'Bridge returned JSON-RPC error.',
      });
      return;
    }

    const result = msg.result as BridgeToolResult | undefined;
    if (!result || typeof result.ok !== 'boolean') {
      pending.resolve({
        ok: false,
        errorCode: 'EXECUTION_ERROR',
        errorMessage: 'Bridge returned malformed tool result.',
      });
      return;
    }

    pending.resolve(result);
  }
}

export function resolveArtifactParentDir(userDataDir: string): string {
  return join(dirname(join(userDataDir, 'local-broker.json')), 'local-app-artifacts');
}
