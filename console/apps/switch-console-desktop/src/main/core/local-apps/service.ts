import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { app } from 'electron';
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

function bundledBlenderAddonDir(): string {
  const here = dirname(fileURLToPath(import.meta.url));
  return join(here, 'blender-addon', 'switch_blender_bridge');
}

function bundledUnrealPluginDir(): string {
  const here = dirname(fileURLToPath(import.meta.url));
  return join(here, 'unreal-plugin', 'SwitchUnrealBridge');
}

class LocalAppsService {
  private broker: LocalAppBroker | null = null;
  private policyStore = new LocalAppsPolicyStore();
  private policyPath: string | null = null;
  private readonly sessionBundles = new Map<string, AgentMcpBundle>();

  async start(): Promise<void> {
    if (this.broker) return;

    const userData = app.getPath('userData');
    this.policyPath = join(userData, POLICY_FILENAME);
    await this.loadPolicy();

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
  }

  async stop(): Promise<void> {
    for (const bundle of this.sessionBundles.values()) {
      await bundle.close().catch(() => undefined);
    }
    this.sessionBundles.clear();
    if (!this.broker) return;
    const broker = this.broker;
    this.broker = null;
    await broker.stop();
  }

  /**
   * Provision scoped local MCP servers (auto + guarded) for a local SDK session.
   * Returns empty maps if the broker is not running or no local apps are active.
   */
  async provisionSessionMcpServers(options: {
    sessionId: string;
    agentId: string;
    workingDir?: string;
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
    const targetApps: LocalAppKind[] = options.apps
      ? [...options.apps]
      : Array.from(new Set(this.broker.listInstances().map((i) => i.app)));
    if (targetApps.length === 0) {
      return { mcpServers: {}, connectorMcpServers: [] };
    }
    const bundle = await this.broker.createAgentMcpServers({
      agentId: options.agentId,
      apps: targetApps,
      workingDir: options.workingDir,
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

  async setGlobalMode(safetyClass: SafetyClass, mode: ApprovalMode): Promise<LocalAppsPolicyConfig> {
    const updated = this.policyStore.setGlobalMode(safetyClass, mode);
    await this.savePolicy();
    return updated;
  }

  async setGlobalPolicy(patch: Partial<SafetyClassPolicy>): Promise<LocalAppsPolicyConfig> {
    const updated = this.policyStore.setGlobalPolicy(patch);
    await this.savePolicy();
    return updated;
  }

  async setAppOverride(
    appKind: LocalAppKind,
    safetyClass: SafetyClass,
    mode: ApprovalMode | null
  ): Promise<LocalAppsPolicyConfig> {
    const updated = this.policyStore.setAppOverride(appKind, safetyClass, mode);
    await this.savePolicy();
    return updated;
  }

  async setAgentOverride(
    agentId: string,
    safetyClass: SafetyClass,
    mode: ApprovalMode | null
  ): Promise<LocalAppsPolicyConfig> {
    const updated = this.policyStore.setAgentOverride(agentId, safetyClass, mode);
    await this.savePolicy();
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
}

export const localAppsService = new LocalAppsService();
