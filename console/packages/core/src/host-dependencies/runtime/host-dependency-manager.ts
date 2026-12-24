import { compareVersions, Emitter, err, ok, type Result } from '@switch-console/shared';
import type { IExecutionContext } from '../../exec/execution-context';
import { isTransportFailure } from '../../exec/transport-error';
import { consoleLogger, type Logger } from '../../lib/logger';
import type { InstallMethod, Platform } from '../capability';
import { resolveInstallOptions, pickInstallOption, toPlatform } from './install-options';
import { createInstallMethodDetector, type InstallMethodDetector } from './method-detection';
import {
  resolveAllCommandPaths,
  resolveCommandPath,
  resolveRealpath,
  runVersionProbe,
} from './probe';
import type {
  DependencyCategory,
  DependencyDescriptor,
  DependencyId,
  DependencyInstallResult,
  DependencyProbeOptions,
  DependencyUninstallError,
  DependencyState,
  DependencyStatus,
  DependencyStatusUpdatedEvent,
  DependencyUninstallResult,
  DependencyUpdateError,
  DependencyUpdateResult,
  HostDependency,
  HostDependencySelection,
  InstallCommandError,
  InstallCommandSpec,
  Installation,
  ProbeResult,
  Provenance,
  SelectedSource,
} from './types';
import { resolveActiveInstallation, resolveSelectedSource } from './types';

/**
 * Runs an install or update command (e.g. "brew install claude") through the
 * host's shell. Deliberately not part of IExecutionContext: install commands are run
 * through the user's shell profile (typically in a PTY), with failures
 * classified into InstallCommandError instead of thrown.
 */
export type InstallCommandRunner = (
  command: InstallCommandSpec
) => Promise<Result<void, InstallCommandError>>;

const VERSION_RE = /(\d+\.\d+[\d.]*)/;

/** Methods that are non-PM origins — cannot be used for PM routing. */
const NON_PM_KINDS = new Set(['manual', 'version-manager', 'unknown']);

/**
 * `detected`, or the method of the dependency's own install option that installed the
 * binary at `realpath` (`InstallOption.installedAt`, relative to `homeDir`) when no
 * package manager confirmed it. A provider's own installer knows where it writes; the
 * generic location hints do not.
 *
 * A path ending in a separator is a folder the binary is anywhere under; any other is the
 * binary itself. Both are anchored at the home directory, so a copy with the same name
 * elsewhere, or beside it (`claude.exe.old`), is not taken for the one the option's
 * uninstall removes.
 */
export function ownProvenance(
  detected: Provenance,
  descriptor: Pick<DependencyDescriptor, 'installCommands'>,
  platform: Platform,
  realpath: string,
  homeDir: string | undefined
): Provenance {
  if (detected.confidence === 'confirmed' || !homeDir) return detected;
  const normalise = (path: string) => path.replace(/[\\/]+/g, '/').toLowerCase();
  const where = normalise(realpath);
  const home = normalise(homeDir).replace(/\/$/, '');
  const owns = (path: string) => {
    const at = `${home}/${normalise(path).replace(/^\//, '')}`;
    return at.endsWith('/') ? where.startsWith(at) : where === at;
  };
  const owner = descriptor.installCommands?.[platform]?.find((option) =>
    option.installedAt?.some(owns)
  );
  return owner ? { kind: owner.method, confidence: 'confirmed' } : detected;
}

/** Returns true when a provenance kind is a real InstallMethod that can be PM-routed. */
function isRealInstallMethod(kind: Provenance['kind'] | null | undefined): kind is InstallMethod {
  return !!kind && !NON_PM_KINDS.has(kind);
}

/**
 * Derives whether Switch Console can manage (update/uninstall) an installation given its
 * provenance and the dependency's update/uninstall strategy.
 *
 * - CLI strategy: always manageable (binary self-updates regardless of install source)
 * - package-manager strategy: manageable only when provenance is confirmed (we know the PM)
 * - none / auto / absent: not manageable
 */
function computeManageable(provenance: Provenance, descriptor: DependencyDescriptor): boolean {
  const updates = descriptor.updates;
  const strategyKind = updates?.kind === 'supported' ? updates.update.kind : 'none';
  const uninstallKind = descriptor.uninstall?.kind ?? 'none';

  if (strategyKind === 'cli' || uninstallKind === 'cli') return true;
  if (strategyKind === 'package-manager' || uninstallKind === 'package-manager') {
    return provenance.confidence === 'confirmed';
  }
  return false;
}

function resolveProbeStatus(
  descriptor: DependencyDescriptor,
  resolvedPath: string | null,
  probe: ProbeResult
): DependencyStatus {
  if (descriptor.resolveStatus) {
    return descriptor.resolveStatus(probe);
  }
  if (resolvedPath !== null) return 'available';
  if (probe.exitCode !== null && (probe.stdout || probe.stderr)) return 'available';
  if (probe.timedOut && probe.stdout) return 'available';
  return probe.exitCode === null ? 'missing' : 'error';
}

function extractVersion(probe: ProbeResult): string | null {
  const raw = (probe.stdout || probe.stderr).trim();
  // Scan every line for a version token rather than assuming line one: a remote
  // login shell can prepend an MOTD banner to stdout, whose (version-less) art
  // would otherwise be returned verbatim as the "version".
  for (const line of raw.split('\n')) {
    const m = VERSION_RE.exec(line);
    if (m) return m[1];
  }
  return null;
}

