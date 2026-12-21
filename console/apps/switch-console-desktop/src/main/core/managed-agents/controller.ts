import {
  MAX_SECRET_VALUE_BYTES,
  bedrockLoginCredential,
  modelKeyLoginCredential,
  modelKeyRefusal,
  parseGoogleCredentials,
  parseModelKeyLogin,
  type ProviderLogin,
  sealAgentSecret,
  sealProviderLogin,
  type SecretScope,
  secretNameProblem,
  signsInThroughVertex,
  validateSecretScope,
  VERTEX_PROVIDERS_ONLY,
  vertexLoginCredential,
} from '@switch-console/agent-providers';
import type {
  AgentSecret,
  AgentSecretDelivery,
  AgentSecretRequest,
  GiveAgentSecretInput,
  SecretAnswerResult,
  SecretExpiryChange,
} from '@switch-console/chat-ui/contracts/agent-secrets';
import type {
  BrowserSignInState,
  MachineLoginInput,
} from '@switch-console/chat-ui/contracts/machine-logins';
import type { KiroSignInChoice } from '@switch-console/chat-ui/contracts/machine-logins';
import {
  boxModelLoginSupport,
  boxModelProviders,
  type ListedLogin,
  modelLoginId,
  modelProviderOfLogin,
} from '@switch-console/chat-ui/model/box-model-logins';
import { browserSignInState } from '@switch-console/chat-ui/model/browser-sign-in';
import { isModelProvider, type ModelProvider } from '@switch-console/chat-ui/model/model-key-login';
import { modelKeyOn } from '@switch-console/chat-ui/model/provider-catalogue';
import { agentMigrationService } from '@main/core/agent-migration/agent-migration';
import { embeddedControllerService } from '@main/core/embedded-controller/embedded-controllers';
import { hostControllerService } from '@main/core/host-controllers/host-controllers';
import {
  AgentManagementUnavailableError,
  createAgentSecret,
  deleteAgent,
  deleteAgentSecret,
  declineAgentSecretRequest,
  deleteAgentSecretGrant,
  fetchAgentSecretDeliveries,
  fetchAgentSecretRequests,
  fetchAgentSecrets,
  fetchAdvancedConfigSchema,
  fetchMachineBrowserSignIn,
  fetchMachineGivenLogins,
  fetchMachineListedLogins,
  fetchManagedAgents,
  fetchMachineOperation,
  fetchManagementControllers,
  GatewayError,
  giveMachineLogin,
  issueMachineEnrollment,
  managementErrorCode,
  recheckMachineProvider,
  type ManagementController,
  managementErrorMessage,
  putAgentSecretGrant,
  revokeManagementController,
  sendMachineSignInCode,
  setAgentSecretExpiry,
  setAgentSecretNote,
  setManagedAgentDesiredState,
  startMachineBrowserSignIn,
  updateManagedAgent,
  updateManagementController,
  withdrawMachineLogin,
} from '@main/core/switch-servers/gateway-client';
import {
  localClaudeSettingsPath,
  localClaudeUsesVertex,
} from '@main/core/switch-servers/local-claude-vertex';
import {
  localGoogleCredentialsPath,
  readLocalGoogleCredentials,
} from '@main/core/switch-servers/local-google-sign-in';
import {
  localProviderAuthPath,
  readLocalProviderSignIn,
} from '@main/core/switch-servers/local-provider-sign-in';
import { withReachableServerWorkspaceSession } from '@main/core/workspaces/workspace-session';
import { requireWorkspaceForServer } from '@main/core/workspaces/workspaces-store';
import { log } from '@main/lib/logger';
import type { MachineEnrollment } from '@shared/core/managed-agents/machine-enrollment';
import {
  type AdvancedConfigField,
  isCloudMachine,
  type MachineDetail,
  type MachineLoginOutcome,
  type MachineSealingKey,
  type ManagedAgentChanges,
  type ManagedAgentView,
  type ManagedMachine,
  type OwnedMachine,
  type ThisComputerReport,
} from '@shared/core/managed-agents/managed-agents';
import {
  type AgentProviderId,
  agentProviders,
  providerDisplayName,
  providerSupport,
} from '@shared/core/providers/agent-provider-registry';
import { isLoopbackUrl } from '@shared/core/switch-servers/loopback';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
import { createRPCController } from '@shared/lib/ipc/rpc';
import {
  type LocalControllers,
  machineDetails,
  machineLocal,
  ownedMachines,
  preferredFirst,
  thisComputerReport,
} from './owned-machines';
import { sealingKeyPins } from './sealing-key-pins';
import {
  keyToSealTo,
  type ResolvedSealingKey,
  resolveSealingKey,
  type SealingKeyDeps,
  sealingKeyView,
} from './sealing-keys';

