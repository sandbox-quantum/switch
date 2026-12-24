import { describe, expect, it } from 'vitest';
import {
  DEFAULT_SAFETY_CLASS_POLICY,
  LocalAppsPolicyStore,
  partitionToolsByPolicy,
} from './policy';
import { BLENDER_TOOL_SPECS } from './protocol';

describe('LocalAppsPolicyStore', () => {
  it('starts with sensible defaults (read/visual/scene_edit auto, file_io/destructive/exec_code ask)', () => {
    const store = new LocalAppsPolicyStore();
    expect(store.resolve('blender')).toEqual(DEFAULT_SAFETY_CLASS_POLICY);
    expect(store.resolve('blender').read).toBe('auto');
    expect(store.resolve('blender').visual).toBe('auto');
    expect(store.resolve('blender').scene_edit).toBe('auto');
    expect(store.resolve('blender').file_io).toBe('ask');
    expect(store.resolve('blender').destructive).toBe('ask');
    expect(store.resolve('blender').exec_code).toBe('ask');
  });

  it('applies override precedence: global -> byApp -> byAgent', () => {
    const store = new LocalAppsPolicyStore();
    store.setGlobalMode('exec_code', 'ask');
    store.setAppOverride('blender', 'exec_code', 'auto');
    store.setAgentOverride('strict-agent', 'exec_code', 'ask');

    expect(store.resolve('unreal').exec_code).toBe('ask');
    expect(store.resolve('blender').exec_code).toBe('auto');
    expect(store.resolve('blender', 'strict-agent').exec_code).toBe('ask');

    // Clearing an override falls back cleanly
    store.setAgentOverride('strict-agent', 'exec_code', null);
    expect(store.resolve('blender', 'strict-agent').exec_code).toBe('auto');
  });

  it('partitions Blender tools into auto and guarded sets according to policy', () => {
    const store = new LocalAppsPolicyStore();
    const initial = partitionToolsByPolicy(BLENDER_TOOL_SPECS, store.resolve('blender'));
    const autoNames = initial.autoTools.map((t) => t.name);
    const guardedNames = initial.guardedTools.map((t) => t.name);

    expect(autoNames).toContain('blender_get_state');
    expect(autoNames).toContain('blender_capture_viewport');
    expect(autoNames).toContain('blender_manage_objects');
    expect(guardedNames).toContain('blender_export_asset');
    expect(guardedNames).toContain('blender_exec_python');

    // User flips exec_code to auto
    store.setGlobalMode('exec_code', 'auto');
    const updated = partitionToolsByPolicy(BLENDER_TOOL_SPECS, store.resolve('blender'));
    expect(updated.autoTools.map((t) => t.name)).toContain('blender_exec_python');
    expect(updated.guardedTools.map((t) => t.name)).not.toContain('blender_exec_python');
  });
});