function dependencyStateFromProbeResult(
  descriptor: DependencyDescriptor,
  resolvedPath: string | null,
  probe: ProbeResult | null
): DependencyState {
  let status: DependencyStatus;
  let version: string | null = null;

  if (probe === null) {
    status = resolvedPath !== null ? 'available' : 'missing';
  } else {
    status = resolveProbeStatus(descriptor, resolvedPath, probe);
  }

  if (status === 'available' && probe) {
    version = extractVersion(probe);
  }

  // An installed-but-too-old binary must report as not-ready. Downgrade to
  // `error` while keeping the detected version visible, so the UI shows e.g.
  // "Node.js 12.22.9" with a clear "needs ≥ 18" message rather than a green tick.
  let belowMinError: string | undefined;
  if (
    status === 'available' &&
    descriptor.minVersion &&
    version &&
    compareVersions(version, descriptor.minVersion) < 0
  ) {
    status = 'error';
    belowMinError = `${descriptor.name} ${version} is too old — needs ${descriptor.minVersion} or newer.`;
  }

  return {
    id: descriptor.id,
    category: descriptor.category,
    status,
    version,
    path: resolvedPath,
    checkedAt: Date.now(),
    error:
      status === 'error'
        ? (belowMinError ?? (probe?.stderr?.trim() || 'Unknown error'))
        : undefined,
  };
}

export type HostDependencyManagerOptions = {
  /**
   * Runs install / update command strings.
   * Required when `install()` or `update()` will be called.
   */
  runInstallCommand?: InstallCommandRunner;
  connectionId?: string;
  platform?: Platform;
  /**
   * Reads the user's persisted installation selection for a dependency on this host.
   * Persistence is owned entirely by the application layer; the manager only asks
   * for the current preference when building host-scoped installation state.
   */
  getSelection?: (depId: DependencyId) => Promise<HostDependencySelection | null>;
  logger?: Logger;
  /** All dependency descriptors to manage. Injected by the application layer (e.g. desktop registry). */
  dependencies?: DependencyDescriptor[];
  /** Lookup function for a single descriptor by id. Defaults to searching `dependencies`. */
  getDependencyDescriptor?: (id: string) => DependencyDescriptor | undefined;
  /**
   * Override the install-method detector. Defaults to createInstallMethodDetector(ctx, platform).
   * Inject a stub in tests to avoid live brew/npm queries.
   */
  installMethodDetector?: InstallMethodDetector;
  /**
   * The target machine's home directory, which `InstallOption.installedAt` paths are
   * relative to. Without it, no installation is matched to an install option by where it is.
   */
  homeDir?: string;
};

/**
 * Portable dependency manager for a single host.
 * Responsible only for probing installed versions and running install/update/uninstall
 * commands. It does NOT fetch latest published versions or compute updateAvailable — that
 * is the responsibility of the application layer (e.g. AgentUpdateService in desktop).
 * Desktop composes this with PTY install-runner, KV-backed store, and event bridge.
 */
export class HostDependencyManager {
  private state = new Map<DependencyId, DependencyState>();
  /** Host-scoped installation data, populated for agent-category deps during probe(). */
  private hostState = new Map<DependencyId, HostDependency>();

  private readonly ctx: IExecutionContext;
  private readonly runInstallCommand: InstallCommandRunner;
  private readonly connectionId: string | undefined;
  private readonly getSelection: (depId: DependencyId) => Promise<HostDependencySelection | null>;
  private readonly logger: Logger;
  private readonly _dependencies: DependencyDescriptor[];
  private readonly _getDependencyDescriptor: (id: string) => DependencyDescriptor | undefined;
  private readonly detector: InstallMethodDetector;
  private readonly homeDir: string | undefined;
  /** Platform of the target machine. Defaults to process.platform; SSH callers pass the remote platform. */
  readonly platform: Platform;

  /** Fired after every state update. */
  readonly onStatusUpdated = new Emitter<DependencyStatusUpdatedEvent>();

  /**
   * Fired when a binary's resolved-path cache should be invalidated (after
   * install / update / setSelection). Desktop bridges this to clearResolvedPathCache().
   */
  readonly onExecutableInvalidated = new Emitter<{ id: DependencyId }>();

  constructor(ctx: IExecutionContext, options: HostDependencyManagerOptions = {}) {
    this.ctx = ctx;
    this.connectionId = options.connectionId;
    this.platform = options.platform ?? toPlatform(process.platform);
    this.homeDir = options.homeDir;
    this.getSelection = options.getSelection ?? (() => Promise.resolve(null));
    this.logger = options.logger ?? consoleLogger;
    this._dependencies = options.dependencies ?? [];
    this._getDependencyDescriptor =
      options.getDependencyDescriptor ?? ((id) => this._dependencies.find((d) => d.id === id));
    this.detector =
      options.installMethodDetector ?? createInstallMethodDetector(this.ctx, this.platform);
    this.runInstallCommand =
      options.runInstallCommand ??
      (() =>
        Promise.resolve(
          err({
            type: 'command-failed' as const,
            message: 'No install runner configured',
            output: '',
            exitCode: undefined,
          })
        ));
  }

  /** Kick off background probing for all dependencies. Returns immediately. */
  initialize(): void {
    void this.probeAll();
  }

  getAll(): Map<DependencyId, DependencyState> {
    return new Map(this.state);
  }

  get(id: DependencyId): DependencyState | undefined {
    return this.state.get(id);
  }

  getByCategory(cat: DependencyCategory): DependencyState[] {
    return [...this.state.values()].filter((s) => {
      const desc = this._getDependencyDescriptor(s.id);
      return desc?.category === cat;
    });
  }

  /** Returns the host-scoped installation data for an agent dep, if available. */
  getHostDependency(id: DependencyId): HostDependency | undefined {
    return this.hostState.get(id);
  }

