import { checkAcpSignIn, createAcpAdapter } from '../acp/acp-adapter';
import type { AcpProviderHooks } from '../acp/hooks';
import type { ProviderAdapter } from '../adapter';
import { antigravityAcp } from '../antigravity/antigravity-adapter';
import { createClaudeAdapter } from '../claude/claude-adapter';
import { checkClaudeSignIn, CLAUDE_LOGIN, verifyClaudeSignIn } from '../claude/sign-in';
import { cliHasFlag } from '../cli-flag';
import { clineAcp } from '../cline/cline-adapter';
import { createCodexAdapter } from '../codex/codex-adapter';
import { checkCodexSignIn, CODEX_LOGIN } from '../codex/sign-in';
import { readCodexSubscriptionUsage } from '../codex/subscription-usage';
import { copilotAcp } from '../copilot/copilot-acp';
import { cursorAcp } from '../cursor/cursor-adapter';
import { deepseekHarnessAcp } from '../deepseek-harness/deepseek-harness-acp';
import { droidAcp } from '../droid/droid-adapter';
import { gooseAcp } from '../goose/goose-adapter';
import { hermesAcp } from '../hermes/hermes-acp';
import { type ManagedSkill, sessionSkills } from '../host/managed-skills';
import { junieAcp } from '../junie/junie-adapter';
import { kiroAcp } from '../kiro/kiro-acp';
import { mistralVibeAcp } from '../mistral-vibe/mistral-vibe-acp';
import { createMuseAdapter } from '../muse/muse-adapter';
import { checkMuseSignIn, MUSE_INHERIT_ENV, MUSE_LOGIN } from '../muse/sign-in';
import { checkOpencodeSignInAnyLine, createOpencodeRuntimeAdapter } from '../opencode/runtime';
import { OPENCODE_LOGIN } from '../opencode/sign-in';
import { createPiAdapter } from '../pi/pi-adapter';
import { checkPiSignIn, PI_INHERIT_ENV } from '../pi/sign-in';
import { qwenAcp } from '../qwen/qwen-acp';
import type { ProviderReadiness, SignInCheckInput } from '../readiness';
import type { ReadSubscriptionUsage } from '../subscription-usage';
import type { ProviderLogger } from '../transport/stdio-json-rpc';
import {
  ANTIGRAVITY_SUPPORT,
  CLAUDE_SUPPORT,
  CLINE_SUPPORT,
  CODEX_SUPPORT,
  COPILOT_SUPPORT,
  CURSOR_SUPPORT,
  DEEPSEEK_HARNESS_SUPPORT,
  DROID_SUPPORT,
  GOOSE_SUPPORT,
  HERMES_SUPPORT,
  JUNIE_SUPPORT,
  KIRO_SUPPORT,
  MISTRAL_VIBE_SUPPORT,
  MUSE_SUPPORT,
  NO_SUPPORT,
  OPENCODE_SUPPORT,
  PI_SUPPORT,
  type ProviderSupport,
  QWEN_SUPPORT,
} from './support';

export interface ProviderRuntimeOptions {
  /** The provider's executable; the provider's default when undefined. */
  binaryPath: string | undefined;
  logger: ProviderLogger | undefined;
  /**
   * The Switch skill file, for a provider that loads skills from a directory
   * it is given (OpenCode), or '' for none. Codex and the ACP agents take it
   * through the session's system context instead (Codex as its
   * `developerInstructions`).
   */
  skill: string;
  /**
   * The skills of the agent's service grants, which OpenCode loads the same
   * way as `skill`, beside `agentSkills` (`sessionSkills`). The other
   * providers take them in `prepareSharedConfig`.
   */
  serviceSkills: readonly { name: string; content: string }[];
  /**
   * Switch-managed skills (system & attached Library skills) for providers
   * that load skills via the adapter (OpenCode).
   */
  agentSkills?: readonly ManagedSkill[];
}

/**
 * What the execution host needs to run one provider, and what Switch can do
 * for it beyond running it (`ProviderSupport`: logins given to a
 * machine, browser sign-in, Switch Cloud, this computer's sign-in).
 */
