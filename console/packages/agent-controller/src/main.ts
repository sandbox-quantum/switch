import { existsSync, realpathSync } from 'node:fs';
import { mkdir, rm } from 'node:fs/promises';
import { homedir, hostname } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { parseArgs } from 'node:util';
import {
  allowInPolicy,
  changeDevicePolicy,
  cliToolsBase,
  BoxModeMismatch,
  DEVICE_CONSENT_NEEDED_KIND,
  type DeviceConsentNeededMessage,
  type DevicePolicy,
  disallowInPolicy,
  EVERY_AGENT,
  generateSealingKeyPair,
  insideBox,
  isDevicePolicyChangedMessage,
  readDevicePolicy,
  isProviderRecheckRequest,
  isSafeAgentId,
  isStopMessage,
  PROVIDER_RECHECKED_KIND,
  type ProviderRecheckReply,
  resolveControllerBoxMode,
  SDK_SESSIONS_DIR_ENV,
  sealingKeyFingerprint,
  windowsRegistryPath,
  withWindowsPathEntries,
} from '@switch-console/agent-providers';
import type { RestartNotice } from '@switch-console/agent-providers/box';
import {
  withWindowsAgyBinDir,
  withWindowsCodexBinDir,
  withWindowsInstallerBinDirs,
  withWindowsGitBashDir,
} from '@switch-console/plugins/agents';
import { setGrokBuildEnabled } from '@switch-console/shared';
import packageJson from '../package.json' with { type: 'json' };
import {
  AccessTokens,
  ControllerApiError,
  ControllerClient,
  enroll,
  exchangeToken,
  isRevoked,
  normalizeServerUrl,
  nodeWebSocket,
} from './api';
import { type ControllerExit, DEFAULT_TIMING, runController } from './controller';
import {
  controllerFlags,
  type EnrolledDir,
  enrolledDataDirs,
  enrollTarget,
  locateDataDir,
  workspaceArgument,
} from './data-dirs';
import { DetachedRuntime } from './detached-runtime';
import { readDeviceId, SYSTEM_SOURCES } from './device-id';
import { type DefinitionContext, DevicePolicySource, shellQuoted } from './device-policy';
import { formatChecks, runDoctor } from './doctor';
import { readEnvFile } from './env-file';
import { ConfigurationError, UsageError } from './errors';
import {
  EXIT_CONFIGURATION,
  EXIT_OK,
  EXIT_REVOKED,
  EXIT_TAKEN_OVER,
  EXIT_UPGRADE_REQUIRED,
  EXIT_CREDENTIAL_INVALID,
  EXIT_RESTARTING,
  exitCodeFor,
  isParseArgsError,
} from './exit-codes';
import {
  adoptIdentity,
  CREDENTIAL_STDIN_TIMEOUT_MS,
  readCredential,
  handover,
  defaultSharedHostBundle,
  resolveSharedHostBundle,
} from './handover';
import { createLogger, errorMessage, type Logger } from './log';
import { loginShellPath, withInstallBinDirs, withUserBinDirs } from './login-path';
import {
  controllerSessionsDir,
  DATA_DIR_ENV,
  dataLayout,
  deviceRoot,
  ensureDataDir,
  expandHome,
  resolveDataDir,
  serverSegment,
  serverWorkspacesDir,
} from './paths';
import { ProviderRechecks } from './provider-rechecks';
import { readProviderSeed, writeProviderSeed } from './provider-seed';
import { providersFor } from './providers';
import { definitionProblem } from './reconcile';
import { TRUSTED_RELEASE_KEYS } from './release-keys';
import { assertTrustedKeys, verifyDownloadedRelease } from './release-signing';
import { isManagedRelease, readCurrent, throughCurrent } from './releases';
import {
  clearLeftLoginChecks,
  emptyObservation,
  InProcessRuntime,
  observeOnDisk,
  probeProvider,
} from './runtime';
import { AgentRuntimes } from './runtimes';
import { type ControllerInfoChange, PROTOCOL_VERSION, PROVIDERS, type UpdatedBy } from './schemas';
import { savedSealingPublicKey } from './sealed-logins';
import {
  CONTROLLER_CREDENTIAL,
  defaultSecretStoreKind,
  isSecretStoreKind,
  MemorySecretStore,
  runCommand as runSecretCommand,
  SEALING_KEY,
  SECRET_STORE_KINDS,
  type SecretStore,
  secretStoreFor,
} from './secrets';
import {
  downloadPackage,
  downloadVerified,
  installRelease,
  MAX_PACKAGE_BYTES,
  type NpmSetup,
  npmInstall,
  PrefixInstaller,
  readControllerRelease,
  type ReleaseInstaller,
  ReleasesDirInstaller,
  runInstallCommand,
  SELF_UPDATE_OFF,
  SelfUpdater,
  selfUpdateTurnedOff,
  unavailableInstaller,
} from './self-update';
import {
  AGENT_SANDBOXES,
  assertControllerCanRunSeparateUsers,
  codexTemplateInstalled,
  DEFAULT_AGENT_USERS,
  ensureReleases,
  findSeparateUsersConfig,
  installSeparateUsers,
  loadSeparateUsersConfig,
  MAX_AGENT_USERS,
  type SeparateUsersConfig,
  separateUserNames,
  uninstallSeparateUsers,
  unitAgentRoot,
} from './separate-users';
import {
  installService,
  LAUNCHD_FINAL_EXIT_CODES,
  restartService,
  serviceIdentity,
  serviceState,
  systemdUserDir,
  uninstallService,
} from './service';
import {
  confirmPendingUpdate,
  dropStalePendingUpdate,
  readBootId,
  runStartGuard,
  systemdStartGuard,
  type UserSystemctl,
} from './start-guard';
import {
  contractPlatform,
  mapAgentProcess,
  PathProviderLocator,
  providerLoginTest,
  ProviderStatuses,
  toolStatuses,
} from './status';
import {
  ControllerStore,
  STORE_SCHEMA_VERSION,
  storeQuickCheck,
  storeSchemaVersion,
} from './store';
import { SystemdRuntime, systemctl } from './systemd-runtime';
import { installPrefix, isNewer, latestRelease, releaseLine, releasesRepository } from './update';

export const VERSION: string = packageJson.version;

const SIGNALS = ['SIGINT', 'SIGTERM'] as const;

const MAX_NAME = 200;
const MAX_DESCRIPTION = 500;

