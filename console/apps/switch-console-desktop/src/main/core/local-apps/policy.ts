import {
  ALL_SAFETY_CLASSES,
  type LocalAppKind,
  type LocalToolSpec,
  type SafetyClass,
} from './protocol';

export type ApprovalMode = 'auto' | 'ask';

export type SafetyClassPolicy = Record<SafetyClass, ApprovalMode>;

export interface LocalAppsPolicyConfig {
  /** Global defaults for every safety class. */
  global: SafetyClassPolicy;
  /** Optional per-app overrides (e.g. blender vs unreal). */
  byApp: Partial<Record<LocalAppKind, Partial<SafetyClassPolicy>>>;
  /** Optional per-agent overrides keyed by agent slug/id. */
  byAgent: Record<string, Partial<SafetyClassPolicy>>;
}

export const DEFAULT_SAFETY_CLASS_POLICY: SafetyClassPolicy = {
  read: 'auto',
  visual: 'auto',
  scene_edit: 'auto',
  file_io: 'ask',
  destructive: 'ask',
  exec_code: 'ask',
};

export function createDefaultLocalAppsPolicy(): LocalAppsPolicyConfig {
  return {
    global: { ...DEFAULT_SAFETY_CLASS_POLICY },
    byApp: {},
    byAgent: {},
  };
}

/**
 * Resolve the effective policy for one (app, agentId) pair:
 * global -> byApp[app] -> byAgent[agentId].
 */
export function resolveSafetyPolicy(
  config: LocalAppsPolicyConfig,
  app: LocalAppKind,
  agentId?: string
): SafetyClassPolicy {
  const resolved: SafetyClassPolicy = { ...config.global };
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
 * - `guardedTools`: tools whose static safety class is set to `ask` (served on
 *   an MCP server listed in `connectorMcpServers` so the provider shows its
 *   native approval card).
 *
 * Note: Tools with dynamic `resolveSafetyClass` (such as `blender_manage_objects`
 * with `action: 'delete'`) are also checked at call time by the broker so a
 * destructive call cannot slip through if `destructive` is set to `ask`.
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

export class LocalAppsPolicyStore {
  private config: LocalAppsPolicyConfig;

  constructor(initial?: LocalAppsPolicyConfig) {
    this.config = initial ? structuredClone(initial) : createDefaultLocalAppsPolicy();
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

  resolve(app: LocalAppKind, agentId?: string): SafetyClassPolicy {
    return resolveSafetyPolicy(this.config, app, agentId);
  }
}
