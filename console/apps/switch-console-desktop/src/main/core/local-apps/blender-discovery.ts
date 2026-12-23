import { execFile } from 'node:child_process';
import { existsSync } from 'node:fs';
import { cp, mkdir, readdir, readFile, rename, rm, writeFile } from 'node:fs/promises';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { BLENDER_BRIDGE_PLUGIN_VERSION } from './protocol';

const execFileAsync = promisify(execFile);

export const BLENDER_ADDON_MODULE = 'switch_blender_bridge';
export const MIN_BLENDER_VERSION = { major: 4, minor: 0 } as const;

export function isSupportedBlenderVersion(majorMinor: string): boolean {
  const match = majorMinor.match(/^(\d+)\.(\d+)$/);
  if (!match) return false;
  const major = Number(match[1]);
  const minor = Number(match[2]);
  if (major > MIN_BLENDER_VERSION.major) return true;
  return major === MIN_BLENDER_VERSION.major && minor >= MIN_BLENDER_VERSION.minor;
}

export interface DiscoveredBlenderInstall {
  executablePath: string;
  fullVersion: string;
  majorMinor: string;
  addonsDir: string;
  addonInstalled: boolean;
  installedPluginVersion: string | null;
  pluginOutdated: boolean;
}

export function parseBlenderVersionOutput(output: string): {
  fullVersion: string;
  majorMinor: string;
} | null {
  const match = output.match(/Blender\s+(\d+)\.(\d+)(?:\.(\d+))?/i);
  if (!match) return null;
  const major = match[1]!;
  const minor = match[2]!;
  const patch = match[3] ?? '0';
  return {
    fullVersion: `${major}.${minor}.${patch}`,
    majorMinor: `${major}.${minor}`,
  };
}

export function resolveBlenderAddonsDir(
  majorMinor: string,
  platform: NodeJS.Platform = process.platform,
  home: string = homedir(),
  env: NodeJS.ProcessEnv = process.env
): string {
  if (platform === 'darwin') {
    return join(home, 'Library', 'Application Support', 'Blender', majorMinor, 'scripts', 'addons');
  }
  if (platform === 'win32') {
    const appData = env.APPDATA ?? join(home, 'AppData', 'Roaming');
    return join(appData, 'Blender Foundation', 'Blender', majorMinor, 'scripts', 'addons');
  }
  const xdgConfig = env.XDG_CONFIG_HOME ?? join(home, '.config');
  return join(xdgConfig, 'blender', majorMinor, 'scripts', 'addons');
}

async function candidateBlenderPaths(
  platform: NodeJS.Platform = process.platform,
  env: NodeJS.ProcessEnv = process.env
): Promise<string[]> {
  const candidates = new Set<string>();

  if (env.SWITCH_BLENDER_PATH) {
    candidates.add(env.SWITCH_BLENDER_PATH);
  }

  if (platform === 'darwin') {
    candidates.add('/Applications/Blender.app/Contents/MacOS/Blender');
    try {
      const entries = await readdir('/Applications');
      for (const entry of entries) {
        if (/^Blender.*\.app$/i.test(entry)) {
          candidates.add(join('/Applications', entry, 'Contents', 'MacOS', 'Blender'));
        }
      }
    } catch {
      // Ignore unreadable /Applications
    }
  } else if (platform === 'win32') {
    const programFiles = env.PROGRAMFILES ?? 'C:\\Program Files';
    const base = join(programFiles, 'Blender Foundation');
    try {
      const entries = await readdir(base);
      for (const entry of entries) {
        candidates.add(join(base, entry, 'blender.exe'));
      }
    } catch {
      // Ignore missing directory
    }
  } else {
    candidates.add('/usr/bin/blender');
    candidates.add('/usr/local/bin/blender');
    candidates.add('/snap/bin/blender');
  }

  return Array.from(candidates).filter((p) => existsSync(p));
}

async function readInstalledAddonVersion(addonsDir: string): Promise<string | null> {
  const versionFile = join(addonsDir, BLENDER_ADDON_MODULE, 'VERSION');
  try {
    const content = await readFile(versionFile, 'utf8');
    return content.trim() || null;
  } catch {
    return null;
  }
}

