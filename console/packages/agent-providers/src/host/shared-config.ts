import { execFile } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { readFile, stat } from 'node:fs/promises';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { sessionSchema } from '@switch-console/shared/session-v1';
import { z } from 'zod';
import type { CodexKeyringLogin, HttpMcpServerSpec, ProviderSessionStartInput } from '../adapter';
import { codexSourceHome, managedCodexSandbox, prepareCodexSessionHome } from '../codex/home';
import { providerBinary, providerRuntime, withSelfUpdateOff } from '../providers/registry';
import { secretNameProblem } from '../sealed-secret';
import { codexKeyringReaderEnvironment } from './agent-env';
import { agentHasOwnUser } from './host-permissions';
import {
  managedSkillSchema,
  prepareClaudeSkillsPlugin,
  buildFallbackSkillsContext,
  prepareSessionSkillsDir,
  realDirectoryUnder,
  sessionSkills,
  type ManagedSkill,
} from './managed-skills';
import { type HostedCredential, hostedCredentialSchema } from './provider-login';
import { sweepRemovals } from './replace-file';
import { roomConnectionSchema } from './room-inbox';
import { startSchema } from './server';
import { grantedSkills, readServiceGrants, type ServiceGrant } from './service-access';
import type { ServiceEndpointServer } from './service-endpoint';
import {
  githubSessionEnvironment,
  machineGitHubHelpers,
  writeGitHubWrapper,
} from './service-github';
import { loadSessionSkills, skillIndexSchema, skillRefSchema } from './skill-pieces';
import { applySkillPrecedence, skillFolders, skillPrecedenceContext } from './skill-precedence';

/**
 * What an agent's definition makes of a session in one room where the agent
 * has settings of its own (another model, advanced configuration, extra
 * instructions): the same pieces a watcher's template carries for the agent
 * everywhere, worked out by whoever writes the template. A session placed in
 * that room is started with these in place of the template's
 * (`forRoom`).
 */
export const roomDefinitionSchema = z.strictObject({
  model: startSchema.shape.input.shape.model,
  settings: startSchema.shape.input.shape.settings,
  agentName: z.string().optional(),
  agentDefinition: startSchema.shape.input.shape.agentDefinition,
  codexConfig: z.string(),
  skill: z.string(),
  context: z.string(),
  instructions: z.string().optional(),
  compactAtTokens: z.number().int().positive().optional(),
});
export type RoomDefinition = z.infer<typeof roomDefinitionSchema>;

