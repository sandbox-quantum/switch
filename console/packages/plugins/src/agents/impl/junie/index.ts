import { definePlugin, registerPluginBehavior } from '@switch-console/core/agents/plugins';
import { icon } from './icon';

/**
 * The Junie build Install puts on a device (Junie 26.12.1), named to Junie's
 * installers in `JUNIE_VERSION`. Update runs `junie update`, and sessions run
 * with Junie's own update check off. Junie's npm package is a launcher that
 * lags the builds, so it is offered as it is, unpinned.
 */
export const JUNIE_BUILD = '4289.3';
export const JUNIE_INSTALL_COMMAND = `curl -fsSL https://junie.jetbrains.com/install.sh | JUNIE_VERSION=${JUNIE_BUILD} bash`;
export const JUNIE_INSTALL_COMMAND_WINDOWS = `powershell -NoProfile -ExecutionPolicy Bypass -Command "[Environment]::SetEnvironmentVariable('JUNIE_VERSION', '${JUNIE_BUILD}', 'Process'); iex (irm 'https://junie.jetbrains.com/install.ps1')"`;
const JUNIE_NPM_INSTALL = 'npm install -g @jetbrains/junie';
const JUNIE_NPM_LINUX = {
  method: 'npm' as const,
  command: 'npm install -g --prefix "$HOME/.local" @jetbrains/junie',
  installedAt: ['.local/lib/node_modules/@jetbrains/junie/'],
};
/** Junie's release builds, one line per build and platform: the feed its installer reads. */
export const JUNIE_UPDATE_INFO_URL =
  'https://raw.githubusercontent.com/jetbrains-junie/junie/main/update-info.jsonl';

export const plugin = definePlugin(
  {
    id: 'junie',
    name: 'JetBrains Junie',
    shortName: 'Junie',
    description:
      "JetBrains' coding agent, run through its CLI over ACP with native approvals, model choice and saved conversations.",
    websiteUrl: 'https://junie.jetbrains.com/docs/junie-cli-acp.html',
    cliLabel: 'Junie CLI',
  },
  {
    autoApprove: {
      kind: 'supported',
    },
    effort: {
      kind: 'none',
    },
    hostDependency: {
      id: 'junie',
      binaryNames: ['junie'],
      versionEnv: { JUNIE_SKIP_UPDATE_CHECK: '1' },
      // The curl install's launcher reads its builds from JUNIE_DATA, else
      // from under $HOME, which the controller's version probe replaces.
      versionHomeEnv: { JUNIE_DATA: '.local/share/junie' },
      installCommands: {
        macos: [
          { method: 'curl', command: JUNIE_INSTALL_COMMAND, recommended: true },
          { method: 'homebrew', command: 'brew tap jetbrains-junie/junie && brew install junie' },
          { method: 'npm', command: JUNIE_NPM_INSTALL },
        ],
        linux: [
          { method: 'curl', command: JUNIE_INSTALL_COMMAND, recommended: true },
          JUNIE_NPM_LINUX,
        ],
        windows: [
          { method: 'powershell', command: JUNIE_INSTALL_COMMAND_WINDOWS, recommended: true },
          { method: 'npm', command: JUNIE_NPM_INSTALL },
        ],
      },
      updates: {
        kind: 'supported',
        releaseSource: {
          kind: 'none',
        },
        // `junie update` downloads the next version, applied at the next start.
        update: {
          kind: 'cli',
          args: ['update'],
        },
      },
    },
    mcp: {
      kind: 'none',
    },
    models: {
      kind: 'none',
    },
    plugins: {
      kind: 'none',
    },
    prompt: {
      kind: 'none',
    },
    sessions: {
      kind: 'resumable',
    },
    repoAgents: { kind: 'none' },
  },
  { icon }
);

/**
 * The version `junie --version` reports (`26.12.1`) for the newest build in
 * Junie's release feed, one JSON object per line and platform.
 */
export function junieLatestVersion(feed: string): string | null {
  let newest: { build: string; version: string } | null = null;
  for (const line of feed.split('\n')) {
    if (!line.trim()) continue;
    const entry = JSON.parse(line) as { version?: unknown; marketing?: unknown };
    if (typeof entry.version !== 'string' || typeof entry.marketing !== 'string') continue;
    if (!newest || compareBuilds(entry.version, newest.build) > 0)
      newest = { build: entry.version, version: entry.marketing };
  }
  return newest?.version ?? null;
}

/** Orders Junie builds (`4289.3`) part by part. */
function compareBuilds(a: string, b: string): number {
  const pa = a.split('.').map(Number);
  const pb = b.split('.').map(Number);
  for (let i = 0; i < Math.max(pa.length, pb.length); i++) {
    const difference = (pa[i] ?? 0) - (pb[i] ?? 0);
    if (difference) return difference;
  }
  return 0;
}

/** Junie's latest release, from the feed its own installer reads. */
export async function latestJunieVersion(): Promise<string | null> {
  const response = await fetch(JUNIE_UPDATE_INFO_URL, { signal: AbortSignal.timeout(10_000) });
  if (!response.ok) throw new Error(`Junie's release feed answered ${response.status}.`);
  return junieLatestVersion(await response.text());
}

export const provider = registerPluginBehavior(plugin, {
  hostDependency: { resolveLatestVersion: latestJunieVersion },
  prompt: {
    buildCommand: () => {
      throw new Error('Junie runs through the ACP session host.');
    },
  },
});