  /**
   * Two-phase probe for a single dependency:
   *   1. Resolve path (fast, ~5ms) — fires onStatusUpdated immediately.
   *   2. Run version probe (slow, up to 10s) — fires a second update on completion.
   *
   * For agent-category deps, also builds a HostDependency with per-installation
   * status (enumerated via which -a + path/cli overrides).
   *
   * Note: emitted state does not carry latestVersion/updateAvailable — those are
   * filled in by the application layer (AgentUpdateService) after receiving this event.
   */
  async probe(id: DependencyId): Promise<DependencyState> {
    const descriptor = this._getDependencyDescriptor(id);
    if (!descriptor) {
      throw new Error(`Unknown dependency id: ${id}`);
    }

    // Phase 1: path resolution
    const resolvedPath = await this.resolveFirstPath(descriptor);
    const pathState = dependencyStateFromProbeResult(descriptor, resolvedPath, null);
    this.updateState(pathState);

    if (pathState.status === 'missing' || descriptor.skipVersionProbe) {
      if (descriptor.category === 'agent') {
        // Fire-and-forget: hostState is populated asynchronously after probe() returns.
        this.buildAndStoreHostDependencySafe(id, descriptor, null, null);
      }
      return pathState;
    }

    // Phase 2: version probe
    const versionArgs = descriptor.versionArgs ?? ['--version'];
    const probeResult = await runVersionProbe(
      descriptor.commands[0] ?? id,
      resolvedPath,
      versionArgs,
      this.ctx,
      undefined,
      this.versionEnv(descriptor)
    );
    const fullState = dependencyStateFromProbeResult(descriptor, resolvedPath, probeResult);
    this.updateState(fullState);

    // Phase 3: build HostDependency for agent deps (async, non-blocking).
    if (descriptor.category === 'agent') {
      this.buildAndStoreHostDependencySafe(id, descriptor, fullState, probeResult);
    }

    return fullState;
  }

  /** Fire-and-forget wrapper: a failure in the async host-state enrichment
   * (including a transport failure) must not become an unhandled rejection. */
  private buildAndStoreHostDependencySafe(
    id: DependencyId,
    descriptor: DependencyDescriptor,
    fullState: DependencyState | null,
    probeResult: ProbeResult | null
  ): void {
    void this.buildAndStoreHostDependency(id, descriptor, fullState, probeResult).catch(
      (buildErr: unknown) => {
        this.logger.warn(`[HostDependencyManager] Failed to build host state for ${id}:`, buildErr);
      }
    );
  }

  /**
   * Enumerate all installed copies of a dependency binary by running `which -a`
   * (or `where` on Windows) for all configured command names.
   *
   * Each discovered path is:
   *   1. realpathd to the canonical path (following symlinks)
   *   2. Deduplicated by realpath
   *   3. Marked isActive = true for the first PATH hit overall
   *   4. Probed for version
   *   5. Classified by the provenance detector
   *   6. Assessed for manageability
   *
   * The primary binary name (`descriptor.commands[0]`) is used for `which -a`;
   * additional command names are tried only if the first produces no results, to
   * handle renamed binaries across versions.
   */
  private async enumerateInstallations(
    descriptor: DependencyDescriptor,
    fullState: DependencyState | null
  ): Promise<Installation[]> {
    const installations: Installation[] = [];
    const seenRealpaths = new Set<string>();

    // Try each command in order; stop once we get PATH hits to avoid mixing
    // different binary names (e.g., claude-code vs claude).
    let allPaths: string[] = [];
    for (const command of descriptor.commands) {
      allPaths = await resolveAllCommandPaths(command, this.ctx, this.platform);
      if (allPaths.length > 0) break;
    }

    const primaryCommand = descriptor.commands[0] ?? descriptor.id;
    const versionArgs = descriptor.versionArgs ?? ['--version'];

    for (let i = 0; i < allPaths.length; i++) {
      const pathEntry = allPaths[i]!;
      const isFirstOverall = i === 0;

      const realpath = await resolveRealpath(pathEntry, this.ctx, this.platform);

      if (seenRealpaths.has(realpath)) continue;
      seenRealpaths.add(realpath);

      const isActive = isFirstOverall;
      const provenance = ownProvenance(
        await this.detector.detect(realpath),
        descriptor,
        this.platform,
        realpath,
        this.homeDir
      );
      const manageable = computeManageable(provenance, descriptor);

      // For the active (first) installation, reuse the already-computed fullState
      // to avoid a redundant version probe.
      let version: string | null = null;
      let status: DependencyStatus = 'available';

      if (isActive && fullState) {
        version = fullState.version;
        status = fullState.status;
      } else if (!descriptor.skipVersionProbe) {
        const probe = await runVersionProbe(
          primaryCommand,
          pathEntry,
          versionArgs,
          this.ctx,
          undefined,
          this.versionEnv(descriptor)
        );
        status = resolveProbeStatus(descriptor, pathEntry, probe);
        if (status === 'available') version = extractVersion(probe);
      }

      installations.push({
        id: realpath,
        realpath,
        pathEntry,
        isActive,
        manageable,
        provenance,
        status,
        version,
        latestVersion: null,
        updateAvailable: false,
      });
    }

    return installations;
  }