export const sharedConfigSchema = z.strictObject({
  session: sessionSchema,
  resumeOperationId: z.string().uuid().optional(),
  start: startSchema,
  roomConnection: roomConnectionSchema.optional(),
  /**
   * The room delivery this session was started to answer, and the right the
   * server issued to start it.
   *
   * Sent with the session's first claim, so the session is created already
   * holding the room instead of created empty and then binding it: between
   * those two writes the room is free, and the next delivery for it would be
   * answered by starting a second session. Absent from a session nobody
   * addressed a room message to.
   */
  grant: z.strictObject({ roomId: z.string().min(1), messageId: z.string().min(1) }).optional(),
  /**
   * The session continues a native conversation started outside Switch
   * (`start.input.resume`), and its transcript starts with that conversation.
   * Absent from every other session, and from configurations written before it.
   */
  importHistory: z.boolean().optional(),
  /**
   * Compact the provider's context as soon as a turn ends with at least this
   * many tokens in it, rather than leaving it to the provider. Absent leaves
   * compaction to the provider.
   */
  compactAtTokens: z.number().int().positive().optional(),
  /**
   * A watcher template's definitions for the rooms where its agent has
   * settings of its own, by room id. Written only when there are some, so a
   * host from before them never reads one. Never part of a session's own
   * config: a session takes its room's when it starts.
   */
  rooms: z.record(z.string().min(1), roomDefinitionSchema).optional(),
  /**
   * Written only by a controller in box mode. The host takes box mode from the box image's marker alone; this can
   * only make a host refuse to start where the marker is missing (`hostBoxMode`), never turn box mode off.
   */
  box: z.literal(true).optional(),
  execution: z
    .strictObject({
      credentialsPath: z.string().min(1),
      inheritEnv: z.array(z.string()),
      shellSetup: z.string().optional(),
      binaryPath: z.string().min(1).optional(),
      /** Written by Consoles that registered an npx runtime; read by nothing. */
      mcpRuntime: z.string().min(1).optional(),
      codexConfig: z.string(),
      /**
       * A Codex session with no `sandbox_mode` from the host's configuration
       * or the agent's runs in the sandbox its runtime mode picks
       * (`managedCodexSandbox`) rather than Codex's read-only default. Set by
       * the agent controller, whose hosts may have no Codex configuration at
       * all; absent from Console's own sessions.
       */
      defaultCodexSandbox: z.boolean().optional(),
      skill: z.string(),
      /** Switch-managed skills (system & attached Library skills) installed only for this session. */
      skills: z.array(managedSkillSchema).optional(),
      /**
       * An agent's skills named by digest (`skill-pieces.ts`), in a watcher
       * template from a controller that keeps them as pieces, never with
       * `skills`. In memory only: on disk it is `skill-index.json` beside
       * `config.json` (`skill-index-file.ts`), which an older reader never
       * sees. Never part of a session's: a session takes its room's
       * `skillRefs` when it starts.
       */
      skillIndex: skillIndexSchema.optional(),
      /**
       * A session's skills by digest, read from its own folder's pieces
       * (`loadSessionSkills`). Made by the host, from `skillIndex`; on disk,
       * like it, only in `skill-index.json`.
       */
      skillRefs: z.array(skillRefSchema).optional(),
      context: z.string(),
      /**
       * The agent's own instructions, alone (they are also part of
       * `context`). What a running conversation is told when they change.
       * Absent from configurations written before it existed.
       */
      instructions: z.string().optional(),
      /**
       * A definition on the host's disk to run as, named by an earlier Console.
       * Sessions saved then still relaunch from it; a current Console hands the
       * definition over in `start.input` instead.
       */
      agentDefinition: z
        .strictObject({ name: z.string().min(1), path: z.string().min(1) })
        .optional(),
    })
    .optional(),
});
export type SharedHostConfig = z.infer<typeof sharedConfigSchema>;

/** The agent's services as a session starts: its grants, or why Switch could not say. */
export type SessionServices = {
  /** Empty when the grants could not be read. */
  grants: ServiceGrant[];
  /** Why the grants could not be read, or null. */
  unavailable: string | null;
};

/**
 * Where a session's helpers get its service tokens (`service-endpoint.ts`),
 * and the bundle they run from: this host's own, on this host's runtime.
 */
export type ServiceHelpers = {
  endpoint: Pick<ServiceEndpointServer, 'url' | 'token'>;
  execPath: string;
  entrypoint: string;
};

/**
 * Whether the session gets Switch's Git credential helper and `gh` wrapper:
 * for a GitHub grant, and when the grants could not be read, so that falling
 * back to this machine's own sign-in is said, not silent.
 */
export function needsGitHubHelpers(services: SessionServices): boolean {
  return (
    services.unavailable !== null || services.grants.some((grant) => grant.service === 'github')
  );
}

/** What a session is told when its agent's grants could not be read as it started. */
export function servicesUnavailableNotice(reason: string): string {
  return (
    `Switch could not load the services granted to this agent when this session started (${reason}). ` +
    "Their skills and access (GitHub's, for one) are not set up in this session, so do not rely on " +
    "them, and say so when a task needs one: git and gh use this machine's own GitHub sign-in here, if it has one, rather than the agent's grant. " +
    'They are loaded again when the session next starts.'
  );
}

/**
 * What the provider is started with. Its Switch tools are `runtime`, the MCP
 * server this host serves on loopback: no Switch credential, connection or
 * session name reaches the CLI or its environment. With `helpers`, an agent
 * granted GitHub gets Git's credential helper and the `gh` wrapper, which ask
 * the session's service endpoint for the token. `vendors` are the granted
 * vendors' MCP servers this host serves on loopback (`vendor-mcp.ts`), given
 * to the CLI beside Switch's own under their own names, and named in
 * `connectorMcpServers`, so their tools follow the session's runtime mode
 * where Switch's own are always allowed.
 */
