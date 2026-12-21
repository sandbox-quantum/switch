import { PageHeader } from '@switch-console/chat-ui/primitives/page-header';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { toast } from 'sonner';
import { describeFailure } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { SectionLabel } from './settings-server';

type SafetyClassKey = 'read' | 'visual' | 'scene_edit' | 'file_io' | 'destructive' | 'exec_code';
type ApprovalMode = 'auto' | 'ask';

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

  const blenderQuery = useQuery({
    queryKey: ['local-apps', 'blender-installs'],
    queryFn: () => rpc.localApps.discoverBlender(),
  });

  const unrealEnginesQuery = useQuery({
    queryKey: ['local-apps', 'unreal-engines'],
    queryFn: () => rpc.localApps.discoverUnrealEngines(),
  });

  const policyQuery = useQuery({
    queryKey: ['local-apps', 'policy'],
    queryFn: () => rpc.localApps.getPolicy(),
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
  const blenderInstalls = blenderQuery.data?.success ? blenderQuery.data.data : [];
  const unrealEngines = unrealEnginesQuery.data?.success ? unrealEnginesQuery.data.data : [];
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
                  <span className="shrink-0 rounded-full bg-green-500/15 px-2 py-0.5 text-xs text-green-600 dark:text-green-400">
                    Connected
                  </span>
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
                    C++ Bridge ready
                  </span>
                </div>
              ))}
            </div>
          )}
        </div>
      </section>

      <section className="space-y-3">
        <SectionLabel>Auto-mode & approval policy</SectionLabel>
        <p className="text-xs text-foreground-muted">
          Choose which local app action categories run automatically and which ask for your approval
          first. Applies to new agent sessions.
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
