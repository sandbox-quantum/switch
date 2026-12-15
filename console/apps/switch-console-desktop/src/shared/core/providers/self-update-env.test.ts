import { PROVIDER_RUNTIMES } from '@switch-console/agent-providers';
import { pluginRegistry } from '@switch-console/plugins/agents';
import { expect, it } from 'vitest';

// Sessions run with the runtime's half, and Console's and the agent controller's
// version probes with the plugin's: the version a device shows is the one its
// sessions run. A probe may set more (Cline's telemetry off, so `--version`
// doesn't wait on a request), never less.
it.each(PROVIDER_RUNTIMES.map((runtime) => [runtime.id, runtime.selfUpdateOffEnv] as const))(
  "probes %s's version with the same updating off as its sessions",
  (id, selfUpdateOffEnv) => {
    const plugin = pluginRegistry.getAll().find((p) => p.metadata.id === id);
    expect(plugin?.capabilities.hostDependency.versionEnv ?? {}).toMatchObject(selfUpdateOffEnv);
  }
);
