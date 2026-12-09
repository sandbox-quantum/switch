import z from 'zod';
import { definePluginCapability } from '../lib/plugins/capability';
import type { DependencyStatus, ProbeResult } from './runtime/types';

export const PLATFORMS = ['macos', 'windows', 'linux'] as const;
export type Platform = (typeof PLATFORMS)[number];

export const INSTALL_METHODS = [
  'installer-macos',
  'installer-windows',
  'installer-linux',
  'homebrew',
  'winget',
  'powershell',
  'npm',
  'apt',
  'curl',
  'pip',
  'cargo',
  'other',
] as const;
export type InstallMethod = (typeof INSTALL_METHODS)[number];

export const installOptionSchema = z.object({
  method: z.enum(INSTALL_METHODS),
  command: z.string(),
  /** Human-readable display name shown in the UI. Defaults to a humanized method label. */
  label: z.string().optional(),
  /** When true this option is preselected and sorted first. */
  recommended: z.boolean().optional(),
  /** Update command for installs made via this method. When absent, falls back to re-running
   *  `command` for package-manager updates or the dependency's own CLI update command. */
  updateCommand: z.string().optional(),
  /** Uninstall command for installs made via this method. Required when the descriptor's
   *  `uninstall.kind` is `'package-manager'`. */
  uninstallCommand: z.string().optional(),
  /** Where this option puts the binary, relative to the home directory and matched without
   *  regard to case or slash direction: a folder when it ends in a separator
   *  (`.opencode\\bin\\`), else the binary itself. An installation found there was made by this
   *  option, so it is updated and uninstalled with this option's commands: an installer that
   *  writes to a folder of its own leaves nothing a package manager could be asked about. */
  installedAt: z.array(z.string()).optional(),
  /**
   * An installation older than `below` is on an earlier release line that this option
   * replaces rather than updates, typically because a renamed package owns the same
   * command and the package manager will not install over it. Updating such an
   * installation runs `removeCommand`, then `command`; if that install fails,
   * `restoreCommand`, with `{version}` replaced by the removed version, puts the
   * earlier line back, so the host is not left without the dependency. `summary` is
   * shown to the person before they choose to upgrade: what carries over and what changes.
   */
  lineMigration: z
    .object({
      below: z.string(),
      removeCommand: z.string(),
      restoreCommand: z.string(),
      summary: z.string(),
      /**
       * Run before anything is removed; the migration goes ahead only when it
       * succeeds, and otherwise stops with `blockedMessage`, changing nothing.
       * For a platform that cannot replace a program while it runs.
       */
      precheck: z.object({ command: z.string(), blockedMessage: z.string() }).optional(),
    })
    .optional(),
});
export type InstallOption = z.output<typeof installOptionSchema>;

/** Where to look up the latest published version. */
export const releaseSourceSchema = z.discriminatedUnion('kind', [
  z.object({ kind: z.literal('npm'), package: z.string() }),
  z.object({ kind: z.literal('github'), repo: z.templateLiteral([z.string(), '/', z.string()]) }),
  z.object({ kind: z.literal('none') }),
]);
export type ReleaseSource = z.output<typeof releaseSourceSchema>;

export const updateStrategySchema = z.discriminatedUnion('kind', [
  /** Re-run the install command for the method that was used, or the first/recommended option. */
  z.object({ kind: z.literal('package-manager') }),
  /** Run the dependency's own update subcommand, e.g. `claude update`. */
  z.object({ kind: z.literal('cli'), args: z.array(z.string()) }),
  /** Dependency manages its own updates; Switch Console reports the version diff but takes no action. */
  z.object({ kind: z.literal('auto') }),
  z.object({ kind: z.literal('none') }),
]);
export type UpdateStrategy = z.output<typeof updateStrategySchema>;

export const updatesDescriptorSchema = z.discriminatedUnion('kind', [
  z.object({
    kind: z.literal('supported'),
    releaseSource: releaseSourceSchema,
    update: updateStrategySchema,
  }),
  z.object({ kind: z.literal('none') }),
]);
export type UpdatesDescriptor = z.output<typeof updatesDescriptorSchema>;

export const uninstallStrategySchema = z.discriminatedUnion('kind', [
  /** Run the per-method `uninstallCommand` declared on the matching InstallOption. */
  z.object({ kind: z.literal('package-manager') }),
  /** Run the dependency's own uninstall subcommand, e.g. `claude uninstall`. */
  z.object({ kind: z.literal('cli'), args: z.array(z.string()) }),
  /** Uninstall not supported via Switch Console; hide the option in the UI. */
  z.object({ kind: z.literal('none') }),
]);
export type UninstallStrategy = z.output<typeof uninstallStrategySchema>;

export const hostDependencyDescriptorSchema = z.object({
  id: z.string(),
  /** Binary names to try in order; first success wins. */
  binaryNames: z.array(z.string()).min(1),
  /** Args passed when probing for a version string. Defaults to ['--version']. */
  versionArgs: z.array(z.string()).optional(),
  /**
   * Environment the version probe runs with: what stops the CLI updating
   * itself as it starts, so the probe neither updates it nor reports a build
   * it downloaded for itself. The same as its runtime's `selfUpdateOffEnv`.
   * Applied on macOS and Linux.
   */
  versionEnv: z.record(z.string(), z.string()).optional(),
  /**
   * Variables the agent controller's version probe sets, unless its
   * environment does, to these paths relative to the home the controller
   * runs in: where a launcher installed into that home finds its builds
   * (Junie's `JUNIE_DATA`). The controller probes with a home of its own,
   * under which such a launcher finds nothing.
   */
  versionHomeEnv: z.record(z.string(), z.string()).optional(),
  /** Skip executing the CLI after resolving its path.
   *  Use for CLIs whose version command has project-local side effects. */
  skipVersionProbe: z.boolean().optional(),
  installCommands: z.partialRecord(z.enum(PLATFORMS), z.array(installOptionSchema)),
  /** Optional link to installation documentation, shown in the dependency detail view. */
  installDocs: z.string().optional(),
  updates: updatesDescriptorSchema,
  /** Uninstall strategy. When absent, uninstall is not supported. */
  uninstall: uninstallStrategySchema.optional(),
});
export type HostDependencyDescriptor = z.output<typeof hostDependencyDescriptorSchema>;

export type IHostDependencyBehavior = {
  /**
   * Override the generic release-source resolution for unusual version feeds.
   * Used even where `releaseSource` is `none`: the feed is the vendor's own.
   */
  resolveLatestVersion?(): Promise<string | null>;
  /**
   * Override the static UpdateStrategy.cli args with a computed command.
   * Receives the resolved binary path; return { command, args } to run.
   */
  buildUpdateCommand?(binaryPath: string): { command: string; args: string[] };
  /**
   * Override the static UninstallStrategy.cli args with a computed command.
   * Receives the resolved binary path; return { command, args } to run.
   */
  buildUninstallCommand?(binaryPath: string): { command: string; args: string[] };
  /**
   * Override the default status resolution logic.
   * Useful for CLIs that exit non-zero on `--version` but are still available.
   */
  resolveStatus?(result: ProbeResult): DependencyStatus;
};

export const hostDependencyCapability = definePluginCapability<IHostDependencyBehavior>()(
  'host-dependency',
  hostDependencyDescriptorSchema
);
