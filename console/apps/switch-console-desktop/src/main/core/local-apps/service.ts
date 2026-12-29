import { existsSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import type { RuntimeMode } from '@switch-console/agent-providers';
import {
  type ApprovalMode,
  defaultBundledPluginsDir,
  type DiscoveredBlenderInstall,
  type LocalAppBroker,
  type LocalAppKind,
  type LocalAppPin,
  type LocalAppsPolicyConfig,
  LocalAppsHost,
  type ManagedMcpSpecs,
  type SafetyClass,
  type SafetyClassPolicy,
} from '@switch-console/local-apps';
import { app, dialog } from 'electron';
import { getMainWindow } from '@main/app/window';
import { log } from '@main/lib/logger';

const MANAGED_MCP_DISCOVERY_DIRNAME = 'agent-controller';
const MANAGED_MCP_DISCOVERY_FILENAME = 'local-apps-mcp.json';
const DEFAULT_APPROVAL_DETAIL_MAX_CHARS = 2_000;

export type { LocalAppPin };

export interface ApprovalDialogContent {
  message: string;
  detail: string;
  fullDetail: string;
  truncated: boolean;
  omittedChars: number;
}

export function formatApprovalDialogContent(
  req: {
    agentId?: string;
    toolName: string;
    safetyClass: SafetyClass;
    args: Record<string, unknown>;
    instance: { app: LocalAppKind; projectName: string | null; projectPath: string | null };
  },
  options?: { maxDetailChars?: number }
): ApprovalDialogContent {
  const maxDetailChars = options?.maxDetailChars ?? DEFAULT_APPROVAL_DETAIL_MAX_CHARS;
  const target = req.instance.projectName ?? req.instance.projectPath ?? req.instance.app;
  const agentLabel = req.agentId ? `@${req.agentId}` : 'an agent';
  const message = `Allow ${agentLabel} to run ${req.toolName} in ${req.instance.app} (${target})?`;

  const lines = [`Agent: ${req.agentId ?? 'unknown'}`, `Safety class: ${req.safetyClass}`];
  const { code, ...restArgs } = req.args;
  if (typeof code === 'string') {
    if (Object.keys(restArgs).length > 0) {
      lines.push('', `Arguments:\n${JSON.stringify(restArgs, null, 2)}`);
    }
    lines.push('', `Code:\n${code}`);
  } else {
    lines.push('', JSON.stringify(req.args, null, 2));
  }

  const fullDetail = lines.join('\n');
  if (fullDetail.length <= maxDetailChars) {
    return {
      message,
      detail: fullDetail,
      fullDetail,
      truncated: false,
      omittedChars: 0,
    };
  }
  const omittedChars = fullDetail.length - maxDetailChars;
  return {
    message,
    detail: `${fullDetail.slice(0, maxDetailChars)}\n… (${omittedChars} more characters hidden)`,
    fullDetail,
    truncated: true,
    omittedChars,
  };
}

function resolveDesktopPluginsDir(): string {
  if (app.isPackaged) {
    return join(process.resourcesPath, 'local-apps');
  }
  const workspacePlugins = join(app.getAppPath(), '..', '..', 'packages', 'local-apps', 'plugins');
  if (existsSync(workspacePlugins)) return workspacePlugins;
  const here = dirname(fileURLToPath(import.meta.url));
  const relative = join(here, '..', '..', '..', '..', '..', 'packages', 'local-apps', 'plugins');
  if (existsSync(relative)) return relative;
  return defaultBundledPluginsDir();
}

async function promptLocalAppApproval(req: {
  agentId?: string;
  toolName: string;
  safetyClass: SafetyClass;
  args: Record<string, unknown>;
  instance: { app: LocalAppKind; projectName: string | null; projectPath: string | null };
}): Promise<boolean> {
  const formatted = formatApprovalDialogContent(req);
  const win = getMainWindow();
  const show = (options: Electron.MessageBoxOptions) =>
    win && !win.isDestroyed()
      ? dialog.showMessageBox(win, options)
      : dialog.showMessageBox(options);

  const first = await show({
    type: 'question',
    buttons: formatted.truncated ? ['Approve', 'Deny', 'Show full details'] : ['Approve', 'Deny'],
    defaultId: 1,
    cancelId: 1,
    title: 'Local App Tool Approval',
    message: formatted.message,
    detail: formatted.detail,
  });

  if (formatted.truncated && first.response === 2) {
    const second = await show({
      type: 'question',
      buttons: ['Approve', 'Deny'],
      defaultId: 1,
      cancelId: 1,
      title: 'Local App Tool Approval (Full Details)',
      message: formatted.message,
      detail: formatted.fullDetail,
    });
    return second.response === 0;
  }

  return first.response === 0;
}

/**
 * Thin Electron desktop adapter around `@switch-console/local-apps`'s
 * `LocalAppsHost`, binding `userData` paths, packaged resource discovery,
 * and feature-flag lifecycle reconciliation.
 */
export class LocalAppsService {
  private host: LocalAppsHost | null = null;
  private onLocalWatchersNeedRefresh:
    | ((reason: { agentIds?: readonly string[] }) => Promise<void> | void)
    | null = null;
  private desiredEnabled = false;
  private lifecycleTail: Promise<void> = Promise.resolve();

  private createHost(): LocalAppsHost {
    const userData = app.getPath('userData');
    return new LocalAppsHost({
      runtimeDir: userData,
      artifactsDir: join(userData, 'local-app-artifacts'),
      managedDiscoveryPath: join(
        userData,
        MANAGED_MCP_DISCOVERY_DIRNAME,
        MANAGED_MCP_DISCOVERY_FILENAME
      ),
      pluginsDir: resolveDesktopPluginsDir(),
      onApprovalRequired: promptLocalAppApproval,
      onInstancesChanged: this.onLocalWatchersNeedRefresh ?? undefined,
      logger: {
        info: (msg, meta) => log.info(msg, meta),
        warn: (msg, meta) => log.warn(msg, meta),
      },
    });
  }

  private ensureHost(): LocalAppsHost {
    if (!this.host) {
      this.host = this.createHost();
    }
    return this.host;
  }

  setOnLocalWatchersNeedRefresh(
    handler: ((reason: { agentIds?: readonly string[] }) => Promise<void> | void) | null
  ): void {
    this.onLocalWatchersNeedRefresh = handler;
    this.host?.setOnInstancesChanged(handler);
  }

  async cleanupStaleDiscovery(): Promise<void> {
    if (this.host?.isRunning()) return;
    await this.createHost().cleanupStaleDiscovery();
  }

  setEnabled(enabled: boolean): Promise<void> {
    this.desiredEnabled = enabled;
    const next = this.lifecycleTail.then(async () => {
      if (this.desiredEnabled && !this.host?.isRunning()) {
        await this.startInternal();
      } else if (!this.desiredEnabled && this.host?.isRunning()) {
        await this.stopInternal();
      }
    });
    this.lifecycleTail = next.catch(() => undefined);
    return next;
  }

  async start(): Promise<void> {
    this.desiredEnabled = true;
    await this.startInternal();
  }

  private async startInternal(): Promise<void> {
    if (this.host?.isRunning()) return;
    this.host = this.createHost();
    await this.host.start();
  }

  async stop(): Promise<void> {
    this.desiredEnabled = false;
    const next = this.lifecycleTail.then(() => this.stopInternal());
    this.lifecycleTail = next.catch(() => undefined);
    await next;
  }

  private async stopInternal(): Promise<void> {
    if (!this.host) return;
    const host = this.host;
    this.host = null;
    await host.stop();
  }

  async configureAgentLocalApps(
    agentId: string,
    entries: readonly { app: LocalAppKind }[]
  ): Promise<void> {
    await this.ensureHost().configureAgentLocalApps(agentId, entries);
  }

  async provisionSessionMcpServers(options: {
    sessionId: string;
    agentId: string;
    workingDir?: string;
    runtimeMode?: RuntimeMode;
    apps?: readonly LocalAppKind[];
  }): Promise<ManagedMcpSpecs> {
    if (!this.host?.isRunning()) {
      return { mcpServers: {}, connectorMcpServers: [] };
    }
    return this.host.provisionSessionMcpServers(options);
  }

  async releaseSessionMcpServers(sessionId: string): Promise<void> {
    await this.host?.releaseSessionMcpServers(sessionId);
  }

  getBroker(): LocalAppBroker {
    if (!this.host?.isRunning()) {
      throw new Error('LocalAppsService has not been started.');
    }
    return this.host.getBroker();
  }

  getStatus() {
    if (!this.host) {
      return {
        running: false,
        port: null,
        discoveryFilePath: null,
        instanceCount: 0,
      };
    }
    return this.host.getStatus();
  }

  listInstances(appKind?: LocalAppKind) {
    return this.host ? this.host.listInstances(appKind) : [];
  }

  async pinInstance(
    agentId: string,
    appKind: LocalAppKind,
    instanceId: string | null
  ): Promise<void> {
    if (!this.host?.isRunning()) {
      throw new Error('LocalAppsService has not been started.');
    }
    await this.host.pinInstance(agentId, appKind, instanceId);
  }

  listPins(): LocalAppPin[] {
    return this.host ? this.host.listPins() : [];
  }

  getPolicy(): LocalAppsPolicyConfig {
    return this.ensureHost().getPolicy();
  }

  async setGlobalMode(
    safetyClass: SafetyClass,
    mode: ApprovalMode
  ): Promise<LocalAppsPolicyConfig> {
    return this.ensureHost().setGlobalMode(safetyClass, mode);
  }

  async setGlobalPolicy(patch: Partial<SafetyClassPolicy>): Promise<LocalAppsPolicyConfig> {
    return this.ensureHost().setGlobalPolicy(patch);
  }

  async setAppOverride(
    appKind: LocalAppKind,
    safetyClass: SafetyClass,
    mode: ApprovalMode | null
  ): Promise<LocalAppsPolicyConfig> {
    return this.ensureHost().setAppOverride(appKind, safetyClass, mode);
  }

  async setAgentOverride(
    agentId: string,
    safetyClass: SafetyClass,
    mode: ApprovalMode | null
  ): Promise<LocalAppsPolicyConfig> {
    return this.ensureHost().setAgentOverride(agentId, safetyClass, mode);
  }

  async discoverBlender(extraPaths?: string[]): Promise<DiscoveredBlenderInstall[]> {
    return this.ensureHost().discoverBlender(extraPaths);
  }

  async installBlenderBridge(options: {
    addonsDir: string;
    executablePath?: string;
    enableInPreferences?: boolean;
  }) {
    return this.ensureHost().installBlenderBridge(options);
  }

  async uninstallBlenderBridge(addonsDir: string): Promise<void> {
    await this.ensureHost().uninstallBlenderBridge(addonsDir);
  }

  async discoverUnrealEngines() {
    return this.ensureHost().discoverUnrealEngines();
  }

  async inspectUnrealProject(uprojectPath: string) {
    return this.ensureHost().inspectUnrealProject(uprojectPath);
  }

  async installUnrealBridge(options: { uprojectPath: string; enableInUproject?: boolean }) {
    return this.ensureHost().installUnrealBridge(options);
  }

  async uninstallUnrealBridge(uprojectPath: string): Promise<void> {
    await this.ensureHost().uninstallUnrealBridge(uprojectPath);
  }
}

export const localAppsService = new LocalAppsService();
