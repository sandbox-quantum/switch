import { embeddedControllerService } from '@main/core/embedded-controller/embedded-controllers';
import { fetchManagementControllers } from '@main/core/switch-servers/gateway-client';
import { getServer } from '@main/core/switch-servers/servers-store';
import type { TelemetryLocationKind } from '@main/core/telemetry/events';
import { log } from '@main/lib/logger';
import { isCloudMachine } from '@shared/core/managed-agents/managed-agents';

/**
 * Where managed agents on `serverId` run, from one read of this computer's
 * enrollment and one of the person's machines: `cloud` on their Switch Cloud
 * machine, `local` on this computer's controller, `remote` elsewhere, and
 * `unknown` (logged) when this computer's enrollment cannot be read. A machine
 * list that cannot be read only costs `cloud`, which then reads as `remote`.
 */
export async function managedAgentLocator(
  serverId: string
): Promise<(controllerId: string) => TelemetryLocationKind> {
  const cloud = await cloudControllerIds(serverId);
  try {
    const thisComputer = await embeddedControllerService.enrolledControllerId(serverId);
    return (controllerId) =>
      cloud.has(controllerId) ? 'cloud' : thisComputer === controllerId ? 'local' : 'remote';
  } catch (error) {
    log.warn('Could not tell whether managed agents run on this computer; reporting unknown', {
      event: 'telemetry_managed_agent_location',
      error: String(error),
    });
    return (controllerId) => (cloud.has(controllerId) ? 'cloud' : 'unknown');
  }
}

async function cloudControllerIds(serverId: string): Promise<Set<string>> {
  try {
    const server = await getServer(serverId);
    if (!server) return new Set();
    const controllers = await fetchManagementControllers(server);
    return new Set(controllers.filter(isCloudMachine).map((controller) => controller.id));
  } catch (error) {
    log.warn('Could not tell which machines are Switch Cloud; reporting them as remote', {
      event: 'telemetry_managed_agent_location',
      error: String(error),
    });
    return new Set();
  }
}