/**
 * What a box's session host adds to a provider's start (`box/owner-marker-env`):
 * its host's owner marker, and no marker an agent planted in a configured MCP
 * server's environment. Given only in box mode.
 */
export type SharedConfigBox = {
  withOwnerMarker: (env: Record<string, string>, host: NodeJS.ProcessEnv) => Record<string, string>;
  withoutPlantedMarkers: <T extends object>(servers: Record<string, T>) => Record<string, T>;
};

/**
 * The agent's own skills a session has: read from the session's copies of
 * the pieces its `skillRefs` name, or its inline `skills` from a controller
 * that sends them so. For OpenCode, whose adapter writes them itself.
 */
export async function sessionAgentSkills(
  root: string,
  execution: NonNullable<SharedHostConfig['execution']>
): Promise<readonly ManagedSkill[]> {
  if (!execution.skillRefs) return execution.skills ?? [];
  return (await loadSessionSkills(root, execution.skillRefs)).skills;
}

export async function prepareSharedConfig(
  root: string,
  config: SharedHostConfig,
  runtime: HttpMcpServerSpec,
  services: SessionServices,
  helpers: ServiceHelpers | null,
  vendors: Record<string, HttpMcpServerSpec>,
  redact: (secret: string) => void,
  /** The agent's secrets delivered as environment variables. */
  secretEnv: Record<string, string>,
  box?: SharedConfigBox
) {
  if (config.session.provider !== config.start.provider)
    throw new Error('Shared SDK host provider mismatch.');
  if (!config.execution && Object.keys(secretEnv).length > 0)
    throw new Error('A session with no execution settings is given no secrets.');
  // What the session's owner should see about its services, beyond the log.
  const notices: string[] = [];
  let agentApiUrl = process.env.SWITCH_API_ENDPOINT;
  let token = process.env.SWITCH_API_TOKEN;
  const input = structuredClone(config.start.input);
  let codexKeyringLogin: CodexKeyringLogin | undefined;
  let pluginDirs: string[] | undefined;
  let skillsDir: string | undefined;
  let nativeSkillsDir = false;
  // The agent's skills this session has as files (`installedSkills`): not
  // one that couldn't be read here, nor one a repository's own outranks.
  let installedSkills: string[] = [];
  if (config.execution) {
    const execution = config.execution;
    let agentSkills: readonly ManagedSkill[] = execution.skills ?? [];
    if (execution.skillRefs) {
      const loaded = await loadSessionSkills(root, execution.skillRefs);
      agentSkills = loaded.skills;
      if (loaded.missing.length > 0)
        notices.push(
          `These skills couldn't be read on this device, so this session started without them: ${loaded.missing.join(', ')}. Restarting the agent fetches them again.`
        );
    }
    const provider = config.start.provider;
    if (execution.agentDefinition) {
      try {
        if (!(await stat(join(input.cwd, execution.agentDefinition.path))).isFile())
          throw new Error('The provider agent definition is not a file.');
        input.agentName = execution.agentDefinition.name;
      } catch (error) {
        if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error;
      }
    }
    const credentials = await readSharedCredentials(config);
    agentApiUrl = credentials.SWITCH_API_ENDPOINT;
    token = credentials.SWITCH_API_TOKEN;
    const inherited = await executionEnvironment(
      input.cwd,
      input.env,
      execution.shellSetup,
      execution.inheritEnv
    );
    const inheritedNames = new Set(execution.inheritEnv.map((name) => name.toUpperCase()));
    for (const name of Object.keys(secretEnv)) {
      const problem =
        secretNameProblem(name) ??
        (inheritedNames.has(name.toUpperCase()) ? 'is inherited from the host' : null);
      if (problem)
        throw new Error(`The secret ${name} cannot be an environment variable: it ${problem}.`);
    }
    input.env = { ...inherited, ...input.env, ...secretEnv };
    // Every provider gets the skills of the agent's grants as files, beside
    // its own (`sessionSkills`), read from the grants rather than saved with
    // the session, so a resume takes the grants as they are then. A skill the
    // repository has its own of is left out (`applySkillPrecedence`). OpenCode
    // takes its skills through its adapter (`adapterFor`), which applies the
    // same rule as it writes them.
    const precedence =
      provider === 'opencode'
        ? { skills: [], repo: [], home: [] }
        : await applySkillPrecedence(
            sessionSkills(agentSkills, grantedSkills(services.grants)),
            skillFolders(provider, input.cwd, input.env)
          );
    const skills = precedence.skills;
    // OpenCode's adapter writes its skills itself, after the same rule
    // (`opencode/home.ts`), so what it will have is worked out the same way.
    installedSkills = (
      provider === 'opencode'
        ? (
            await applySkillPrecedence(
              sessionSkills(agentSkills, grantedSkills(services.grants), () => {}),
              skillFolders(provider, input.cwd, input.env),
              () => {}
            )
          ).skills
        : skills
    )
      .filter((skill) => !skill.fromConnection)
      .map((skill) => skill.name);
    // Every provider's files go under `provider-home`. Only the session root
    // is trusted: a link planted there is replaced before anything is written.
    const providerHome = await realDirectoryUnder(root, ['provider-home']);
    await sweepRemovals(providerHome);
    await sweepRemovals(join(providerHome, 'claude-skills-plugin'));
    if (config.start.provider === 'codex') {
      const sourceHome = codexSourceHome(input.env);
      const prepared = await prepareCodexSessionHome({
        root: providerHome,
        sessionId: config.session.sessionId,
        sourceHome,
        config: execution.codexConfig,
        defaultSandbox: execution.defaultCodexSandbox
          ? managedCodexSandbox(input.runtimeMode)
          : null,
        sandboxNetwork: box !== undefined,
        skills,
      });
      if (prepared.keyringLogin)
        codexKeyringLogin = {
          home: sourceHome,
          env: codexKeyringReaderEnvironment(input.env, process.env, process.platform),
          redact,
        };
      input.env.CODEX_HOME = prepared.home;
    }
    let fallbackSkillsContext: string | null = null;
    // Where Switch's copy of a skill is, for the clash notes.
    let switchSkills: string | null = null;
    if (provider === 'codex') switchSkills = join(input.env.CODEX_HOME!, 'skills');
    if (provider === 'claude') {
      const pluginDir = await prepareClaudeSkillsPlugin(root, config.session.sessionId, skills);
      if (pluginDir) {
        pluginDirs = [pluginDir];
        switchSkills = join(pluginDir, 'skills');
      }
    } else if (provider !== 'codex' && provider !== 'opencode') {
      // No skills folder of their own: the files go in one of the session's.
      const runtime = providerRuntime(provider);
      const prepared = await prepareSessionSkillsDir(root, skills, runtime.skillsDirLayout);
      if (prepared) {
        skillsDir = prepared.dir;
        switchSkills = prepared.dir;
        // One that loads the folder as its own skills needs no index of them.
        const native =
          runtime.nativeSkillsDir === true &&
          ((await runtime.nativeSkillsDirUsable?.(
            // As the launch runs it, self-update off included.
            withSelfUpdateOff(provider, input.env),
            providerBinary(provider, execution.binaryPath),
            prepared.dir
          )) ??
            true);
        if (native) nativeSkillsDir = true;
        // Until native delivery is seen working live for the CLI, the list
        // comes too.
        if (!native || !runtime.nativeSkillsLiveChecked)
          fallbackSkillsContext = buildFallbackSkillsContext(prepared.written);
      }
    }
    // OpenCode's notes come with its home (`prepareOpencodeHome`), which
    // knows where it writes Switch's copies.
    // A home clash always has a copy written, so `switchSkills` is set then.
    // Claude keeps Switch's skills apart under their plugin's name.
    const clashes = skillPrecedenceContext(precedence, (name) => {
      if (provider === 'claude') return { name: `switch-skills:${name}` };
      if (switchSkills === null)
        throw new Error(`No Switch copy of the skill ${name} was written.`);
      return { path: join(switchSkills, name, 'SKILL.md') };
    });
    input.systemContext = [
      execution.context,
      ...(fallbackSkillsContext ? [fallbackSkillsContext] : []),
      ...(clashes ? [clashes] : []),
      ...(services.unavailable ? [servicesUnavailableNotice(services.unavailable)] : []),
    ]
      .filter(Boolean)
      .join('\n\n');
    if (helpers && needsGitHubHelpers(services)) {
      const wrapperDirectory = join(root, 'bin');
      await writeGitHubWrapper({
        directory: wrapperDirectory,
        execPath: helpers.execPath,
        entrypoint: helpers.entrypoint,
      });
      // An agent run as a user of its own (a cloud machine) keeps every other
      // credential helper out; elsewhere the machine's own follow Switch's,
      // for when Switch gives no token.
      const isolate = agentHasOwnUser();
      input.env = {
        ...input.env,
        ...githubSessionEnvironment({
          env: input.env,
          execPath: helpers.execPath,
          entrypoint: helpers.entrypoint,
          wrapperDirectory,
          isolate,
          machineHelpers: isolate ? [] : await machineGitHubHelpers(input.env, input.cwd),
        }),
        SWITCH_SERVICE_ENDPOINT: helpers.endpoint.url,
        SWITCH_SERVICE_BEARER: helpers.endpoint.token,
      };
    }
  }
  input.env = withSelfUpdateOff(config.start.provider, input.env);
  for (const [name, spec] of Object.entries(vendors)) {
    if (name === 'switch' || name in input.mcpServers)
      throw new Error(`A granted service's MCP server is named ${name}, which is taken.`);
    input.mcpServers[name] = spec;
  }
  input.mcpServers.switch = runtime;
  // A login shell (Codex runs every command as `bash -lc`) starts from the
  // PATH its profile sets, which on Debian drops the GitHub wrapper and the
  // image's own folders; a cloud image's profile puts this one back.
  if (input.env.PATH) input.env = { ...input.env, SWITCH_SESSION_PATH: input.env.PATH };
  if (box) {
    input.env = box.withOwnerMarker(input.env, process.env);
    input.mcpServers = box.withoutPlantedMarkers(input.mcpServers);
  }
  if (!agentApiUrl || !token)
    throw new Error('Shared SDK host requires execution-host Switch credentials.');
  // Read from the grants as the session starts, never from the saved
  // configuration, so a resume follows the grants as they are then.
  const started: ProviderSessionStartInput = {
    ...input,
    attachmentRoot: join(root, 'attachments'),
    connectorMcpServers: Array.from(
      new Set([...(input.connectorMcpServers ?? []), ...Object.keys(vendors)])
    ),
    ...(pluginDirs ? { pluginDirs } : {}),
    ...(skillsDir ? { skillsDir } : {}),
    ...(nativeSkillsDir ? { nativeSkillsDir } : {}),
    ...(codexKeyringLogin ? { codexKeyringLogin } : {}),
  };
  return { agentApiUrl, token, input: started, notices, installedSkills };
}

