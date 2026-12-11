import { PROVIDER_RUNTIMES } from '@switch-console/agent-providers';
import { pluginRegistry } from '@switch-console/plugins/agents';
import { setGrokBuildEnabled } from '@switch-console/shared';
import { ensureUserBinDirsInPath } from '@main/utils/userEnv';
import { setAgentProviderCatalogue } from '@shared/core/providers/agent-provider-registry';
import { buildAgentProviderCatalogue } from './agent-provider-catalogue';

/**
 * Makes the `cursor` provider Grok Build in this process, or Cursor's CLI
 * again, as the servers Console is connected to say: Grok Build while any of
 * them turns `grok_build` on, as for the providers a flag offers. What
 * Console shows of the provider and looks for and installs on this computer
 * follow it: the catalogue is made again, for the window to read once it hears
 * the flags changed, and `~/.grok/bin` joins the PATH. Each agent controller
 * follows its own server instead. True when that changed it.
 */
export function followGrokBuild(on: boolean): boolean {
  if (!setGrokBuildEnabled(on)) return false;
  setAgentProviderCatalogue(
    buildAgentProviderCatalogue(pluginRegistry.getAll(), PROVIDER_RUNTIMES)
  );
  ensureUserBinDirsInPath();
  return true;
}