const USAGE = `Usage: switch-agent-controller <command> [options]

Commands:
  enroll --server <agent-bridge-url> --code <code> [--name <name>]
      [--description <text>] [--data-dir <dir>]
      Enroll this machine with a one-time code from Switch. --name defaults to
      the host name; --description says what the machine is for (optional,
      at most 500 characters, editable later in the gateway).
  run [--data-dir <dir>] [--shared-host-bundle <path>]
      [--controller-id <id> --server <agent-bridge-url> [--name <name>]]
      [--credential-stdin] [--agent-runtime default|separate-user]
      [--releases-dir <dir> | --updated-by-console] [--no-self-update]
      Run the agents assigned to this machine and report their status.
      --agent-runtime separate-user runs every agent as a Linux user of its
      own, as set up by install-service --separate-users.
      --controller-id and --server adopt an identity enrolled elsewhere when
      the data directory holds none, and move the same identity to a new
      server URL when it holds that one. --credential-stdin reads the
      controller credential from stdin and keeps it in memory only; with
      --sealing-key-stdin, stdin is JSON carrying the credential and the
      keypair provider logins given to this machine are sealed to
      ({"credential", "sealingKey": {"publicKey", "privateKey"}}), which
      the parent keeps across starts.
      --releases-dir, which install-service passes, is where it installs
      the releases Switch names, beside the ones before.
      --updated-by-console, which Switch Console passes to a controller it
      runs on an SSH host, says Console updates it: it follows no release
      Switch names, and tells Switch so. --no-self-update (or
      SWITCH_CONTROLLER_SELF_UPDATE=off in the environment or the env file)
      turns following the release Switch names off on this machine; it
      reports why when Switch names another. --provider-seed <file> takes the
      provider checks precheck wrote, so the first report carries them.
  precheck --out <file> --probe-dir <dir> [--shared-host-bundle <path>]
      Check every provider's installation and sign-in as run would, with no
      enrollment, writing the results to <file> as each comes back.
  set-info [--name <name>] [--description <text>] [--data-dir <dir>]
      Rename this machine and/or change its description on the server, with
      this controller's own credential. Either or both; --description ""
      clears the description. The same limits as at enrollment.
  status [--data-dir <dir>] [--shared-host-bundle <path>]
      Show this controller's identity and its agents, from local state only.
  allow <agent-id> | --every-agent [--bypass] [--directory <dir>] [--data-dir <dir>]
      Let an agent Switch assigns this machine run without asking for
      approval (--bypass), or work in <dir> or anything inside it, outside
      the workspaces folder. Neither is applied, whatever the agent's
      definition asks, until it is allowed here: an agent asking for bypass
      runs and asks, and one asking for another directory is refused. Kept in
      the data directory, never sent to Switch; a running controller applies
      it within seconds. Agents run as users of their own are contained by
      their units instead, and need neither.
  disallow <agent-id> | --every-agent [--bypass] [--directory <dir>] [--data-dir <dir>]
      Take back what allow gave; with neither flag, everything it gave the agent.
      A session in the middle of a turn finishes that turn as it started;
      its next turn runs under what is allowed now.
  policy [--data-dir <dir>]
      Show what this machine allows its agents.
  sealing-key [--data-dir <dir>]
      Print the public key provider logins given to this machine are sealed
      to, and its fingerprint, as one line of JSON (both null without one).
      Switch Console shows the same fingerprint when it gives the machine a
      login.
  install-service [--data-dir <dir>] [--env-file <path>] [--shared-host-bundle <path>]
      Run this controller as a service of this user: a systemd user unit on
      Linux, a launchd agent on macOS. It starts now and again at each login
      (at boot too, on Linux with lingering on), and restarts after an error
      that may pass. It keeps the PATH of the shell that installed it. It
      runs the controller through <data dir>/releases/current, where it
      installs the releases Switch names and keeps the one before.
  uninstall-service [--data-dir <dir>]
      Stop the service and remove it, and the releases it installed. The
      enrollment and data are kept.
  install-service --separate-users [--user <name>] [--data-dir <dir>] [--workspace <workspace>]
      [--env-file <path>] [--agents-dir <dir>] [--agent-users <n>] [--no-block]
      [--releases-dir <dir>]
      As root, once (Linux with systemd and polkit): run every agent as a
      Linux user of its own, seeing only its own directory. Makes <n> agent
      users (default 16), a unit template for them, a polkit rule that lets
      the controller start only those units, and runs the controller as a
      system service of --user (default: the user who ran sudo). Node and the
      controller must be installed system-wide. Run it again to change it.
      --no-block queues the controller's start rather than waiting for it,
      for a service the controller's unit is ordered after. --releases-dir
      (default /var/lib/switch-agent-controller-<uid>/releases) is where the
      controller installs the releases Switch names; the units run it
      through <dir>/current.
  uninstall-service --separate-users [--user <name>]
      As root: stop the controller and its agents, and remove what the setup
      made. The agents' directories are kept.
  doctor [--data-dir <dir>] [--shared-host-bundle <path>] [--env-file <path>]
      Check this machine can run agents: Node, enrollment, the credential, the
      server, the provider CLIs and their sign-in, the service, and updates.
  update [--check] [--data-dir <dir>]
      Install the newest release with npm, and restart the service if it runs.
      --check only says whether there is one.
  install-release --prefix <dir> --version <v> --url <https url> --sha256 <hex>
      Install that release into a new npm prefix, checked against the
      SHA-256 and the release signature, with no install scripts run, and
      print the CLI to enroll and install the service from. Switch Console
      runs it on an SSH host with the release its server names.

When Switch names a release for this controller, run installs it once no
session runs and exits 7 for its service to start it again on it. run and
update install only a release signed with a key built into this controller.

run, install-service and doctor --env-file read NAME=value lines (as for
systemd's EnvironmentFile) into the agents' environment: provider API keys, or
Vertex AI and Bedrock settings such as CLAUDE_CODE_USE_VERTEX,
ANTHROPIC_VERTEX_PROJECT_ID and CLOUD_ML_REGION.
enroll --secret-store keychain|secret-service|file says where the controller
credential is kept: the macOS keychain by default on a Mac, owner-only files
by default elsewhere. secret-service (the desktop keyring) needs an unlocked
keyring whenever the controller starts.

The data directory defaults to SWITCH_CONTROLLER_DATA_DIR, then the OS default.
Each workspace's controller has a folder of its own in it,
workspace-controllers/<server>/workspace-<id>. Without --workspace <[server/]id
or name>, commands use the one the data directory holds itself, else the only
one there.
The shared host bundle defaults to SWITCH_CONTROLLER_SHARED_HOST_BUNDLE, then
the one built in the workspace.
Log level: SWITCH_CONTROLLER_LOG_LEVEL (debug, info, warn, error; default info).
Exit codes: 0 stopped, 1 error that may pass, 2 configuration error,
3 revoked, 4 taken over by another instance, 5 the server needs a newer
controller, 6 the server knows no controller by this credential, 7 restarting
into an update (start it again).
`;

const EXIT_CODE_FOR: Record<ControllerExit, number> = {
  stopped: EXIT_OK,
  revoked: EXIT_REVOKED,
  taken_over: EXIT_TAKEN_OVER,
  upgrade_required: EXIT_UPGRADE_REQUIRED,
  credential_invalid: EXIT_CREDENTIAL_INVALID,
  restarting: EXIT_RESTARTING,
};

function bundlePath(flag: string | undefined): string {
  return resolveSharedHostBundle(flag, process.env, defaultSharedHostBundle);
}

/** The data directory a command acts on (`locateDataDir`). */
function dataDirOf(values: { 'data-dir'?: string; workspace?: string }): Promise<string> {
  return locateDataDir({
    dataDir: values['data-dir'],
    workspace: values.workspace,
  });
}

/**
 * The flags `update --check` suggests `update` with: the controller's, or a
 * placeholder when the data directory holds several and none was named.
 */
async function updateFlags(values: { 'data-dir'?: string; workspace?: string }): Promise<string> {
  try {
    return controllerFlags(await dataDirOf(values));
  } catch (error) {
    if (!(error instanceof UsageError)) throw error;
    return ' --workspace <server>/<workspace id>, once for each controller';
  }
}

async function openState(dataDir: string) {
  await ensureDataDir(dataDir);
  const layout = dataLayout(dataDir);
  const store = ControllerStore.open(layout.database);
  const recorded = store.secretStoreKind() ?? 'file';
  if (!isSecretStoreKind(recorded)) {
    store.close();
    throw new ConfigurationError(
      `${dataDir} keeps its credential in '${recorded}', which this version does not know. Update switch-agent-controller.`
    );
  }
  return {
    dataDir,
    layout,
    store,
    secrets: secretStoreFor(recorded, { dir: layout.secrets, dataDir }, runSecretCommand),
  };
}

/**
 * A refusal Switch says won't change on its own (an enrolment code that's
 * invalid, expired or spent, or a server with no such route) as a
 * configuration error, so `enroll` exits 2 and a caller that retries (the
 * box's entrypoint) stops at once. Anything that may pass on a later try exits
 * 1 as before: a network or proxy failure, a 5xx, a 429, and the proxy's own
 * 407 or a 408, which aren't Switch's answer about the code.
 */
export function refusedEnrollment(error: unknown): unknown {
  if (
    error instanceof ControllerApiError &&
    !error.retryable &&
    error.status !== 407 &&
    error.status !== 408
  )
    // Worded as before (`code: message`), so a caller showing the last line sees the same reason.
    return new ConfigurationError(`${error.code}: ${error.message}`);
  return error;
}

async function enrollCommand(args: string[], box: boolean): Promise<number> {
  const { values } = parseArgs({
    args,
    options: {
      server: { type: 'string' },
      code: { type: 'string' },
      name: { type: 'string' },
      description: { type: 'string' },
      'data-dir': { type: 'string' },
      'secret-store': { type: 'string' },
    },
    strict: true,
  });
  if (!values.server) throw new UsageError('enroll needs --server <agent-bridge-url>.');
  const secretStore = values['secret-store'] ?? defaultSecretStoreKind(process.platform);
  if (!isSecretStoreKind(secretStore))
    throw new UsageError(`--secret-store must be one of ${SECRET_STORE_KINDS.join(', ')}.`);
  if (!values.code) throw new UsageError('enroll needs --code <code>.');
  const server = normalizeServerUrl(values.server);
  const name = values.name ?? hostname();
  const description = values.description?.trim() || undefined;
  if (description !== undefined && description.length > MAX_DESCRIPTION)
    throw new UsageError(`--description must be at most ${MAX_DESCRIPTION} characters.`);
  // Each workspace's controller gets a folder of its own in the data
  // directory, known once Switch says which workspace the code was for
  // (`enrollTarget`). A box's data directory holds its one controller.
  const base = resolveDataDir(values['data-dir']);
  await ensureDataDir(base);
  // Before the code is spent: a server address that cannot name a folder,
  // and the workspace of each controller here that does not know its own.
  if (!box) serverSegment(server);
  const found = box ? null : await withWorkspaces(await enrolledDataDirs(base), server);
  if (box) {
    const { store } = await openState(base);
    try {
      const existing = store.identity();
      if (existing && !store.revokedAt())
        throw new ConfigurationError(
          `${base} already belongs to controller ${existing.controllerId} on ${existing.server}. Use another --data-dir, or remove that directory to enroll this machine afresh.`
        );
    } finally {
      store.close();
    }
  }
  // Provider logins given to this machine are sealed to this key; only the
  // machine holds the private half.
  const keys = generateSealingKeyPair();
  // A box never sends a device id: see `runController`'s `deviceId` below.
  const deviceId = box ? null : await readDeviceId(SYSTEM_SOURCES, deviceRoot(base));
  const enrolled = await enroll(fetch, server, {
    proof: { kind: 'enrollment_code', code: values.code },
    public_key: { alg: 'X25519', key: keys.publicKey },
    controller: {
      kind: 'daemon',
      name,
      ...(description !== undefined ? { description } : {}),
      platform: contractPlatform(),
      version: VERSION,
      ...(deviceId === null ? {} : { device_id: deviceId }),
    },
  }).catch((error: unknown) => {
    throw refusedEnrollment(error);
  });
  const workspace = enrolled.workspace ?? null;
  const target =
    found === null
      ? { dataDir: base, replaces: null }
      : enrollTarget(base, found, {
          server,
          controllerId: enrolled.controller_id,
          workspace,
        });
  // Switch takes over the controller this machine already is in the
  // workspace only once it is offline; while it runs, it adds another.
  const replaced = target.replaces;
  if (replaced && !replaced.revoked)
    throw new ConfigurationError(
      `Switch enrolled controller ${enrolled.controller_id}, but ${replaced.dataDir} already holds controller ${replaced.controllerId} for the same workspace, which Switch did not take over because it is still connected. Nothing was changed here. Stop that controller (its service: switch-agent-controller uninstall-service${controllerFlags(replaced.dataDir)}), remove controller ${enrolled.controller_id} in the Devices page in Switch, and enroll again with a new code.`
    );
  const { dataDir, layout, store } = await openState(target.dataDir);
  const secrets = secretStoreFor(secretStore, { dir: layout.secrets, dataDir }, runSecretCommand);
  try {
    await secrets.set(CONTROLLER_CREDENTIAL, enrolled.credential);
    await secrets.set(SEALING_KEY, JSON.stringify(keys));
    store.saveSecretStoreKind(secretStore);
    // A controller enrolled again where it ran before keeps its agents'
    // folder: one from before it knew its workspace keeps the server's.
    const sameController = store.identity()?.controllerId === enrolled.controller_id;
    const agentsByWorkspace = !sameController || store.agentsWorkspace() !== null;
    store.saveIdentity({
      controllerId: enrolled.controller_id,
      server,
      name,
      enrolledAt: new Date().toISOString(),
    });
    store.saveWorkspace(workspace, agentsByWorkspace);
    // Printed commands name the controller beyond doubt: its data directory
    // and workspace, or its folder when it knows no workspace.
    const argument = workspaceArgument({ server, workspace });
    const dataDirFlag = argument
      ? ` --data-dir ${shellQuoted(base)} --workspace ${shellQuoted(argument)}`
      : ` --data-dir ${shellQuoted(dataDir)}`;
    const lines = [
      enrolled.adopted
        ? `Enrolled as controller ${enrolled.controller_id} on ${server}, which this machine was before; its agents stay on it.`
        : `Enrolled as controller ${enrolled.controller_id} ("${name}") on ${server}.`,
      ...(workspace && argument ? [`Workspace: ${workspace.name} (${argument})`] : []),
      `Login key: ${sealingKeyFingerprint(keys.publicKey)}`,
      `Data: ${dataDir}`,
      `Run it as a service: switch-agent-controller install-service${dataDirFlag}`,
      `or in this terminal: switch-agent-controller run${dataDirFlag}`,
      '',
    ];
    process.stdout.write(lines.join('\n'));
    if (target.replaces && !target.replaces.revoked)
      process.stderr.write(
        `Warning: this replaces controller ${target.replaces.controllerId}, which this machine ran for the same workspace. Remove it in the Devices page in Switch.\n`
      );
    const warning = secrets.startupWarning();
    if (warning) process.stderr.write(`Warning: ${warning}\n`);
    return EXIT_OK;
  } finally {
    store.close();
  }
}

