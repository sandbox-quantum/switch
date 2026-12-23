import { existsSync } from 'node:fs';
import { cp, mkdir, readdir, readFile, rename, rm, writeFile } from 'node:fs/promises';
import { homedir } from 'node:os';
import { basename, dirname, join } from 'node:path';
import { UNREAL_BRIDGE_PLUGIN_VERSION } from './protocol';

export const UNREAL_PLUGIN_NAME = 'SwitchUnrealBridge';

export interface DiscoveredUnrealEngine {
  enginePath: string;
  version: string;
}

export interface InspectedUnrealProject {
  uprojectPath: string;
  projectName: string;
  engineAssociation: string | null;
  pluginInstalled: boolean;
  installedPluginVersion: string | null;
  pluginOutdated: boolean;
  pluginEnabledInUproject: boolean;
  pythonScriptPluginEnabled: boolean;
}

interface UProjectJson {
  EngineAssociation?: string;
  Plugins?: Array<{ Name: string; Enabled: boolean }>;
  [key: string]: unknown;
}

export async function discoverUnrealEngines(
  platform: NodeJS.Platform = process.platform,
  env: NodeJS.ProcessEnv = process.env
): Promise<DiscoveredUnrealEngine[]> {
  const results: DiscoveredUnrealEngine[] = [];
  const seen = new Set<string>();

  const addIfValid = (enginePath: string, version: string) => {
    if (!seen.has(enginePath) && existsSync(enginePath)) {
      seen.add(enginePath);
      results.push({ enginePath, version });
    }
  };

  if (env.SWITCH_UNREAL_PATH) {
    addIfValid(env.SWITCH_UNREAL_PATH, basename(env.SWITCH_UNREAL_PATH));
  }

  const scanParent = async (parentDir: string) => {
    try {
      const entries = await readdir(parentDir);
      for (const entry of entries) {
        const match = entry.match(/^UE_(\d+\.\d+(?:\.\d+)?)$/i);
        if (match) {
          addIfValid(join(parentDir, entry), match[1]!);
        }
      }
    } catch {
      // Ignore missing or unreadable Epic Games folder
    }
  };

  if (platform === 'darwin') {
    await scanParent('/Users/Shared/Epic Games');
  } else if (platform === 'win32') {
    await scanParent(join(env.PROGRAMFILES ?? 'C:\\Program Files', 'Epic Games'));
  } else {
    await scanParent(join(homedir(), 'UnrealEngine'));
  }

  return results;
}

export async function inspectUnrealProject(uprojectPath: string): Promise<InspectedUnrealProject> {
  const raw = await readFile(uprojectPath, 'utf8');
  const parsed = JSON.parse(raw) as UProjectJson;
  const projectDir = dirname(uprojectPath);
  const pluginDir = join(projectDir, 'Plugins', UNREAL_PLUGIN_NAME);
  const pluginInstalled = existsSync(join(pluginDir, `${UNREAL_PLUGIN_NAME}.uplugin`));

  let installedPluginVersion: string | null = null;
  if (pluginInstalled) {
    try {
      installedPluginVersion = (await readFile(join(pluginDir, 'VERSION'), 'utf8')).trim() || null;
    } catch {
      installedPluginVersion = null;
    }
  }

  const plugins = Array.isArray(parsed.Plugins) ? parsed.Plugins : [];
  const isEnabled = (name: string) => plugins.some((p) => p.Name === name && p.Enabled === true);

  return {
    uprojectPath,
    projectName: basename(uprojectPath, '.uproject'),
    engineAssociation:
      typeof parsed.EngineAssociation === 'string' ? parsed.EngineAssociation : null,
    pluginInstalled,
    installedPluginVersion,
    pluginOutdated: pluginInstalled && installedPluginVersion !== UNREAL_BRIDGE_PLUGIN_VERSION,
    pluginEnabledInUproject: isEnabled(UNREAL_PLUGIN_NAME),
    pythonScriptPluginEnabled: isEnabled('PythonScriptPlugin'),
  };
}

export async function installUnrealPlugin(options: {
  sourcePluginDir: string;
  uprojectPath: string;
  enableInUproject?: boolean;
}): Promise<{ installedPath: string; version: string; updatedUproject: boolean }> {
  const projectDir = dirname(options.uprojectPath);
  const pluginsDir = join(projectDir, 'Plugins');
  const targetDir = join(pluginsDir, UNREAL_PLUGIN_NAME);
  const stamp = `${process.pid}-${Date.now()}`;
  const stagingDir = join(pluginsDir, `.${UNREAL_PLUGIN_NAME}.staging-${stamp}`);
  const backupDir = join(pluginsDir, `.${UNREAL_PLUGIN_NAME}.backup-${stamp}`);

  await mkdir(pluginsDir, { recursive: true });
  let movedExisting = false;
  try {
    await cp(options.sourcePluginDir, stagingDir, { recursive: true });
    await writeFile(join(stagingDir, 'VERSION'), `${UNREAL_BRIDGE_PLUGIN_VERSION}\n`, 'utf8');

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

  let updatedUproject = false;
  if (options.enableInUproject ?? true) {
    const raw = await readFile(options.uprojectPath, 'utf8');
    const parsed = JSON.parse(raw) as UProjectJson;
    const plugins = Array.isArray(parsed.Plugins) ? [...parsed.Plugins] : [];

    for (const requiredName of [
      UNREAL_PLUGIN_NAME,
      'PythonScriptPlugin',
      'EditorScriptingUtilities',
    ]) {
      const existing = plugins.find((p) => p.Name === requiredName);
      if (existing) {
        if (!existing.Enabled) {
          existing.Enabled = true;
          updatedUproject = true;
        }
      } else {
        plugins.push({ Name: requiredName, Enabled: true });
        updatedUproject = true;
      }
    }

    if (updatedUproject) {
      parsed.Plugins = plugins;
      await writeFile(options.uprojectPath, `${JSON.stringify(parsed, null, '\t')}\n`, 'utf8');
    }
  }

  return {
    installedPath: targetDir,
    version: UNREAL_BRIDGE_PLUGIN_VERSION,
    updatedUproject,
  };
}

export async function uninstallUnrealPlugin(uprojectPath: string): Promise<void> {
  const targetDir = join(dirname(uprojectPath), 'Plugins', UNREAL_PLUGIN_NAME);
  await rm(targetDir, { recursive: true, force: true });

  if (!existsSync(uprojectPath)) return;
  const raw = await readFile(uprojectPath, 'utf8');
  const parsed = JSON.parse(raw) as UProjectJson;
  if (!Array.isArray(parsed.Plugins)) return;
  const filtered = parsed.Plugins.filter((p) => p.Name !== UNREAL_PLUGIN_NAME);
  if (filtered.length !== parsed.Plugins.length) {
    parsed.Plugins = filtered;
    await writeFile(uprojectPath, `${JSON.stringify(parsed, null, '\t')}\n`, 'utf8');
  }
}