  /**
   * Builds and stores a HostDependency for an agent dep.
   *
   * Enumerates all discovered installations via `which -a`, classifies each by
   * provenance, and appends any path/cli override installations from the persisted
   * selection. The `used` source is read from the KV store; missing → auto.
   *
   * latestVersion/updateAvailable are always null/false here; the application
   * layer enriches them after receiving the emitted event.
   */
  private async buildAndStoreHostDependency(
    id: DependencyId,
    descriptor: DependencyDescriptor,
    fullState: DependencyState | null,
    _probeResult: ProbeResult | null
  ): Promise<void> {
    const hostId = this.connectionId ?? 'local';
    const selection = await this.getSelection(id);
    const used: SelectedSource = resolveSelectedSource(selection);

    // Enumerate all discovered installations
    const installations = await this.enumerateInstallations(descriptor, fullState);

    // Path override: probe when explicitly selected or previously saved
    if (selection?.kind === 'path') {
      installations.push(await this.probeOverrideSource(descriptor, 'path', selection.path));
    }

    // CLI override: probe when explicitly selected or previously saved
    if (selection?.kind === 'cli') {
      installations.push(await this.probeOverrideSource(descriptor, 'cli', selection.command));
    }

    // If nothing is on PATH and the descriptor was probed missing, ensure at least
    // one entry so the UI can show "not found".
    if (installations.length === 0 && (fullState === null || fullState.status === 'missing')) {
      // Add a sentinel missing entry so resolveActiveInstallation(auto) returns a
      // missing status instead of undefined (which also maps to 'missing').
      // This is optional but makes event payloads more explicit for the update service.
    }

    const hostDependency: HostDependency = {
      hostId,
      dependencyId: id,
      installations,
      used,
    };

    this.hostState.set(id, hostDependency);
    const currentState = this.state.get(id);
    if (!currentState) return;
    this.onStatusUpdated.emit({
      id,
      state: currentState,
      connectionId: this.connectionId,
      hostDependency,
    });
  }

  /**
   * Probe a single path or cli override value without persisting or emitting any events.
   * Used both internally by buildAndStoreHostDependency and publicly by probeOverride.
   *
   * Override installations use fixed ids ('path'/'cli') to preserve backward compatibility
   * with lookups by sourceKey('path'|'cli').
   */
  private async probeOverrideSource(
    descriptor: DependencyDescriptor,
    kind: 'path' | 'cli',
    value: string
  ): Promise<Installation> {
    const versionArgs = descriptor.versionArgs ?? ['--version'];

    if (kind === 'path') {
      const pathExists = await resolveCommandPath(value, this.ctx, this.platform);
      if (pathExists) {
        const realpath = await resolveRealpath(pathExists, this.ctx, this.platform);
        const pathProbe = await runVersionProbe(
          value,
          value,
          versionArgs,
          this.ctx,
          undefined,
          this.versionEnv(descriptor)
        );
        const status = dependencyStateFromProbeResult(descriptor, pathExists, pathProbe).status;
        return {
          id: 'path',
          realpath,
          pathEntry: value,
          isActive: false,
          manageable: false,
          provenance: { kind: 'unknown', confidence: 'inferred' },
          status,
          version: status === 'available' ? extractVersion(pathProbe) : null,
          latestVersion: null,
          updateAvailable: false,
        };
      }
      return {
        id: 'path',
        realpath: value,
        pathEntry: value,
        isActive: false,
        manageable: false,
        provenance: { kind: 'unknown', confidence: 'inferred' },
        status: 'missing',
        version: null,
        latestVersion: null,
        updateAvailable: false,
      };
    }

    // cli
    const cliPath = await resolveCommandPath(value, this.ctx, this.platform);
    if (cliPath) {
      const realpath = await resolveRealpath(cliPath, this.ctx, this.platform);
      const cliProbe = await runVersionProbe(
        value,
        cliPath,
        versionArgs,
        this.ctx,
        undefined,
        this.versionEnv(descriptor)
      );
      const status = dependencyStateFromProbeResult(descriptor, cliPath, cliProbe).status;
      return {
        id: 'cli',
        realpath,
        pathEntry: value,
        isActive: false,
        manageable: false,
        provenance: { kind: 'unknown', confidence: 'inferred' },
        status,
        version: status === 'available' ? extractVersion(cliProbe) : null,
        latestVersion: null,
        updateAvailable: false,
      };
    }
    return {
      id: 'cli',
      realpath: value,
      pathEntry: value,
      isActive: false,
      manageable: false,
      provenance: { kind: 'unknown', confidence: 'inferred' },
      status: 'missing',
      version: null,
      latestVersion: null,
      updateAvailable: false,
    };
  }

  /**
   * Dry-run probe of a path or cli override value.
   * Does NOT persist any selection, mutate hostState, or emit onStatusUpdated.
   * Returns null when selection is empty.
   */
  async probeOverride(
    id: DependencyId,
    selection: { path?: string; cli?: string }
  ): Promise<Installation | null> {
    const descriptor = this._getDependencyDescriptor(id);
    if (!descriptor) throw new Error(`Unknown dependency id: ${id}`);
    if (selection.path) return this.probeOverrideSource(descriptor, 'path', selection.path);
    if (selection.cli) return this.probeOverrideSource(descriptor, 'cli', selection.cli);
    return null;
  }

  /**
   * Resolves the update/uninstall command based on effective method and descriptor.
   *
   * effectiveMethod semantics:
   *   - InstallMethod: known method → use PM routing
   *   - null:          probed but no method → refuse PM; CLI only
   *   - undefined:     no probe yet → fall back to recommended option
   */
  private versionEnv(
    descriptor: DependencyDescriptor
  ): { vars: Readonly<Record<string, string>>; platform: Platform } | undefined {
    return descriptor.versionEnv
      ? { vars: descriptor.versionEnv, platform: this.platform }
      : undefined;
  }