/**
 * `found`, with the workspace of each live controller on `server` that does
 * not know its own (enrolled before Switch said so) asked of Switch with its
 * credential and recorded. A Switch that does not say, or a controller with
 * no credential here, is refused as before workspace folders: another
 * workspace's controller could not be told from this one's.
 */
async function withWorkspaces(found: EnrolledDir[], server: string): Promise<EnrolledDir[]> {
  const known: EnrolledDir[] = [];
  for (const enrolled of found)
    known.push(
      enrolled.revoked ||
        enrolled.workspace !== null ||
        serverSegment(enrolled.server) !== serverSegment(server)
        ? enrolled
        : await learnWorkspace(enrolled)
    );
  return known;
}

async function learnWorkspace(enrolled: EnrolledDir): Promise<EnrolledDir> {
  const refusal = (why: string) =>
    new ConfigurationError(
      `${enrolled.dataDir} already belongs to controller ${enrolled.controllerId} on ${enrolled.server}, and ${why}. Use another --data-dir, or remove that directory to enroll this machine afresh.`
    );
  const { store, secrets } = await openState(enrolled.dataDir);
  try {
    const credential = await secrets.get(CONTROLLER_CREDENTIAL);
    if (!credential)
      throw refusal('it holds no credential here to ask Switch which workspace it is in');
    let response: Awaited<ReturnType<typeof exchangeToken>>;
    try {
      response = await exchangeToken(fetch, enrolled.server, enrolled.controllerId, credential);
    } catch (error) {
      // Revoked, or deleted in Switch: nothing runs on that credential any more.
      const gone =
        isRevoked(error) ||
        (error instanceof ControllerApiError && error.code === 'invalid_credential');
      if (!gone) throw refusedEnrollment(error);
      store.markRevoked(new Date().toISOString());
      return { ...enrolled, revoked: true };
    }
    if (!response.workspace)
      throw refusal('this Switch server does not say which workspace it is in');
    store.saveWorkspace(response.workspace, store.agentsWorkspace() !== null);
    return { ...enrolled, workspace: response.workspace };
  } finally {
    store.close();
  }
}

/** The change `set-info` asks for, checked as the server checks it. */
export function infoChange(values: { name?: string; description?: string }): ControllerInfoChange {
  if (values.name === undefined && values.description === undefined)
    throw new UsageError('set-info needs --name, --description, or both.');
  const change: ControllerInfoChange = {};
  if (values.name !== undefined) {
    const name = values.name.trim();
    if (!name) throw new UsageError('--name must not be blank.');
    if (name.length > MAX_NAME)
      throw new UsageError(`--name must be at most ${MAX_NAME} characters.`);
    change.name = name;
  }
  if (values.description !== undefined) {
    const description = values.description.trim();
    if (description.length > MAX_DESCRIPTION)
      throw new UsageError(`--description must be at most ${MAX_DESCRIPTION} characters.`);
    change.description = description || null;
  }
  return change;
}

/**
 * `allow` and `disallow`: what this device lets an agent Switch assigns it do,
 * whatever its definition asks (`device-policy.ts`). Written to the data
 * directory, where a running controller picks it up within seconds.
 */
async function devicePolicyCommand(change: 'allow' | 'disallow', args: string[]): Promise<number> {
  const { values, positionals } = parseArgs({
    args,
    options: {
      bypass: { type: 'boolean' },
      directory: { type: 'string' },
      'every-agent': { type: 'boolean' },
      'data-dir': { type: 'string' },
      workspace: { type: 'string' },
    },
    allowPositionals: true,
    strict: true,
  });
  const everyAgent = values['every-agent'] === true;
  if (positionals.length !== (everyAgent ? 0 : 1))
    throw new UsageError(`${change} takes one agent id, or --every-agent.`);
  const agentId = everyAgent ? EVERY_AGENT : positionals[0]!;
  if (!isSafeAgentId(agentId)) throw new UsageError(`'${agentId}' is not an agent id.`);
  const directory = values.directory === undefined ? null : resolve(expandHome(values.directory));
  const bypass = values.bypass === true;
  if (change === 'allow' && !bypass && directory === null)
    throw new UsageError('allow needs --bypass, --directory <dir>, or both.');
  const dataDir = await dataDirOf(values);
  await ensureDataDir(dataDir);
  const after = await changeDevicePolicy(dataDir, (before) =>
    change === 'allow'
      ? allowInPolicy(before, agentId, { bypass, directory })
      : disallowInPolicy(
          before,
          agentId,
          !bypass && directory === null ? 'all' : { bypass, directory }
        )
  );
  process.stdout.write(describeDevicePolicy(after));
  return EXIT_OK;
}

/** The device policy as `policy` and the policy commands print it. */
function describeDevicePolicy(policy: DevicePolicy): string {
  const lines = Object.entries(policy.agents).map(([agentId, grant]) => {
    const who = agentId === EVERY_AGENT ? 'every agent' : agentId;
    const what = [
      ...(grant.bypass ? ['runs without asking for approval'] : []),
      ...(grant.directories ?? []).map((directory) => `works in ${directory}`),
    ];
    return `  ${who}: ${what.join('; ')}`;
  });
  return lines.length
    ? `This device allows:\n${lines.join('\n')}\n`
    : 'This device allows no agent to run without approvals or outside its workspaces folder.\n';
}

async function showDevicePolicyCommand(args: string[]): Promise<number> {
  const { values } = parseArgs({
    args,
    options: { 'data-dir': { type: 'string' }, workspace: { type: 'string' } },
    strict: true,
  });
  process.stdout.write(describeDevicePolicy(await readDevicePolicy(await dataDirOf(values))));
  return EXIT_OK;
}

async function setInfoCommand(args: string[]): Promise<number> {
  const { values } = parseArgs({
    args,
    options: {
      name: { type: 'string' },
      description: { type: 'string' },
      'data-dir': { type: 'string' },
      workspace: { type: 'string' },
    },
    strict: true,
  });
  const change = infoChange(values);
  const { dataDir, store, secrets } = await openState(await dataDirOf(values));
  try {
    const identity = store.identity();
    if (!identity)
      throw new ConfigurationError(`${dataDir} holds no enrolled controller. Enroll it first.`);
    if (store.revokedAt())
      throw new ConfigurationError(
        `Controller ${identity.controllerId} was revoked; it has to be enrolled again.`
      );
    const credential = await secrets.get(CONTROLLER_CREDENTIAL);
    if (!credential)
      throw new ConfigurationError(
        `${dataDir} holds no controller credential (it is handed over at run time, or was removed). Change the name and description in the gateway's Devices page instead.`
      );
    const log = createLogger({
      level: process.env.SWITCH_CONTROLLER_LOG_LEVEL,
      write: (line) => process.stderr.write(line),
    });
    const client = new ControllerClient({
      fetch,
      server: identity.server,
      controllerId: identity.controllerId,
      version: VERSION,
      tokens: new AccessTokens({
        fetch,
        server: identity.server,
        controllerId: identity.controllerId,
        credential: async () => credential,
        now: Date.now,
        log,
      }),
      openWebSocket: nodeWebSocket,
    });
    const updated = await client.updateInfo(change);
    store.saveName(updated.name);
    process.stdout.write(
      `Controller ${updated.id} is now "${updated.name}"${updated.description ? `: ${updated.description}` : ', with no description'}.\n`
    );
    return EXIT_OK;
  } finally {
    store.close();
  }
}

