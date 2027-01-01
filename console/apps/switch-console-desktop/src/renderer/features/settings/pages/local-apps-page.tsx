import { PageHeader } from '@switch-console/chat-ui/primitives/page-header';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useState } from 'react';
import { toast } from 'sonner';
import { describeFailure } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { SectionLabel } from './settings-server';

const DEFAULT_PIN_AGENT_ID = '__default__';

type SafetyClassKey = 'read' | 'visual' | 'scene_edit' | 'file_io' | 'destructive' | 'exec_code';
type ApprovalMode = 'auto' | 'ask' | 'deny';

const SAFETY_CLASS_META: readonly {
  key: SafetyClassKey;
  label: string;
  description: string;
}[] = [
  {
    key: 'read',
    label: 'Inspect & read',
    description: 'Scene hierarchy, active selection, asset registry, editor state, and logs.',
  },
  {
    key: 'visual',
    label: 'Visual capture',
    description: 'Viewport screenshots and fast preview renders for visual feedback.',
  },
  {
    key: 'scene_edit',
    label: 'Scene edits (Undo-safe)',
    description: 'Object/actor transforms, modifiers, materials, and data assets wrapped in Undo.',
  },
  {
    key: 'file_io',
    label: 'Save, import & export',
    description: 'Saving .blend/level files, exporting FBX/glTF/USD, and importing assets.',
  },
  {
    key: 'destructive',
    label: 'Destructive & heavy builds',
    description: 'Deleting objects or assets, overwriting files, and heavy compiles or bakes.',
  },
  {
    key: 'exec_code',
    label: 'Direct Python execution',
    description: 'Running arbitrary bpy / unreal Python scripts inside an Undo transaction.',
  },
];