  private resolveUpdatePlan(
    effectiveMethod: InstallMethod | null | undefined,
    descriptor: DependencyDescriptor,
    operation: 'update' | 'uninstall'
  ):
    | { kind: 'package-manager'; command: string }
    | { kind: 'cli'; command: string; args: string[] }
    | { kind: 'none' } {
    const updates = descriptor.updates;
    const strategyKind = updates?.kind === 'supported' ? updates.update.kind : 'none';

    if (effectiveMethod != null) {
      // Known method: route to the matching PM option
      const opt = pickInstallOption(descriptor, this.platform, effectiveMethod);
      if (opt) {
        if (operation === 'uninstall' && opt.uninstallCommand) {
          return { kind: 'package-manager', command: opt.uninstallCommand };
        }
        if (operation === 'update') {
          const cmd = opt.updateCommand ?? opt.command;
          if (cmd) return { kind: 'package-manager', command: cmd };
        }
      }
    } else if (effectiveMethod === undefined) {
      // No prior probe — fall back to the recommended install option
      const fallback = pickInstallOption(descriptor, this.platform);
      if (fallback) {
        if (operation === 'uninstall' && fallback.uninstallCommand) {
          return { kind: 'package-manager', command: fallback.uninstallCommand };
        }
        if (operation === 'update') {
          const cmd = fallback.updateCommand ?? fallback.command;
          if (cmd) return { kind: 'package-manager', command: cmd };
        }
      }
    }

    // CLI strategy fallback
    if (operation === 'update' && strategyKind === 'cli' && updates?.kind === 'supported') {
      return {
        kind: 'cli',
        command: '',
        args: (updates.update as { kind: 'cli'; args: string[] }).args,
      };
    }
    if (operation === 'uninstall' && descriptor.uninstall?.kind === 'cli') {
      return { kind: 'cli', command: '', args: descriptor.uninstall.args };
    }

    return { kind: 'none' };
  }

  async probeAll(options: DependencyProbeOptions = {}): Promise<void> {
    await this.refreshShellEnvIfRequested(options);
    await this.probeEach(this._dependencies);
  }

  async probeCategory(
    cat: DependencyCategory,
    options: DependencyProbeOptions = {}
  ): Promise<void> {
    await this.refreshShellEnvIfRequested(options);
    await this.probeEach(this._dependencies.filter((d) => d.category === cat));
  }

  /**
   * Probe a set of dependencies, tolerating per-dependency failures but
   * propagating transport failures: a dead connection would mislabel every
   * dependency, so the whole pass fails loud and the caller reports the host
   * unreachable instead of "everything missing".
   */
  private async probeEach(targets: DependencyDescriptor[]): Promise<void> {
    let transportFailure: unknown;
    await Promise.all(
      targets.map((d) =>
        this.probe(d.id).catch((probErr: unknown) => {
          if (isTransportFailure(probErr)) {
            transportFailure = probErr;
            return;
          }
          this.logger.warn(`[HostDependencyManager] Failed to probe ${d.id}:`, probErr);
        })
      )
    );
    if (transportFailure !== undefined) throw transportFailure;
  }

  /**
   * Run the install command for a dependency, then re-probe to update state.
   * When `method` is provided, picks the matching InstallOption for the manager's platform;
   * otherwise picks the recommended/first option.
   * After a successful install, invalidates the detector cache so re-probe picks up
   * the new binary's provenance correctly.
   */
  async install(id: DependencyId, method?: InstallMethod): Promise<DependencyInstallResult> {
    const descriptor = this._getDependencyDescriptor(id);
    if (!descriptor) {
      return err({ type: 'unknown-dependency', id });
    }

    const command = pickInstallOption(descriptor, this.platform, method)?.command;

    if (!command) {
      return err({ type: 'no-install-command', id });
    }

    this.logger.info(`[HostDependencyManager] Installing ${id}: ${command}`);

    await this.ctx.refreshShellEnv?.();

    const installResult = await this.runCommandLogged('install', id, command);
    if (!installResult.success) {
      return err(installResult.error);
    }

    await this.ctx.refreshShellEnv?.();
    this.detector.invalidate();

    const state = await this.probe(id);
    if (state.status !== 'available') {
      return err({ type: 'not-detected-after-install', id });
    }

    this.onExecutableInvalidated.emit({ id });
    return ok(state);
  }

