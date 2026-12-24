import { definePlugin, registerPluginBehavior } from '@switch-console/core/agents/plugins';
import { icon } from './icon';

/**
 * The Muse Code release tested with Switch and installed in Switch Cloud boxes
 * (`deploy/hosted/box/image/Dockerfile`).
 */
export const MUSE_VERSION = '1.4.28-R10562.1';

/**
 * Each macOS and Linux build of `MUSE_VERSION` and its SHA-256, from Meta's
 * release manifest for that version (`…/download/?channel=muse&version=…&file=manifest.json`).
 * The Linux ones are the box image's.
 */
export const MUSE_BUILDS: Readonly<Record<string, { file: string; sha256: string }>> = {
  'Darwin:arm64': {
    file: 'muse-aarch64-macos',
    sha256: 'b1d3a4032de4adceb19e247e1a423d1c4b0edaf425b1627333413382411a956e',
  },
  'Darwin:x86_64': {
    file: 'muse-x86-macos',
    sha256: '1325a2dc30e34766dd0306e3fa90a4b3155af677861cbaa59e021289c4ad4497',
  },
  'Linux:aarch64': {
    file: 'muse-aarch64-linux',
    sha256: '393b3b966506ea0d6576ac3e7dc0327873d1c1fb2845561033061a631b708246',
  },
  'Linux:x86_64': {
    file: 'muse-x86-linux',
    sha256: '987080744b3928c3dd9b6ad1165632991b089c044609af7daec1efcd303d4202',
  },
};

/** Where Meta serves `file` of `MUSE_VERSION` (a build, or `manifest.json`), to the launcher's user agent. */
export const museDownloadUrl = (file: string): string =>
  `https://lookaside.facebook.com/lookaside/muse/download/?channel=muse&version=${MUSE_VERSION}&file=${file}`;

/**
 * Install on macOS and Linux: `MUSE_VERSION`'s standalone binary for the
 * machine, checked against its SHA-256 and put in `~/.local/bin/muse`, as the
 * box image installs it. Meta's own installer always installs the newest
 * release behind a launcher that updates it. Run in bash whatever the
 * person's shell, which it is written for.
 */
export const MUSE_INSTALL_COMMAND = `bash -c '${[
  'set -euo pipefail',
  'case "$(uname -s):$(uname -m)" in ' +
    Object.entries(MUSE_BUILDS)
      .map(([platform, build]) => {
        const match = platform === 'Linux:aarch64' ? 'Linux:aarch64|Linux:arm64' : platform;
        return `${match}) f=${build.file}; s=${build.sha256};;`;
      })
      .join(' ') +
    ' *) echo "Muse Code has no build for $(uname -s) $(uname -m)" >&2; exit 1;; esac',
  'd="$HOME/.local/bin"; mkdir -p "$d"; t="$(mktemp)"; trap "rm -f $t" EXIT',
  `curl -fsSL -A muse-code/launcher-4 -o "$t" "${museDownloadUrl('$f')}"`,
  'if command -v sha256sum >/dev/null; then echo "$s  $t" | sha256sum -c - >/dev/null; else echo "$s  $t" | shasum -a 256 -c - >/dev/null; fi',
  'chmod 755 "$t"; mv -f "$t" "$d/muse"',
].join('; ')}'`;

/** Install on Windows: Meta's installer, which installs the newest release, with its updates off. */
export const MUSE_INSTALL_COMMAND_WINDOWS =
  "powershell -ExecutionPolicy ByPass -c \"[Environment]::SetEnvironmentVariable('MUSE_NO_AUTO_UPDATE', '1', 'Process'); irm https://dev.meta.ai/install.ps1 | iex\"";

export const plugin = definePlugin(
  {
    id: 'muse',
    name: 'Muse Code',
    shortName: 'Muse',
    description:
      "Meta's terminal coding agent powered by Muse Spark over MSP (Muse Session Protocol), with approvals, reasoning effort, model switching and resumable sessions.",
    websiteUrl: 'https://dev.meta.ai',
    cliLabel: 'Muse CLI',
  },
  {
    autoApprove: {
      kind: 'supported',
    },
    effort: {
      kind: 'none',
    },
    hostDependency: {
      id: 'muse',
      binaryNames: ['muse'],
      versionEnv: { MUSE_NO_AUTO_UPDATE: '1' },
      installCommands: {
        macos: [
          {
            method: 'curl',
            command: MUSE_INSTALL_COMMAND,
            recommended: true,
            installedAt: ['.local/bin/muse'],
          },
        ],
        linux: [
          {
            method: 'curl',
            command: MUSE_INSTALL_COMMAND,
            recommended: true,
            installedAt: ['.local/bin/muse'],
          },
        ],
        windows: [
          { method: 'powershell', command: MUSE_INSTALL_COMMAND_WINDOWS, recommended: true },
        ],
      },
      updates: {
        kind: 'none',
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

export const provider = registerPluginBehavior(plugin, {
  prompt: {
    buildCommand: () => {
      throw new Error('Muse Code runs through the MSP session host.');
    },
  },
  mcp: {
    // Muse takes its MCP servers over the MSP session host, not a config
    // file, so there is no file for these to read or write.
    readServers: async () => [],
    writeServers: async () => {},
    removeServer: async () => {},
    // Read at session start, and only the model and the instructions.
    launchProfileSettings: () => ({}),
  },
});