/**
 * The agent's service grants, read as this session starts.
 *
 * A session starts without them when Switch cannot tell it what they are: its
 * Switch tools and the rest of its work do not depend on them. It is told so
 * (`servicesUnavailableNotice`), and the log says why.
 */
export async function sessionServiceGrants(config: SharedHostConfig): Promise<SessionServices> {
  if (!config.execution) return { grants: [], unavailable: null };
  try {
    const credentials = await readSharedCredentials(config);
    const grants = await readServiceGrants({
      endpoint: credentials.SWITCH_API_ENDPOINT,
      token: credentials.SWITCH_API_TOKEN,
      agentId: credentials.SWITCH_AGENT_ID,
    });
    return { grants, unavailable: null };
  } catch (error) {
    const reason = error instanceof Error ? error.message : String(error);
    console.warn(
      `Session ${config.session.sessionId} starts without its agent's service grants: ${reason}`
    );
    return { grants: [], unavailable: reason };
  }
}

/**
 * The provider login an agent controller hands this agent host with its
 * credentials, when the machine has none of its own for the provider and
 * Switch gave it one; null when it hands none.
 */
export async function readProviderLogin(
  config: SharedHostConfig
): Promise<HostedCredential | null> {
  if (!config.execution) return null;
  const { providerLogin } = z
    .object({ providerLogin: hostedCredentialSchema.nullable().optional() })
    .parse(JSON.parse(await readFile(config.execution.credentialsPath, 'utf8')));
  if (!providerLogin) return null;
  if (providerLogin.status === 'connected' && providerLogin.provider !== config.start.provider)
    throw new Error('The provider login handed over is for another provider than this agent’s.');
  return providerLogin;
}

