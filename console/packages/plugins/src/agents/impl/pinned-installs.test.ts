import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { pluginRegistry } from '../registry';
import { CLINE_VERSION } from './cline';
import { COPILOT_VERSION } from './copilot';
import { DSH_INSTALL_VERSION } from './deepseek-harness';
import { DROID_VERSION } from './droid';
import { GOOSE_VERSION } from './goose';
import { HERMES_COMMIT } from './hermes';
import { JUNIE_BUILD, junieLatestVersion } from './junie';
import {
  KIRO_INSTALL_COMMAND,
  KIRO_UPDATE_COMMAND,
  KIRO_VERSION,
  kiroManifestVersion,
} from './kiro';
import { MISTRAL_VIBE_VERSION } from './mistral-vibe';
import { MUSE_BUILDS, MUSE_INSTALL_COMMAND, MUSE_VERSION } from './muse';
import { PI_VERSION } from './pi';
import { QWEN_VERSION } from './qwen';

/**
 * Each flagged provider's install names the release Switch has tested, so a
 * device gets that version rather than whatever the vendor shipped last.
 */
const PINS: Record<string, { pin: string; platforms: readonly ('macos' | 'linux' | 'windows')[] }> =
  {
    copilot: {
      pin: `@github/copilot@${COPILOT_VERSION}`,
      platforms: ['macos', 'linux', 'windows'],
    },
    pi: {
      pin: `@earendil-works/pi-coding-agent@${PI_VERSION}`,
      platforms: ['macos', 'linux', 'windows'],
    },
    droid: { pin: `@factory/cli@${DROID_VERSION}`, platforms: ['macos', 'linux', 'windows'] },
    qwen: { pin: `@qwen-code/qwen-code@${QWEN_VERSION}`, platforms: ['macos', 'linux', 'windows'] },
    cline: { pin: `cline@${CLINE_VERSION}`, platforms: ['macos', 'linux', 'windows'] },
    goose: { pin: `GOOSE_VERSION=v${GOOSE_VERSION}`, platforms: ['macos', 'linux'] },
    junie: { pin: `JUNIE_VERSION=${JUNIE_BUILD}`, platforms: ['macos', 'linux'] },
    'mistral-vibe': {
      pin: `mistral-vibe==${MISTRAL_VIBE_VERSION}`,
      platforms: ['macos', 'linux', 'windows'],
    },
    // Kiro's Windows installer takes no version.
    kiro: { pin: `--version ${KIRO_VERSION}`, platforms: ['macos', 'linux'] },
    'deepseek-harness': {
      pin: `@deepseek-ai/dsh@${DSH_INSTALL_VERSION}`,
      platforms: ['macos', 'linux'],
    },
    hermes: { pin: HERMES_COMMIT, platforms: ['macos', 'linux', 'windows'] },
  };

function hostDependency(id: string) {
  const plugin = pluginRegistry.getAll().find((p) => p.metadata.id === id);
  if (!plugin) throw new Error(`no plugin ${id}`);
  return plugin.capabilities.hostDependency;
}

function recommended(id: string, platform: 'macos' | 'linux' | 'windows') {
  const options = hostDependency(id).installCommands[platform] ?? [];
  return options.find((option) => option.recommended) ?? options[0];
}

