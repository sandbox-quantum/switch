import { existsSync, realpathSync } from 'node:fs';
import { dirname, isAbsolute, join, relative, resolve, sep } from 'node:path';
import {
  ALL_SAFETY_CLASSES,
  type LocalAppKind,
  type LocalToolSpec,
  type SafetyClass,
} from './protocol';

export type ApprovalMode = 'auto' | 'ask' | 'deny';

export type SafetyClassPolicy = Record<SafetyClass, ApprovalMode>;

export interface LocalAppsPolicyConfig {
  /** Global defaults for every safety class (local owner on workstation). */
  global: SafetyClassPolicy;
  /** Defaults for remote callers or unattended/shared hosts. */
  remote?: SafetyClassPolicy;
  /** Optional per-app overrides (e.g. blender vs unreal). */
  byApp: Partial<Record<LocalAppKind, Partial<SafetyClassPolicy>>>;
  /** Optional per-agent overrides keyed by agent slug/id. */
  byAgent: Record<string, Partial<SafetyClassPolicy>>;
}

export interface PolicyResolutionContext {
  /** True when the turn was initiated by someone other than the host owner. */
  remote?: boolean;
  /** True when the host runs unattended/shared (always selects remote profile). */
  unattended?: boolean;
}

export const DEFAULT_SAFETY_CLASS_POLICY: SafetyClassPolicy = {
  read: 'auto',
  visual: 'auto',
  scene_edit: 'auto',
  file_io: 'ask',
  destructive: 'ask',
  exec_code: 'ask',
};

export const DEFAULT_REMOTE_SAFETY_CLASS_POLICY: SafetyClassPolicy = {
  read: 'auto',
  visual: 'auto',
  scene_edit: 'auto',
  file_io: 'ask',
  destructive: 'ask',
  exec_code: 'deny',
};

export function createDefaultLocalAppsPolicy(): LocalAppsPolicyConfig {
  return {
    global: { ...DEFAULT_SAFETY_CLASS_POLICY },
    remote: { ...DEFAULT_REMOTE_SAFETY_CLASS_POLICY },
    byApp: {},
    byAgent: {},
  };
}

/**
 * Resolve the effective policy for one (app, agentId) pair:
 * (remote ?? global) -> byApp[app] -> byAgent[agentId].
 */
export function resolveSafetyPolicy(
  config: LocalAppsPolicyConfig,
  app: LocalAppKind,
  agentId?: string,
  context?: PolicyResolutionContext
): SafetyClassPolicy {
  const useRemote = Boolean(context?.remote || context?.unattended);
  const base = useRemote
    ? { ...DEFAULT_REMOTE_SAFETY_CLASS_POLICY, ...(config.remote ?? {}) }
    : { ...config.global };
  const resolved: SafetyClassPolicy = { ...base };
  const appOverrides = config.byApp[app];
  if (appOverrides) {
    for (const cls of ALL_SAFETY_CLASSES) {
      const mode = appOverrides[cls];
      if (mode) resolved[cls] = mode;
    }
  }
  if (agentId && config.byAgent[agentId]) {
    const agentOverrides = config.byAgent[agentId];
    for (const cls of ALL_SAFETY_CLASSES) {
      const mode = agentOverrides[cls];
      if (mode) resolved[cls] = mode;
    }
  }
  return resolved;
}

/**
 * Partition a set of tools into:
 * - `autoTools`: tools whose static safety class is set to `auto` (served on an
 *   auto-approved MCP server).
 * - `guardedTools`: tools whose static safety class is set to `ask` or `deny`
 *   (served on an MCP server listed in `connectorMcpServers` so the provider
 *   shows its native approval card, or denied by the broker at call time).
 */
export function partitionToolsByPolicy(
  tools: readonly LocalToolSpec[],
  policy: SafetyClassPolicy
): { autoTools: LocalToolSpec[]; guardedTools: LocalToolSpec[] } {
  const autoTools: LocalToolSpec[] = [];
  const guardedTools: LocalToolSpec[] = [];

  for (const tool of tools) {
    if (policy[tool.safetyClass] === 'auto') {
      autoTools.push(tool);
    } else {
      guardedTools.push(tool);
    }
  }

  return { autoTools, guardedTools };
}

/**
 * Resolve a path to its real canonical path, walking up to the nearest
 * existing ancestor so non-existent output targets under an existing symlinked
 * directory are still checked against symlink escapes.
 */
function canonicalizePath(targetPath: string): string {
  const absolute = resolve(targetPath);
  const missingSegments: string[] = [];
  let cursor = absolute;

  while (!existsSync(cursor)) {
    const parent = dirname(cursor);
    if (parent === cursor) break;
    missingSegments.unshift(cursor.slice(parent.length).replace(/^[/\\]+/, ''));
    cursor = parent;
  }

  const realBase = existsSync(cursor) ? realpathSync(cursor) : cursor;
  return missingSegments.length > 0 ? join(realBase, ...missingSegments) : realBase;
}

function isSubpath(candidate: string, root: string): boolean {
  const rel = relative(root, candidate);
  if (rel === '') return true;
  if (isAbsolute(rel)) return false;
  return rel !== '..' && !rel.startsWith(`..${sep}`) && !rel.startsWith('../');
}

export interface PathJailCheckResult {
  ok: true;
  canonicalPath: string;
}

export interface PathJailCheckFailure {
  ok: false;
  reason: string;
}

/**
 * Verify that `candidatePath` (resolved relative to `baseDir` when relative)
 * resolves inside at least one of `allowedRoots`, with symlink resolution.
 */