export interface ProviderRuntime extends ProviderSupport {
  id: string;
  /**
   * The command a person runs on the execution machine to sign the CLI in.
   * Null where Switch offers none, and says to give it a key instead: Pi's
   * own sign-in (`/login` in its terminal app) offers a Claude Pro or Max
   * subscription, which Anthropic does not allow through a third-party tool.
   */
  loginCommand: string | null;
  /**
   * The sign-in command for the executable at `binaryPath`, where it is not
   * `loginCommand` for every one. Read it through `loginCommandOf`.
   */
  loginCommandFor?(binaryPath: string): string;
  /**
   * A sign-in Console can run with no terminal where `loginCommand` cannot:
   * a device flow, which prints a page and a code and exits once the person
   * signed in. Read it through `consoleLoginCommandOf`.
   */
  deviceLoginCommand?: string;
  /** `deviceLoginCommand` for the executable at `binaryPath`, where it depends on which one it is. */
  deviceLoginCommandFor?(binaryPath: string): string | undefined;
  /**
   * Whether `loginCommand` is a terminal app that cannot run without a
   * terminal: Console then runs `deviceLoginCommand` instead, or offers the
   * key form where there is none.
   */
  terminalLogin: boolean;
  /**
   * Environment variables the CLI reads (credentials, endpoints) that a
   * session host passes through from the machine's environment.
   */
  inheritEnv: readonly string[];
  /**
   * Environment that keeps the CLI at the version installed: it turns off the
   * CLI's own update check and self-update. Set on every session the host
   * starts, over anything inherited or configured, so a newer version comes
   * only from the person pressing Update (`withSelfUpdateOff`). Empty for a
   * CLI that never updates itself. The GA providers' are left as they run
   * today; a Switch Cloud box image turns theirs off in its own environment.
   */
  selfUpdateOffEnv: Readonly<Record<string, string>>;
  /**
   * Variables naming folders under the agent's own state root
   * (`agentStateRoot`, the agent host's root, where a login given to the
   * machine is written too) for what the CLI otherwise keeps once per
   * machine and one agent must not see of another: Qwen Code's saved memory.
   * Put in every agent's configuration as its sessions' environment
   * (`providerAgentEnvironment`). Absent for a CLI that keeps nothing so.
   */
  agentEnvironment?(agentStateRoot: string): Record<string, string>;
  /** The platforms the CLI cannot run on, each with the reason a person is told. */
  unsupportedPlatforms: Partial<Record<NodeJS.Platform, string>>;
  /**
   * Whether the CLI loads the session's Switch skills folder as skills of its
   * own (`ProviderSessionStartInput.skillsDir`), so the context needs no index
   * of them. Absent for one that gets the index (`buildFallbackSkillsContext`).
   * Claude, Codex and OpenCode have skills folders of their own instead.
   */
  nativeSkillsDir?: boolean;
  /** See `AcpProviderHooks.nativeSkillsLiveChecked`. */
  nativeSkillsLiveChecked?: boolean;
  /** See `AcpProviderHooks.nativeSkillsDirUsable`. */
  nativeSkillsDirUsable?(
    env: Record<string, string>,
    binaryPath: string,
    skillsDir: string
  ): Promise<boolean>;
  /**
   * The command a session runs when its agent names no binary: the ACP
   * hooks' `defaultBinary`, Pi's `pi`. Read through `providerBinary`.
   */
  defaultBinary?: string;
  /** See `AcpProviderHooks.skillsDirLayout`. */
  skillsDirLayout?: readonly string[];
  /**
   * Whether a new agent on this provider starts in auto mode. False where
   * nothing reviews an action before it runs in auto mode: room text reaches
   * an agent as a prompt, so anyone who can post in its rooms could have
   * commands run on its owner's machine. Such an agent starts
   * approval-required, and its owner can still turn auto mode on. The same as
   * `new_agent_auto_mode` in switch-core's `providers/registry.py`, which a
   * core test holds this to. Read it through `newAgentPermissions`.
   */
  newAgentAutoMode: boolean;
  /**
   * Whether it has an automatic review of its own that auto mode turns on,
   * letting safe actions run and asking before risky ones. False where nothing
   * of the provider's reviews an action (Pi, Kiro, Cline, DeepSeek Harness),
   * no session mode turns its review on (Hermes), or its interface has no such
   * mode (Cursor over ACP): auto mode is not offered
   * for it, and `newAgentAutoMode` is not read. The same as
   * `supports_auto_mode` in switch-core's `providers/registry.py`.
   */
  supportsAutoMode: boolean;
  /**
   * Whether a new agent on it starts with bypass permissions on. Only for a
   * provider with no auto mode whose agents would otherwise ask before every
   * action (Cursor); one with no review of its own starts asking instead. The
   * same as `new_agent_auto_approve` in switch-core's `providers/registry.py`.
   */
  newAgentAutoApprove: boolean;
  /**
   * Whether a new agent on it placed on a Switch Cloud machine starts with
   * bypass permissions on, as `newAgentAutoApprove` does everywhere. Only for
   * a provider with no auto mode (Pi): on a cloud box its agents work in the
   * box's own workspace, while on a person's own computer they keep asking.
   * The same as `new_agent_auto_approve_on_cloud` in switch-core's
   * `providers/registry.py`. Read it through `newAgentPermissions`.
   */
  newAgentAutoApproveOnCloud: boolean;
  /**
   * Whether a message sent while its agent works can reach the running turn:
   * its adapter's `capabilities.steering` on the CLI Switch installs. Where it
   * can't, every such message waits for the turn to end, whatever the agent's
   * `mid_turn_delivery` says. The same as `steers_mid_turn` in switch-core's
   * `providers/registry.py`.
   */
  steersMidTurn: boolean;
  createAdapter(options: ProviderRuntimeOptions): ProviderAdapter;
  /** Whether the CLI is signed in, answered without signing it in. */
  checkSignIn(input: SignInCheckInput): Promise<ProviderReadiness>;
  /**
   * Whether a login the CLI says it has, or may have (`unconfirmed`),
   * actually gets answers: one small real request, as an agent's first would
   * make. Only for providers whose `checkSignIn` can't tell (Claude Code's
   * says a login is there, not that it works; a key in the environment is
   * taken as given). It may cost a request, so it runs when a login is given
   * or rechecked (and, with `verifyOnStart`, on any check while the login
   * is not known to work), never on a periodic check otherwise. Null when there is nothing to
   * try for this login, and the check's answer stands.
   */
  verifySignIn?(input: SignInCheckInput): Promise<ProviderReadiness | null>;
  /**
   * Whether the agent controller also runs `verifySignIn` on its checks of
   * the provider, the first after it starts and periodic ones, while the
   * login is not known to work there, as it always did for Claude Code: a
   * login that failed its test is tried again until it works, and one known
   * to work costs nothing. Only for a provider whose `checkSignIn` says a
   * login is there but never whether it works (Claude Code's): every other
   * provider is tried only when a login is given or rechecked, so no request
   * is spent on start-up or periodic checks.
   */
  verifyOnStart?: boolean;
  readSubscriptionUsage?: ReadSubscriptionUsage;
}

