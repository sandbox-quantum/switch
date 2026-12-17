import { ok } from '@switch-console/shared';
import { createRPCController } from '@shared/lib/ipc/rpc';
import type { ApprovalMode, SafetyClassPolicy } from './policy';
import type { LocalAppKind, SafetyClass } from './protocol';
import { localAppsService } from './service';

export const localAppsController = createRPCController({
  status: () => ok(localAppsService.getStatus()),

  listInstances: (appKind?: LocalAppKind) => ok(localAppsService.listInstances(appKind)),

  pinInstance: (params: { agentId: string; app: LocalAppKind; instanceId: string | null }) => {
    localAppsService.pinInstance(params.agentId, params.app, params.instanceId);
    return ok();
  },

  getPolicy: () => ok(localAppsService.getPolicy()),

  setGlobalMode: async (params: { safetyClass: SafetyClass; mode: ApprovalMode }) =>
    ok(await localAppsService.setGlobalMode(params.safetyClass, params.mode)),

  setGlobalPolicy: async (patch: Partial<SafetyClassPolicy>) =>
    ok(await localAppsService.setGlobalPolicy(patch)),

  setAppOverride: async (params: {
    app: LocalAppKind;
    safetyClass: SafetyClass;
    mode: ApprovalMode | null;
  }) => ok(await localAppsService.setAppOverride(params.app, params.safetyClass, params.mode)),

  setAgentOverride: async (params: {
    agentId: string;
    safetyClass: SafetyClass;
    mode: ApprovalMode | null;
  }) =>
    ok(await localAppsService.setAgentOverride(params.agentId, params.safetyClass, params.mode)),

  configureAgentLocalApps: async (params: {
    agentId: string;
    entries: { app: LocalAppKind; autoApprove?: SafetyClass[] }[];
  }) => {
    await localAppsService.configureAgentLocalApps(params.agentId, params.entries);
    return ok();
  },

  discoverBlender: async (extraPaths?: string[]) =>
    ok(await localAppsService.discoverBlender(extraPaths)),

  installBlenderBridge: async (params: {
    addonsDir: string;
    executablePath?: string;
    enableInPreferences?: boolean;
  }) => ok(await localAppsService.installBlenderBridge(params)),

  uninstallBlenderBridge: async (addonsDir: string) => {
    await localAppsService.uninstallBlenderBridge(addonsDir);
    return ok();
  },

  discoverUnrealEngines: async () => ok(await localAppsService.discoverUnrealEngines()),

  inspectUnrealProject: async (uprojectPath: string) =>
    ok(await localAppsService.inspectUnrealProject(uprojectPath)),

  installUnrealBridge: async (params: { uprojectPath: string; enableInUproject?: boolean }) =>
    ok(await localAppsService.installUnrealBridge(params)),

  uninstallUnrealBridge: async (uprojectPath: string) => {
    await localAppsService.uninstallUnrealBridge(uprojectPath);
    return ok();
  },
});