  /**
   * Apply an available update for an agent dependency, then re-probe.
   * Routing is driven by the active installation's provenance: method selection
   * uses PM commands, unknown/manual sources fall back to CLI self-update.
   * When `method` is explicitly passed it overrides the provenance-based routing.
   */
  async update(id: DependencyId, method?: InstallMethod): Promise<DependencyUpdateResult> {
    const descriptor = this._getDependencyDescriptor(id);
    if (!descriptor) {
      return err({ type: 'unknown-dependency', id });
    }

    const updates = descriptor.updates;
    if (!updates || updates.kind !== 'supported') {
      return err({ type: 'no-update-strategy', id });
    }

    if (updates.update.kind === 'auto' || updates.update.kind === 'none') {
      const state = this.state.get(id);
      if (state) return ok(state);
      return err({ type: 'no-update-strategy', id });
    }

    // Determine effective routing method from provenance or explicit override
    let effectiveMethod: InstallMethod | null | undefined;
    let activeVersion = this.state.get(id)?.version ?? null;

    if (method) {
      effectiveMethod = method;
    } else {
      const hostDep = this.hostState.get(id);
      const storedSelection = await this.getSelection(id);
      const selection: SelectedSource = resolveSelectedSource(storedSelection);

      if (hostDep !== undefined) {
        const activeInst = resolveActiveInstallation(hostDep.installations, selection);
        if (activeInst && !activeInst.manageable) {
          return err({ type: 'no-update-strategy', id });
        }
        if (activeInst) activeVersion = activeInst.version;
        const provKind = activeInst?.provenance.kind;
        effectiveMethod = isRealInstallMethod(provKind) ? (provKind as InstallMethod) : null;
      } else {
        effectiveMethod = undefined; // no probe yet — use recommended
      }
    }

    this.logger.info(
      `[HostDependencyManager] Updating ${id} (effectiveMethod: ${String(effectiveMethod ?? 'none')})`
    );

    await this.ctx.refreshShellEnv?.();

    const option = effectiveMethod
      ? pickInstallOption(descriptor, this.platform, effectiveMethod)
      : undefined;
    const migration = option?.lineMigration;
    if (
      option &&
      migration &&
      activeVersion !== null &&
      compareVersions(activeVersion, migration.below) < 0
    ) {
      const migrated = await this.migrateLine(id, option.command, migration, activeVersion);
      if (!migrated.success) return migrated;
    } else {
      const updated = await this.runUpdatePlan(id, descriptor, effectiveMethod);
      if (!updated.success) return updated;
    }

    await this.ctx.refreshShellEnv?.();
    this.detector.invalidate();

    const state = await this.probe(id);
    if (state.status !== 'available') {
      return err({ type: 'not-detected-after-update', id });
    }

    this.onExecutableInvalidated.emit({ id });
    return ok(state);
  }

  /**
   * Replaces `previousVersion`, on an earlier release line, with what `installCommand`
   * installs. The earlier line is removed first, since the two own the same command; if the
   * install then fails, the exact previous version is put back.
   */
  private async migrateLine(
    id: DependencyId,
    installCommand: string,
    migration: {
      below: string;
      removeCommand: string;
      restoreCommand: string;
      precheck?: { command: string; blockedMessage: string };
    },
    previousVersion: string
  ): Promise<Result<void, DependencyUpdateError>> {
    if (migration.precheck) {
      const checked = await this.runInstallCommand(migration.precheck.command);
      if (!checked.success) {
        this.logger.warn(
          `[HostDependencyManager] Not moving ${id} ${previousVersion} to a new release line: ${migration.precheck.command} failed`,
          checked.error
        );
        return err({
          type: 'line-migration-blocked',
          id,
          message: migration.precheck.blockedMessage,
        });
      }
    }
    this.logger.info(
      `[HostDependencyManager] Moving ${id} ${previousVersion} to a new release line: ${migration.removeCommand}; ${installCommand}`
    );
    const removed = await this.runInstallCommand(migration.removeCommand);
    if (!removed.success) {
      await this.ctx.refreshShellEnv?.();
      this.detector.invalidate();
      const state = await this.probe(id);
      if (state.status === 'available' && state.version === previousVersion) {
        this.logger.warn(
          `[HostDependencyManager] Removing ${id} ${previousVersion} failed; it is still installed`,
          removed.error
        );
        return err({ type: 'line-migration-unremoved', id, previousVersion, cause: removed.error });
      }
      this.logger.warn(
        `[HostDependencyManager] Removing ${id} ${previousVersion} failed partway; it now probes as ${state.status} ${String(state.version)}`
      );
      return this.restoreLine(id, installCommand, migration, previousVersion, removed.error);
    }
    this.detector.invalidate();
    const installed = await this.runInstallCommand(installCommand);
    const cause = installed.success
      ? await this.stillOnEarlierLine(id, migration.below)
      : installed.error;
    if (cause === null) return ok();
    this.logger.warn(`[HostDependencyManager] Installing the new line of ${id} failed`, cause);
    return this.restoreLine(id, installCommand, migration, previousVersion, cause);
  }

  /** Puts `previousVersion` back after moving to a new release line failed with `cause`. */
  private async restoreLine(
    id: DependencyId,
    installCommand: string,
    migration: { restoreCommand: string },
    previousVersion: string,
    cause: InstallCommandError
  ): Promise<Result<void, DependencyUpdateError>> {
    const restoreCommand = migration.restoreCommand.replaceAll('{version}', previousVersion);
    this.logger.warn(
      `[HostDependencyManager] Restoring ${id} ${previousVersion}: ${restoreCommand}`
    );
    const restored = await this.runInstallCommand(restoreCommand);
    await this.ctx.refreshShellEnv?.();
    this.detector.invalidate();
    const state = await this.probe(id);
    if (restored.success && state.status === 'available' && state.version === previousVersion)
      return err({ type: 'line-migration-failed', id, restoredVersion: previousVersion, cause });
    const restoreError: InstallCommandError = restored.success
      ? {
          type: 'command-failed',
          message:
            state.status === 'available'
              ? `It finished, but ${state.version ?? 'an unreadable version'} runs instead.`
              : `It finished, but ${this._getDependencyDescriptor(id)?.name ?? id} can’t be found afterwards.`,
          output: '',
        }
      : restored.error;
    this.logger.error(
      `[HostDependencyManager] Restoring ${id} ${previousVersion} failed too; it now probes as ${state.status} ${String(state.version)}`,
      restoreError
    );
    return err({
      type: 'line-migration-unrestored',
      id,
      previousVersion,
      cause,
      restoreError,
      installCommand,
      restoreCommand,
    });
  }