/** How auto mode stands for a provider, and what a new agent on it starts with. */
export type ProviderAutoMode = Pick<
  ProviderRuntime,
  'supportsAutoMode' | 'newAgentAutoMode' | 'newAgentAutoApprove' | 'newAgentAutoApproveOnCloud'
>;

/** Auto mode is the provider's own review: offered, and a new agent starts in it. */
export const REVIEWED_AUTO_MODE: ProviderAutoMode = {
  supportsAutoMode: true,
  newAgentAutoMode: true,
  newAgentAutoApprove: false,
  newAgentAutoApproveOnCloud: false,
};

/**
 * Auto mode that can run a risky command unasked (OpenCode answers every ask
 * itself; Droid runs commands up to a risk level; Copilot's review lets some
 * through): offered, but a new agent starts asking its owner.
 */
export const OPT_IN_AUTO_MODE: ProviderAutoMode = {
  supportsAutoMode: true,
  newAgentAutoMode: false,
  newAgentAutoApprove: false,
  newAgentAutoApproveOnCloud: false,
};

/** No review of the provider's own to turn on: auto mode is not offered, and a new agent starts asking. */
export const NO_AUTO_MODE: ProviderAutoMode = {
  supportsAutoMode: false,
  newAgentAutoMode: true,
  newAgentAutoApprove: false,
  newAgentAutoApproveOnCloud: false,
};