export function validateJailedPath(
  candidatePath: string,
  allowedRoots: readonly string[],
  baseDir?: string
): PathJailCheckResult | PathJailCheckFailure {
  if (allowedRoots.length === 0) {
    return {
      ok: false,
      reason: 'No allowed project or inbox roots are configured for path access.',
    };
  }
  const trimmed = candidatePath.trim();
  if (!trimmed) {
    return { ok: false, reason: 'Path must be a non-empty string.' };
  }
  if (trimmed.includes('\0')) {
    return { ok: false, reason: 'Path contains a NUL byte.' };
  }

  const resolvedCandidate =
    !isAbsolute(trimmed) && baseDir ? resolve(baseDir, trimmed) : resolve(trimmed);
  const canonicalCandidate = canonicalizePath(resolvedCandidate);
  const canonicalRoots = allowedRoots.map((root) => canonicalizePath(root));

  for (const root of canonicalRoots) {
    if (isSubpath(canonicalCandidate, root)) {
      return { ok: true, canonicalPath: canonicalCandidate };
    }
  }

  return {
    ok: false,
    reason: `Path "${candidatePath}" escapes the configured allowed project/inbox roots.`,
  };
}

const TOP_LEVEL_PATH_ARGS = [
  'outputPath',
  'sourcePath',
  'checkpointPath',
  'beforeImagePath',
  'filePath',
  'blendPath',
] as const;

const TEXTURE_PATH_ARGS = [
  'baseColorPath',
  'normalPath',
  'roughnessPath',
  'metallicPath',
] as const;

/**
 * Validate every path-bearing argument in a tool call against `allowedRoots`.
 */
export function validateToolPathArgs(
  args: Record<string, unknown>,
  allowedRoots: readonly string[],
  baseDir?: string
): { ok: true } | { ok: false; field: string; reason: string } {
  for (const key of TOP_LEVEL_PATH_ARGS) {
    const val = args[key];
    if (typeof val === 'string' && val.length > 0) {
      const check = validateJailedPath(val, allowedRoots, baseDir);
      if (!check.ok) {
        return { ok: false, field: key, reason: check.reason };
      }
    }
  }

  const textures = args.textures;
  if (textures && typeof textures === 'object' && !Array.isArray(textures)) {
    const rec = textures as Record<string, unknown>;
    for (const key of TEXTURE_PATH_ARGS) {
      const val = rec[key];
      if (typeof val === 'string' && val.length > 0) {
        const check = validateJailedPath(val, allowedRoots, baseDir);
        if (!check.ok) {
          return { ok: false, field: `textures.${key}`, reason: check.reason };
        }
      }
    }
  }

  return { ok: true };
}

export class LocalAppsPolicyStore {
  private config: LocalAppsPolicyConfig;

  constructor(initial?: LocalAppsPolicyConfig) {
    if (initial) {
      this.config = {
        ...structuredClone(initial),
        remote: {
          ...DEFAULT_REMOTE_SAFETY_CLASS_POLICY,
          ...(initial.remote ?? {}),
        },
      };
    } else {
      this.config = createDefaultLocalAppsPolicy();
    }
  }

  getConfig(): LocalAppsPolicyConfig {
    return structuredClone(this.config);
  }

  setGlobalMode(safetyClass: SafetyClass, mode: ApprovalMode): LocalAppsPolicyConfig {
    this.config.global[safetyClass] = mode;
    return this.getConfig();
  }

  setGlobalPolicy(patch: Partial<SafetyClassPolicy>): LocalAppsPolicyConfig {
    for (const cls of ALL_SAFETY_CLASSES) {
      const mode = patch[cls];
      if (mode) this.config.global[cls] = mode;
    }
    return this.getConfig();
  }

  setRemoteMode(safetyClass: SafetyClass, mode: ApprovalMode): LocalAppsPolicyConfig {
    this.config.remote = {
      ...DEFAULT_REMOTE_SAFETY_CLASS_POLICY,
      ...(this.config.remote ?? {}),
      [safetyClass]: mode,
    };
    return this.getConfig();
  }

  setRemotePolicy(patch: Partial<SafetyClassPolicy>): LocalAppsPolicyConfig {
    const current = {
      ...DEFAULT_REMOTE_SAFETY_CLASS_POLICY,
      ...(this.config.remote ?? {}),
    };
    for (const cls of ALL_SAFETY_CLASSES) {
      const mode = patch[cls];
      if (mode) current[cls] = mode;
    }
    this.config.remote = current;
    return this.getConfig();
  }

  setAppOverride(
    app: LocalAppKind,
    safetyClass: SafetyClass,
    mode: ApprovalMode | null
  ): LocalAppsPolicyConfig {
    const existing = { ...(this.config.byApp[app] ?? {}) };
    if (mode === null) {
      delete existing[safetyClass];
    } else {
      existing[safetyClass] = mode;
    }
    if (Object.keys(existing).length === 0) {
      delete this.config.byApp[app];
    } else {
      this.config.byApp[app] = existing;
    }
    return this.getConfig();
  }

  setAgentOverride(
    agentId: string,
    safetyClass: SafetyClass,
    mode: ApprovalMode | null
  ): LocalAppsPolicyConfig {
    const existing = { ...(this.config.byAgent[agentId] ?? {}) };
    if (mode === null) {
      delete existing[safetyClass];
    } else {
      existing[safetyClass] = mode;
    }
    if (Object.keys(existing).length === 0) {
      delete this.config.byAgent[agentId];
    } else {
      this.config.byAgent[agentId] = existing;
    }
    return this.getConfig();
  }

  resolve(
    app: LocalAppKind,
    agentId?: string,
    context?: PolicyResolutionContext
  ): SafetyClassPolicy {
    return resolveSafetyPolicy(this.config, app, agentId, context);
  }
}