/**
 * The PATH a provider's CLI is looked up on: this process's, then the folders
 * Switch's install commands use, so a CLI installed into one created since
 * start (`~/.local/bin` often is) is found by the next sweep, with no login
 * shell started to re-read the PATH.
 */
function providerLookupPath(): string {
  return withInstallBinDirs(process.env.PATH ?? '', homedir());
}

/**
 * Puts the login shell's PATH, and the user's own bin folders, on this
 * process's: a controller started by a service or an app has neither, and
 * would not find the provider CLIs a person installed.
 */
function pathRefresher(log: Logger): () => Promise<void> {
  return async () => {
    if (process.platform === 'win32') {
      const registry = await windowsRegistryPath(process.env);
      if (registry === null)
        log.warn(
          'Could not read the PATH from the registry; a CLI installed since this controller started may not be found',
          { path: process.env.PATH }
        );
      const current = withUserBinDirs(
        withWindowsPathEntries(process.env.PATH ?? '', registry ?? ''),
        homedir()
      );
      process.env.PATH = withWindowsGitBashDir(
        withWindowsInstallerBinDirs(
          withWindowsCodexBinDir(
            withWindowsAgyBinDir(current, process.env.LOCALAPPDATA),
            process.env.LOCALAPPDATA
          ),
          process.env.LOCALAPPDATA
        ),
        {
          localAppData: process.env.LOCALAPPDATA,
          programFiles: process.env.ProgramFiles,
          programFilesX86: process.env['ProgramFiles(x86)'],
        },
        existsSync
      );
      return;
    }
    const shell = process.env.SHELL ?? (process.platform === 'darwin' ? '/bin/zsh' : '/bin/bash');
    const path = await loginShellPath(shell, process.env.PATH ?? '');
    if (path === null)
      log.warn(
        "Could not read the login shell's PATH; provider CLIs, git and gh are looked for on this process's own",
        { shell, path: process.env.PATH }
      );
    process.env.PATH = withUserBinDirs(path ?? process.env.PATH ?? '', homedir());
  };
}

/**
 * Checks every provider as `run` would, before there is any enrollment, and
 * writes what it finds to `--out` as each check comes back, for a `run`
 * started later to take (`--provider-seed`).
 */
async function precheckCommand(args: string[], box: boolean): Promise<number> {
  const { values } = parseArgs({
    args,
    options: {
      out: { type: 'string' },
      'probe-dir': { type: 'string' },
      'shared-host-bundle': { type: 'string' },
    },
    strict: true,
  });
  if (!values.out || !values['probe-dir'])
    throw new UsageError('precheck needs --out <file> and --probe-dir <dir>.');
  const out = resolve(values.out);
  const probeDir = resolve(values['probe-dir']);
  await mkdir(probeDir, { recursive: true, mode: 0o700 });
  const log = createLogger({
    level: process.env.SWITCH_CONTROLLER_LOG_LEVEL,
    write: (line) => process.stderr.write(line),
  });
  await pathRefresher(log)();
  const sharedHostBundle = bundlePath(values['shared-host-bundle']);
  const providers = new ProviderStatuses({
    providers: PROVIDERS,
    box,
    locator: new PathProviderLocator(providerLookupPath, join(probeDir, 'version-probe')),
    runtime: {
      probe: (provider, binaryPath, cwd) =>
        probeProvider(sharedHostBundle, provider, binaryPath, cwd, process.env),
    },
    sealed: null,
    probeCwd: probeDir,
    verify: providerLoginTest(probeDir),
    now: Date.now,
    log,
    onChange: () => {},
  });
  // One write at a time, each with every result so far.
  let writing = Promise.resolve();
  const write = () => {
    writing = writing.then(() => writeProviderSeed(out, providers.results()));
    return writing;
  };
  // Setting up is when a login that is there but does not work must show.
  await Promise.all(
    PROVIDERS.map((provider) => providers.check(provider, { verify: true }).then(write))
  );
  await writing;
  return EXIT_OK;
}