export async function probeBlenderExecutable(
  executablePath: string,
  platform: NodeJS.Platform = process.platform
): Promise<DiscoveredBlenderInstall | null> {
  try {
    const { stdout } = await execFileAsync(executablePath, ['--version'], {
      timeout: 5_000,
    });
    const parsed = parseBlenderVersionOutput(stdout);
    if (!parsed || !isSupportedBlenderVersion(parsed.majorMinor)) return null;

    const addonsDir = resolveBlenderAddonsDir(parsed.majorMinor, platform);
    const addonPath = join(addonsDir, BLENDER_ADDON_MODULE);
    const addonInstalled = existsSync(addonPath);
    const installedPluginVersion = addonInstalled
      ? await readInstalledAddonVersion(addonsDir)
      : null;

    return {
      executablePath,
      fullVersion: parsed.fullVersion,
      majorMinor: parsed.majorMinor,
      addonsDir,
      addonInstalled,
      installedPluginVersion,
      pluginOutdated: addonInstalled && installedPluginVersion !== BLENDER_BRIDGE_PLUGIN_VERSION,
    };
  } catch {
    return null;
  }
}

export async function discoverBlenderInstalls(
  extraPaths: readonly string[] = []
): Promise<DiscoveredBlenderInstall[]> {
  const found = new Set<string>(await candidateBlenderPaths());
  for (const p of extraPaths) {
    if (existsSync(p)) found.add(p);
  }

  const results: DiscoveredBlenderInstall[] = [];
  for (const executablePath of found) {
    const probed = await probeBlenderExecutable(executablePath);
    if (probed) results.push(probed);
  }
  return results;
}

export async function installBlenderAddon(options: {
  sourceAddonDir: string;
  addonsDir: string;
  executablePath?: string;
  enableInPreferences?: boolean;
}): Promise<{ installedPath: string; version: string; enabledInPreferences: boolean }> {
  const targetDir = join(options.addonsDir, BLENDER_ADDON_MODULE);
  const stamp = `${process.pid}-${Date.now()}`;
  const stagingDir = join(options.addonsDir, `.${BLENDER_ADDON_MODULE}.staging-${stamp}`);
  const backupDir = join(options.addonsDir, `.${BLENDER_ADDON_MODULE}.backup-${stamp}`);

  await mkdir(options.addonsDir, { recursive: true });
  let movedExisting = false;
  try {
    await cp(options.sourceAddonDir, stagingDir, { recursive: true });
    await writeFile(join(stagingDir, 'VERSION'), `${BLENDER_BRIDGE_PLUGIN_VERSION}\n`, 'utf8');

    if (existsSync(targetDir)) {
      await rename(targetDir, backupDir);
      movedExisting = true;
    }
    await rename(stagingDir, targetDir);
  } catch (error) {
    await rm(stagingDir, { recursive: true, force: true }).catch(() => undefined);
    if (movedExisting && !existsSync(targetDir) && existsSync(backupDir)) {
      await rename(backupDir, targetDir).catch(() => undefined);
    }
    throw error;
  }

  if (movedExisting) {
    await rm(backupDir, { recursive: true, force: true }).catch(() => undefined);
  }

  let enabledInPreferences = false;
  if (options.enableInPreferences && options.executablePath) {
    const probed = await probeBlenderExecutable(options.executablePath);
    if (!probed) {
      throw new Error(
        `Blender at ${options.executablePath} is missing or older than the minimum supported version (${MIN_BLENDER_VERSION.major}.${MIN_BLENDER_VERSION.minor}).`
      );
    }
    const expr = [
      'import bpy',
      `res = bpy.ops.preferences.addon_enable(module="${BLENDER_ADDON_MODULE}")`,
      `assert res == {"FINISHED"}, f"addon_enable returned {res}"`,
      'bpy.ops.wm.save_userpref()',
    ].join('; ');
    await execFileAsync(
      options.executablePath,
      ['--background', '--python-exit-code', '1', '--python-expr', expr],
      {
        timeout: 30_000,
      }
    );
    enabledInPreferences = true;
  }

  return {
    installedPath: targetDir,
    version: BLENDER_BRIDGE_PLUGIN_VERSION,
    enabledInPreferences,
  };
}

export async function uninstallBlenderAddon(addonsDir: string): Promise<void> {
  const targetDir = join(addonsDir, BLENDER_ADDON_MODULE);
  await rm(targetDir, { recursive: true, force: true });
}
