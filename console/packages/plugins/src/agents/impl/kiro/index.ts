import { definePlugin, registerPluginBehavior } from '@switch-console/core/agents/plugins';
import { icon } from './icon';

/**
 * The Kiro CLI release Install puts on a device. `--force` replaces an
 * installation without asking on a terminal, which an install from Switch does
 * not have. Update runs the script without a version, which installs the
 * latest. Kiro's Windows installer takes no version, so Windows installs the
 * latest.
 *
 * On macOS and Linux nothing but Kiro's own `app.disableAutoupdates` setting
 * stops its background updates (`KIRO_NO_AUTO_UPDATE` is read on Windows), so
 * an install from Switch, which is of the version Switch tested, turns that
 * setting on, in the person's own Kiro settings. A Kiro installed some other
 * way keeps its settings; `kiro-cli settings --delete app.disableAutoupdates`
 * gives the updates back. Both installers put `kiro-cli` in `~/.local/bin`.
 */
export const KIRO_VERSION = '3.10.0';
const KIRO_AUTOUPDATES_OFF = '"$HOME/.local/bin/kiro-cli" settings app.disableAutoupdates true';
export const KIRO_INSTALL_COMMAND = `curl -fsSL https://cli.kiro.dev/install | bash -s -- --version ${KIRO_VERSION} --force && ${KIRO_AUTOUPDATES_OFF}`;
export const KIRO_UPDATE_COMMAND = 'curl -fsSL https://cli.kiro.dev/install | bash -s -- --force';
/** The latest release Kiro's own installer and updater read. */
export const KIRO_MANIFEST_URL = 'https://prod.download.cli.kiro.dev/stable/latest/manifest.json';
/**
 * Kiro's documented Windows install, `irm 'https://cli.kiro.dev/install.ps1' | iex`
 * (https://kiro.dev/docs/getting-started/installation/), run through `powershell -c` so it
 * works from cmd.exe as well as PowerShell. Written without `$` or `%` for the same reason.
 */
export const KIRO_INSTALL_WINDOWS =
  'powershell -ExecutionPolicy ByPass -c "irm https://cli.kiro.dev/install.ps1 | iex"';

export const plugin = definePlugin(
  {
    id: 'kiro',
    name: 'AWS Kiro',
    shortName: 'Kiro',
    description:
      "Kiro's agent CLI over ACP, with its own sign-in, model choice, approvals and persistent conversations.",
    websiteUrl: 'https://kiro.dev/docs/cli/acp/',
    cliLabel: 'Kiro CLI',
  },
  {
    autoApprove: {
      kind: 'supported',
    },
    effort: {
      kind: 'none',
    },
    hostDependency: {
      id: 'kiro',
      binaryNames: ['kiro-cli'],
      versionEnv: { KIRO_NO_AUTO_UPDATE: '1' },
      installCommands: {
        macos: [
          {
            method: 'curl',
            command: KIRO_INSTALL_COMMAND,
            updateCommand: KIRO_UPDATE_COMMAND,
          },
        ],
        linux: [
          {
            method: 'curl',
            command: KIRO_INSTALL_COMMAND,
            updateCommand: KIRO_UPDATE_COMMAND,
            installedAt: ['.local/bin/kiro-cli'],
          },
        ],
        windows: [
          {
            method: 'powershell',
            command: KIRO_INSTALL_WINDOWS,
          },
        ],
      },
      updates: {
        kind: 'supported',
        releaseSource: {
          kind: 'none',
        },
        update: {
          kind: 'package-manager',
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

/** The version in Kiro's release manifest, or null when it names none. */
export function kiroManifestVersion(manifest: unknown): string | null {
  const version = (manifest as { version?: unknown } | null)?.version;
  return typeof version === 'string' && version.trim() ? version.trim() : null;
}

/** Kiro's latest release, from the manifest its own installer reads. */
export async function latestKiroVersion(): Promise<string | null> {
  const response = await fetch(KIRO_MANIFEST_URL, { signal: AbortSignal.timeout(10_000) });
  if (!response.ok) throw new Error(`Kiro's release manifest answered ${response.status}.`);
  return kiroManifestVersion(await response.json());
}

export const provider = registerPluginBehavior(plugin, {
  hostDependency: { resolveLatestVersion: latestKiroVersion },
  prompt: {
    buildCommand: () => {
      throw new Error('Kiro CLI runs through the ACP session host.');
    },
  },
});