async function runCommand(args: string[], box = false): Promise<number> {
  // Box mode's half of this command, loaded only in box mode.
  const boxRun = box ? await import('./box/run-box') : null;
  const { values } = parseArgs({
    args,
    options: {
      ...boxRun?.BOX_RUN_OPTIONS,
      'data-dir': { type: 'string' },
      workspace: { type: 'string' },
      'shared-host-bundle': { type: 'string' },
      'controller-id': { type: 'string' },
      server: { type: 'string' },
      name: { type: 'string' },
      'credential-stdin': { type: 'boolean' },
      'sealing-key-stdin': { type: 'boolean' },
      'env-file': { type: 'string' },
      launchd: { type: 'boolean' },
      'agent-runtime': { type: 'string' },
      'releases-dir': { type: 'string' },
      'updated-by-console': { type: 'boolean' },
      'no-self-update': { type: 'boolean' },
      'provider-seed': { type: 'string' },
      // The data folder the device id names, where it is not `--data-dir`:
      // Switch Console's own, holding one data directory per server.
      'device-root': { type: 'string' },
    },
    strict: true,
  });
  const agentRuntime = values['agent-runtime'] ?? 'default';
  if (agentRuntime !== 'default' && agentRuntime !== 'separate-user')
    throw new UsageError('--agent-runtime must be default or separate-user.');
  if (agentRuntime === 'separate-user' && values['releases-dir'] !== undefined)
    throw new UsageError(
      '--releases-dir is for a service of your user; agents as users of their own read it from their setup.'
    );
  const releasesDir = values['releases-dir'] ? resolve(values['releases-dir']) : null;
  if (values['updated-by-console'] && releasesDir !== null)
    throw new UsageError(
      '--updated-by-console and --releases-dir disagree: a controller Switch Console updates installs no releases of its own.'
    );
  // Before anything reads the environment: the agents inherit it.
  const fromFile = values['env-file'] ? await readEnvFile(resolve(values['env-file'])) : {};
  Object.assign(process.env, fromFile);
  const boxFlags = boxRun ? boxRun.boxRunFlags(values) : null;
  if (boxRun && boxFlags) boxRun.checkBoxRunFlags(boxFlags, agentRuntime, process.env);
  const selfUpdateOff = selfUpdateTurnedOff(values['no-self-update'] === true, process.env);
  const controllerId = values['controller-id'];
  if ((controllerId === undefined) !== (values.server === undefined))
    throw new UsageError('--controller-id and --server adopt an identity together; pass both.');
  if (values.name !== undefined && controllerId === undefined)
    throw new UsageError('--name names an identity adopted with --controller-id and --server.');
  const log = createLogger({
    level: process.env.SWITCH_CONTROLLER_LOG_LEVEL,
    write: (line) => process.stderr.write(line),
  });
  // Box mode turns on only the box's own behaviour; with it off, this controller runs exactly as before.
  if (box) log.info('Running in box mode.');
  // Read again on every provider recheck, so a CLI installed since start is found.
  const refreshPath = pathRefresher(log);
  await refreshPath();
  const providerSeed = values['provider-seed']
    ? await readProviderSeed(resolve(values['provider-seed']), log)
    : [];
  const handedOver = values['credential-stdin']
    ? handover(
        await readCredential(process.stdin, CREDENTIAL_STDIN_TIMEOUT_MS),
        values['sealing-key-stdin'] === true
      )
    : null;
  const sharedHostBundle = bundlePath(values['shared-host-bundle']);
  const { dataDir, layout, store, secrets: fileSecrets } = await openState(await dataDirOf(values));
  let separateUsers: SeparateUsersConfig | null = null;
  if (agentRuntime === 'separate-user') {
    try {
      separateUsers = await loadSeparateUsersConfig(currentUid(), dataDir);
      assertControllerCanRunSeparateUsers(separateUsers);
    } catch (error) {
      store.close();
      throw error;
    }
  }
  const secrets =
    handedOver === null
      ? fileSecrets
      : new MemorySecretStore(
          {
            [CONTROLLER_CREDENTIAL]: handedOver.credential,
            ...(handedOver.sealingKey ? { [SEALING_KEY]: handedOver.sealingKey } : {}),
          },
          'handed over on stdin'
        );
  const stop = new AbortController();
  const onSignal = (signal: NodeJS.Signals | 'a stop request') => {
    log.info(`Received ${signal}; stopping this controller's agents and exiting.`);
    stop.abort();
  };
  for (const signal of SIGNALS) process.once(signal, onSignal);
  // Windows has no signal a parent can send that is caught here, so Console
  // asks over the IPC channel it starts this controller with.
  const rechecks = new ProviderRechecks();
  // Agents running as users of their own are contained by their units, and a
  // box's agents by the box; the device policy is for agents that run as this
  // controller's user on a person's own machine.
  const devicePolicy = separateUsers || box ? null : new DevicePolicySource(dataDir, log);
  await devicePolicy?.refresh();
  const onMessage = (message: unknown) => {
    if (isStopMessage(message)) onSignal('a stop request');
    if (isDevicePolicyChangedMessage(message))
      void devicePolicy?.refresh().catch((error: unknown) =>
        log.error('Could not read what this device allows its agents', {
          error: errorMessage(error),
        })
      );
    if (isProviderRecheckRequest(message)) {
      const reply = (error: string | null) => {
        const answer: ProviderRecheckReply = {
          kind: PROVIDER_RECHECKED_KIND,
          id: message.id,
          error,
        };
        process.send?.(answer);
      };
      rechecks.run().then(
        () => reply(null),
        (error: unknown) => {
          log.warn('Could not check the providers again on request', {
            error: errorMessage(error),
          });
          reply(errorMessage(error));
        }
      );
    }
  };
  process.on('message', onMessage);
  process.channel?.unref();
  if (Object.keys(fromFile).length)
    log.info("Read the agents' environment from a file", {
      file: values['env-file'],
      names: Object.keys(fromFile),
    });
  // A controller Switch Console runs (its own, handed its credential on stdin,
  // or one it starts on an SSH host) is updated with Console, not by itself.
  const updatedBy: UpdatedBy =
    handedOver !== null || values['updated-by-console'] === true ? 'console' : 'self';
  if (updatedBy === 'self') void announceUpdate(log, dataDir);
  try {
    // Before any agent host starts: each reads it, and passes it to the
    // session hosts it starts.
    if (!process.env[SDK_SESSIONS_DIR_ENV]) {
      const sessionsDir = await controllerSessionsDir({
        dataDir,
        named:
          values['data-dir'] !== undefined ||
          Boolean(process.env[DATA_DIR_ENV]) ||
          deviceRoot(dataDir) !== dataDir,
        runByConsole: updatedBy === 'console',
      });
      if (sessionsDir !== null) {
        process.env[SDK_SESSIONS_DIR_ENV] = sessionsDir;
        log.info("Keeping agent sessions in this controller's data directory", {
          dir: sessionsDir,
        });
      }
    }
    // The start guard (`start-guard.ts`) covers a controller run by the
    // systemd user unit install-service wrote, which passes --releases-dir.
    const guarded =
      updatedBy === 'self' &&
      !selfUpdateOff &&
      releasesDir !== null &&
      separateUsers === null &&
      process.platform === 'linux' &&
      Boolean(process.env.INVOCATION_ID);
    if (releasesDir !== null)
      await dropStalePendingUpdate({
        releasesDir,
        database: layout.database,
        version: VERSION,
        log,
      });
    const selfUpdate =
      updatedBy === 'self'
        ? new SelfUpdater({
            version: VERSION,
            installer: selfUpdateOff
              ? unavailableInstaller(SELF_UPDATE_OFF)
              : await installerFor(
                  separateUsers,
                  releasesDir,
                  updateNpm(dataDir),
                  process.platform,
                  log
                ),
            download: (release, signal) =>
              downloadVerified({
                fetch,
                release,
                keys: TRUSTED_RELEASE_KEYS,
                dir: updatesDir(dataDir),
                maxBytes: MAX_PACKAGE_BYTES,
                signal,
              }),
            attempts: {
              last: () => store.updateAttempt(),
              save: (attempt) => store.saveUpdateAttempt(attempt),
            },
            guard:
              guarded && releasesDir !== null
                ? systemdStartGuard({
                    unit: serviceIdentity(dataDir).unit,
                    unitDir: systemdUserDir(process.env, homedir()),
                    releasesDir,
                    dataDir,
                    database: layout.database,
                    node: process.execPath,
                    path: process.env.PATH ?? '/usr/local/bin:/usr/bin:/bin',
                    pid: process.pid,
                    snapshot: (path) => store.snapshotTo(path),
                    quickCheck: storeQuickCheck,
                    systemctl: userSystemctl,
                    bootId: readBootId,
                    log,
                    now: Date.now,
                  })
                : null,
            supervised: isSupervised(separateUsers, values.launchd === true, process.env),
            log,
            now: Date.now,
          })
        : null;
    // Switch Console starts its controllers again when they end on their own.
    const supervised =
      updatedBy === 'console' || isSupervised(separateUsers, values.launchd === true, process.env);
    if (controllerId !== undefined && values.server !== undefined) {
      const previousServer = store.identity()?.server;
      const adopted = adoptIdentity(
        store,
        {
          controllerId,
          server: values.server,
          name: values.name ?? hostname(),
          now: new Date(),
        },
        dataDir
      );
      if (adopted === 'adopted')
        log.info('Adopted an identity enrolled elsewhere', {
          controllerId,
          dataDir,
        });
      if (adopted === 'server_changed')
        log.warn('The server URL changed; this controller now talks to the new one', {
          controllerId,
          from: previousServer,
          to: store.identity()?.server,
        });
    }
    // A login check cut off by the box controller stopping left a copy of the login.
    if (box) await clearLeftLoginChecks(dataDir);
    const codexTemplate = separateUsers ? await codexTemplateInstalled(separateUsers.uid) : false;
    if (separateUsers && !codexTemplate)
      log.warn(
        'The setup has no unit template for Codex agents, so they run as the one other agents do. Run the setup again to give each its own.'
      );
    const boxParts =
      boxRun && boxFlags
        ? await boxRun.prepareBoxRun({
            flags: boxFlags,
            agentRuntime,
            dataDir,
            layout,
            env: process.env,
            log,
            rechecks,
          })
        : null;
    const exit = await runController(
      {
        store,
        secrets,
        runtime: (openStream, workspaces, restartNotice?: (agentId: string) => RestartNotice) =>
          boxParts?.splitRuntime?.(openStream, workspaces, restartNotice) ??
          (separateUsers
            ? new SystemdRuntime({
                config: separateUsers,
                store,
                systemctl,
                env: process.env,
                log,
                now: Date.now,
                codexTemplate,
              })
            : new AgentRuntimes(
                new InProcessRuntime({
                  layout,
                  workspaces,
                  bundlePath: sharedHostBundle,
                  openStream,
                  log,
                  crashBackoffMs: 2_000,
                  // Box mode's half: owner markers and restart notices (`InProcessBox`).
                  box: boxParts ? boxParts.inProcess(restartNotice) : null,
                  devicePolicy,
                }),
                new DetachedRuntime({
                  layout,
                  bundlePath: sharedHostBundle,
                  ...boxParts?.detached,
                })
              )),
        locator: new PathProviderLocator(providerLookupPath, join(dataDir, 'version-probe')),
        // Agents running as users of their own sign in as those users, which
        // a test prompt from the controller's user would not show.
        // Nor on a split box, where a provider's CLI never runs as the controller's user.
        verifyLogin:
          agentRuntime === 'default' && (boxParts?.verifyLogin ?? true)
            ? providerLoginTest(dataDir)
            : undefined,
        rechecks,
        refreshPath,
        providerSeed,
        tools: () => toolStatuses(process.env.PATH, process.platform, cliToolsBase()),
        fetch,
        openWebSocket: nodeWebSocket,
        log,
        dataDir,
        // Each agent sees its own directory at the same path: an agent named
        // no directory works in a folder of its own there.
        workspacesFor: separateUsers
          ? () => unitAgentRoot(separateUsers)
          : (boxParts?.workspacesFor ??
            ((server) => serverWorkspacesDir(server, store.agentsWorkspace()))),
        devicePolicy,
        tellConsentNeeds: process.send
          ? (needs) => {
              const message: DeviceConsentNeededMessage = {
                kind: DEVICE_CONSENT_NEEDED_KIND,
                needs,
              };
              process.send?.(message);
            }
          : undefined,
        version: VERSION,
        // A box never sends a device id. Upstream's id lets Switch hand a
        // re-enrolling controller the device it was before, with its agents; a
        // box stays one device through the credential on its volume, and
        // adopting an earlier device could give back a paused or deleted
        // machine's agents past hosted agents v2's own re-enrolment.
        deviceId: box
          ? null
          : await readDeviceId(SYSTEM_SOURCES, values['device-root'] ?? deviceRoot(dataDir)),
        updatedBy,
        selfUpdate,
        ...(releasesDir !== null
          ? {
              confirmUpdate: () =>
                confirmPendingUpdate({
                  releasesDir,
                  database: layout.database,
                  version: VERSION,
                  log,
                }),
            }
          : {}),
        supervised,
        box,
        ...(boxParts ? { boxDeps: boxParts.deps } : {}),
        now: Date.now,
        random: Math.random,
        timing: DEFAULT_TIMING,
      },
      stop.signal
    );
    return EXIT_CODE_FOR[exit];
  } finally {
    for (const signal of SIGNALS) process.off(signal, onSignal);
    process.off('message', onMessage);
    store.close();
  }
}

/** The sealing key's fingerprint for `status`, or why there is none to show. */
async function loginKeyLine(secrets: SecretStore): Promise<string> {
  try {
    const publicKey = await savedSealingPublicKey(secrets);
    return publicKey === null
      ? 'none here (made when the controller next runs, if its credential is kept here)'
      : sealingKeyFingerprint(publicKey);
  } catch (error) {
    return `could not be read: ${errorMessage(error)}`;
  }
}

async function sealingKeyCommand(args: string[]): Promise<number> {
  const { values } = parseArgs({
    args,
    options: { 'data-dir': { type: 'string' }, workspace: { type: 'string' } },
    strict: true,
  });
  const { store, secrets } = await openState(await dataDirOf(values));
  try {
    const publicKey = await savedSealingPublicKey(secrets);
    process.stdout.write(
      `${JSON.stringify({
        publicKey,
        fingerprint: publicKey === null ? null : sealingKeyFingerprint(publicKey),
      })}\n`
    );
    return EXIT_OK;
  } finally {
    store.close();
  }
}