describe.each(Object.entries(PINS))('%s install', (id, { pin, platforms }) => {
  it.each(platforms)('names the tested version on %s', (platform) => {
    expect(recommended(id, platform)?.command).toContain(pin);
  });

  it.each(platforms)('updates past that version on %s', (platform) => {
    if (id === 'deepseek-harness') return; // Its update stays on the gate's version.
    const option = recommended(id, platform);
    const updates = hostDependency(id).updates;
    const update =
      option?.updateCommand ??
      (updates.kind === 'supported' && updates.update.kind === 'cli'
        ? updates.update.args.join(' ')
        : undefined);
    expect(update).toBeDefined();
    expect(update).not.toContain(pin);
  });

  it('installs npm packages into the user prefix on Linux', () => {
    for (const option of hostDependency(id).installCommands.linux ?? []) {
      if (option.method !== 'npm') continue;
      expect(option.command).toContain('npm install -g --prefix "$HOME/.local" ');
      expect(option.installedAt?.[0]).toMatch(/^\.local\/lib\/node_modules\//);
    }
  });

  it('has somewhere to check for a newer release', () => {
    const updates = hostDependency(id).updates;
    expect(updates.kind).toBe('supported');
    const plugin = pluginRegistry.getAll().find((p) => p.metadata.id === id);
    const hasSource = updates.kind === 'supported' && updates.releaseSource.kind !== 'none';
    // Kiro and Junie read their vendor's own feed.
    const hasResolver = plugin?.behavior.hostDependency?.resolveLatestVersion !== undefined;
    expect(hasSource || hasResolver).toBe(true);
  });
});

describe('Muse install', () => {
  it('puts the tested release’s binary for the machine on macOS and Linux, checked against its SHA-256', () => {
    for (const platform of ['macos', 'linux'] as const) {
      const option = recommended('muse', platform);
      expect(option?.command).toBe(MUSE_INSTALL_COMMAND);
      expect(option?.installedAt).toEqual(['.local/bin/muse']);
    }
    expect(MUSE_INSTALL_COMMAND).toContain(`version=${MUSE_VERSION}&file=$f`);
    for (const build of Object.values(MUSE_BUILDS)) {
      expect(MUSE_INSTALL_COMMAND).toContain(`f=${build.file}; s=${build.sha256};;`);
    }
    // Meta's launcher would install the newest release and keep updating it.
    expect(MUSE_INSTALL_COMMAND).not.toContain('dev.meta.ai/install.sh');
  });

  it('installs the Linux builds the box image does', () => {
    const dockerfile = readFileSync(
      join(__dirname, '../../../../../../deploy/hosted/box/image/Dockerfile'),
      'utf8'
    );
    expect(dockerfile).toContain(`ARG MUSE_VERSION=${MUSE_VERSION}\n`);
    expect(dockerfile).toContain(`ARG MUSE_SHA256_AMD64=${MUSE_BUILDS['Linux:x86_64']!.sha256}\n`);
    expect(dockerfile).toContain(`ARG MUSE_SHA256_ARM64=${MUSE_BUILDS['Linux:aarch64']!.sha256}\n`);
  });
});

describe('Kiro install', () => {
  it('turns off its background updates once installed from Switch, which Update leaves off', () => {
    expect(KIRO_INSTALL_COMMAND).toMatch(
      / --force && "\$HOME\/\.local\/bin\/kiro-cli" settings app\.disableAutoupdates true$/
    );
    expect(KIRO_UPDATE_COMMAND).not.toContain('disableAutoupdates');
  });
});

describe('Kiro release manifest', () => {
  it('reads the version', () => {
    expect(kiroManifestVersion({ version: '3.10.0', packages: [] })).toBe('3.10.0');
  });

  it('has no version when the manifest names none', () => {
    expect(kiroManifestVersion({ packages: [] })).toBeNull();
    expect(kiroManifestVersion(null)).toBeNull();
  });
});

describe('Junie release feed', () => {
  it('answers the version `junie --version` reports for the newest build', () => {
    const feed = [
      '{"version":"4119.2","marketing":"26.11.2","platform":"linux-amd64"}',
      '{"version":"4289.3","marketing":"26.12.1","platform":"linux-amd64"}',
      '{"version":"4289.3","marketing":"26.12.1","platform":"macos-aarch64"}',
      '{"version":"999.9","marketing":"26.1.1","platform":"linux-amd64"}',
      '',
    ].join('\n');
    expect(junieLatestVersion(feed)).toBe('26.12.1');
  });

  it('has no version for an empty feed', () => {
    expect(junieLatestVersion('')).toBeNull();
  });
});