  /**
   * Why an install that reported success did not move `id` to its new line: nothing is found
   * to run, or it still runs a version below `below`, as when the command fetched a release of
   * the earlier line. Null when it moved, including to a version that can't be read.
   */
  private async stillOnEarlierLine(
    id: DependencyId,
    below: string
  ): Promise<InstallCommandError | null> {
    await this.ctx.refreshShellEnv?.();
    this.detector.invalidate();
    const state = await this.probe(id);
    const name = this._getDependencyDescriptor(id)?.name ?? id;
    if (state.status !== 'available') {
      this.logger.warn(
        `[HostDependencyManager] Installing the new line of ${id} left nothing to run`
      );
      return {
        type: 'command-failed',
        message: `It finished, but ${name} can’t be found afterwards.`,
        output: '',
      };
    }
    if (state.version === null || compareVersions(state.version, below) >= 0) return null;
    this.logger.warn(
      `[HostDependencyManager] Installing the new line of ${id} left ${state.version} in place`
    );
    return {
      type: 'command-failed',
      message: `It installed ${state.version} instead of ${name} ${below.split('.')[0]}.`,
      output: '',
    };
  }

  private async runUpdatePlan(
    id: DependencyId,
    descriptor: DependencyDescriptor,
    effectiveMethod: InstallMethod | null | undefined
  ): Promise<Result<void, DependencyUpdateError>> {
    const plan = this.resolveUpdatePlan(effectiveMethod, descriptor, 'update');

    if (plan.kind === 'package-manager') {
      const runResult = await this.runCommandLogged('update', id, plan.command);
      if (!runResult.success) return err(runResult.error);
    } else if (plan.kind === 'cli') {
      const resolvedPath = await this.resolveFirstPath(descriptor);
      let command: string;
      let args: string[];

      if (descriptor.commandHooks?.buildUpdateCommand && resolvedPath) {
        ({ command, args } = descriptor.commandHooks.buildUpdateCommand(resolvedPath));
      } else {
        command = resolvedPath ?? descriptor.commands[0] ?? id;
        args = plan.args;
      }

      const runResult = await this.runCommandLogged('update', id, { command, args });
      if (!runResult.success) return err(runResult.error);
    } else {
      return err({ type: 'no-update-strategy', id });
    }
    return ok();
  }

  /**
   * Extracts package/formula names from an uninstall command string.
   * Returns all targets — a command may name several packages (e.g.
   * `npm uninstall -g @opencode/cli opencode-ai` for migration).
   *
   * For npm: every non-flag, non-subcommand token after `npm uninstall`.
   * For homebrew: every non-flag token after `brew uninstall`.
   */
  private extractUninstallTargets(command: string, method: InstallMethod): string[] {
    const tokens = command.split(/\s+/).filter(Boolean);
    if (tokens.length < 2) return [];

    if (method === 'npm') {
      const flagsWithValue = new Set(['--prefix', '--registry']);
      const targets: string[] = [];
      for (let i = 0; i < tokens.length; i++) {
        const tok = tokens[i]!;
        if (tok.startsWith('-')) {
          if (flagsWithValue.has(tok)) i++; // skip the flag's value
          continue;
        }
        if (tok === 'npm' || tok === 'uninstall') continue;
        targets.push(tok);
      }
      return targets;
    }

    if (method === 'homebrew') {
      const targets: string[] = [];
      for (const tok of tokens) {
        if (tok.startsWith('-') || tok === 'brew' || tok === 'uninstall') continue;
        targets.push(tok);
      }
      return targets;
    }

    return [];
  }