/** This Console's own controllers on a server: this computer's, and its SSH hosts'. */
async function localControllersOn(serverId: string): Promise<LocalControllers> {
  const [thisComputer, hosts, cleanups, thisComputerKey] = await Promise.all([
    embeddedControllerService.enrolledControllerId(serverId),
    hostControllerService.recordsOn(serverId),
    hostControllerService.cleanupsOn(serverId),
    embeddedControllerService.sealingPublicKey(serverId).catch(() => null),
  ]);
  return {
    thisComputer,
    thisComputerKeyed: thisComputerKey !== null,
    sshHosts: [
      ...hosts.map(({ controllerId, sshHost }) => ({ controllerId, sshHost })),
      ...cleanups.map(({ controllerId, sshHost }) => ({
        controllerId,
        sshHost,
        cleanup: true as const,
      })),
    ],
  };
}

const sealingKeyDeps: SealingKeyDeps = {
  pins: sealingKeyPins,
  hostKey: async (serverId, sshHost) => {
    const record = await hostControllerService.record(sshHost, serverId);
    return record
      ? hostControllerService.sealingPublicKey(record)
      : { kind: 'unknown', reason: `Console no longer has a record of ${sshHost}.` };
  },
  thisComputerKey: (serverId) => embeddedControllerService.sealingPublicKey(serverId),
  warn: (message, fields) => log.warn(message, fields),
};

/**
 * One of the owner's machines on a server, and the key a login given to it
 * would be sealed to (`resolveSealingKey`).
 */
async function sealingKeyFor(
  server: SwitchServer,
  machineId: string
): Promise<{ controller: ManagementController; key: ResolvedSealingKey }> {
  const [controllers, local] = await Promise.all([
    fetchManagementControllers(server),
    localControllersOn(server.id),
  ]);
  const controller = controllers.find((candidate) => candidate.id === machineId);
  if (!controller) throw new Error('That machine is not one of yours on this server.');
  return {
    controller,
    key: await resolveSealingKey(
      sealingKeyDeps,
      server.id,
      controller,
      machineLocal(controller, local)
    ),
  };
}

export const CANNOT_DELIVER_SECRETS =
  "This machine's agent controller is too old to deliver secrets; update it.";

/** `sealingKeyFor`, refused for a machine whose controller does not report delivering secrets. */
async function secretSealingKeyFor(
  server: SwitchServer,
  machineId: string
): Promise<{ controller: ManagementController; key: ResolvedSealingKey }> {
  const found = await sealingKeyFor(server, machineId);
  if (found.key.state === 'refused' || found.controller.deliversSecrets) return found;
  return { ...found, key: { state: 'refused', reason: CANNOT_DELIVER_SECRETS } };
}

/** The owner's controllers on a server, as `view` makes them; null without agent management. */
async function controllersOn<T>(
  serverId: string,
  view: (controllers: ManagementController[], local: LocalControllers) => T
): Promise<T | null> {
  const local = await localControllersOn(serverId);
  return withReachableServerWorkspaceSession(serverId, async (server) => {
    let controllers;
    try {
      controllers = await fetchManagementControllers(server);
    } catch (error) {
      if (error instanceof AgentManagementUnavailableError) return null;
      throw error;
    }
    return view(controllers, local);
  });
}

function machinesOn(serverId: string): Promise<OwnedMachine[] | null> {
  return controllersOn(serverId, ownedMachines);
}

/** Runs a management call, giving a refusal Switch explains (a 4xx) in Switch's own words. */
/** Why an agent can't start when its machine has no working login for its provider, and what to do. */
export function notSignedInToStart(
  code: 'provider_login_missing' | 'provider_login_expired',
  names: { provider: string; machine: string }
): string {
  return code === 'provider_login_expired'
    ? `${names.provider}'s sign-in on ${names.machine} has expired. Sign in again from ${names.machine}'s page, then start the agent.`
    : `${names.provider} isn't signed in on ${names.machine}. Sign in from ${names.machine}'s page, then start the agent.`;
}

async function inSwitchsWords<T>(call: () => Promise<T>): Promise<T> {
  try {
    return await call();
  } catch (error) {
    if (error instanceof GatewayError && error.status !== undefined && error.status < 500)
      throw new Error(managementErrorMessage(error));
    throw error;
  }
}

/**
 * The signed-in user's managed agents on a server, as the server holds them:
 * every one, whatever machine it runs on. Console keeps no copy.
 */