export async function readSharedCredentials(config: SharedHostConfig) {
  if (!config.execution) throw new Error('Shared execution credentials are required.');
  const credentials = z
    .object({
      env: z.object({
        SWITCH_API_ENDPOINT: z.string().min(1),
        SWITCH_API_TOKEN: z.string().min(1),
        SWITCH_AGENT_ID: z.string().min(1),
        // Set when an agent controller runs the agent host in a process of
        // its own: the hub it hears its events on instead of Switch.
        SWITCH_AGENT_HUB: z.string().min(1).optional(),
        // Set beside the hub by a controller that opens the agent's secrets
        // over it: the controller's own id, which its secret files are kept under.
        SWITCH_CONTROLLER_ID: z.string().min(1).optional(),
      }),
    })
    .parse(JSON.parse(await readFile(config.execution.credentialsPath, 'utf8'))).env;
  if (credentials.SWITCH_AGENT_ID !== config.session.agentId)
    throw new Error('The execution host credentials belong to a different agent.');
  return credentials;
}

/**
 * The variables of `source` that `inheritEnv` names, never Switch's or
 * Electron's own. Matched without regard to case on Windows.
 */
function inheritable(
  source: Record<string, string | undefined>,
  inheritEnv: string[]
): Record<string, string> {
  const env: Record<string, string> = {};
  const isWindows = process.platform === 'win32';
  const inherited = isWindows
    ? new Set(inheritEnv.map((key) => key.toUpperCase()))
    : new Set(inheritEnv);
  for (const [key, value] of Object.entries(source)) {
    const matchKey = isWindows ? key.toUpperCase() : key;
    if (
      value !== undefined &&
      inherited.has(matchKey) &&
      !matchKey.startsWith('SWITCH_') &&
      !matchKey.startsWith('ELECTRON_')
    )
      env[key] = value;
  }
  return env;
}

