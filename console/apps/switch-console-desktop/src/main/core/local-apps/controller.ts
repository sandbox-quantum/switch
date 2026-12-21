import { err, ok } from '@switch-console/shared';
import { featureFlagsService } from '@main/core/feature-flags/feature-flags';
import { createRPCController } from '@shared/lib/ipc/rpc';
import type { ApprovalMode, SafetyClassPolicy } from './policy';
import type { LocalAppKind, SafetyClass } from './protocol';
import { localAppsService } from './service';

export const LOCAL_APPS_DISABLED_ERROR =
  'Local apps are not enabled on any connected Switch server.';

function localAppsDisabled() {
  return featureFlagsService.anyEnabled('local_apps') ? null : err(LOCAL_APPS_DISABLED_ERROR);
}

export const localAppsController = createRPCController({
  status: () => ok(localAppsService.getStatus()),

  listInstances: (appKind?: LocalAppKind) => ok(localAppsService.listInstances(appKind)),

  pinInstance: (params: { agentId: string; app: LocalAppKind; instanceId: string | null }) => {
    const disabled = localAppsDisabled();
    if (disabled) return disabled;
    localAppsService.pinInstance(params.agentId, params.app, params.instanceId);
    return ok();
  },

  getPolicy: () => ok(localAppsService.getPolicy()),

  setGlobalMode: async (params: { safetyClass: SafetyClass; mode: ApprovalMode }) => {
    const disabled = localAppsDisabled();
    if (disabled) return disabled;
    return ok(await localAppsService.setGlobalMode(params.safetyClass, params.mode));
  },

  setGlobalPolicy: async (patch: Partial<SafetyClassPolicy>) => {
    const disabled = localAppsDisabled();
    if (disabled) return disabled;
    return ok(await localAppsService.setGlobalPolicy(patch));
  },

  setAppOverride: async (params: {
    app: LocalAppKind;
    safetyClass: SafetyClass;
    mode: ApprovalMode | null;
  }) => {
    const disabled = localAppsDisabled();
    if (disabled) return disabled;
    return ok(await localAppsService.setAppOverride(params.app, params.safetyClass, params.mode));
  },

  setAgentOverride: async (params: {
    agentId: string;
    safetyClass: SafetyClass;
    mode: ApprovalMode | null;
  }) => {
    const disabled = localAppsDisabled();
    if (disabled) return disabled;
    return ok(
      await localAppsService.setAgentOverride(params.agentId, params.safetyClass, params.mode)
    );
  },

  configureAgentLocalApps: async (params: {
    agentId: string;
    entries: { app: LocalAppKind; autoApprove?: SafetyClass[] }[];
  }) => {
    const disabled = localAppsDisabled();
    if (disabled) return disabled;
    await localAppsService.configureAgentLocalApps(params.agentId, params.entries);
    return ok();
  },

  discoverBlender: async (extraPaths?: string[]) => {
    const disabled = localAppsDisabled();
    if (disabled) return disabled;
    return ok(await localAppsService.discoverBlender(extraPaths));
  },

  installBlenderBridge: async (params: {
    addonsDir: string;
    executablePath?: string;
    enableInPreferences?: boolean;
  }) => {
    const disabled = localAppsDisabled();
    if (disabled) return disabled;
    return ok(await localAppsService.installBlenderBridge(params));
  },

  uninstallBlenderBridge: async (addonsDir: string) => {
    const disabled = localAppsDisabled();
    if (disabled) return disabled;
    await localAppsService.uninstallBlenderBridge(addonsDir);
    return ok();
  },

  discoverUnrealEngines: async () => {
    const disabled = localAppsDisabled();
    if (disabled) return disabled;
    return ok(await localAppsService.discoverUnrealEngines());
  },

  inspectUnrealProject: async (uprojectPath: string) => {
    const disabled = localAppsDisabled();
    if (disabled) return disabled;
    return ok(await localAppsService.inspectUnrealProject(uprojectPath));
  },

  installUnrealBridge: async (params: { uprojectPath: string; enableInUproject?: boolean }) => {
    const disabled = localAppsDisabled();
    if (disabled) return disabled;
    return ok(await localAppsService.installUnrealBridge(params));
  },

  uninstallUnrealBridge: async (uprojectPath: string) => {
    const disabled = localAppsDisabled();
    if (disabled) return disabled;
    await localAppsService.uninstallUnrealBridge(uprojectPath);
    return ok();
  },
});