async function statusCommand(args: string[], box: boolean): Promise<number> {
  // Box mode's half of this command (the live status), loaded only in box mode.
  const boxRun = box ? await import('./box/run-box') : null;
  const { values } = parseArgs({
    args,
    options: {
      'data-dir': { type: 'string' },
      workspace: { type: 'string' },
      'shared-host-bundle': { type: 'string' },
      ...boxRun?.BOX_STATUS_OPTIONS,
    },
    strict: true,
  });
  if (boxRun) {
    const flags = boxRun.boxStatusFlags(values);
    if (flags.live || flags.json) return boxRun.boxStatusCommand(flags, process.env);
    if (flags['live-dir'] || flags.since)
      throw new ConfigurationError('--live-dir and --since go with --live or --json.');
  }
  const { dataDir, layout, store, secrets } = await openState(await dataDirOf(values));
  try {
    const separateUsers = await separateUsersConfigHere(dataDir);
    const separateRuntime = separateUsers
      ? new SystemdRuntime({
          config: separateUsers,
          store,
          systemctl,
          env: process.env,
          log: createLogger({
            level: 'error',
            write: (line) => process.stderr.write(line),
          }),
          now: Date.now,
          codexTemplate: await codexTemplateInstalled(separateUsers.uid),
        })
      : null;
    const out: string[] = [`Data directory: ${dataDir}`];
    if (separateUsers)
      out.push(
        `Agents:         each as a user of its own, in ${separateUsers.agentsDir} (${separateUserNames(separateUsers.uid).controllerUnit})`
      );
    const identity = store.identity();
    if (!identity) {
      out.push('Not enrolled.');
      process.stdout.write(`${out.join('\n')}\n`);
      return 1;
    }
    out.push(
      `Controller:     ${identity.controllerId} ("${identity.name}")`,
      `Server:         ${identity.server}`,
      `Enrolled at:    ${identity.enrolledAt}`,
      `Secret store:   ${secrets.description}`,
      `Login key:      ${await loginKeyLine(secrets)}`
    );
    const relayPort = store.relayPort();
    out.push(
      `Relay:          ${relayPort === null ? 'never started' : `http://127.0.0.1:${relayPort} (where agents were last pointed)`}`
    );
    const revokedAt = store.revokedAt();
    if (revokedAt) out.push(`Revoked at:     ${revokedAt}`);
    else if (!(await secrets.get(CONTROLLER_CREDENTIAL)))
      out.push('Credential:     not in this data directory (missing, or handed over at run time)');
    const cached = store.cachedAssignment();
    if (cached.kind === 'none') {
      out.push('Assignment:     not pulled yet');
      process.stdout.write(`${out.join('\n')}\n`);
      return 0;
    }
    if (cached.kind === 'unreadable') {
      out.push(
        `Assignment:     saved by an earlier version and not readable by this one (${cached.detail}); pulled again when the controller next runs`
      );
      process.stdout.write(`${out.join('\n')}\n`);
      return 0;
    }
    out.push(
      `Assignment:     revision ${cached.assignment.revision}, ${cached.assignment.agents.length} agent(s)`
    );
    const context: DefinitionContext = {
      dataDir,
      workspaces: separateUsers
        ? unitAgentRoot(separateUsers)
        : serverWorkspacesDir(identity.server, store.agentsWorkspace()),
      policy: separateUsers || box ? null : await readDevicePolicy(dataDir),
    };
    for (const entry of cached.assignment.agents) {
      const row = store.agent(entry.agent_id);
      let observation = emptyObservation();
      let unreadable: string | null = null;
      if (!definitionProblem(entry, { ...context, offered: providersFor(box) })) {
        if (separateRuntime)
          observation = await separateRuntime.observe(entry.agent_id).catch((error: unknown) => {
            unreadable = errorMessage(error);
            return emptyObservation();
          });
        else
          observation = await observeOnDisk(
            layout,
            entry.agent_id,
            boxRun ? boxRun.statusObserveBox() : null
          );
      }
      // Whether events flow is the running controller's to know; this reads only disk.
      const mapped = mapAgentProcess({
        assignment: entry,
        row,
        observation,
        relayAttached: false,
        nowMs: Date.now(),
      });
      out.push(
        '',
        `  ${entry.definition.name} (${entry.agent_id})`,
        `    provider ${entry.definition.provider}, desired ${entry.desired_state}, revision ${entry.revision}, applied ${row?.appliedRevision ?? 'never'}`,
        unreadable && separateUsers
          ? `    ${await unitSummary(separateUsers, store.agentUser(entry.agent_id))}; the rest needs the agents' group (${unreadable})`
          : `    ${mapped.process}${mapped.reason ? ` [${mapped.reason}]` : ''}${mapped.detail ? `: ${mapped.detail}` : ''}`
      );
    }
    process.stdout.write(`${out.join('\n')}\n`);
    return 0;
  } finally {
    store.close();
  }
}

/** Logs that a newer release exists; a check that fails says so at debug and changes nothing. */
export async function announceUpdate(
  log: Logger,
  dataDir: string,
  version: string = VERSION,
  fetchImpl: typeof fetch = fetch
): Promise<void> {
  // The check knows only stable releases, which a development build always
  // ranks below although they are older code: it would always offer one.
  if (releaseLine(version) === 'prerelease') return;
  try {
    const latest = await latestRelease(fetchImpl, releasesRepository(process.env));
    if (latest && isNewer(latest.version, version))
      log.warn(
        `switch-agent-controller ${latest.version} is available (this is ${version}). Install it with: switch-agent-controller update${controllerFlags(dataDir)}`
      );
  } catch (error) {
    log.debug('Could not check for a newer release', {
      error: errorMessage(error),
    });
  }
}

/** `install-release`: see `installRelease`. Prints the CLI it installed. */
async function installReleaseCommand(args: string[]): Promise<number> {
  const { values } = parseArgs({
    args,
    options: {
      prefix: { type: 'string' },
      version: { type: 'string' },
      url: { type: 'string' },
      sha256: { type: 'string' },
    },
    strict: true,
  });
  if (!values.prefix)
    throw new UsageError('install-release needs --prefix <dir>, --version, --url and --sha256.');
  const { release, problem } = readControllerRelease({
    version: values.version,
    url: values.url,
    sha256: values.sha256,
  });
  if (!release) throw new UsageError(`install-release: ${problem ?? 'no release given'}.`);
  const cli = await installRelease({
    release,
    prefix: resolve(values.prefix),
    npm: { run: runInstallCommand, node: process.execPath, env: process.env },
    download: (named, dir) =>
      downloadVerified({
        fetch,
        release: named,
        keys: TRUSTED_RELEASE_KEYS,
        dir,
        maxBytes: MAX_PACKAGE_BYTES,
        signal: null,
      }),
  });
  process.stdout.write(`${cli}\n`);
  return EXIT_OK;
}

/** `systemctl --user`, for the service of this user's that runs the controller. */
const userSystemctl: UserSystemctl = (args) => systemctl(['--user', ...args]);

/**
 * `start-guard`, which the unit a controller arms before switching releases
 * runs (`start-guard.ts`): not for people.
 */
async function startGuardCommand(args: string[]): Promise<number> {
  const { values } = parseArgs({
    args,
    options: {
      unit: { type: 'string' },
      'data-dir': { type: 'string' },
      'releases-dir': { type: 'string' },
      attempt: { type: 'string' },
    },
    strict: true,
  });
  const { unit, attempt } = values;
  if (!unit || !values['data-dir'] || !values['releases-dir'] || !attempt)
    throw new UsageError(
      'start-guard needs --unit, --data-dir, --releases-dir and --attempt; it is run by the unit a controller arms before an update.'
    );
  const dataDir = resolve(values['data-dir']);
  const database = dataLayout(dataDir).database;
  const log = createLogger({
    level: process.env.SWITCH_CONTROLLER_LOG_LEVEL,
    write: (line) => process.stderr.write(line),
  });
  const outcome = await runStartGuard({
    unit,
    unitDir: systemdUserDir(process.env, homedir()),
    releasesDir: resolve(values['releases-dir']),
    database,
    systemctl: userSystemctl,
    ownSchema: STORE_SCHEMA_VERSION,
    schemaOf: storeSchemaVersion,
    quickCheck: storeQuickCheck,
    hasIdentity: (path) => ControllerStore.peek(path) !== null,
    saveAttempt: (saved) => {
      const store = ControllerStore.open(database);
      try {
        store.saveUpdateAttempt(saved);
      } finally {
        store.close();
      }
    },
    log,
    now: Date.now,
    monotonic: () => performance.now(),
    sleep: (ms) => new Promise((done) => setTimeout(done, ms)),
    attempt,
    boot: await readBootId(),
  });
  log.info(
    {
      confirmed: 'The update is confirmed; the start guard is done',
      superseded: "Another update's start guard is in charge now",
      reverted: 'Undid the update',
    }[outcome],
    { unit }
  );
  return EXIT_OK;
}

/** Where downloaded releases and npm's cache go: the controller's own data directory. */
function updatesDir(dataDir: string): string {
  return join(dataDir, 'updates');
}

function updateNpm(dataDir: string): NpmSetup {
  return {
    run: runInstallCommand,
    node: process.execPath,
    cacheDir: join(updatesDir(dataDir), 'npm-cache'),
    env: process.env,
  };
}

/**
 * Whether exiting with `EXIT_RESTARTING` starts this controller again: the
 * separate-users runtime only runs as its system service, `--launchd` is the
 * launchd agent, and systemd sets `INVOCATION_ID` for what it runs (whose
 * `Restart=on-failure` restarts a non-zero exit).
 */
export function isSupervised(
  separateUsers: SeparateUsersConfig | null,
  launchd: boolean,
  env: NodeJS.ProcessEnv
): boolean {
  return separateUsers !== null || launchd || Boolean(env.INVOCATION_ID);
}