export const managedAgentsController = createRPCController({
  /** Null when the server does not run agent management. */
  list: async (serverId: string): Promise<ManagedAgentView[] | null> => {
    const workspace = await requireWorkspaceForServer(serverId);
    return withReachableServerWorkspaceSession(serverId, async (server) => {
      let agents;
      let machines = new Map<string, ManagedMachine>();
      try {
        agents = await fetchManagedAgents(server);
        // A server that does not send each agent's machine with it is asked for its machines.
        if (agents.some((agent) => agent.machine === undefined))
          machines = new Map(
            (await fetchManagementControllers(server)).map((controller) => [
              controller.id,
              controller,
            ])
          );
      } catch (error) {
        if (error instanceof AgentManagementUnavailableError) return null;
        throw error;
      }
      return agents.map((agent): ManagedAgentView => {
        const machine =
          agent.machine !== undefined
            ? agent.machine
            : agent.controllerId
              ? machines.get(agent.controllerId)
              : undefined;
        return {
          serverId,
          workspaceId: workspace.id,
          agentId: agent.agentId,
          name: agent.name,
          displayName: agent.displayName,
          iconUrl: agent.iconUrl,
          description: agent.description,
          machine: machine
            ? { id: machine.id, name: machine.name, kind: machine.kind, state: machine.state }
            : null,
          desiredState: agent.desiredState,
          revision: agent.revision,
          ...(agent.canEdit !== undefined ? { canEdit: agent.canEdit } : {}),
          ...(agent.controllerSupportsSkills !== undefined
            ? { controllerSupportsSkills: agent.controllerSupportsSkills }
            : {}),
          ...(agent.template !== undefined ? { template: agent.template } : {}),
          definition: {
            provider: agent.provider,
            model: agent.model,
            advancedConfig: agent.advancedConfig,
            instructions: agent.instructions,
            autoMode: agent.autoMode,
            autoApprove: agent.autoApprove,
            directory: agent.directory,
            isolation: agent.isolation,
          },
          status: agent.status,
        };
      });
    });
  },

  /**
   * The owner's machines an agent can be placed on, with the providers each
   * last reported. Null when the server does not run agent management.
   */
  machines: (serverId: string): Promise<OwnedMachine[] | null> => machinesOn(serverId),

  /**
   * Every one of the owner's machines on a server, revoked ones included, with
   * all each last reported, for the Machines page. Null when the server does
   * not run agent management.
   */
  machineDetails: (serverId: string): Promise<MachineDetail[] | null> =>
    controllersOn(serverId, machineDetails),

  /**
   * This computer's providers as its controller last reported them to a
   * server it runs for, `preferServerId` (the one Console is on now) first
   * when it is one; null when it runs for none, or none has a report, and
   * Console's own check is what there is to go by.
   */
  thisComputerProviders: async (
    preferServerId: string | null = null
  ): Promise<ThisComputerReport | null> =>
    thisComputerReport(
      preferredFirst(await embeddedControllerService.runningServerIds(), preferServerId),
      machinesOn
    ),

  /**
   * The key a login given to one of the owner's machines would be sealed to,
   * by fingerprint, and whether Console read it from the machine, holds the
   * server to the key it pinned, would pin it now, or refuses it.
   */
  machineSealingKey: (params: {
    serverId: string;
    machineId: string;
  }): Promise<MachineSealingKey> =>
    withReachableServerWorkspaceSession(params.serverId, async (server) =>
      sealingKeyView((await sealingKeyFor(server, params.machineId)).key)
    ),

  /**
   * Pins the key Switch now sends for a machine in place of the one Console
   * pinned before, once the user has checked it is the machine's. Only the
   * key the user was shown, by `fingerprint`, is trusted.
   */
  trustMachineSealingKey: (params: {
    serverId: string;
    machineId: string;
    fingerprint: string;
  }): Promise<void> =>
    withReachableServerWorkspaceSession(params.serverId, async (server) => {
      const { controller, key } = await sealingKeyFor(server, params.machineId);
      if (key.state === 'refused') throw new Error(key.reason);
      if (key.state !== 'changed')
        throw new Error(
          `Switch sends no new key for ${controller.name}: there is nothing to trust.`
        );
      if (key.fingerprint !== params.fingerprint)
        throw new Error(
          `Switch now sends yet another key for ${controller.name} (${key.fingerprint}). Look at it again before trusting it.`
        );
      await sealingKeyPins.set(server.id, controller.id, key.key);
      log.warn('Trusted a new sealing key for a machine in place of the pinned one', {
        serverId: server.id,
        controllerId: controller.id,
        previousFingerprint: key.previousFingerprint,
        fingerprint: key.fingerprint,
      });
    }),

  /**
   * Gives one of the owner's machines a provider login, sealed here to the
   * machine's own key so the server only ever holds ciphertext: the key read
   * from the machine, or the one Console pinned the first time, never one the
   * server swapped in since (`resolveSealingKey`). `fingerprint` is the key
   * the user was shown; a first login pins it. Answers the operation the
   * machine takes it up with; `machineLoginOutcome` says how that went.
   */
  giveMachineLogin: (params: {
    serverId: string;
    machineId: string;
    provider: AgentProviderId;
    login: MachineLoginInput;
    fingerprint: string;
  }): Promise<{ operationId: string }> =>
    withReachableServerWorkspaceSession(params.serverId, async (server) => {
      const { controller, key } = await sealingKeyFor(server, params.machineId);
      const publicKey = keyToSealTo(controller.name, key, params.fingerprint);
      const login = await loginToGive(params.provider, params.login, isCloudMachine(controller));
      if (key.state === 'first-use') await sealingKeyPins.set(server.id, controller.id, publicKey);
      const { operationId } = await giveMachineLogin(
        server,
        controller.id,
        params.provider,
        sealProviderLogin({
          publicKey,
          controllerId: controller.id,
          provider: params.provider,
          login,
        })
      );
      return { operationId };
    }),

  /** The owner's secrets with their grants, never a value; null when the server keeps none. */
  agentSecrets: (serverId: string): Promise<AgentSecret[] | null> =>
    withReachableServerWorkspaceSession(serverId, fetchAgentSecrets),

  /** The newest deliveries of the owner's secrets into agent sessions, newest first. */
  agentSecretDeliveries: (serverId: string): Promise<AgentSecretDelivery[]> =>
    withReachableServerWorkspaceSession(serverId, fetchAgentSecretDeliveries),

  /** The secrets the owner's agents asked for; null when the server takes no requests. */
  agentSecretRequests: (serverId: string): Promise<AgentSecretRequest[] | null> =>
    withReachableServerWorkspaceSession(serverId, fetchAgentSecretRequests),

  /** Declines a secret one of the owner's agents asked for; Switch tells the agent. */
  declineAgentSecretRequest: (params: {
    serverId: string;
    requestId: string;
  }): Promise<SecretAnswerResult> =>
    withReachableServerWorkspaceSession(params.serverId, async (server) => ({
      agentTold: (await declineAgentSecretRequest(server, params.requestId)).agent_told,
    })),

  /** `machineSealingKey` for a secret: refused too where the machine cannot deliver one. */
  secretSealingKey: (params: { serverId: string; machineId: string }): Promise<MachineSealingKey> =>
    withReachableServerWorkspaceSession(params.serverId, async (server) =>
      sealingKeyView((await secretSealingKeyFor(server, params.machineId)).key)
    ),

  /** Why `name` cannot carry a secret, or null when it can. */
  secretNameProblem: async (name: string): Promise<string | null> => secretNameProblem(name),

  /**
   * Gives one of the owner's agents a secret, sealed here to its machine's
   * key exactly as `giveMachineLogin` seals a login, for a scope naming the
   * machine, agent, secret and delivery and the expiry as Switch stored it.
   * A secret the owner already has by name is reused; any other is created
   * first. The value is not kept once sealed.
   */
  giveAgentSecret: (params: {
    serverId: string;
    agentId: string;
    machineId: string;
    fingerprint: string;
    secret: GiveAgentSecretInput;
  }): Promise<SecretAnswerResult> =>
    withReachableServerWorkspaceSession(params.serverId, async (server) => {
      const given = params.secret;
      const { controller, key } = await secretSealingKeyFor(server, params.machineId);
      const publicKey = keyToSealTo(controller.name, key, params.fingerprint);
      if (!given.value || Buffer.byteLength(given.value, 'utf8') > MAX_SECRET_VALUE_BYTES)
        throw new Error(`A secret's value must be 1 to ${MAX_SECRET_VALUE_BYTES} bytes.`);
      const scopeFor = (secretId: string, expiresAt: string | null): SecretScope => ({
        controllerId: controller.id,
        agentId: params.agentId,
        secretId,
        name: given.name,
        delivery: given.delivery,
        expiresAt,
      });
      // Checked before a new secret is created, so a refused grant leaves none behind.
      validateSecretScope(scopeFor('new', given.expiresAt));
      const secrets = await fetchAgentSecrets(server);
      if (secrets === null) throw new Error(`${server.name} keeps no agent secrets; update it.`);
      const secret =
        secrets.find((candidate) => candidate.name === given.name) ??
        (await createAgentSecret(server, {
          name: given.name,
          note: given.note,
          expires_at: given.expiresAt,
        }));
      // Switch compares the sealed expiry with the one it stored, so it is sealed as Switch wrote it.
      const scope = scopeFor(secret.id, secret.expires_at);
      const sealed = sealAgentSecret({ publicKey, scope, value: given.value });
      if (key.state === 'first-use') await sealingKeyPins.set(server.id, controller.id, publicKey);
      const granted = await putAgentSecretGrant(server, secret.id, params.agentId, {
        delivery: given.delivery,
        scope,
        sealed,
      });
      return { agentTold: granted.answered_request?.agent_told ?? null };
    }),

  /** Takes a secret back from an agent; its running sessions holding it are ended. */
  revokeAgentSecret: (params: {
    serverId: string;
    secretId: string;
    agentId: string;
  }): Promise<void> =>
    withReachableServerWorkspaceSession(params.serverId, (server) =>
      deleteAgentSecretGrant(server, params.secretId, params.agentId)
    ),

  setAgentSecretNote: (params: {
    serverId: string;
    secretId: string;
    note: string;
  }): Promise<void> =>
    withReachableServerWorkspaceSession(params.serverId, (server) =>
      setAgentSecretNote(server, params.secretId, params.note)
    ),

  /** Changes when a secret expires, revoking it from every agent that holds it. */
  setAgentSecretExpiry: (params: {
    serverId: string;
    secretId: string;
    expiresAt: string | null;
  }): Promise<SecretExpiryChange> =>
    withReachableServerWorkspaceSession(params.serverId, (server) =>
      setAgentSecretExpiry(server, params.secretId, params.expiresAt)
    ),

  /** Deletes a secret, revoking it from every agent it was given to. */
  deleteAgentSecret: (params: { serverId: string; secretId: string }): Promise<void> =>
    withReachableServerWorkspaceSession(params.serverId, (server) =>
      deleteAgentSecret(server, params.secretId)
    ),

  /**
   * Gives one of the owner's Switch Cloud boxes a model login of its own,
   * for every provider there that can use that model provider: a
   * `model-key` login, sealed here to the box's own key as any provider
   * login is (`giveMachineLogin`), under the model provider's box login id
   * (`model:<model provider>`). One for a model provider the box already has
   * a login for replaces it. Answers the operation the box takes it up with.
   */
  giveBoxModelLogin: (params: {
    serverId: string;
    machineId: string;
    login: Extract<MachineLoginInput, { source: 'model-key' }>;
    fingerprint: string;
  }): Promise<{ operationId: string }> =>
    withReachableServerWorkspaceSession(params.serverId, async (server) => {
      if (!isModelProvider(params.login.provider))
        throw new Error(`'${String(params.login.provider)}' is not a model provider.`);
      const { controller, key } = await sealingKeyFor(server, params.machineId);
      if (!isCloudMachine(controller))
        throw new Error(
          `${controller.name} is not a Switch Cloud box: only one takes a model login.`
        );
      const publicKey = keyToSealTo(controller.name, key, params.fingerprint);
      const login: ProviderLogin = {
        kind: 'model-key',
        credential: modelKeyLoginCredential(params.login),
      };
      // As the form takes it: a model provider some provider on a box uses, its
      // model named, and never an endpoint of the person's own.
      const refusal = modelKeyRefusal(
        controller.name,
        boxModelLoginSupport(boxModelProviders(agentProviders().map((each) => each.support))),
        parseModelKeyLogin(login.credential)
      );
      if (refusal) throw new Error(refusal);
      const provider = modelLoginId(params.login.provider);
      if (key.state === 'first-use') await sealingKeyPins.set(server.id, controller.id, publicKey);
      const { operationId } = await giveMachineLogin(
        server,
        controller.id,
        provider,
        sealProviderLogin({ publicKey, controllerId: controller.id, provider, login })
      );
      return { operationId };
    }),

  /**
   * A one-time code to enroll a new machine with, and the address it enrolls
   * against: the one the server names, else the one Console reaches it at,
   * which `fallback` discloses. `loopback` says that address only works on
   * this computer, and `remoteDevices` is what the server says about another
   * device enrolling at all.
   */
  machineEnrollment: (serverId: string): Promise<MachineEnrollment> =>
    withReachableServerWorkspaceSession(serverId, async (server) => {
      const issued = await issueMachineEnrollment(server);
      // A server with GATEWAY_PUBLIC_URL set but empty names "" rather than null.
      const named = issued.serverUrl?.trim() || null;
      const serverUrl = named ?? server.url;
      return {
        code: issued.code,
        expiresAt: issued.expiresAt,
        serverUrl,
        loopback: isLoopbackUrl(serverUrl),
        fallback: named === null,
        remoteDevices: issued.remoteDevices,
      };
    }),

  /** How the machine took up a login given to it, by the operation `giveMachineLogin` answered. */
  machineLoginOutcome: (params: {
    serverId: string;
    machineId: string;
    operationId: string;
  }): Promise<MachineLoginOutcome> =>
    withReachableServerWorkspaceSession(params.serverId, (server) =>
      machineOperationOutcome(server, params.machineId, params.operationId, 'take the login up')
    ),

  /**
   * Whether Claude Code on this computer runs on Google Vertex AI, so a
   * machine is offered Vertex AI for Claude before a browser sign-in: an
   * Anthropic sign-in is no use to someone whose company has them on Vertex.
   */
  localClaudeUsesVertex: (): Promise<boolean> =>
    localClaudeUsesVertex(process.env, localClaudeSettingsPath(process.env)),

  /**
   * Has one of the owner's machines sign a provider in through a browser:
   * the machine runs the provider's own sign-in and keeps the login it ends
   * with, sealed to its own key, so nothing is sealed or sent from here.
   * Answers the operation; `machineBrowserSignIn` follows it.
   */
  startMachineBrowserSignIn: (params: {
    serverId: string;
    machineId: string;
    provider: AgentProviderId;
    /** Kiro: the account to sign in with; its default, a Builder ID, without. */
    kiro?: KiroSignInChoice;
  }): Promise<{ operationId: string }> =>
    withReachableServerWorkspaceSession(params.serverId, (server) =>
      inSwitchsWords(() =>
        startMachineBrowserSignIn(
          server,
          params.machineId,
          params.provider,
          params.kiro ? { kiro: params.kiro } : {}
        )
      )
    ),

  /** Where a browser sign-in `startMachineBrowserSignIn` started stands: the page to open, or how it ended. */
  machineBrowserSignIn: (params: {
    serverId: string;
    machineId: string;
    operationId: string;
  }): Promise<BrowserSignInState> =>
    withReachableServerWorkspaceSession(params.serverId, async (server) =>
      browserSignInState(
        (await fetchMachineBrowserSignIn(server, params.machineId, params.operationId)) ??
          undefined,
        {
          expired: 'The machine did not finish the sign-in in time. Start it again.',
          cancelled: 'A newer sign-in replaced this one.',
          failed: 'The machine could not sign in.',
        }
      )
    ),

  /** Sends a browser sign-in the code its page showed, once. */
  sendMachineSignInCode: (params: {
    serverId: string;
    operationId: string;
    code: string;
  }): Promise<void> =>
    withReachableServerWorkspaceSession(params.serverId, (server) =>
      inSwitchsWords(() => sendMachineSignInCode(server, params.operationId, params.code))
    ),

  /**
   * Has one of the owner's machines check a provider's install and sign-in
   * again. Answers the operation; `machineRecheckOutcome` says how it went,
   * and the machine's next report carries what it found.
   */
  recheckMachineProvider: (params: {
    serverId: string;
    machineId: string;
    provider: AgentProviderId;
  }): Promise<{ operationId: string }> =>
    withReachableServerWorkspaceSession(params.serverId, (server) =>
      recheckMachineProvider(server, params.machineId, params.provider)
    ),

  /** The providers one of the owner's machines holds a login for that Switch gave it. */
  machineGivenLogins: (params: { serverId: string; machineId: string }): Promise<string[]> =>
    withReachableServerWorkspaceSession(params.serverId, (server) =>
      inSwitchsWords(() => fetchMachineGivenLogins(server, params.machineId))
    ),

  /**
   * The logins Switch holds for one of the owner's machines, with each one's
   * revision and when it was last given: each provider's own and, on a
   * Switch Cloud box, its box model logins.
   */
  machineListedLogins: (params: { serverId: string; machineId: string }): Promise<ListedLogin[]> =>
    withReachableServerWorkspaceSession(params.serverId, (server) =>
      inSwitchsWords(() => fetchMachineListedLogins(server, params.machineId))
    ),

  /**
   * Takes back one of a Switch Cloud box's model logins. Every provider there
   * that used it, with no login of its own, signs out.
   */
  removeBoxModelLogin: (params: {
    serverId: string;
    machineId: string;
    modelProvider: ModelProvider;
  }): Promise<void> => {
    const provider = modelLoginId(params.modelProvider);
    if (modelProviderOfLogin(provider) === null)
      throw new Error(`'${params.modelProvider}' is not a model provider.`);
    return withReachableServerWorkspaceSession(params.serverId, (server) =>
      inSwitchsWords(() => withdrawMachineLogin(server, params.machineId, provider))
    );
  },

  /**
   * Takes back the login Switch gave one of the owner's machines for a
   * provider. The machine stops using it and checks the provider again.
   */
  removeMachineLogin: (params: {
    serverId: string;
    machineId: string;
    provider: AgentProviderId;
  }): Promise<void> =>
    withReachableServerWorkspaceSession(params.serverId, (server) =>
      inSwitchsWords(() => withdrawMachineLogin(server, params.machineId, params.provider))
    ),

  /**
   * Renames one of the owner's machines and/or changes its description;
   * `description: null` clears it. Switch refuses a name it does not take,
   * in its own words.
   */
  updateMachine: (params: {
    serverId: string;
    machineId: string;
    changes: { name?: string; description?: string | null };
  }): Promise<void> =>
    withReachableServerWorkspaceSession(params.serverId, (server) =>
      inSwitchsWords(() => updateManagementController(server, params.machineId, params.changes))
    ),

  /**
   * Removes one of the owner's machines from Switch: its credential is
   * deleted and it cannot reconnect. The agents placed on it stay placed on
   * it, and do not run until they are moved.
   */
  removeMachine: (params: { serverId: string; machineId: string }): Promise<void> =>
    withReachableServerWorkspaceSession(params.serverId, (server) =>
      inSwitchsWords(() => revokeManagementController(server, params.machineId))
    ),

  /** How a recheck went, by the operation `recheckMachineProvider` answered. */
  machineRecheckOutcome: (params: {
    serverId: string;
    machineId: string;
    operationId: string;
  }): Promise<MachineLoginOutcome> =>
    withReachableServerWorkspaceSession(params.serverId, (server) =>
      machineOperationOutcome(server, params.machineId, params.operationId, 'check the provider')
    ),

  /** Each provider's advanced configuration fields, keyed by provider, as the server checks a definition against them. */
  advancedConfigSchema: (serverId: string): Promise<Record<string, AdvancedConfigField[]>> =>
    withReachableServerWorkspaceSession(serverId, (server) => fetchAdvancedConfigSchema(server)),

  /** Changes its settings on the server; Switch refuses a change its machine cannot run, in its own words. */
  update: (params: {
    serverId: string;
    agentId: string;
    changes: ManagedAgentChanges;
  }): Promise<void> =>
    withReachableServerWorkspaceSession(params.serverId, async (server) => {
      const definition = definitionBody(params.changes.definition);
      await inSwitchsWords(() =>
        updateManagedAgent(server, params.agentId, {
          definition: Object.keys(definition).length > 0 ? definition : null,
          ...(params.changes.machineId !== undefined
            ? { controllerId: params.changes.machineId }
            : {}),
        })
      );
    }),

  /** Starts or stops it on its machine. */
  setDesiredState: (params: {
    serverId: string;
    agentId: string;
    desiredState: 'running' | 'stopped';
    /** How to name its provider and machine when starting it is refused for want of a login. */
    names?: { provider: string; machine: string };
  }): Promise<void> =>
    withReachableServerWorkspaceSession(params.serverId, async (server) => {
      try {
        await setManagedAgentDesiredState(server, params.agentId, params.desiredState);
      } catch (error) {
        const code = managementErrorCode(error);
        if (
          params.names &&
          (code === 'provider_login_missing' || code === 'provider_login_expired')
        )
          throw new Error(notSignedInToStart(code, params.names));
        throw error;
      }
    }),

  /** Deletes the agent: its machine stops it, and it is gone from Switch.
   * One call: Switch stops managing an agent it deletes, while stopping
   * managing it first would leave the agent behind if the delete then failed.
   * An agent this Console moved to managed also loses the Console row it was
   * moved from; a failure there is left to the next automatic pass. */
  remove: async (params: { serverId: string; agentId: string }): Promise<void> => {
    await withReachableServerWorkspaceSession(params.serverId, (server) =>
      deleteAgent(server, params.agentId)
    );
    await agentMigrationService
      .forgetDeleted(params.serverId, params.agentId)
      .catch((error: unknown) => {
        log.error('Could not remove the Console agent a deleted managed agent was moved from', {
          serverId: params.serverId,
          agentId: params.agentId,
          error: error instanceof Error ? error.message : String(error),
        });
      });
  },
});