export function LocalAppsSettingsPage() {
  const queryClient = useQueryClient();
  const [uprojectPath, setUprojectPath] = useState('');

  const statusQuery = useQuery({
    queryKey: ['local-apps', 'status'],
    queryFn: () => rpc.localApps.status(),
    refetchInterval: 4_000,
  });

  const instancesQuery = useQuery({
    queryKey: ['local-apps', 'instances'],
    queryFn: () => rpc.localApps.listInstances(),
    refetchInterval: 4_000,
  });

  const pinsQuery = useQuery({
    queryKey: ['local-apps', 'pins'],
    queryFn: () => rpc.localApps.listPins(),
  });

  const blenderQuery = useQuery({
    queryKey: ['local-apps', 'blender-installs'],
    queryFn: () => rpc.localApps.discoverBlender(),
  });

  const unrealEnginesQuery = useQuery({
    queryKey: ['local-apps', 'unreal-engines'],
    queryFn: () => rpc.localApps.discoverUnrealEngines(),
  });

  const trimmedUprojectPath = uprojectPath.trim();
  const unrealProjectQuery = useQuery({
    queryKey: ['local-apps', 'unreal-project', trimmedUprojectPath],
    queryFn: () => rpc.localApps.inspectUnrealProject(trimmedUprojectPath),
    enabled: trimmedUprojectPath.endsWith('.uproject'),
  });

  const policyQuery = useQuery({
    queryKey: ['local-apps', 'policy'],
    queryFn: () => rpc.localApps.getPolicy(),
  });

  const pinInstanceMutation = useMutation({
    mutationFn: (params: { app: 'blender' | 'unreal'; instanceId: string | null }) =>
      rpc.localApps.pinInstance({
        agentId: DEFAULT_PIN_AGENT_ID,
        app: params.app,
        instanceId: params.instanceId,
      }),
    onSuccess: (res) => {
      if (!res.success) {
        toast.error(res.error);
        return;
      }
      void queryClient.invalidateQueries({ queryKey: ['local-apps', 'pins'] });
    },
    onError: (error) => {
      toast.error(describeFailure(error, 'Could not update default pinned instance.').headline);
    },
  });

  const installUnrealMutation = useMutation({
    mutationFn: (path: string) =>
      rpc.localApps.installUnrealBridge({
        uprojectPath: path,
        enableInUproject: true,
      }),
    onSuccess: (res) => {
      if (!res.success) {
        toast.error(res.error);
        return;
      }
      toast.success('SwitchUnrealBridge installed. Rebuild and relaunch the editor to connect.');
      void queryClient.invalidateQueries({ queryKey: ['local-apps', 'unreal-project'] });
    },
    onError: (error) => {
      toast.error(describeFailure(error, 'Could not install SwitchUnrealBridge.').headline);
    },
  });

  const uninstallUnrealMutation = useMutation({
    mutationFn: (path: string) => rpc.localApps.uninstallUnrealBridge(path),
    onSuccess: (res) => {
      if (!res.success) {
        toast.error(res.error);
        return;
      }
      toast.success('SwitchUnrealBridge removed from project and .uproject.');
      void queryClient.invalidateQueries({ queryKey: ['local-apps', 'unreal-project'] });
    },
    onError: (error) => {
      toast.error(describeFailure(error, 'Could not remove SwitchUnrealBridge.').headline);
    },
  });

  const setGlobalModeMutation = useMutation({
    mutationFn: (params: { safetyClass: SafetyClassKey; mode: ApprovalMode }) =>
      rpc.localApps.setGlobalMode(params),
    onSuccess: (res) => {
      if (!res.success) {
        toast.error(res.error);
        return;
      }
      void queryClient.invalidateQueries({ queryKey: ['local-apps', 'policy'] });
    },
    onError: (error) => {
      toast.error(describeFailure(error, 'Could not update approval policy.').headline);
    },
  });

  const clearAgentOverrideMutation = useMutation({
    mutationFn: (params: { agentId: string; safetyClass: SafetyClassKey }) =>
      rpc.localApps.setAgentOverride({
        agentId: params.agentId,
        safetyClass: params.safetyClass,
        mode: null,
      }),
    onSuccess: (res) => {
      if (!res.success) {
        toast.error(res.error);
        return;
      }
      void queryClient.invalidateQueries({ queryKey: ['local-apps', 'policy'] });
    },
    onError: (error) => {
      toast.error(describeFailure(error, 'Could not clear per-agent override.').headline);
    },
  });

  const installBlenderMutation = useMutation({
    mutationFn: (params: { addonsDir: string; executablePath: string }) =>
      rpc.localApps.installBlenderBridge({
        addonsDir: params.addonsDir,
        executablePath: params.executablePath,
        enableInPreferences: true,
      }),
    onSuccess: (res) => {
      if (!res.success) {
        toast.error(res.error);
        return;
      }
      toast.success('Switch Blender Bridge installed and enabled.');
      void queryClient.invalidateQueries({ queryKey: ['local-apps', 'blender-installs'] });
    },
    onError: (error) => {
      toast.error(describeFailure(error, 'Could not install Switch Blender Bridge.').headline);
    },
  });

  const uninstallBlenderMutation = useMutation({
    mutationFn: (addonsDir: string) => rpc.localApps.uninstallBlenderBridge(addonsDir),
    onSuccess: (res) => {
      if (!res.success) {
        toast.error(res.error);
        return;
      }
      toast.success('Switch Blender Bridge removed.');
      void queryClient.invalidateQueries({ queryKey: ['local-apps', 'blender-installs'] });
    },
    onError: (error) => {
      toast.error(describeFailure(error, 'Could not remove Switch Blender Bridge.').headline);
    },
  });

  const brokerStatus = statusQuery.data?.data;
  const instances = instancesQuery.data?.data ?? [];
  const pins = pinsQuery.data?.data ?? [];
  const defaultPinByApp = new Map(
    pins.filter((p) => p.agentId === DEFAULT_PIN_AGENT_ID).map((p) => [p.app, p.instanceId])
  );
  const blenderInstalls = blenderQuery.data?.success ? blenderQuery.data.data : [];
  const unrealEngines = unrealEnginesQuery.data?.success ? unrealEnginesQuery.data.data : [];
  const inspectedProject = unrealProjectQuery.data?.success ? unrealProjectQuery.data.data : null;
  const inspectedProjectError =
    unrealProjectQuery.data && !unrealProjectQuery.data.success
      ? unrealProjectQuery.data.error
      : unrealProjectQuery.error
        ? describeFailure(unrealProjectQuery.error, 'Could not inspect .uproject.').headline
        : null;
  const globalPolicy = policyQuery.data?.data.global;
  const agentOverrides = Object.entries(policyQuery.data?.data.byAgent ?? {});

  return (
    <div className="space-y-8 pb-10">
      <PageHeader
        sticky
        title="Local apps"
        description="Connect local creative tools like Blender and Unreal Engine to your Switch agents."
      />

      <section className="space-y-3">
        <div className="flex items-center justify-between">
          <SectionLabel>Live connections</SectionLabel>
          <button
            type="button"
            onClick={() => {
              void queryClient.invalidateQueries({ queryKey: ['local-apps'] });
            }}
            className="hover:bg-muted rounded-md border border-border px-2.5 py-1 text-xs text-foreground"
          >
            Refresh
          </button>
        </div>
        <div className="space-y-3 rounded-lg border border-border p-4">
          <div className="flex items-center justify-between text-sm">
            <span className="flex items-center gap-2 text-foreground">
              <span
                aria-hidden
                className={`inline-block size-2 rounded-full ${
                  brokerStatus?.running ? 'bg-green-500' : 'bg-[var(--fg-passive)]'
                }`}
              />
              {brokerStatus?.running
                ? `Local Tool Broker listening on 127.0.0.1:${brokerStatus.port}`
                : 'Local Tool Broker is stopped'}
            </span>
            <span className="text-xs text-foreground-muted">
              {instances.length} {instances.length === 1 ? 'instance' : 'instances'} connected
            </span>
          </div>

          {instances.length === 0 ? (
            <p className="text-xs text-foreground-muted">
              No local apps connected yet. Open Blender with the Switch Bridge addon enabled and it
              will register here automatically.
            </p>
          ) : (
            <div className="divide-y divide-border rounded-md border border-border">
              {instances.map((inst) => (
                <div
                  key={inst.instanceId}
                  className="flex items-center justify-between gap-4 px-3 py-2.5 text-sm"
                >
                  <div className="min-w-0">
                    <div className="flex items-center gap-2 font-medium text-foreground">
                      <span className="capitalize">{inst.app}</span>
                      <span className="text-xs font-normal text-foreground-muted">
                        v{inst.appVersion} · {inst.mode} · PID {inst.pid}
                      </span>
                      {inst.pluginOutdated ? (
                        <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[11px] text-amber-600 dark:text-amber-400">
                          Plugin update available
                        </span>
                      ) : null}
                    </div>
                    <p className="truncate text-xs text-foreground-muted">
                      {inst.projectPath ?? 'Unsaved file'}
                    </p>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    <button
                      type="button"
                      disabled={pinInstanceMutation.isPending}
                      onClick={() => {
                        const isPinned = defaultPinByApp.get(inst.app) === inst.instanceId;
                        pinInstanceMutation.mutate({
                          app: inst.app,
                          instanceId: isPinned ? null : inst.instanceId,
                        });
                      }}
                      className={`rounded-md border px-2 py-0.5 text-xs transition-colors disabled:opacity-50 ${
                        defaultPinByApp.get(inst.app) === inst.instanceId
                          ? 'border-foreground bg-foreground text-background'
                          : 'hover:bg-muted border-border text-foreground'
                      }`}
                    >
                      {defaultPinByApp.get(inst.app) === inst.instanceId
                        ? 'Pinned'
                        : 'Pin as default'}
                    </button>
                    <span className="shrink-0 rounded-full bg-green-500/15 px-2 py-0.5 text-xs text-green-600 dark:text-green-400">
                      Connected
                    </span>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      </section>

      <section className="space-y-3">
        <SectionLabel>Blender installations</SectionLabel>
        <div className="space-y-3 rounded-lg border border-border p-4">
          {blenderQuery.isLoading ? (
            <p className="text-xs text-foreground-muted">Scanning for Blender installations…</p>
          ) : blenderInstalls.length === 0 ? (
            <p className="text-xs text-foreground-muted">
              No Blender installations detected in standard locations. Install Blender 4.x or set{' '}
              <code className="bg-muted rounded px-1 py-0.5">SWITCH_BLENDER_PATH</code>.
            </p>
          ) : (
            <div className="divide-y divide-border rounded-md border border-border">
              {blenderInstalls.map((install) => (
                <div
                  key={install.executablePath}
                  className="flex items-center justify-between gap-4 px-3 py-2.5 text-sm"
                >
                  <div className="min-w-0">
                    <div className="flex items-center gap-2 font-medium text-foreground">
                      <span>Blender {install.fullVersion}</span>
                      {install.addonInstalled ? (
                        <span
                          className={`rounded px-1.5 py-0.5 text-[11px] ${
                            install.pluginOutdated
                              ? 'bg-amber-500/15 text-amber-600 dark:text-amber-400'
                              : 'bg-green-500/15 text-green-600 dark:text-green-400'
                          }`}
                        >
                          {install.pluginOutdated
                            ? `Update available (v${install.installedPluginVersion ?? '?'})`
                            : `Bridge v${install.installedPluginVersion ?? 'installed'}`}
                        </span>
                      ) : (
                        <span className="bg-muted rounded px-1.5 py-0.5 text-[11px] text-foreground-muted">
                          Not installed
                        </span>
                      )}
                    </div>
                    <p className="truncate text-xs text-foreground-muted">
                      {install.executablePath}
                    </p>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    <button
                      type="button"
                      disabled={installBlenderMutation.isPending}
                      onClick={() =>
                        installBlenderMutation.mutate({
                          addonsDir: install.addonsDir,
                          executablePath: install.executablePath,
                        })
                      }
                      className="rounded-md bg-foreground px-2.5 py-1 text-xs font-medium text-background hover:opacity-90 disabled:opacity-50"
                    >
                      {install.addonInstalled
                        ? install.pluginOutdated
                          ? 'Update bridge'
                          : 'Reinstall'
                        : 'Install bridge'}
                    </button>
                    {install.addonInstalled ? (
                      <button
                        type="button"
                        disabled={uninstallBlenderMutation.isPending}
                        onClick={() => uninstallBlenderMutation.mutate(install.addonsDir)}
                        className="hover:bg-muted rounded-md border border-border px-2.5 py-1 text-xs text-foreground disabled:opacity-50"
                      >
                        Remove
                      </button>
                    ) : null}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      </section>

      <section className="space-y-3">
        <SectionLabel>Unreal Engine installations</SectionLabel>
        <div className="space-y-3 rounded-lg border border-border p-4">
          {unrealEnginesQuery.isLoading ? (
            <p className="text-xs text-foreground-muted">
              Scanning for Unreal Engine installations…
            </p>
          ) : unrealEngines.length === 0 ? (
            <p className="text-xs text-foreground-muted">
              No Unreal Engine 5.x installations detected in standard Epic Games folders. Install UE
              5.x or set <code className="bg-muted rounded px-1 py-0.5">SWITCH_UNREAL_PATH</code>.
            </p>
          ) : (
            <div className="divide-y divide-border rounded-md border border-border">
              {unrealEngines.map((engine) => (
                <div
                  key={engine.enginePath}
                  className="flex items-center justify-between gap-4 px-3 py-2.5 text-sm"
                >
                  <div className="min-w-0">
                    <div className="font-medium text-foreground">
                      Unreal Engine {engine.version}
                    </div>
                    <p className="truncate text-xs text-foreground-muted">{engine.enginePath}</p>
                  </div>
                  <span className="bg-muted shrink-0 rounded px-2 py-0.5 text-xs text-foreground-muted">
                    Engine detected
                  </span>
                </div>
              ))}
            </div>
          )}

          <div className="space-y-2 border-t border-border pt-3">
            <p className="text-xs font-medium text-foreground">Project bridge (.uproject)</p>
            <div className="flex items-center gap-2">
              <input
                type="text"
                value={uprojectPath}
                onChange={(e) => setUprojectPath(e.target.value)}
                placeholder="/path/to/MyGame.uproject"
                className="min-w-0 flex-1 rounded-md border border-border bg-background px-2.5 py-1.5 text-xs text-foreground"
              />
              <button
                type="button"
                onClick={async () => {
                  const res = await rpc.localApps.pickUnrealProject();
                  if (!res.success) {
                    toast.error(res.error);
                    return;
                  }
                  if (res.data) setUprojectPath(res.data);
                }}
                className="hover:bg-muted shrink-0 rounded-md border border-border px-2.5 py-1.5 text-xs text-foreground"
              >
                Choose .uproject
              </button>
            </div>
            {trimmedUprojectPath && !trimmedUprojectPath.endsWith('.uproject') ? (
              <p className="text-xs text-foreground-muted">
                Enter or choose a path ending in{' '}
                <code className="bg-muted rounded px-1">.uproject</code>.
              </p>
            ) : null}
            {unrealProjectQuery.isFetching ? (
              <p className="text-xs text-foreground-muted">Inspecting project…</p>
            ) : inspectedProjectError ? (
              <p className="text-xs text-destructive">{inspectedProjectError}</p>
            ) : inspectedProject ? (
              <div className="flex items-center justify-between gap-4 rounded-md border border-border px-3 py-2.5 text-sm">
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2 font-medium text-foreground">
                    <span>{inspectedProject.projectName}</span>
                    {inspectedProject.pluginInstalled ? (
                      <span
                        className={`rounded px-1.5 py-0.5 text-[11px] ${
                          inspectedProject.pluginOutdated
                            ? 'bg-amber-500/15 text-amber-600 dark:text-amber-400'
                            : 'bg-green-500/15 text-green-600 dark:text-green-400'
                        }`}
                      >
                        {inspectedProject.pluginOutdated
                          ? `Update available (v${inspectedProject.installedPluginVersion ?? '?'})`
                          : `Bridge v${inspectedProject.installedPluginVersion ?? 'installed'}`}
                      </span>
                    ) : (
                      <span className="bg-muted rounded px-1.5 py-0.5 text-[11px] text-foreground-muted">
                        Not installed
                      </span>
                    )}
                    {inspectedProject.pluginEnabledInUproject ? (
                      <span className="bg-muted rounded px-1.5 py-0.5 text-[11px] text-foreground-muted">
                        Enabled in .uproject
                      </span>
                    ) : null}
                    {!inspectedProject.pythonScriptPluginEnabled ? (
                      <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[11px] text-amber-600 dark:text-amber-400">
                        PythonScriptPlugin disabled
                      </span>
                    ) : null}
                  </div>
                  <p className="truncate text-xs text-foreground-muted">
                    {inspectedProject.engineAssociation
                      ? `UE ${inspectedProject.engineAssociation} · `
                      : ''}
                    {inspectedProject.uprojectPath}
                  </p>
                </div>
                <div className="flex shrink-0 items-center gap-2">
                  <button
                    type="button"
                    disabled={installUnrealMutation.isPending}
                    onClick={() => installUnrealMutation.mutate(inspectedProject.uprojectPath)}
                    className="rounded-md bg-foreground px-2.5 py-1 text-xs font-medium text-background hover:opacity-90 disabled:opacity-50"
                  >
                    {inspectedProject.pluginInstalled
                      ? inspectedProject.pluginOutdated
                        ? 'Update bridge'
                        : 'Reinstall'
                      : 'Install bridge'}
                  </button>
                  {inspectedProject.pluginInstalled ? (
                    <button
                      type="button"
                      disabled={uninstallUnrealMutation.isPending}
                      onClick={() => uninstallUnrealMutation.mutate(inspectedProject.uprojectPath)}
                      className="hover:bg-muted rounded-md border border-border px-2.5 py-1 text-xs text-foreground disabled:opacity-50"
                    >
                      Remove
                    </button>
                  ) : null}
                </div>
              </div>
            ) : null}
          </div>
        </div>
      </section>

      <section className="space-y-3">
        <SectionLabel>Auto-mode & approval policy</SectionLabel>
        <p className="text-xs text-foreground-muted">
          Choose which local app action categories run automatically and which ask for your approval
          first. Applies immediately to local app tool calls.
        </p>
        <div className="divide-y divide-border rounded-lg border border-border">
          {SAFETY_CLASS_META.map((item) => {
            const currentMode: ApprovalMode = globalPolicy?.[item.key] ?? 'ask';
            return (
              <div
                key={item.key}
                className="flex items-center justify-between gap-4 px-4 py-3 text-sm"
              >
                <div className="min-w-0">
                  <div className="font-medium text-foreground">{item.label}</div>
                  <p className="text-xs text-foreground-muted">{item.description}</p>
                </div>
                <div className="flex shrink-0 overflow-hidden rounded-md border border-border text-xs">
                  <button
                    type="button"
                    disabled={setGlobalModeMutation.isPending}
                    onClick={() =>
                      setGlobalModeMutation.mutate({ safetyClass: item.key, mode: 'auto' })
                    }
                    className={`px-3 py-1 transition-colors ${
                      currentMode === 'auto'
                        ? 'bg-foreground font-medium text-background'
                        : 'hover:bg-muted bg-background text-foreground-muted'
                    }`}
                  >
                    Auto
                  </button>
                  <button
                    type="button"
                    disabled={setGlobalModeMutation.isPending}
                    onClick={() =>
                      setGlobalModeMutation.mutate({ safetyClass: item.key, mode: 'ask' })
                    }
                    className={`border-l border-border px-3 py-1 transition-colors ${
                      currentMode === 'ask'
                        ? 'bg-foreground font-medium text-background'
                        : 'hover:bg-muted bg-background text-foreground-muted'
                    }`}
                  >
                    Ask
                  </button>
                  <button
                    type="button"
                    disabled={setGlobalModeMutation.isPending}
                    onClick={() =>
                      setGlobalModeMutation.mutate({ safetyClass: item.key, mode: 'deny' })
                    }
                    className={`border-l border-border px-3 py-1 transition-colors ${
                      currentMode === 'deny'
                        ? 'bg-foreground font-medium text-background'
                        : 'hover:bg-muted bg-background text-foreground-muted'
                    }`}
                  >
                    Deny
                  </button>
                </div>
              </div>
            );
          })}
        </div>
        {agentOverrides.length > 0 ? (
          <div className="space-y-2 pt-2">
            <p className="text-xs font-medium text-foreground">Per-agent overrides</p>
            <div className="divide-y divide-border rounded-lg border border-border">
              {agentOverrides.flatMap(([agentId, overrides]) =>
                Object.entries(overrides).map(([cls, mode]) => (
                  <div
                    key={`${agentId}:${cls}`}
                    className="flex items-center justify-between gap-4 px-4 py-2 text-xs"
                  >
                    <span className="text-foreground">
                      <code className="bg-muted rounded px-1 py-0.5">{agentId}</code> ·{' '}
                      <span>{cls}</span> → <strong className="capitalize">{mode}</strong>
                    </span>
                    <button
                      type="button"
                      disabled={clearAgentOverrideMutation.isPending}
                      onClick={() =>
                        clearAgentOverrideMutation.mutate({
                          agentId,
                          safetyClass: cls as SafetyClassKey,
                        })
                      }
                      className="hover:bg-muted rounded border border-border px-2 py-0.5 text-foreground disabled:opacity-50"
                    >
                      Reset
                    </button>
                  </div>
                ))
              )}
            </div>
          </div>
        ) : null}
      </section>
    </div>
  );
}