/** How this controller installs a release for itself, as it was installed. */
export async function installerFor(
  separateUsers: SeparateUsersConfig | null,
  releasesDir: string | null,
  npm: NpmSetup,
  platform: NodeJS.Platform,
  log?: Logger
): Promise<ReleaseInstaller> {
  if (platform === 'win32')
    return unavailableInstaller(
      'This controller updates itself on Linux and macOS only. On Windows, install the release Switch names by hand and start the controller again.'
    );
  if (separateUsers)
    return separateUsers.releasesDir
      ? new ReleasesDirInstaller({
          npm,
          releasesDir: separateUsers.releasesDir,
          ...(log ? { log } : {}),
        })
      : unavailableInstaller(
          'The setup for agents as users of their own predates releases directories; run sudo switch-agent-controller install-service --separate-users again so this controller can update itself.'
        );
  if (releasesDir) {
    const current = await readCurrent(releasesDir);
    return current.kind === 'link'
      ? new ReleasesDirInstaller({ npm, releasesDir, ...(log ? { log } : {}) })
      : unavailableInstaller(
          `--releases-dir ${releasesDir} has no current link, which install-service makes; run switch-agent-controller install-service again so this controller can update itself.`
        );
  }
  const cli = cliPath();
  const prefix = installPrefix(cli);
  if (!prefix)
    return unavailableInstaller(
      `This controller runs from ${cli}, not an npm install (a checkout?), so it does not update itself.`
    );
  if (await isManagedRelease(prefix))
    return unavailableInstaller(
      `This controller runs from ${prefix}, a releases directory, but without --releases-dir, which the service install-service sets up passes; only that service installs releases there.`
    );
  return new PrefixInstaller({ npm, prefix, cli });
}

/** The CLI file this process runs, through any npm bin link, as a service names it. */
function cliPath(): string {
  const entry = process.argv[1];
  if (!entry) throw new ConfigurationError('Cannot tell which file this CLI runs from.');
  return realpathSync(entry);
}

async function installServiceCommand(args: string[]): Promise<number> {
  const { values } = parseArgs({
    args,
    options: {
      'data-dir': { type: 'string' },
      workspace: { type: 'string' },
      'env-file': { type: 'string' },
      'shared-host-bundle': { type: 'string' },
      'separate-users': { type: 'boolean' },
      user: { type: 'string' },
      'agents-dir': { type: 'string' },
      'agent-users': { type: 'string' },
      'no-block': { type: 'boolean' },
      'releases-dir': { type: 'string' },
    },
    strict: true,
  });
  if (values['separate-users']) return installSeparateUsersCommand(values);
  for (const flag of ['user', 'agents-dir', 'agent-users', 'no-block', 'releases-dir'] as const)
    if (values[flag] !== undefined)
      throw new UsageError(`--${flag} is for install-service --separate-users.`);
  const envFile = values['env-file'] ? resolve(values['env-file']) : null;
  // Read now, so a broken file fails here rather than in the service.
  if (envFile) await readEnvFile(envFile);
  const sharedHostBundle = values['shared-host-bundle']
    ? bundlePath(values['shared-host-bundle'])
    : null;
  const { dataDir, store } = await openState(await dataDirOf(values));
  let argument: string | null;
  try {
    const identity = store.identity();
    if (!identity)
      throw new ConfigurationError(
        `${dataDir} is not enrolled. Enroll first: switch-agent-controller enroll --server <url> --code <code>`
      );
    argument = workspaceArgument({ server: identity.server, workspace: store.workspace() });
  } finally {
    store.close();
  }
  const cli = cliPath();
  const releases = await planServiceReleases(cli, serviceReleasesDir(dataDir));
  const releasesNote = releases
    ? await ensureReleases({
        releasesDir: releases.dir,
        prefix: releases.prefix,
        version: VERSION,
        owner: null,
      })
    : `This controller runs from ${cli}, not an npm install (a checkout?), so it does not update itself.`;
  const report = await installService(
    {
      node: process.execPath,
      cli: releases ? throughCurrent(releases.dir, releases.prefix, cli) : cli,
      dataDir,
      workspace: argument ? { dataDir: deviceRoot(dataDir), argument } : null,
      envFile,
      sharedHostBundle:
        releases && sharedHostBundle
          ? throughCurrent(releases.dir, releases.prefix, sharedHostBundle)
          : sharedHostBundle,
      releasesDir: releases?.dir ?? null,
      path: process.env.PATH ?? '/usr/local/bin:/usr/bin:/bin',
    },
    runSecretCommand
  );
  process.stdout.write(
    [`Installed and started: ${report.file}`, ...report.notes, releasesNote, ''].join('\n')
  );
  return EXIT_OK;
}

/** Where a service of the user's keeps the releases it installs for itself. */
function serviceReleasesDir(dataDir: string): string {
  return join(dataDir, 'releases');
}

/**
 * The releases directory a service of the user's runs through, for the
 * controller at `cli`, and the npm prefix that controller came from; null
 * when it is not an npm install (a checkout), which cannot have one.
 */
export async function planServiceReleases(
  cli: string,
  dir: string
): Promise<{ dir: string; prefix: string } | null> {
  const prefix = installPrefix(cli);
  if (!prefix) return null;
  if ((await isManagedRelease(prefix)) && resolve(dirname(prefix)) !== resolve(dir))
    throw new ConfigurationError(
      `This controller runs from ${prefix}, the releases directory of another setup. Run install-service with the controller npm installed (switch-agent-controller on your PATH).`
    );
  return { dir, prefix };
}

async function installSeparateUsersCommand(values: {
  'data-dir'?: string;
  workspace?: string;
  'env-file'?: string;
  'shared-host-bundle'?: string;
  user?: string;
  'agents-dir'?: string;
  'agent-users'?: string;
  'no-block'?: boolean;
  'releases-dir'?: string;
}): Promise<number> {
  const user = values.user ?? process.env.SUDO_USER;
  if (!user)
    throw new UsageError(
      'install-service --separate-users needs --user <name>, the user the controller runs as, when not run through sudo.'
    );
  const agentUsers =
    values['agent-users'] === undefined ? DEFAULT_AGENT_USERS : Number(values['agent-users']);
  if (!Number.isInteger(agentUsers) || agentUsers < 1 || agentUsers > MAX_AGENT_USERS)
    throw new UsageError(`--agent-users must be a whole number from 1 to ${MAX_AGENT_USERS}.`);
  const envFile = values['env-file'] ? resolve(values['env-file']) : null;
  if (envFile) await readEnvFile(envFile);
  const report = await installSeparateUsers(
    {
      user,
      dataDir: values['data-dir'] ? resolve(values['data-dir']) : null,
      workspace: values.workspace,
      agentsDir: values['agents-dir'] ? resolve(values['agents-dir']) : null,
      agentUsers,
      node: process.execPath,
      cli: cliPath(),
      bundle: bundlePath(values['shared-host-bundle']),
      version: VERSION,
      releasesDir: values['releases-dir'] ? resolve(values['releases-dir']) : null,
      envFile,
      path: process.env.PATH ?? '/usr/local/bin:/usr/bin:/bin',
      noBlock: values['no-block'] === true,
    },
    runSecretCommand
  );
  process.stdout.write(['Agents now run as users of their own.', ...report.notes, ''].join('\n'));
  return EXIT_OK;
}

async function uninstallServiceCommand(args: string[]): Promise<number> {
  const { values } = parseArgs({
    args,
    options: {
      'data-dir': { type: 'string' },
      workspace: { type: 'string' },
      'separate-users': { type: 'boolean' },
      user: { type: 'string' },
    },
    strict: true,
  });
  if (values['separate-users']) {
    const user = values.user ?? process.env.SUDO_USER;
    if (!user)
      throw new UsageError(
        'uninstall-service --separate-users needs --user <name> when not run through sudo.'
      );
    const report = await uninstallSeparateUsers(user, runSecretCommand);
    process.stdout.write(
      ['Removed the setup for agents as users of their own.', ...report.notes, ''].join('\n')
    );
    return EXIT_OK;
  }
  if (values.user !== undefined)
    throw new UsageError('--user is for uninstall-service --separate-users.');
  const dataDir = await dataDirOf(values);
  const removed = await uninstallService(dataDir, runSecretCommand);
  const releasesDir = serviceReleasesDir(dataDir);
  const current = await readCurrent(releasesDir);
  if (current.kind !== 'missing') await rm(releasesDir, { recursive: true, force: true });
  process.stdout.write(
    [
      removed ? 'Stopped and removed the service.' : 'No service was installed.',
      ...(current.kind !== 'missing'
        ? [`Removed the releases it installed for itself, in ${releasesDir}.`]
        : []),
      '',
    ].join('\n')
  );
  return EXIT_OK;
}

async function doctorCommand(args: string[]): Promise<number> {
  const { values } = parseArgs({
    args,
    options: {
      'data-dir': { type: 'string' },
      workspace: { type: 'string' },
      'shared-host-bundle': { type: 'string' },
      'env-file': { type: 'string' },
    },
    strict: true,
  });
  // The agents' environment, as `run` would have it: a provider signed in by a
  // key or token there reads as signed in here too.
  if (values['env-file'])
    Object.assign(process.env, await readEnvFile(resolve(values['env-file'])));
  const { dataDir, store, secrets } = await openState(await dataDirOf(values));
  const locator = new PathProviderLocator(providerLookupPath, join(dataDir, 'version-probe'));
  try {
    const separateUsers = await separateUsersConfigHere(dataDir);
    const separateRuntime = separateUsers
      ? new SystemdRuntime({
          config: separateUsers,
          store,
          systemctl,
          env: process.env,
          log: createLogger({
            level: 'error',
            write: (line) => process.stderr.write(line),
          }),
          now: Date.now,
          codexTemplate: await codexTemplateInstalled(separateUsers.uid),
        })
      : null;
    const checks = await runDoctor({
      version: VERSION,
      nodeVersion: process.version,
      platform: process.platform,
      flags: controllerFlags(dataDir),
      dataDir,
      identity: store.identity(),
      revokedAt: store.revokedAt(),
      secrets,
      bundle: () => bundlePath(values['shared-host-bundle']),
      exchange: (server, controllerId, credential) =>
        exchangeToken(fetch, server, controllerId, credential),
      locate: (provider) => locator.locate(provider),
      probe: (bundle, provider, binary) =>
        separateRuntime
          ? separateRuntime.probe(provider, binary, dataDir, null)
          : probeProvider(bundle, provider, binary, dataDir, process.env),
      service: () =>
        separateUsers
          ? systemServiceState(separateUserNames(separateUsers.uid).controllerUnit)
          : serviceState(dataDir, runSecretCommand),
      separateUsers: separateUsers && {
        agentsDir: separateUsers.agentsDir,
        agentUsers: separateUsers.agentUsers,
        controllerUnit: separateUserNames(separateUsers.uid).controllerUnit,
      },
      latest: () => latestRelease(fetch, releasesRepository(process.env)),
    });
    process.stdout.write(`${formatChecks(checks)}\n`);
    return checks.some((check) => check.status === 'fail') ? 1 : EXIT_OK;
  } finally {
    store.close();
  }
}

