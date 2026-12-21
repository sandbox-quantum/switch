import type { ControllerProviderReport } from '@main/core/switch-servers/controller-provider-report';
import type { ManagementController } from '@main/core/switch-servers/gateway-client';
import {
  isCloudMachine,
  type MachineDetail,
  type MachineLocal,
  type MachineProvider,
  LOGIN_NOT_CONFIRMED,
  type OwnedMachine,
  PROVIDER_NOT_INSTALLED,
  type ThisComputerReport,
} from '@shared/core/managed-agents/managed-agents';
import {
  type AgentProviderId,
  PROVIDER_FLAGS,
} from '@shared/core/providers/agent-provider-registry';

/** This Console's own controllers on a server: this computer's, and its SSH hosts'. */
export type LocalControllers = {
  thisComputer: string | null;
  /**
   * Whether this computer's controller is handed a key for given logins
   * (Console keeps one only where the server's `additional_agent_providers`
   * flag is on). Absent or false: this computer is offered no login, whatever
   * key Switch reports for it, as before.
   */
  thisComputerKeyed?: boolean;
  /** `cleanup`: a failed set-up's device, still being cleaned up (`MachineLocal`). */
  sshHosts: { controllerId: string; sshHost: string; cleanup?: true }[];
};

/** A provider report as the New agent form offers it: ready, or why not. */
export function machineProvider(report: ControllerProviderReport): MachineProvider {
  const problem = !report.installed
    ? PROVIDER_NOT_INSTALLED
    : report.auth === 'ok'
      ? null
      : report.auth === 'missing'
        ? 'not logged in'
        : report.auth === 'expired'
          ? 'login expired'
          : report.auth === 'unconfirmed'
            ? LOGIN_NOT_CONFIRMED
            : report.problem
              ? 'login could not be checked'
              : 'login not checked yet';
  return {
    provider: report.provider,
    ready: problem === null,
    problem,
    // A ready provider's is a warning about the login it uses (Kiro's stored
    // login over its key), said only of the flagged providers that give one: a
    // GA provider's ready row says nothing more, as before.
    detail:
      problem === null && PROVIDER_FLAGS[report.provider as AgentProviderId] === undefined
        ? null
        : report.problem,
    loginHelps: report.loginHelps,
    ...(report.boxModelLogin ? { boxModelLogin: report.boxModelLogin } : {}),
  };
}

export function machineLocal(
  controller: ManagementController,
  local: LocalControllers
): MachineLocal {
  if (controller.id === local.thisComputer) return { kind: 'this-computer' };
  const host = local.sshHosts.find((one) => one.controllerId === controller.id);
  if (!host) return null;
  return host.cleanup
    ? { kind: 'ssh-host', sshHost: host.sshHost, cleanup: true }
    : { kind: 'ssh-host', sshHost: host.sshHost };
}

function ownedMachine(controller: ManagementController, local: LocalControllers): OwnedMachine {
  const cloud = isCloudMachine(controller);
  const where = machineLocal(controller, local);
  return {
    id: controller.id,
    // Older servers named the cloud machine "Switch cloud"; it is shown by the product's name.
    name: cloud ? 'Switch Cloud' : controller.name,
    kind: controller.kind,
    state: controller.state,
    providers: controller.providers.map(machineProvider),
    // This computer's controller holds the key Console keeps and hands it, where
    // it keeps one (`resolveSealingKey` holds Switch's report to that one).
    acceptsLogins:
      controller.sealingKey !== null &&
      (where?.kind !== 'this-computer' || local.thisComputerKeyed === true),
    browserSignIn: controller.browserSignIn,
    // Said only by a server that knows box model logins.
    ...(typeof controller.modelLogins === 'boolean' ? { modelLogins: controller.modelLogins } : {}),
    ...(typeof controller.antigravityVertex === 'boolean'
      ? { antigravityVertex: controller.antigravityVertex }
      : {}),
    cloud,
    workspacesDir: controller.workspacesDir,
    os: controller.os,
    lastSeenAt: controller.lastSeenAt,
    local: where,
  };
}

/** The owner's machines an agent can be placed on: every controller but the revoked ones. */
export function ownedMachines(
  controllers: ManagementController[],
  local: LocalControllers
): OwnedMachine[] {
  return controllers
    .filter((controller) => controller.state !== 'revoked')
    .map((controller) => ownedMachine(controller, local));
}

/** Every one of the owner's machines, revoked ones included, with all each last reported. */
export function machineDetails(
  controllers: ManagementController[],
  local: LocalControllers
): MachineDetail[] {
  return controllers.map((controller): MachineDetail => {
    const report = controller.report;
    return {
      ...ownedMachine(controller, local),
      description: controller.description,
      providers: controller.providers.map((entry) => {
        const check = report?.providerChecks.find((c) => c.provider === entry.provider);
        return {
          ...machineProvider(entry),
          version: check?.version ?? null,
          authSource: check?.authSource ?? null,
          checkedAt: check?.checkedAt ?? null,
        };
      }),
      platform: controller.platform,
      version: controller.version,
      connection: controller.connection,
      release: controller.release,
      releaseWithheld: controller.releaseWithheld,
      updatedBy: report?.updatedBy ?? null,
      update: report?.update ?? null,
      resources: report?.resources ?? null,
      agents: report?.agents ?? [],
      lastSeenAt: controller.lastSeenAt,
      observedAt: report?.observedAt ?? null,
      createdAt: controller.createdAt,
      revokedAt: controller.revokedAt,
    };
  });
}

/**
 * `serverIds` with `preferred` moved to the front when it is among them: the
 * server Console is on now, whose report is the one its screens are about,
 * since controllers on different servers can each say something different.
 */
export function preferredFirst(serverIds: readonly string[], preferred: string | null): string[] {
  return preferred && serverIds.includes(preferred)
    ? [preferred, ...serverIds.filter((serverId) => serverId !== preferred)]
    : [...serverIds];
}

/**
 * What this computer's controller last reported to the first of `serverIds`
 * that has a report from it, online: Console's own check of the providers
 * is only the fallback, since this report is what Switch decides by. Null
 * when no server has one, or none could be reached; a server that cannot
 * be asked is skipped, not a failure.
 */
export async function thisComputerReport(
  serverIds: readonly string[],
  machinesOn: (serverId: string) => Promise<OwnedMachine[] | null>
): Promise<ThisComputerReport | null> {
  for (const serverId of serverIds) {
    let machines: OwnedMachine[] | null;
    try {
      machines = await machinesOn(serverId);
    } catch {
      continue;
    }
    const machine = machines?.find(
      (candidate) =>
        candidate.local?.kind === 'this-computer' &&
        candidate.state === 'online' &&
        candidate.providers.length > 0
    );
    if (machine) return { serverId, providers: machine.providers };
  }
  return null;
}
