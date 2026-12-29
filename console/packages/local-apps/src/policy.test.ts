import { mkdtemp, mkdir, rm, symlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import {
  createDefaultLocalAppsPolicy,
  DEFAULT_REMOTE_SAFETY_CLASS_POLICY,
  LocalAppsPolicyStore,
  partitionToolsByPolicy,
  resolveSafetyPolicy,
  validateJailedPath,
  validateToolPathArgs,
} from './policy';
import { BLENDER_TOOL_SPECS } from './protocol';

describe('LocalAppsPolicyStore', () => {
  it('resolves global -> byApp -> byAgent overrides in order', () => {
    const store = new LocalAppsPolicyStore();
    expect(store.resolve('blender')).toEqual(createDefaultLocalAppsPolicy().global);

    store.setGlobalMode('file_io', 'auto');
    expect(store.resolve('blender').file_io).toBe('auto');

    store.setAppOverride('blender', 'file_io', 'ask');
    expect(store.resolve('blender').file_io).toBe('ask');
    expect(store.resolve('unreal').file_io).toBe('auto');

    store.setAgentOverride('agent-1', 'file_io', 'auto');
    expect(store.resolve('blender', 'agent-1').file_io).toBe('auto');
    expect(store.resolve('blender', 'agent-2').file_io).toBe('ask');

    store.setAgentOverride('agent-1', 'file_io', null);
    expect(store.resolve('blender', 'agent-1').file_io).toBe('ask');
  });

  it('uses remote policy profile with exec_code denied for remote/unattended callers', () => {
    const config = createDefaultLocalAppsPolicy();
    const localPolicy = resolveSafetyPolicy(config, 'blender', 'studio-blender');
    expect(localPolicy.exec_code).toBe('ask');

    const remotePolicy = resolveSafetyPolicy(config, 'blender', 'studio-blender', {
      remote: true,
    });
    expect(remotePolicy).toEqual(DEFAULT_REMOTE_SAFETY_CLASS_POLICY);
    expect(remotePolicy.exec_code).toBe('deny');

    const unattendedPolicy = resolveSafetyPolicy(config, 'unreal', 'studio-unreal', {
      unattended: true,
    });
    expect(unattendedPolicy.exec_code).toBe('deny');
  });

  it('partitions tools into auto and guarded sets according to resolved policy', () => {
    const store = new LocalAppsPolicyStore();
    const policy = store.resolve('blender');
    const { autoTools, guardedTools } = partitionToolsByPolicy(BLENDER_TOOL_SPECS, policy);

    expect(autoTools.some((t) => t.name === 'blender_get_state')).toBe(true);
    expect(autoTools.some((t) => t.name === 'blender_manage_objects')).toBe(true);
    expect(guardedTools.some((t) => t.name === 'blender_save_or_checkpoint')).toBe(true);
    expect(guardedTools.some((t) => t.name === 'blender_exec_python')).toBe(true);
  });

  it('keeps exec_code in guarded set when policy is deny', () => {
    const store = new LocalAppsPolicyStore();
    const remotePolicy = store.resolve('blender', undefined, { remote: true });
    const { autoTools, guardedTools } = partitionToolsByPolicy(BLENDER_TOOL_SPECS, remotePolicy);
    expect(autoTools.some((t) => t.name === 'blender_exec_python')).toBe(false);
    expect(guardedTools.some((t) => t.name === 'blender_exec_python')).toBe(true);
  });
});

describe('path jailing', () => {
  const dirs: string[] = [];

  afterEach(async () => {
    for (const dir of dirs.splice(0).reverse()) {
      await rm(dir, { recursive: true, force: true });
    }
  });

  it('allows paths inside configured project or inbox roots and rejects traversal or symlink escapes', async () => {
    const root = await mkdtemp(join(tmpdir(), 'switch-jail-'));
    const outside = await mkdtemp(join(tmpdir(), 'switch-outside-'));
    dirs.push(root, outside);

    const projectDir = join(root, 'project');
    const inboxDir = join(root, '.switch-inbox', 'turn-1');
    await mkdir(projectDir, { recursive: true });
    await mkdir(inboxDir, { recursive: true });
    await writeFile(join(outside, 'secret.txt'), 'nope', 'utf8');
    await symlink(outside, join(projectDir, 'escape-link'));

    const allowedRoots = [projectDir, inboxDir];

    expect(validateJailedPath(join(projectDir, 'exports', 'hero.glb'), allowedRoots).ok).toBe(true);
    expect(validateJailedPath(join(inboxDir, 'ref.png'), allowedRoots).ok).toBe(true);
    expect(validateJailedPath('exports/hero.glb', allowedRoots, projectDir).ok).toBe(true);

    // Directory traversal rejected
    expect(validateJailedPath('../outside/secret.txt', allowedRoots, projectDir).ok).toBe(false);
    // Absolute outside path rejected
    expect(validateJailedPath(join(outside, 'secret.txt'), allowedRoots).ok).toBe(false);
    // Symlink escaping allowed root rejected (both existing and non-existent target)
    expect(validateJailedPath(join(projectDir, 'escape-link', 'secret.txt'), allowedRoots).ok).toBe(
      false
    );
    expect(validateJailedPath(join(projectDir, 'escape-link', 'new.glb'), allowedRoots).ok).toBe(
      false
    );

    // Nested texture paths checked too
    const texCheck = validateToolPathArgs(
      {
        textures: {
          baseColorPath: join(projectDir, 'escape-link', 'albedo.png'),
        },
      },
      allowedRoots
    );
    expect(texCheck.ok).toBe(false);
    if (!texCheck.ok) {
      expect(texCheck.field).toBe('textures.baseColorPath');
    }
  });
});