function definitionBody(changes: ManagedAgentChanges['definition']): Record<string, unknown> {
  const body: Record<string, unknown> = {};
  if (changes.provider !== undefined) body.provider = changes.provider;
  if (changes.model !== undefined) body.model = changes.model;
  if (changes.advancedConfig !== undefined) body.advanced_config = changes.advancedConfig;
  if (changes.instructions !== undefined) body.instructions = changes.instructions;
  if (changes.autoMode !== undefined) body.auto_mode = changes.autoMode;
  if (changes.autoApprove !== undefined) body.auto_approve = changes.autoApprove;
  if (changes.directory !== undefined) body.directory = changes.directory;
  if (changes.isolation !== undefined) body.isolation = changes.isolation;
  return body;
}

/**
 * The login a machine is given, from what was typed or this computer's own
 * sign-in. A model provider key is held to the model providers the provider
 * takes there: on a Switch Cloud box (`cloud`), the box's own list, which the
 * provider gateway fronts (`modelKeyOn`).
 */
async function loginToGive(
  provider: AgentProviderId,
  input: MachineLoginInput,
  cloud: boolean
): Promise<ProviderLogin> {
  if (input.source === 'vertex') {
    if (!signsInThroughVertex(provider)) throw new Error(VERTEX_PROVIDERS_ONLY);
    const text =
      input.credentials.from === 'key'
        ? input.credentials.json.trim()
        : await readLocalGoogleCredentials(localGoogleCredentialsPath());
    if (!text) throw new Error('Paste the service account key, or pick its JSON file.');
    const credential = vertexLoginCredential({
      project: input.project,
      region: input.region,
      credentials: parseGoogleCredentials(text),
    });
    if (credential.length > 16384) throw new Error('The Google credential is too large to give.');
    return { kind: 'vertex', credential };
  }
  if (input.source === 'model-key') {
    const credential = modelKeyLoginCredential(input);
    const refusal = modelKeyRefusal(
      providerDisplayName(provider) ?? provider,
      modelKeyOn(providerSupport(provider), cloud),
      parseModelKeyLogin(credential)
    );
    if (refusal) throw new Error(refusal);
    return { kind: 'model-key', credential };
  }
  if (input.source === 'bedrock') {
    if (!providerSupport(provider).loginKinds.includes('bedrock'))
      throw new Error(
        `${providerDisplayName(provider) ?? provider} does not sign in with an Amazon Bedrock API key.`
      );
    return { kind: 'bedrock', credential: bedrockLoginCredential(input) };
  }
  if (input.source === 'typed') {
    const credential = input.credential.trim();
    if (!credential) throw new Error('Enter the key or token to give the machine.');
    if (input.kind === 'setup-token' && provider !== 'claude')
      throw new Error('Only Claude takes a setup token.');
    return { kind: input.kind, credential };
  }
  if (!providerSupport(provider).localSignIn)
    throw new Error(
      `This computer's ${provider} sign-in cannot be given to another machine; give it an API key or token.`
    );
  const credential = await readLocalProviderSignIn(provider, localProviderAuthPath(provider));
  if (!credential)
    throw new Error(
      provider === 'codex'
        ? 'This computer is not signed in to codex. Sign in here first. If Codex says you are ' +
            'already signed in, its login is likely in the OS keyring, which cannot be given to ' +
            'another machine: unless your organization enforces the keyring, set ' +
            'cli_auth_credentials_store = "file" in the Codex config.toml and sign in again.'
        : provider === 'antigravity'
          ? 'This computer has no Antigravity sign-in to give. Google’s agy keeps its sign-in ' +
            'in the OS keychain, which cannot be given to another machine: sign in there with ' +
            'agy acp --login instead.'
          : `This computer is not signed in to ${provider}. Sign in here first.`
    );
  return { kind: 'auth-json', credential };
}

/**
 * Where one of a machine's operations stands: still pending, done, or why it
 * failed. `what` finishes "The machine did not …" for the failures the
 * server gives no words for.
 */
async function machineOperationOutcome(
  server: SwitchServer,
  machineId: string,
  operationId: string,
  what: string
): Promise<MachineLoginOutcome> {
  const operation = await fetchMachineOperation(server, machineId, operationId);
  if (!operation) return { state: 'pending' };
  if (operation.state === 'succeeded') return { state: 'succeeded' };
  if (operation.state === 'pending' || operation.state === 'claimed') return { state: 'pending' };
  return {
    state: 'failed',
    code: operation.error?.code ?? operation.state,
    message:
      operation.error?.message ??
      (operation.state === 'expired'
        ? `The machine did not ${what} in time; is it online?`
        : `The machine did not ${what} (${operation.state}).`),
  };
}
