import { randomUUID } from 'node:crypto';
import { existsSync } from 'node:fs';
import { mkdir, readFile, rename, rm, writeFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import type { RuntimeMode } from '@switch-console/agent-providers';
import { app, dialog } from 'electron';
import { getMainWindow } from '@main/app/window';
import { log } from '@main/lib/logger';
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
import type { LocalAppKind, SafetyClass } from './protocol';
import {
  discoverUnrealEngines,
  inspectUnrealProject,
  installUnrealPlugin,
  uninstallUnrealPlugin,
} from './unreal-discovery';

const POLICY_FILENAME = 'local-apps-policy.json';
const AGENT_APPS_FILENAME = 'local-apps-agents.json';
const MANAGED_MCP_DISCOVERY_DIRNAME = 'agent-controller';
const MANAGED_MCP_DISCOVERY_FILENAME = 'local-apps-mcp.json';
const DEFAULT_MANAGED_AGENT_ID = '__default__';

type ManagedMcpSpecs = {
  mcpServers: AgentMcpBundle['mcpServers'];
  connectorMcpServers: string[];
};

/**
 * MCP servers the embedded (managed-agent) controller attaches to sessions
 * it starts on this machine, published for it to read at session start.
 * Managed sessions run in the agent-controller sidecar, not in Console, so
 * the Console-run provisioning in `provisionSessionMcpServers` never reaches
 * them; this file is how the broker's per-agent servers get there instead.
 * The specs carry bearer tokens for loopback-only servers, like
 * `local-broker.json`.
 */
interface ManagedMcpDiscoveryFile {
  version: 1;
  generatedAt: string;
  default: ManagedMcpSpecs;
  agents: Record<string, ManagedMcpSpecs>;
}

function resolveBundledResourceDir(subpath: string): string {
  if (app.isPackaged) {
    return join(process.resourcesPath, 'local-apps', subpath);
  }
  const devPath = join(app.getAppPath(), 'src', 'main', 'core', 'local-apps', subpath);
  if (existsSync(devPath)) return devPath;
  const here = dirname(fileURLToPath(import.meta.url));
  return join(here, subpath);
}

function bundledBlenderAddonDir(): string {
  return resolveBundledResourceDir(join('blender-addon', 'switch_blender_bridge'));
}

function bundledUnrealPluginDir(): string {
  return resolveBundledResourceDir(join('unreal-plugin', 'SwitchUnrealBridge'));
}

async function promptLocalAppApproval(req: {
  toolName: string;
  safetyClass: SafetyClass;
  args: Record<string, unknown>;
  instance: { app: LocalAppKind; projectName: string | null; projectPath: string | null };
}): Promise<boolean> {
  const argsJson = JSON.stringify(req.args, null, 2);
  const detail = argsJson.length > 1000 ? `${argsJson.slice(0, 1000)}…` : argsJson;
  const target = req.instance.projectName ?? req.instance.projectPath ?? req.instance.app;
  const win = getMainWindow();
  const options = {
    type: 'question' as const,
    buttons: ['Approve', 'Deny'],
    defaultId: 1,
    cancelId: 1,
    title: 'Local App Tool Approval',
    message: `Allow ${req.toolName} in ${req.instance.app} (${target})?`,
    detail: `Safety class: ${req.safetyClass}\n\n${detail}`,
  };
  const response =
    win && !win.isDestroyed()
      ? await dialog.showMessageBox(win, options)
      : await dialog.showMessageBox(options);
  return response.response === 0;
}

export class LocalAppsService {
  private broker: LocalAppBroker | null = null;
  private policyStore = new LocalAppsPolicyStore();
  private policyPath: string | null = null;
  private agentAppsPath: string | null = null;
  private agentApps = new Map<string, LocalAppKind[]>();
  private readonly sessionBundles = new Map<string, AgentMcpBundle>();
  private managedDiscoveryPath: string | null = null;
  private readonly managedBundles = new Map<
    string,
    { bundle: AgentMcpBundle; signature: string }
  >();
  private readonly allManagedBundles = new Set<AgentMcpBundle>();
  private managedRefreshTail: Promise<void> = Promise.resolve();
  private desiredEnabled = false;
  private lifecycleTail: Promise<void> = Promise.resolve();

  /**
   * Remove discovery files left behind by a previous run (for example a crash
   * or forced quit) while the broker is not running.
   */
  async cleanupStaleDiscovery(): Promise<void> {
    if (this.broker) return;
    const userData = app.getPath('userData');
    await Promise.all([
      rm(join(userData, 'local-broker.json'), { force: true }).catch(() => undefined),
      rm(join(userData, MANAGED_MCP_DISCOVERY_DIRNAME, MANAGED_MCP_DISCOVERY_FILENAME), {
        force: true,
      }).catch(() => undefined),
    ]);
  }

  /**
   * Reconcile the LocalAppBroker lifecycle with the `local_apps` feature flag,
   * serialized so rapid flag flips cannot race start and stop.
   */
  setEnabled(enabled: boolean): Promise<void> {
    this.desiredEnabled = enabled;
    const next = this.lifecycleTail.then(async () => {
      if (this.desiredEnabled && !this.broker) {
        await this.start();
      } else if (!this.desiredEnabled && this.broker) {
        await this.stopInternal();
      }
    });
    this.lifecycleTail = next.catch(() => undefined);
    return next;
  }

  async start(): Promise<void> {
    if (this.broker) return;

    const userData = app.getPath('userData');
    this.policyPath = join(userData, POLICY_FILENAME);
    this.agentAppsPath = join(userData, AGENT_APPS_FILENAME);
    this.managedDiscoveryPath = join(
      userData,
      MANAGED_MCP_DISCOVERY_DIRNAME,
      MANAGED_MCP_DISCOVERY_FILENAME
    );
    // A discovery file left by a previous run (a crash or a forced quit skips
    // stop()'s removal) still points at that broker's dead ports. Remove it
    // before rebinding so a session the controller launches in the startup
    // window finds no servers instead of unreachable ones; the fresh publish
    // in this start replaces it.
    await rm(this.managedDiscoveryPath, { force: true }).catch(() => undefined);
    await this.loadPolicy();
    await this.loadAgentApps();

    this.broker = new LocalAppBroker({
      runtimeDir: userData,
      artifactsDir: join(userData, 'local-app-artifacts'),
      policyStore: this.policyStore,
    });

    const started = await this.broker.start();
    log.info('LocalAppBroker started', {
      port: started.port,
      discoveryFilePath: started.discoveryFilePath,
    });
    const onInstanceChange = () => this.scheduleManagedRefresh();
    this.broker.on('instance_connected', onInstanceChange);
    this.broker.on('instance_disconnected', onInstanceChange);
    this.scheduleManagedRefresh();
    await this.managedRefreshTail;
  }

  async stop(): Promise<void> {
    this.desiredEnabled = false;
    const next = this.lifecycleTail.then(() => this.stopInternal());
    this.lifecycleTail = next.catch(() => undefined);
    await next;
  }

  private async stopInternal(): Promise<void> {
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
    await broker.stop();
  }

  /**
   * Persist an agent's configured local apps (e.g. from a template's `local_apps:`).
   * Does not silently escalate per-agent `autoApprove` overrides: agents inherit
   * the user's explicit Settings → Local apps policy unless the user opts in.
   */
  async configureAgentLocalApps(
    agentId: string,
    entries: readonly { app: LocalAppKind; autoApprove?: readonly SafetyClass[] }[]
  ): Promise<void> {
    const apps = Array.from(new Set(entries.map((e) => e.app)));
    if (apps.length === 0) {
      this.agentApps.delete(agentId);
    } else {
      this.agentApps.set(agentId, apps);
    }
    await this.saveAgentApps();
    await this.enqueueManagedRefresh();
  }

  /**
   * Provision scoped local MCP servers (auto + guarded) for a local SDK session.
   * Returns empty maps if the broker is not running or no local apps are active.
   */
  async provisionSessionMcpServers(options: {
    sessionId: string;
    agentId: string;
    workingDir?: string;
    runtimeMode?: RuntimeMode;
    apps?: readonly LocalAppKind[];
  }): Promise<{
    mcpServers: AgentMcpBundle['mcpServers'];
    connectorMcpServers: string[];
  }> {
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
      onApprovalRequired: promptLocalAppApproval,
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

  private scheduleManagedRefresh(): void {
    void this.enqueueManagedRefresh().catch((error: unknown) => {
      log.warn('Local-apps MCP discovery refresh failed', { error: String(error) });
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

  /**
   * (Re)publish the broker's MCP servers for managed sessions to the
   * discovery file the embedded controller reads at session start. One
   * bundle per target: the default for every agent, plus one per agent with
   * configured local apps or per-agent policy overrides. Replaced bundles are
   * closed so stale policies and bearer tokens cannot keep serving.
   */
  private async refreshManagedDiscovery(): Promise<void> {
    if (!this.broker || !this.managedDiscoveryPath) return;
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
        onApprovalRequired: promptLocalAppApproval,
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
      throw new Error('LocalAppsService has not been started.');
    }
    return this.broker;
  }

  getStatus() {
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

  listInstances(appKind?: LocalAppKind) {
    if (!this.broker) return [];
    return this.broker.listInstances(appKind);
  }

  pinInstance(agentId: string, appKind: LocalAppKind, instanceId: string | null): void {
    this.getBroker().pinInstance(agentId, appKind, instanceId);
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

  async installBlenderBridge(options: {
    addonsDir: string;
    executablePath?: string;
    enableInPreferences?: boolean;
  }) {
    return installBlenderAddon({
      sourceAddonDir: bundledBlenderAddonDir(),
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
      sourcePluginDir: bundledUnrealPluginDir(),
      uprojectPath: options.uprojectPath,
      enableInUproject: options.enableInUproject ?? true,
    });
  }

  async uninstallUnrealBridge(uprojectPath: string): Promise<void> {
    await uninstallUnrealPlugin(uprojectPath);
  }

  private async loadPolicy(): Promise<void> {
    if (!this.policyPath) return;
    try {
      const raw = await readFile(this.policyPath, 'utf8');
      const parsed = JSON.parse(raw) as LocalAppsPolicyConfig;
      this.policyStore = new LocalAppsPolicyStore({
        global: { ...createDefaultLocalAppsPolicy().global, ...(parsed.global ?? {}) },
        byApp: parsed.byApp ?? {},
        byAgent: parsed.byAgent ?? {},
      });
    } catch {
      this.policyStore = new LocalAppsPolicyStore();
    }
  }

  private async savePolicy(): Promise<void> {
    if (!this.policyPath) return;
    await mkdir(dirname(this.policyPath), { recursive: true });
    await writeFile(this.policyPath, JSON.stringify(this.policyStore.getConfig(), null, 2), 'utf8');
  }

  private async loadAgentApps(): Promise<void> {
    if (!this.agentAppsPath) return;
    try {
      const raw = await readFile(this.agentAppsPath, 'utf8');
      const parsed = JSON.parse(raw) as Record<string, LocalAppKind[]>;
      this.agentApps = new Map(Object.entries(parsed));
    } catch {
      this.agentApps = new Map();
    }
  }

  private async saveAgentApps(): Promise<void> {
    if (!this.agentAppsPath) return;
    await mkdir(dirname(this.agentAppsPath), { recursive: true });
    const obj = Object.fromEntries(this.agentApps.entries());
    await writeFile(this.agentAppsPath, JSON.stringify(obj, null, 2), 'utf8');
  }
}

export const localAppsService = new LocalAppsService();
