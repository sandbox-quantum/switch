import type { DependencyId } from '@switch-console/core/deps/runtime';
import type { IHostDependencyStore } from '@main/core/dependencies/host-dependency-store';

/**
 * The executable chosen in Settings for each of `providers` that has one, on
 * this computer: a pinned installation or a path (as saved), or a command
 * (looked up on PATH by the controller). An install method or automatic
 * detection chooses no executable, so the controller looks on its own PATH,
 * as Console's own sessions do (`resolveAgentExecutable`).
 */
export async function chosenProviderExecutables(
  store: IHostDependencyStore,
  providers: readonly string[]
): Promise<Record<string, string>> {
  const chosen: Record<string, string> = {};
  for (const provider of providers) {
    const selection = await store.getSelection('local', provider as DependencyId);
    const executable =
      selection?.kind === 'pinned'
        ? selection.realpath
        : selection?.kind === 'path'
          ? selection.path
          : selection?.kind === 'cli'
            ? selection.command
            : null;
    if (executable?.trim()) chosen[provider] = executable.trim();
  }
  return chosen;
}

/** `--provider-executable <provider>=<executable>` for each executable chosen, in provider order. */
export function providerExecutableArgs(executables: Readonly<Record<string, string>>): string[] {
  return Object.keys(executables)
    .sort()
    .flatMap((provider) => ['--provider-executable', `${provider}=${executables[provider]}`]);
}
