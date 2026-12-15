import type {
  HostDependencyDescriptor,
  InstallOption,
  Platform,
} from '../../../host-dependencies/capability';

/** Build a single homebrew InstallOption fragment — composable via npmDependency extraOptions. */
export function homebrewOption(opts: {
  formula: string;
  cask?: boolean;
  recommended?: boolean;
}): InstallOption {
  const flag = opts.cask ? '--cask ' : '';
  return {
    method: 'homebrew',
    command: `brew install ${flag}${opts.formula}`,
    updateCommand: `brew upgrade ${flag}${opts.formula}`,
    uninstallCommand: `brew uninstall ${flag}${opts.formula}`,
    ...(opts.recommended ? { recommended: true } : {}),
  };
}

/** Build a full HostDependencyDescriptor for a globally-installed npm package. */
export function npmDependency(opts: {
  id: string;
  /** Bare package name used for npm install, update, uninstall, and releaseSource. */
  package: string;
  /** Binary names to probe; defaults to [opts.id]. */
  binaryNames?: string[];
  /** Extra flags inserted between `npm install -g` and the package (e.g. '--ignore-scripts'). */
  installFlags?: string;
  /**
   * Version qualifier appended to the install command only (e.g. '@latest').
   * Not appended to update/uninstall commands or releaseSource.
   */
  versionSuffix?: string;
  /**
   * The version Switch has tested, which the install command pins. Update
   * still moves to npm's latest: its command names `@latest`.
   */
  version?: string;
  /**
   * Install into the user prefix (`$HOME/.local`) on Linux. npm's default
   * global prefix there is a system directory, which the user a headless agent
   * controller runs as often cannot write to; Switch Console and the agent
   * controller both look for CLIs in `$HOME/.local/bin`. macOS and Windows keep
   * the plain global install, whose prefixes are the user's.
   */
  linuxUserPrefix?: boolean;
  /** Mark the npm option as the recommended install choice (default true). */
  recommended?: boolean;
  /** Optional link to documentation shown in the UI. */
  installDocs?: string;
  /** Skip executing the CLI after resolving its path (for CLIs with side-effectful --version). */
  skipVersionProbe?: boolean;
  /** Args passed when probing for a version string; defaults to ['--version']. */
  versionArgs?: string[];
  /** Environment the version probe runs with (`HostDependencyDescriptor.versionEnv`). */
  versionEnv?: Record<string, string>;
  /** Extra InstallOption entries appended per platform after the npm option. */
  extraOptions?: Partial<Record<Platform, InstallOption[]>>;
}): HostDependencyDescriptor {
  if (opts.version && opts.versionSuffix)
    throw new Error(`${opts.id}: name a pinned version or a version suffix, not both.`);
  const recommended = opts.recommended !== false;
  const flags = opts.installFlags ? `${opts.installFlags} ` : '';
  const pin = opts.version ? `@${opts.version}` : (opts.versionSuffix ?? '');

  const npmOption = (prefix: string): InstallOption => ({
    method: 'npm',
    command: `npm install -g ${prefix}${flags}${opts.package}${pin}`,
    ...(opts.version
      ? { updateCommand: `npm install -g ${prefix}${flags}${opts.package}@latest` }
      : {}),
    uninstallCommand: `npm uninstall -g ${prefix}${opts.package}`,
    ...(recommended ? { recommended: true } : {}),
  });

  // Where npm puts the package under the user prefix, so an installation found
  // there is known to be this option's and can be updated and uninstalled.
  const userPrefixOption: InstallOption = {
    ...npmOption('--prefix "$HOME/.local" '),
    installedAt: [`.local/lib/node_modules/${opts.package}/`],
  };

  const perPlatform = (platform: Platform): InstallOption[] => [
    platform === 'linux' && opts.linuxUserPrefix ? userPrefixOption : npmOption(''),
    ...(opts.extraOptions?.[platform] ?? []),
  ];

  return {
    id: opts.id,
    binaryNames: opts.binaryNames ?? [opts.id],
    ...(opts.installDocs ? { installDocs: opts.installDocs } : {}),
    ...(opts.skipVersionProbe ? { skipVersionProbe: true } : {}),
    ...(opts.versionArgs ? { versionArgs: opts.versionArgs } : {}),
    ...(opts.versionEnv ? { versionEnv: opts.versionEnv } : {}),
    installCommands: {
      macos: perPlatform('macos'),
      linux: perPlatform('linux'),
      windows: perPlatform('windows'),
    },
    updates: {
      kind: 'supported',
      releaseSource: { kind: 'npm', package: opts.package },
      update: { kind: 'package-manager' },
    },
    uninstall: { kind: 'package-manager' },
  };
}
