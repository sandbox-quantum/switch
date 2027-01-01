import { randomUUID } from 'node:crypto';
import { existsSync } from 'node:fs';
import { mkdir, readFile, rename, rm, writeFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import type { RuntimeMode } from '@switch-console/agent-providers';
import {
  discoverBlenderInstalls,
  installBlenderAddon,
  uninstallBlenderAddon,
  type DiscoveredBlenderInstall,
} from './blender-discovery';
import { type AgentMcpBundle, LocalAppBroker } from './broker';
import {
  type ApprovalMode,
  createDefaultLocalAppsPolicy,
  type LocalAppsPolicyConfig,
  LocalAppsPolicyStore,
  type SafetyClassPolicy,
} from './policy';
import type { ConnectedLocalAppInstance, LocalAppKind, SafetyClass } from './protocol';
import {
  discoverUnrealEngines,
  inspectUnrealProject,
  installUnrealPlugin,
  uninstallUnrealPlugin,
} from './unreal-discovery';

const POLICY_FILENAME = 'local-apps-policy.json';
const AGENT_APPS_FILENAME = 'local-apps-agents.json';
const PINS_FILENAME = 'local-apps-pins.json';
const DEFAULT_MANAGED_AGENT_ID = '__default__';

export interface LocalAppPin {
  agentId: string;
  app: LocalAppKind;
  instanceId: string;
}

export interface ManagedMcpSpecs {
  mcpServers: AgentMcpBundle['mcpServers'];
  connectorMcpServers: string[];
}

export interface ManagedMcpDiscoveryFile {
  version: 1;
  generatedAt: string;
  default: ManagedMcpSpecs;
  agents: Record<string, ManagedMcpSpecs>;
}

export interface LocalAppsLogger {
  info(message: string, meta?: Record<string, unknown>): void;
  warn(message: string, meta?: Record<string, unknown>): void;
}

const noopLogger: LocalAppsLogger = {
  info: () => undefined,
  warn: () => undefined,
};

export interface LocalAppsHostOptions {
  /** Directory for local-broker.json, policy, pins, and agent-app assignments. */
  runtimeDir: string;
  /** Directory for rendered/captured artifacts. Defaults to `<runtimeDir>/local-app-artifacts`. */
  artifactsDir?: string;
  /** Optional path to publish `local-apps-mcp.json` for an external/embedded controller. */
  managedDiscoveryPath?: string | null;
  /** Override directory containing `blender-addon/` and `unreal-plugin/`. */
  pluginsDir?: string;
  /** Optional non-provider approval fallback handler. */
  onApprovalRequired?: Parameters<LocalAppBroker['createAgentMcpServers']>[0]['onApprovalRequired'];
  /** Optional supplier of active turn/requester context for MCP tool calls. */
  getTurnContext?: Parameters<LocalAppBroker['createAgentMcpServers']>[0]['getTurnContext'];
  /** When true, always apply the stricter `remote` policy profile (unattended GPU host). */
  unattended?: boolean;
  /** Allowed project/workspace roots for path-bearing tool arguments. */
  allowedRoots?: string[];
  /** Called whenever connected apps or agent app configs change. */
  onInstancesChanged?: (reason: { agentIds?: readonly string[] }) => Promise<void> | void;
  logger?: LocalAppsLogger;
}

export function defaultBundledPluginsDir(): string {
  const here = dirname(fileURLToPath(import.meta.url));
  const candidates = [join(here, '..', 'plugins'), join(here, 'plugins')];
  for (const dir of candidates) {
    if (existsSync(dir)) return dir;
  }
  return candidates[0];
}

export class LocalAppsHost {
  private readonly runtimeDir: string;
  private readonly artifactsDir: string;
  private readonly managedDiscoveryPath: string | null;
  private readonly pluginsDir: string;
  private readonly onApprovalRequired?: Parameters<
    LocalAppBroker['createAgentMcpServers']
  >[0]['onApprovalRequired'];
  private readonly getTurnContext?: Parameters<
    LocalAppBroker['createAgentMcpServers']
  >[0]['getTurnContext'];
  private readonly unattended: boolean;
  private readonly allowedRoots: string[];
  private readonly logger: LocalAppsLogger;
  private onInstancesChanged:
    | ((reason: { agentIds?: readonly string[] }) => Promise<void> | void)
    | null;

  private broker: LocalAppBroker | null = null;
  private policyStore = new LocalAppsPolicyStore();
  private readonly policyPath: string;
  private readonly agentAppsPath: string;
  private readonly pinsPath: string;
  private agentApps = new Map<string, LocalAppKind[]>();
  private persistedPins: LocalAppPin[] = [];
  private readonly sessionBundles = new Map<string, AgentMcpBundle>();
  private readonly managedBundles = new Map<
    string,
    { bundle: AgentMcpBundle; signature: string }
  >();
  private readonly allManagedBundles = new Set<AgentMcpBundle>();
  private managedRefreshTail: Promise<void> = Promise.resolve();
  private notifyTail: Promise<void> = Promise.resolve();
  private lastConnectedAppsKey = '';

  constructor(options: LocalAppsHostOptions) {
    this.runtimeDir = options.runtimeDir;
    this.artifactsDir = options.artifactsDir ?? join(options.runtimeDir, 'local-app-artifacts');
    this.managedDiscoveryPath = options.managedDiscoveryPath ?? null;
    this.pluginsDir = options.pluginsDir ?? defaultBundledPluginsDir();
    this.onApprovalRequired = options.onApprovalRequired;
    this.getTurnContext = options.getTurnContext;
    this.unattended = options.unattended ?? false;
    this.allowedRoots = options.allowedRoots ? [...options.allowedRoots] : [];
    this.onInstancesChanged = options.onInstancesChanged ?? null;
    this.logger = options.logger ?? noopLogger;
    this.policyPath = join(this.runtimeDir, POLICY_FILENAME);
    this.agentAppsPath = join(this.runtimeDir, AGENT_APPS_FILENAME);
    this.pinsPath = join(this.runtimeDir, PINS_FILENAME);
  }

  setOnInstancesChanged(
    handler: ((reason: { agentIds?: readonly string[] }) => Promise<void> | void) | null
  ): void {
    this.onInstancesChanged = handler;
  }

  private connectedAppsKey(): string {
    if (!this.broker) return '';
    return Array.from(new Set(this.broker.listInstances().map((i) => i.app)))
      .sort()
      .join(',');
  }

  private scheduleNotify(reason: { agentIds?: readonly string[] }): void {
    if (!this.onInstancesChanged) return;
    const handler = this.onInstancesChanged;
    const next = this.notifyTail.then(async () => {
      try {
        await handler(reason);
      } catch (error) {
        this.logger.warn('Local-apps change listener failed', { error: String(error) });
      }
    });
    this.notifyTail = next.catch(() => undefined);
  }

  async cleanupStaleDiscovery(): Promise<void> {
    if (this.broker) return;
    const removals = [rm(join(this.runtimeDir, 'local-broker.json'), { force: true })];
    if (this.managedDiscoveryPath) {
      removals.push(rm(this.managedDiscoveryPath, { force: true }));
    }
    await Promise.all(removals.map((p) => p.catch(() => undefined)));
  }

  async start(): Promise<void> {
    if (this.broker) return;

    if (this.managedDiscoveryPath) {
      await rm(this.managedDiscoveryPath, { force: true }).catch(() => undefined);
    }
    await this.loadPolicy();
    await this.loadAgentApps();
    await this.loadPins();

    this.broker = new LocalAppBroker({
      runtimeDir: this.runtimeDir,
      artifactsDir: this.artifactsDir,
      policyStore: this.policyStore,
      unattended: this.unattended,
      allowedRoots: this.allowedRoots,
      onSocketError: (err) =>
        this.logger.warn('LocalAppBroker socket error', { error: err.message }),
    });
    this.broker.loadPinnedInstances(this.persistedPins);

    const started = await this.broker.start();
    this.logger.info('LocalAppBroker started', {
      port: started.port,
      discoveryFilePath: started.discoveryFilePath,
    });
    this.lastConnectedAppsKey = this.connectedAppsKey();
    const onInstanceChange = () => {
      this.scheduleManagedRefresh();
      const nextKey = this.connectedAppsKey();
      if (nextKey !== this.lastConnectedAppsKey) {
        this.lastConnectedAppsKey = nextKey;
        this.scheduleNotify({});
      }
    };
    this.broker.on('instance_connected', onInstanceChange);
    this.broker.on('instance_disconnected', onInstanceChange);
    this.scheduleManagedRefresh();
    await this.managedRefreshTail;
    this.scheduleNotify({});
  }

  async stop(): Promise<void> {
    for (const bundle of this.sessionBundles.values()) {
      await bundle.close().catch(() => undefined);
    }
    this.sessionBundles.clear();
    for (const bundle of this.allManagedBundles) {
      await bundle.close().catch(() => undefined);
    }
    this.allManagedBundles.clear();
    this.managedBundles.clear();
    if (this.managedDiscoveryPath) {
      await rm(this.managedDiscoveryPath, { force: true }).catch(() => undefined);
    }
    if (!this.broker) return;
    const broker = this.broker;
    this.broker = null;
    this.lastConnectedAppsKey = '';
    await broker.stop();
    this.scheduleNotify({});
  }

  async configureAgentLocalApps(
    agentId: string,
    entries: readonly { app: LocalAppKind }[]
  ): Promise<void> {
    const apps = Array.from(new Set(entries.map((e) => e.app)));
    if (apps.length === 0) {
      this.agentApps.delete(agentId);
    } else {
      this.agentApps.set(agentId, apps);
    }
    await this.saveAgentApps();
    await this.enqueueManagedRefresh();
    this.scheduleNotify({ agentIds: [agentId] });
  }

  async provisionSessionMcpServers(options: {
    sessionId: string;
    agentId: string;
    workingDir?: string;
    runtimeMode?: RuntimeMode;
    apps?: readonly LocalAppKind[];
  }): Promise<ManagedMcpSpecs> {
    if (!this.broker) {
      return { mcpServers: {}, connectorMcpServers: [] };
    }
    const existing = this.sessionBundles.get(options.sessionId);
    if (existing) {
      this.sessionBundles.delete(options.sessionId);
      await existing.close().catch(() => undefined);
    }
    const configuredApps = this.agentApps.get(options.agentId) ?? [];
    const connectedApps = this.broker.listInstances().map((i) => i.app);
    const targetApps: LocalAppKind[] = options.apps
      ? [...options.apps]
      : Array.from(new Set([...configuredApps, ...connectedApps]));
    if (targetApps.length === 0) {
      return { mcpServers: {}, connectorMcpServers: [] };
    }
    const bundle = await this.broker.createAgentMcpServers({
      agentId: options.agentId,
      apps: targetApps,
      workingDir: options.workingDir,
      runtimeMode: options.runtimeMode,
      livePolicy: true,
      getTurnContext: this.getTurnContext,
      onApprovalRequired: this.onApprovalRequired,
    });
    this.sessionBundles.set(options.sessionId, bundle);
    return {
      mcpServers: bundle.mcpServers,
      connectorMcpServers: bundle.connectorMcpServers,
    };
  }

  async releaseSessionMcpServers(sessionId: string): Promise<void> {
    const bundle = this.sessionBundles.get(sessionId);
    if (!bundle) return;
    this.sessionBundles.delete(sessionId);
    await bundle.close().catch(() => undefined);
  }

  /**
   * Direct in-process lookup for a headless `agent-controller`: returns the
   * managed MCP bundle for `agentId` (falling back to the default bundle).
   */
  async getManagedMcpServers(agentId: string): Promise<ManagedMcpSpecs | undefined> {
    if (!this.broker) return undefined;
    await this.managedRefreshTail;
    const perAgent = this.managedBundles.get(agentId);
    if (perAgent) {
      return {
        mcpServers: perAgent.bundle.mcpServers,
        connectorMcpServers: perAgent.bundle.connectorMcpServers,
      };
    }
    const fallback = this.managedBundles.get(DEFAULT_MANAGED_AGENT_ID);
    if (fallback) {
      return {
        mcpServers: fallback.bundle.mcpServers,
        connectorMcpServers: fallback.bundle.connectorMcpServers,
      };
    }
    return undefined;
  }

  private scheduleManagedRefresh(): void {
    void this.enqueueManagedRefresh().catch((error: unknown) => {
      this.logger.warn('Local-apps MCP discovery refresh failed', { error: String(error) });
    });
  }

  private enqueueManagedRefresh(): Promise<void> {
    const next = this.managedRefreshTail.then(
      () => this.refreshManagedDiscovery(),
      () => this.refreshManagedDiscovery()
    );
    this.managedRefreshTail = next.catch(() => undefined);
    return next;
  }

  private async refreshManagedDiscovery(): Promise<void> {
    if (!this.broker) return;
    const connectedApps = Array.from(new Set(this.broker.listInstances().map((i) => i.app)));
    const policyConfig = this.policyStore.getConfig();
    const policySignature = JSON.stringify(policyConfig);
    const perAgentIds = new Set<string>([
      ...this.agentApps.keys(),
      ...Object.keys(policyConfig.byAgent),
    ]);
    const targets: { key: string; agentId: string; apps: LocalAppKind[] }[] = [
      { key: DEFAULT_MANAGED_AGENT_ID, agentId: '', apps: connectedApps },
      ...Array.from(perAgentIds, (agentId) => ({
        key: agentId,
        agentId,
        apps: Array.from(new Set([...(this.agentApps.get(agentId) ?? []), ...connectedApps])),
      })),
    ];

    const specsFor = async (
      key: string,
      agentId: string,
      apps: readonly LocalAppKind[]
    ): Promise<ManagedMcpSpecs> => {
      const existing = this.managedBundles.get(key);
      if (apps.length === 0) {
        if (existing) {
          this.managedBundles.delete(key);
          this.allManagedBundles.delete(existing.bundle);
          await existing.bundle.close().catch(() => undefined);
        }
        return { mcpServers: {}, connectorMcpServers: [] };
      }
      const signature = `${[...apps].sort().join(',')}|${policySignature}`;
      if (existing && existing.signature === signature) {
        return {
          mcpServers: existing.bundle.mcpServers,
          connectorMcpServers: existing.bundle.connectorMcpServers,
        };
      }
      const bundle = await this.broker!.createAgentMcpServers({
        agentId,
        apps: [...apps],
        neverPreApprove: true,
        livePolicy: true,
        onApprovalRequired: this.onApprovalRequired,
      });
      this.managedBundles.set(key, { bundle, signature });
      this.allManagedBundles.add(bundle);
      if (existing) {
        this.allManagedBundles.delete(existing.bundle);
        await existing.bundle.close().catch(() => undefined);
      }
      return {
        mcpServers: bundle.mcpServers,
        connectorMcpServers: bundle.connectorMcpServers,
      };
    };

    const activeKeys = new Set(targets.map((t) => t.key));
    for (const [key, entry] of Array.from(this.managedBundles.entries())) {
      if (!activeKeys.has(key)) {
        this.managedBundles.delete(key);
        this.allManagedBundles.delete(entry.bundle);
        await entry.bundle.close().catch(() => undefined);
      }
    }

    const agents: Record<string, ManagedMcpSpecs> = {};
    let defaultSpecs: ManagedMcpSpecs = { mcpServers: {}, connectorMcpServers: [] };
    for (const target of targets) {
      const specs = await specsFor(target.key, target.agentId, target.apps);
      if (target.key === DEFAULT_MANAGED_AGENT_ID) {
        defaultSpecs = specs;
      } else {
        agents[target.key] = specs;
      }
    }

    if (!this.managedDiscoveryPath) return;

    const discovery: ManagedMcpDiscoveryFile = {
      version: 1,
      generatedAt: new Date().toISOString(),
      default: defaultSpecs,
      agents,
    };
    const path = this.managedDiscoveryPath;
    await mkdir(dirname(path), { recursive: true, mode: 0o700 });
    const tmpPath = `${path}.${process.pid}.${randomUUID().slice(0, 8)}.tmp`;
    await writeFile(tmpPath, JSON.stringify(discovery, null, 2), { mode: 0o600 });
    await rename(tmpPath, path);
  }

  getBroker(): LocalAppBroker {
    if (!this.broker) {
      throw new Error('LocalAppsHost has not been started.');
    }
    return this.broker;
  }

  isRunning(): boolean {
    return this.broker !== null;
  }

  getStatus(): {
    running: boolean;
    port: number | null;
    discoveryFilePath: string | null;
    instanceCount: number;
  } {
    if (!this.broker) {
      return {
        running: false,
        port: null,
        discoveryFilePath: null,
        instanceCount: 0,
      };
    }
    return this.broker.getStatus();
  }

  listInstances(appKind?: LocalAppKind): ConnectedLocalAppInstance[] {
    if (!this.broker) return [];
    return this.broker.listInstances(appKind);
  }

  setInstanceBusy(instanceId: string, busy: boolean): void {
    this.getBroker().setInstanceBusy(instanceId, busy);
  }

  isInstanceBusy(instanceId: string): boolean {
    return this.broker ? this.broker.isInstanceBusy(instanceId) : false;
  }

  async pinInstance(
    agentId: string,
    appKind: LocalAppKind,
    instanceId: string | null
  ): Promise<void> {
    const broker = this.getBroker();
    broker.pinInstance(agentId, appKind, instanceId);
    this.persistedPins = broker.listPinnedInstances();
    await this.savePins();
  }

  listPins(): LocalAppPin[] {
    if (this.broker) return this.broker.listPinnedInstances();
    return [...this.persistedPins];
  }

  getPolicy(): LocalAppsPolicyConfig {
    return this.policyStore.getConfig();
  }

  async setGlobalMode(
    safetyClass: SafetyClass,
    mode: ApprovalMode
  ): Promise<LocalAppsPolicyConfig> {
    const updated = this.policyStore.setGlobalMode(safetyClass, mode);
    await this.savePolicy();
    await this.enqueueManagedRefresh();
    return updated;
  }

  async setGlobalPolicy(patch: Partial<SafetyClassPolicy>): Promise<LocalAppsPolicyConfig> {
    const updated = this.policyStore.setGlobalPolicy(patch);
    await this.savePolicy();
    await this.enqueueManagedRefresh();
    return updated;
  }

  async setAppOverride(
    appKind: LocalAppKind,
    safetyClass: SafetyClass,
    mode: ApprovalMode | null
  ): Promise<LocalAppsPolicyConfig> {
    const updated = this.policyStore.setAppOverride(appKind, safetyClass, mode);
    await this.savePolicy();
    await this.enqueueManagedRefresh();
    return updated;
  }

  async setAgentOverride(
    agentId: string,
    safetyClass: SafetyClass,
    mode: ApprovalMode | null
  ): Promise<LocalAppsPolicyConfig> {
    const updated = this.policyStore.setAgentOverride(agentId, safetyClass, mode);
    await this.savePolicy();
    await this.enqueueManagedRefresh();
    return updated;
  }

  async discoverBlender(extraPaths?: string[]): Promise<DiscoveredBlenderInstall[]> {
    return discoverBlenderInstalls(extraPaths);
  }

  bundledBlenderAddonDir(): string {
    return join(this.pluginsDir, 'blender-addon', 'switch_blender_bridge');
  }

  bundledUnrealPluginDir(): string {
    return join(this.pluginsDir, 'unreal-plugin', 'SwitchUnrealBridge');
  }

  async installBlenderBridge(options: {
    addonsDir: string;
    executablePath?: string;
    enableInPreferences?: boolean;
  }) {
    return installBlenderAddon({
      sourceAddonDir: this.bundledBlenderAddonDir(),
      addonsDir: options.addonsDir,
      executablePath: options.executablePath,
      enableInPreferences: options.enableInPreferences ?? true,
    });
  }

  async uninstallBlenderBridge(addonsDir: string): Promise<void> {
    await uninstallBlenderAddon(addonsDir);
  }

  async discoverUnrealEngines() {
    return discoverUnrealEngines();
  }

  async inspectUnrealProject(uprojectPath: string) {
    return inspectUnrealProject(uprojectPath);
  }

  async installUnrealBridge(options: { uprojectPath: string; enableInUproject?: boolean }) {
    return installUnrealPlugin({
      sourcePluginDir: this.bundledUnrealPluginDir(),
      uprojectPath: options.uprojectPath,
      enableInUproject: options.enableInUproject ?? true,
    });
  }

  async uninstallUnrealBridge(uprojectPath: string): Promise<void> {
    await uninstallUnrealPlugin(uprojectPath);
  }

  private async loadPolicy(): Promise<void> {
    try {
      const raw = await readFile(this.policyPath, 'utf8');
      const parsed = JSON.parse(raw) as LocalAppsPolicyConfig;
      this.policyStore = new LocalAppsPolicyStore({
        global: { ...createDefaultLocalAppsPolicy().global, ...(parsed.global ?? {}) },
        remote: parsed.remote,
        byApp: parsed.byApp ?? {},
        byAgent: parsed.byAgent ?? {},
      });
    } catch {
      this.policyStore = new LocalAppsPolicyStore();
    }
  }

  private async savePolicy(): Promise<void> {
    await mkdir(dirname(this.policyPath), { recursive: true });
    await writeFile(this.policyPath, JSON.stringify(this.policyStore.getConfig(), null, 2), 'utf8');
  }

  private async loadAgentApps(): Promise<void> {
    try {
      const raw = await readFile(this.agentAppsPath, 'utf8');
      const parsed = JSON.parse(raw) as Record<string, LocalAppKind[]>;
      this.agentApps = new Map(Object.entries(parsed));
    } catch {
      this.agentApps = new Map();
    }
  }

  private async saveAgentApps(): Promise<void> {
    await mkdir(dirname(this.agentAppsPath), { recursive: true });
    const obj = Object.fromEntries(this.agentApps.entries());
    await writeFile(this.agentAppsPath, JSON.stringify(obj, null, 2), 'utf8');
  }

  private async loadPins(): Promise<void> {
    try {
      const raw = await readFile(this.pinsPath, 'utf8');
      const parsed = JSON.parse(raw) as unknown;
      if (!Array.isArray(parsed)) {
        this.persistedPins = [];
        return;
      }
      this.persistedPins = parsed.filter(
        (p): p is LocalAppPin =>
          typeof p === 'object' &&
          p !== null &&
          typeof (p as LocalAppPin).agentId === 'string' &&
          ((p as LocalAppPin).app === 'blender' || (p as LocalAppPin).app === 'unreal') &&
          typeof (p as LocalAppPin).instanceId === 'string'
      );
    } catch {
      this.persistedPins = [];
    }
  }

  private async savePins(): Promise<void> {
    await mkdir(dirname(this.pinsPath), { recursive: true });
    await writeFile(this.pinsPath, JSON.stringify(this.persistedPins, null, 2), 'utf8');
  }
}