/**
 * An ACP-speaking CLI's runtime, made entirely from its hooks, what Switch can
 * do for it and its auto mode. Its login command is read from the hooks when
 * used, as a provider's may follow a feature flag (`cursor`'s `grok_build`).
 */
export function acpProviderRuntime(
  hooks: AcpProviderHooks,
  capabilities: ProviderSupport = NO_SUPPORT,
  autoMode: ProviderAutoMode = REVIEWED_AUTO_MODE
): ProviderRuntime {
  const runtime = {
    ...autoMode,
    id: hooks.provider,
    get loginCommand() {
      return hooks.loginCommand;
    },
    ...(hooks.loginCommandFor ? { loginCommandFor: hooks.loginCommandFor } : {}),
    ...(hooks.deviceLoginCommand ? { deviceLoginCommand: hooks.deviceLoginCommand } : {}),
    ...(hooks.deviceLoginCommandFor ? { deviceLoginCommandFor: hooks.deviceLoginCommandFor } : {}),
    terminalLogin: hooks.terminalLogin ?? false,
    inheritEnv: hooks.inheritEnv ?? [],
    selfUpdateOffEnv: hooks.selfUpdateOffEnv ?? {},
    ...(hooks.agentEnvironment ? { agentEnvironment: hooks.agentEnvironment } : {}),
    unsupportedPlatforms: hooks.unsupportedPlatforms ?? {},
    ...(hooks.nativeSkillsDir ? { nativeSkillsDir: true } : {}),
    ...(hooks.nativeSkillsLiveChecked ? { nativeSkillsLiveChecked: true } : {}),
    ...(hooks.nativeSkillsDirUsable ? { nativeSkillsDirUsable: hooks.nativeSkillsDirUsable } : {}),
    ...(hooks.skillsDirLayout ? { skillsDirLayout: hooks.skillsDirLayout } : {}),
    defaultBinary: hooks.defaultBinary,
    steersMidTurn: hooks.capabilities.steering,
    createAdapter: ({ binaryPath, logger }: ProviderRuntimeOptions) =>
      createAcpAdapter(hooks, { binaryPath, logger }),
    checkSignIn: (input: SignInCheckInput) => checkAcpSignIn(hooks, input),
    ...(hooks.verifySignIn ? { verifySignIn: hooks.verifySignIn } : {}),
    ...(hooks.readSubscriptionUsage ? { readSubscriptionUsage: hooks.readSubscriptionUsage } : {}),
  };
  // Copied as they are defined, so one read when used (`cursor`'s browser
  // sign-in account, which follows `grok_build`) stays read when used.
  return Object.defineProperties(
    runtime,
    Object.getOwnPropertyDescriptors(capabilities)
  ) as typeof runtime & ProviderSupport;
}

/**
 * Every provider the execution host can run. This is the runtime half of
 * registering a provider; the other half is its plugin in
 * `packages/plugins/src/agents/plugin-registry.ts`, and the two must name the
 * same providers.
 */
