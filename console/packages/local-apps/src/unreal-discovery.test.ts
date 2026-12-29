import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { afterEach, describe, expect, it } from 'vitest';
import { UNREAL_BRIDGE_PLUGIN_VERSION } from './protocol';
import {
  inspectUnrealProject,
  installUnrealPlugin,
  UNREAL_PLUGIN_NAME,
  uninstallUnrealPlugin,
} from './unreal-discovery';

describe('unreal-discovery', () => {
  const tempDirs: string[] = [];

  afterEach(async () => {
    for (const dir of tempDirs.splice(0)) {
      await rm(dir, { recursive: true, force: true });
    }
  });

  it('installs the bundled C++ SwitchUnrealBridge plugin, enables it in .uproject, inspects, and uninstalls', async () => {
    const root = await mkdtemp(join(tmpdir(), 'switch-unreal-test-'));
    tempDirs.push(root);
    const uprojectPath = join(root, 'MyGame.uproject');
    await writeFile(
      uprojectPath,
      JSON.stringify({ FileVersion: 3, EngineAssociation: '5.5', Plugins: [] }, null, 2),
      'utf8'
    );

    const before = await inspectUnrealProject(uprojectPath);
    expect(before.projectName).toBe('MyGame');
    expect(before.engineAssociation).toBe('5.5');
    expect(before.pluginInstalled).toBe(false);
    expect(before.pluginEnabledInUproject).toBe(false);

    const here = dirname(fileURLToPath(import.meta.url));
    const sourcePluginDir = join(here, '..', 'plugins', 'unreal-plugin', UNREAL_PLUGIN_NAME);

    const installed = await installUnrealPlugin({
      sourcePluginDir,
      uprojectPath,
      enableInUproject: true,
    });
    expect(installed.version).toBe(UNREAL_BRIDGE_PLUGIN_VERSION);
    expect(installed.updatedUproject).toBe(true);

    const after = await inspectUnrealProject(uprojectPath);
    expect(after.pluginInstalled).toBe(true);
    expect(after.installedPluginVersion).toBe(UNREAL_BRIDGE_PLUGIN_VERSION);
    expect(after.pluginOutdated).toBe(false);
    expect(after.pluginEnabledInUproject).toBe(true);
    expect(after.pythonScriptPluginEnabled).toBe(true);

    const upluginRaw = await readFile(
      join(root, 'Plugins', UNREAL_PLUGIN_NAME, `${UNREAL_PLUGIN_NAME}.uplugin`),
      'utf8'
    );
    expect(JSON.parse(upluginRaw).FriendlyName).toBe('Switch Console Bridge');

    await uninstallUnrealPlugin(uprojectPath);
    const removed = await inspectUnrealProject(uprojectPath);
    expect(removed.pluginInstalled).toBe(false);
    expect(removed.pluginEnabledInUproject).toBe(false);
    expect(removed.pythonScriptPluginEnabled).toBe(true);
  });
});