/**
 * A session's environment: the host's variables `inheritEnv` names, then the
 * agent's `configured` ones. A `setup` snippet runs in a login shell with
 * that environment, and may change those variables (prepend to `PATH`, say);
 * anything else it or the user's profile exports is left behind, so set an
 * agent's other variables in its environment, not in its shell setup.
 */
export async function executionEnvironment(
  cwd: string,
  configured: Record<string, string>,
  setup: string | undefined,
  inheritEnv: string[]
): Promise<Record<string, string>> {
  const env = { ...inheritable(process.env, inheritEnv), ...configured };
  if (!setup) return env;
  if (process.platform === 'win32')
    throw new Error(
      "The agent's shell setup is a POSIX shell snippet, which Windows cannot run; remove it from the agent."
    );
  const marker = randomUUID();
  const { stdout } = await promisify(execFile)(
    env.SHELL || '/bin/sh',
    [
      '-lc',
      `set -e\n${setup}\nexec "$@"`,
      'sdk-environment',
      process.execPath,
      '-e',
      `process.stdout.write(${JSON.stringify(marker)} + JSON.stringify(process.env))`,
    ],
    { cwd, env, timeout: 30000, maxBuffer: 1024 * 1024 }
  );
  const offset = stdout.lastIndexOf(marker);
  if (offset < 0) throw new Error('Shell setup did not return the execution environment.');
  const produced = z
    .record(z.string(), z.string())
    .parse(JSON.parse(stdout.slice(offset + marker.length)));
  const kept = inheritable(produced, inheritEnv);
  for (const [key, value] of Object.entries(produced))
    if (Object.hasOwn(configured, key)) kept[key] = value;
  return kept;
}