export const PROVIDER_RUNTIMES: readonly ProviderRuntime[] = [
  {
    ...CLAUDE_SUPPORT,
    id: 'claude',
    loginCommand: CLAUDE_LOGIN,
    terminalLogin: false,
    inheritEnv: [],
    selfUpdateOffEnv: {},
    unsupportedPlatforms: {},
    ...REVIEWED_AUTO_MODE,
    steersMidTurn: true,
    createAdapter: ({ binaryPath, logger }) =>
      createClaudeAdapter({ claudeExecutablePath: binaryPath, ...(logger ? { logger } : {}) }),
    checkSignIn: checkClaudeSignIn,
    verifySignIn: verifyClaudeSignIn,
    verifyOnStart: true,
  },
  {
    ...CODEX_SUPPORT,
    id: 'codex',
    loginCommand: CODEX_LOGIN,
    terminalLogin: false,
    inheritEnv: [],
    selfUpdateOffEnv: {},
    unsupportedPlatforms: {},
    ...REVIEWED_AUTO_MODE,
    steersMidTurn: true,
    createAdapter: ({ binaryPath, logger }) =>
      createCodexAdapter({ binaryPath, ...(logger ? { logger } : {}) }),
    checkSignIn: checkCodexSignIn,
    readSubscriptionUsage: readCodexSubscriptionUsage,
  },
  {
    ...OPENCODE_SUPPORT,
    id: 'opencode',
    loginCommand: OPENCODE_LOGIN,
    terminalLogin: false,
    inheritEnv: [],
    selfUpdateOffEnv: {},
    unsupportedPlatforms: {},
    // OpenCode's auto mode answers every permission ask itself, as its own
    // `--auto` does: no person and no classifier sees a command first.
    ...OPT_IN_AUTO_MODE,
    steersMidTurn: true,
    createAdapter: ({ binaryPath, logger, skill, serviceSkills, agentSkills }) =>
      createOpencodeRuntimeAdapter({
        binaryPath,
        logger,
        skills: [
          ...(skill ? [{ name: 'switch', content: skill }] : []),
          ...sessionSkills(
            (agentSkills ?? []).filter((s) => s.name !== 'switch'),
            serviceSkills
          ),
        ],
      }),
    checkSignIn: checkOpencodeSignInAnyLine,
  },
  acpProviderRuntime(antigravityAcp, ANTIGRAVITY_SUPPORT),
  // Auto mode is Copilot's Assisted review (`copilotPermissions`). It weighs
  // what the prompt asked, and let an explicitly asked `rm -rf` of a folder
  // through in two of three runs, so a new agent starts asking.
  acpProviderRuntime(copilotAcp, COPILOT_SUPPORT, OPT_IN_AUTO_MODE),
  // Cursor's ACP interface has no auto mode, and asking before every action
  // was judged too much for it.
  acpProviderRuntime(cursorAcp, CURSOR_SUPPORT, {
    supportsAutoMode: false,
    newAgentAutoMode: true,
    newAgentAutoApprove: true,
    newAgentAutoApproveOnCloud: false,
  }),
  // Its `auto` permission preset is reserved, not built: Switch's own gate
  // asks before every tool that does more than read.
  acpProviderRuntime(deepseekHarnessAcp, DEEPSEEK_HARNESS_SUPPORT, NO_AUTO_MODE),
  // Kiro trusts tools by list or not at all; nothing reviews a call.
  acpProviderRuntime(kiroAcp, KIRO_SUPPORT, NO_AUTO_MODE),
  acpProviderRuntime(mistralVibeAcp, MISTRAL_VIBE_SUPPORT),
  {
    ...PI_SUPPORT,
    id: 'pi',
    defaultBinary: 'pi',
    // `--skill <folder>` (pi/pi-adapter.ts), only for a Pi whose help names
    // it (Pi has had it since 0.50): an older one would not start.
    nativeSkillsDir: true,
    nativeSkillsLiveChecked: true,
    nativeSkillsDirUsable: (env, binaryPath) => cliHasFlag(binaryPath, ['--help'], '--skill', env),
    // No sign-in command is offered: Pi's `/login` offers a Claude Pro or Max
    // subscription. Pi signs in with a model provider's key or AWS credentials.
    loginCommand: null,
    terminalLogin: false,
    inheritEnv: PI_INHERIT_ENV,
    // Pi never updates itself; this stops its startup check for a newer release.
    selfUpdateOffEnv: { PI_SKIP_VERSION_CHECK: '1' },
    unsupportedPlatforms: {},
    // Pi never asks before a tool runs; only Switch's own gate does.
    ...NO_AUTO_MODE,
    // With no review to turn on, asking before every command was judged too
    // much on a Switch Cloud box, where it works in the box's own workspace;
    // on a person's own computer it keeps asking.
    newAgentAutoApproveOnCloud: true,
    steersMidTurn: true,
    createAdapter: ({ binaryPath, logger }) =>
      createPiAdapter({ binaryPath, ...(logger ? { logger } : {}) }),
    checkSignIn: checkPiSignIn,
  },
  acpProviderRuntime(gooseAcp, GOOSE_SUPPORT),
  acpProviderRuntime(qwenAcp, QWEN_SUPPORT),
  // Auto mode is Droid's medium autonomy level: edits, installs, builds, tests
  // and git pushes run without asking, by the risk Droid gives each command
  // rather than a review of it.
  acpProviderRuntime(droidAcp, DROID_SUPPORT, OPT_IN_AUTO_MODE),
  // Its CLI approves every tool or none; nothing reviews a call.
  acpProviderRuntime(clineAcp, CLINE_SUPPORT, NO_AUTO_MODE),
  acpProviderRuntime(junieAcp, JUNIE_SUPPORT),
  // Hermes asks before edits and before the commands its own patterns flag
  // (its `approvals.mode` may have a reviewer judge those), and runs any other
  // command unasked in every mode. No ACP mode changes that, so auto mode has
  // no review to turn on.
  acpProviderRuntime(hermesAcp, HERMES_SUPPORT, NO_AUTO_MODE),
  {
    ...MUSE_SUPPORT,
    id: 'muse',
    loginCommand: MUSE_LOGIN,
    deviceLoginCommand: MUSE_LOGIN,
    terminalLogin: false,
    inheritEnv: MUSE_INHERIT_ENV,
    selfUpdateOffEnv: { MUSE_NO_AUTO_UPDATE: '1' },
    unsupportedPlatforms: {},
    ...REVIEWED_AUTO_MODE,
    steersMidTurn: false,
    createAdapter: ({ binaryPath, logger }) =>
      createMuseAdapter({ binaryPath, ...(logger ? { logger } : {}) }),
    checkSignIn: checkMuseSignIn,
  },
];

