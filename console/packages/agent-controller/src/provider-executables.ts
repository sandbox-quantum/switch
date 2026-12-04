import { UsageError } from './errors';
import type { Provider } from './schemas';

/**
 * The executable chosen for each provider that has one, by provider: an
 * absolute path, or a bare name looked up on PATH. A provider with none is
 * looked up on PATH under the names its plugin declares.
 */
export type ProviderExecutables = Readonly<Record<Provider, string>>;

/**
 * The environment variable that chooses `provider`'s executable on a machine
 * whose controller runs as a service (set in its --env-file):
 * `SWITCH_CONTROLLER_CLAUDE_EXECUTABLE`, `SWITCH_CONTROLLER_MISTRAL_VIBE_EXECUTABLE`.
 */
export function providerExecutableVariable(provider: Provider): string {
  return `SWITCH_CONTROLLER_${provider.toUpperCase().replace(/[^A-Z0-9]/g, '_')}_EXECUTABLE`;
}

/**
 * The executables chosen with `--provider-executable <provider>=<path>`
 * (which Switch Console passes for what is chosen in its settings), over
 * those chosen in the environment. A flag naming a provider this controller
 * does not run, or no executable, is refused rather than ignored.
 */
export function providerExecutables(
  flags: readonly string[],
  env: NodeJS.ProcessEnv,
  providers: readonly Provider[]
): ProviderExecutables {
  const chosen: Record<Provider, string> = {};
  for (const provider of providers) {
    const value = env[providerExecutableVariable(provider)]?.trim();
    if (value) chosen[provider] = value;
  }
  for (const flag of flags) {
    const at = flag.indexOf('=');
    const provider = at > 0 ? flag.slice(0, at) : '';
    const executable = at > 0 ? flag.slice(at + 1).trim() : '';
    if (!provider || !executable)
      throw new UsageError(
        `--provider-executable takes <provider>=<executable>, as claude=/usr/local/bin/claude; got '${flag}'.`
      );
    if (!providers.includes(provider))
      throw new UsageError(
        `--provider-executable names '${provider}', which is not a provider this controller runs (${providers.join(', ')}).`
      );
    chosen[provider] = executable;
  }
  return chosen;
}