export async function updateCommand(args: string[], version: string = VERSION): Promise<number> {
  const { values } = parseArgs({
    args,
    options: {
      check: { type: 'boolean' },
      'data-dir': { type: 'string' },
      workspace: { type: 'string' },
    },
    strict: true,
  });
  if (releaseLine(version) === 'prerelease')
    throw new ConfigurationError(
      `This is a development build, ${version}: it follows the development build its Switch server names, and update installs only stable releases, which are older code than this build. To move this machine to a stable release, install it by hand with npm (npm install --global <the release's .tgz URL>) and run switch-agent-controller install-service again.`
    );
  const latest = await latestRelease(fetch, releasesRepository(process.env));
  if (!latest) {
    process.stdout.write('No switch-agent-controller release is published yet.\n');
    return 1;
  }
  if (!isNewer(latest.version, version)) {
    process.stdout.write(`This is the latest release, ${version}.\n`);
    return EXIT_OK;
  }
  if (values.check) {
    process.stdout.write(
      `${latest.version} is available (this is ${version}). Install it with: switch-agent-controller update${await updateFlags(values)}\n`
    );
    return EXIT_OK;
  }
  const prefix = installPrefix(cliPath());
  if (prefix && (await isManagedRelease(prefix)))
    throw new ConfigurationError(
      `This controller runs from ${prefix}, a releases directory install-service set up: it installs the release Switch names itself, once no session is mid-turn. To install another by hand, install it with npm and run install-service again.`
    );
  assertTrustedKeys(TRUSTED_RELEASE_KEYS);
  const dataDir = await dataDirOf(values);
  process.stdout.write(`Installing ${latest.version} from ${latest.packageUrl}\n`);
  const { file, sha256 } = await downloadPackage({
    fetch,
    url: latest.packageUrl,
    dir: updatesDir(dataDir),
    maxBytes: MAX_PACKAGE_BYTES,
    signal: null,
  });
  const keyId = await verifyDownloadedRelease({
    fetch,
    file,
    url: latest.packageUrl,
    version: latest.version,
    sha256,
    keys: TRUSTED_RELEASE_KEYS,
    signal: null,
  });
  process.stdout.write(`The package is signed with trusted release key ${keyId}.\n`);
  try {
    await npmInstall(updateNpm(dataDir), prefix, file, null);
  } catch (error) {
    throw new Error(
      `${errorMessage(error)}\nIf npm could not write where the controller is installed, install it again with the installer, which falls back to ~/.local.`
    );
  } finally {
    await rm(file, { force: true });
  }
  const releasesDir = serviceReleasesDir(dataDir);
  if (prefix && (await readCurrent(releasesDir)).kind === 'link')
    process.stdout.write(
      `${await ensureReleases({ releasesDir, prefix, version: latest.version, owner: null })}\n`
    );
  if ((await serviceState(dataDir, runSecretCommand)) === 'running') {
    await restartService(dataDir, runSecretCommand);
    process.stdout.write(`Installed ${latest.version} and restarted the service.\n`);
  } else process.stdout.write(`Installed ${latest.version}.\n`);
  return EXIT_OK;
}

/**
 * Box mode (`box-mode.ts` in agent-providers), from `--box` anywhere on the command line and the box image's marker,
 * for every command: either without the other refuses. Returns the arguments without `--box`, so each command's own
 * parsing is as it was.
 */
export function boxModeFrom(
  args: string[],
  inBox: boolean = insideBox()
): { box: boolean; rest: string[] } {
  const rest = args.filter((arg) => arg !== '--box');
  try {
    return {
      box: resolveControllerBoxMode(rest.length !== args.length, inBox),
      rest,
    };
  } catch (error) {
    if (error instanceof BoxModeMismatch) throw new UsageError(error.message);
    throw error;
  }
}

export async function main(argv: string[], inBox: boolean = insideBox()): Promise<number> {
  const [command, ...given] = argv;
  try {
    const { box, rest } = boxModeFrom(given, inBox);
    if (box) {
      const boxRun = await import('./box/run-box');
      // Before anything is started: no child may inherit the gateway's proxy password.
      boxRun.takeBoxGatewayProxy(process.env);
      // The agents container's pid 1 on boxes where the controller runs as its own user.
      if (command === 'launcher')
        return await boxRun.runBoxLauncher(rest, {
          bundle: bundlePath(undefined),
          version: VERSION,
        });
    }
    // Whether `cursor` is Grok Build is the server's to say (each status answer
    // carries `grok_build`), not what the process that started this one had.
    setGrokBuildEnabled(false);
    switch (command) {
      case 'enroll':
        return await enrollCommand(rest, box);
      case 'run': {
        const code = await runCommand(rest, box).catch((error: unknown) => {
          reportFailure(error);
          return exitCodeFor(error);
        });
        // launchd cannot spare exit codes from a restart; the reason is logged above.
        return rest.includes('--launchd') && LAUNCHD_FINAL_EXIT_CODES.includes(code)
          ? EXIT_OK
          : code;
      }
      case 'set-info':
        return await setInfoCommand(rest);
      case 'allow':
      case 'disallow':
        return await devicePolicyCommand(command, rest);
      case 'policy':
        return await showDevicePolicyCommand(rest);
      case 'status':
        return await statusCommand(rest, box);
      case 'sealing-key':
        return await sealingKeyCommand(rest);
      case 'install-service':
        return await installServiceCommand(rest);
      case 'uninstall-service':
        return await uninstallServiceCommand(rest);
      case 'doctor':
        return await doctorCommand(rest);
      case 'precheck':
        return await precheckCommand(rest, box);
      case 'update':
        return await updateCommand(rest);
      case 'start-guard':
        return await startGuardCommand(rest);
      case 'install-release':
        return await installReleaseCommand(rest);
      case undefined:
      case '-h':
      case '--help':
      case 'help':
        process.stdout.write(USAGE);
        return command === undefined ? EXIT_CONFIGURATION : EXIT_OK;
      case '--version':
        process.stdout.write(`${VERSION}\n`);
        return 0;
      case '--protocol':
        process.stdout.write(`${PROTOCOL_VERSION}\n`);
        return 0;
      // For Switch Console, which enrolls this computer itself and names its
      // own data folder: an empty line when the machine id cannot be read.
      case '--device-id': {
        const { values } = parseArgs({
          args: rest,
          options: { 'device-root': { type: 'string' } },
          strict: true,
        });
        if (!values['device-root']) throw new UsageError('--device-id needs --device-root.');
        const deviceId = box ? null : await readDeviceId(SYSTEM_SOURCES, values['device-root']);
        process.stdout.write(`${deviceId ?? ''}\n`);
        return 0;
      }
      default:
        throw new UsageError(`Unknown command '${command}'.`);
    }
  } catch (error) {
    reportFailure(error);
    return exitCodeFor(error);
  }
}

/** What systemd says of an agent's unit, for a shell without the agents' group. */
async function unitSummary(config: SeparateUsersConfig, slot: number | null): Promise<string> {
  if (slot === null) return 'no agent user claimed';
  const names = separateUserNames(config.uid);
  const summaries: string[] = [];
  for (const sandbox of AGENT_SANDBOXES) {
    const unit = names.agentUnit(slot, sandbox);
    const state = await systemctl(['is-active', unit]).catch(
      (error: { stdout?: string }) => error.stdout ?? 'unknown'
    );
    summaries.push(`${unit} is ${state.trim()}`);
  }
  return summaries.join(', ');
}

/** The separate-users setup this data directory has, or none: Windows has no Linux users. */
async function separateUsersConfigHere(dataDir: string): Promise<SeparateUsersConfig | null> {
  if (process.platform === 'win32') return null;
  return findSeparateUsersConfig(currentUid(), dataDir);
}

function currentUid(): number {
  const uid = process.getuid?.();
  if (uid === undefined) throw new ConfigurationError('This platform has no user ids.');
  return uid;
}

/** Whether a system service is running, as a user may ask. */
async function systemServiceState(unit: string): Promise<'running' | 'stopped'> {
  const state = await systemctl(['is-active', unit]).catch(() => 'inactive');
  return state.trim() === 'active' ? 'running' : 'stopped';
}

/** The last line is the reason: a parent that supervises this process shows it. */
function reportFailure(error: unknown): void {
  if (error instanceof UsageError || isParseArgsError(error))
    process.stderr.write(`${USAGE}\nswitch-agent-controller: ${errorMessage(error)}\n`);
  else if (error instanceof ControllerApiError)
    process.stderr.write(`switch-agent-controller: ${error.code}: ${error.message}\n`);
  else process.stderr.write(`switch-agent-controller: ${errorMessage(error)}\n`);
}