  /**
   * Extracts the `--prefix` value from an npm command string, if present.
   * The Linux OpenCode option installs under `--prefix "$HOME/.local"`, so
   * the verification must query the same prefix rather than the default global root.
   */
  private extractNpmPrefix(command: string): string | null {
    const tokens = command.split(/\s+/).filter(Boolean);
    for (let i = 0; i < tokens.length - 1; i++) {
      if (tokens[i] === '--prefix') {
        const val = tokens[i + 1];
        // Strip surrounding quotes that may appear in shell command strings
        return val ? val.replace(/^["']|["']$/g, '') : null;
      }
    }
    return null;
  }

  /**
   * Pre-flight check: verify at least one of the target packages/formulas is
   * actually installed before running the uninstall command. A command may list
   * several packages (e.g. `npm uninstall -g @opencode/cli opencode-ai` for
   * migration from a renamed package); the check passes when any one is found.
   *
   * For npm commands with `--prefix`, the same prefix is forwarded to `npm list`
   * so the check queries the right install root.
   *
   * Returns the first found target on success, or an error when none is installed.
   */
  private async verifyUninstallTarget(
    id: DependencyId,
    command: string,
    method: InstallMethod
  ): Promise<Result<string, DependencyUninstallError>> {
    const targets = this.extractUninstallTargets(command, method);
    if (targets.length === 0) return ok('');

    const VERIFY_TIMEOUT_MS = 10_000;

    if (method === 'npm') {
      const prefix = this.extractNpmPrefix(command);

      for (const target of targets) {
        const listArgs = ['list', '-g', target, '--depth=0'];
        if (prefix) listArgs.push('--prefix', prefix);

        try {
          await this.ctx.exec('npm', listArgs, { timeout: VERIFY_TIMEOUT_MS });
          return ok(target);
        } catch {
          // This target not found; try the next one
        }
      }

      this.logger.warn(
        `[HostDependencyManager] Pre-flight check: none of [${targets.join(', ')}] installed globally via npm`
      );
      return err({
        type: 'uninstall-target-not-found',
        id,
        package: targets.join(', '),
        method,
      });
    }

    if (method === 'homebrew') {
      for (const target of targets) {
        try {
          await this.ctx.exec('brew', ['list', target], { timeout: VERIFY_TIMEOUT_MS });
          return ok(target);
        } catch {
          // This target not found; try the next one
        }
      }

      this.logger.warn(
        `[HostDependencyManager] Pre-flight check: none of [${targets.join(', ')}] installed via homebrew`
      );
      return err({
        type: 'uninstall-target-not-found',
        id,
        package: targets.join(', '),
        method,
      });
    }

    // No verification available for this method; proceed
    return ok('');
  }

  /**
   * Uninstall an agent dependency on this host, then re-probe to confirm it is gone.
   *
   * Before running the uninstall command, a pre-flight check verifies the target
   * package/formula is actually installed under the expected name. This catches
   * mismatches like a descriptor naming `opencode-ai` when the binary was installed
   * as `@opencode/cli` — npm silently exits 0 for packages that aren't installed,
   * which would otherwise produce a false success.
   *
   * Routing is driven by the active installation's provenance: method selections use
   * PM uninstall commands when available (e.g. `brew uninstall <formula>`), otherwise
   * fall back to CLI self-uninstall. `manageable === false` → no-uninstall-strategy.
   *
   * A `status: 'missing'` result after the command is the success condition.
   * Returns a 'still-present' error when the binary is still found after the command completes.
   */
  async uninstall(id: DependencyId, method?: InstallMethod): Promise<DependencyUninstallResult> {
    const descriptor = this._getDependencyDescriptor(id);
    if (!descriptor) {
      return err({ type: 'unknown-dependency', id });
    }

    const strategy = descriptor.uninstall;
    if (!strategy || strategy.kind === 'none') {
      return err({ type: 'no-uninstall-strategy', id });
    }

    // Determine effective routing method
    let effectiveMethod: InstallMethod | null | undefined;

    if (method) {
      effectiveMethod = method;
    } else {
      const hostDep = this.hostState.get(id);
      const storedSelection = await this.getSelection(id);
      const selection: SelectedSource = resolveSelectedSource(storedSelection);

      if (hostDep !== undefined) {
        const activeInst = resolveActiveInstallation(hostDep.installations, selection);
        const provKind = activeInst?.provenance.kind;
        effectiveMethod = isRealInstallMethod(provKind) ? (provKind as InstallMethod) : null;
      } else {
        effectiveMethod = undefined; // no probe yet — use recommended
      }
    }

    this.logger.info(
      `[HostDependencyManager] Uninstalling ${id} (effectiveMethod: ${String(effectiveMethod ?? 'none')})`
    );

    await this.ctx.refreshShellEnv?.();

    const plan = this.resolveUpdatePlan(effectiveMethod, descriptor, 'uninstall');

    if (plan.kind === 'package-manager') {
      // Pre-flight: verify the target package is actually installed
      const resolvedMethod =
        effectiveMethod ?? pickInstallOption(descriptor, this.platform)?.method;
      if (resolvedMethod) {
        const verify = await this.verifyUninstallTarget(id, plan.command, resolvedMethod);
        if (!verify.success) return verify;
      }

      const runResult = await this.runCommandLogged('uninstall', id, plan.command);
      if (!runResult.success) return err(runResult.error);
    } else if (plan.kind === 'cli') {
      const resolvedPath = await this.resolveFirstPath(descriptor);
      let command: string;
      let args: string[];

      if (descriptor.commandHooks?.buildUninstallCommand && resolvedPath) {
        ({ command, args } = descriptor.commandHooks.buildUninstallCommand(resolvedPath));
      } else {
        command = resolvedPath ?? descriptor.commands[0] ?? id;
        args = plan.args;
      }

      const runResult = await this.runCommandLogged('uninstall', id, { command, args });
      if (!runResult.success) return err(runResult.error);
    } else {
      return err({ type: 'no-uninstall-command', id });
    }

    await this.ctx.refreshShellEnv?.();
    this.detector.invalidate();

    const state = await this.probe(id);
    this.onExecutableInvalidated.emit({ id });

    if (state.status === 'available') {
      return err({ type: 'still-present', id });
    }

    return ok(state);
  }

  /** Returns the resolved install options for an agent dep on the current platform. */
  getInstallOptions(id: DependencyId) {
    const descriptor = this._getDependencyDescriptor(id);
    if (!descriptor) return [];
    return resolveInstallOptions(descriptor, this.platform);
  }

  /**
   * Runs an install, update or uninstall command and, when it fails, logs everything it
   * printed and its exit code: the UI can show only a line of it, and the log is where
   * the rest of a failure can be read.
   */
  private async runCommandLogged(
    action: 'install' | 'update' | 'uninstall',
    id: DependencyId,
    command: InstallCommandSpec
  ): Promise<Result<void, InstallCommandError>> {
    const result = await this.runInstallCommand(command);
    if (!result.success) {
      const error = result.error;
      this.logger.warn(`[HostDependencyManager] Failed to ${action} ${id}: ${error.message}`, {
        type: error.type,
        exitCode: 'exitCode' in error ? (error.exitCode ?? null) : null,
        output: 'output' in error ? error.output : '',
      });
    }
    return result;
  }

  private async resolveFirstPath(descriptor: DependencyDescriptor): Promise<string | null> {
    for (const command of descriptor.commands) {
      const path = await resolveCommandPath(command, this.ctx, this.platform);
      if (path) return path;
    }
    return null;
  }

  private async refreshShellEnvIfRequested(options: DependencyProbeOptions = {}): Promise<void> {
    if (options.refreshShellEnv) {
      await this.ctx.refreshShellEnv?.();
    }
  }

  private updateState(state: DependencyState): void {
    this.state.set(state.id, state);
    this.onStatusUpdated.emit({
      id: state.id,
      state,
      connectionId: this.connectionId,
    });
  }
}