const RUNTIMES = new Map(PROVIDER_RUNTIMES.map((runtime) => [runtime.id, runtime]));

export function providerRuntimeIds(): string[] {
  return [...RUNTIMES.keys()];
}

export function isProviderRuntime(id: string): boolean {
  return RUNTIMES.has(id);
}

/** Why the provider cannot run on `platform`, or null when it can. */
export function providerUnsupportedReason(id: string, platform: NodeJS.Platform): string | null {
  return RUNTIMES.get(id)?.unsupportedPlatforms[platform] ?? null;
}

/**
 * The permission settings a new agent on `providerId` starts with: bypass as
 * its runtime's `newAgentAutoApprove` says, or on a Switch Cloud machine
 * (`cloud`) its `newAgentAutoApproveOnCloud`, and auto mode as its
 * `newAgentAutoMode` says where it has one (`supportsAutoMode`).
 */
export function newAgentPermissions(
  providerId: string,
  { cloud = false }: { cloud?: boolean } = {}
): {
  autoApprove: boolean;
  autoMode: boolean;
} {
  const runtime = providerRuntime(providerId);
  return {
    autoApprove: runtime.newAgentAutoApprove || (cloud && runtime.newAgentAutoApproveOnCloud),
    autoMode: runtime.supportsAutoMode && runtime.newAgentAutoMode,
  };
}

/**
 * `env` with the provider's `selfUpdateOffEnv` set over it, for every process
 * the host starts on the provider: sessions, sign-in checks and model lookups.
 */
export function withSelfUpdateOff(
  providerId: string,
  env: Record<string, string>
): Record<string, string> {
  return { ...env, ...providerRuntime(providerId).selfUpdateOffEnv };
}

/**
 * The environment every session of an agent on `providerId` gets for what
 * must stay that agent's own, under its state root `agentStateRoot` (the
 * runtime's `agentEnvironment`); empty for most providers.
 */
export function providerAgentEnvironment(
  providerId: string,
  agentStateRoot: string
): Record<string, string> {
  return providerRuntime(providerId).agentEnvironment?.(agentStateRoot) ?? {};
}

/**
 * The binary a session of `provider` runs: the agent's own, else the
 * provider's default (what its adapter falls back to: the ACP adapter to its
 * hooks' `defaultBinary`, Pi's to `pi`). What a check of the CLI must probe.
 */
export function providerBinary(provider: string, binaryPath: string | undefined): string {
  return binaryPath ?? providerRuntime(provider).defaultBinary ?? provider;
}

export function providerRuntime(id: string): ProviderRuntime {
  const runtime = RUNTIMES.get(id);
  if (!runtime) throw new Error(`Unsupported execution provider: ${id}`);
  return runtime;
}
