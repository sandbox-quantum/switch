import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { LocalAppBroker } from './broker';
import { DiskSaveCommit } from './commit';
import { validateVisualArtifactSize, VISUAL_SIZE_LIMITS } from './media';

describe('DiskSaveCommit', () => {
  const dirs: string[] = [];

  afterEach(async () => {
    for (const dir of dirs.splice(0).reverse()) {
      await rm(dir, { recursive: true, force: true });
    }
  });

  it('commits Blender save + optional export with approved context', async () => {
    const callTool = vi.fn().mockResolvedValue({ ok: true, data: {} });
    const broker = { callTool } as unknown as LocalAppBroker;
    const action = new DiskSaveCommit(broker);

    const res = await action.commit({
      instanceId: 'blender-1',
      app: 'blender',
      projectPath: '/studio/hero.blend',
      checkpointRef: '/studio/hero.checkpoint.blend',
      requestedBy: 'artist-a',
      approvedBy: 'art-lead',
      summary: 'Adjusted silhouette',
      artifacts: [],
      exportPath: '/studio/pipeline/exports/hero.glb',
      exportFormat: 'GLB',
      agentId: 'studio-blender',
    });

    expect(res.savedPaths).toEqual(['/studio/hero.blend', '/studio/pipeline/exports/hero.glb']);
    expect(callTool).toHaveBeenCalledTimes(2);
    expect(callTool.mock.calls[0]?.[0]).toBe('blender_save_or_checkpoint');
    expect(callTool.mock.calls[0]?.[2]?.approved).toBe(true);
    expect(callTool.mock.calls[1]?.[0]).toBe('blender_export_asset');
  });

  it('commits Unreal save_all and reverts Blender checkpoint on disk', async () => {
    const callTool = vi.fn().mockResolvedValue({ ok: true, data: {} });
    const broker = { callTool } as unknown as LocalAppBroker;
    const action = new DiskSaveCommit(broker);

    const ueRes = await action.commit({
      instanceId: 'ue-1',
      app: 'unreal',
      projectPath: '/studio/Game.uproject',
      checkpointRef: 'baseline-1',
      requestedBy: 'designer-b',
      approvedBy: 'tech-art-lead',
      summary: 'Updated lighting',
      artifacts: [],
    });
    expect(ueRes.savedPaths).toEqual(['/studio/Game.uproject']);
    expect(callTool.mock.calls[0]?.[0]).toBe('unreal_run_build_or_compile');

    const dir = await mkdtemp(join(tmpdir(), 'switch-commit-'));
    dirs.push(dir);
    const blend = join(dir, 'hero.blend');
    const cp = join(dir, 'hero.checkpoint.blend');
    await writeFile(cp, 'clean-checkpoint', 'utf8');
    await writeFile(blend, 'dirty-edits', 'utf8');

    const rev = await action.revert({
      instanceId: 'blender-1',
      app: 'blender',
      projectPath: blend,
      checkpointRef: cp,
      requestedBy: 'artist-a',
      approvedBy: 'art-lead',
      summary: 'Discard',
      artifacts: [],
    });
    expect(rev.revertedTo).toBe(cp);
    expect(await readFile(blend, 'utf8')).toBe('clean-checkpoint');
    expect(callTool).toHaveBeenCalledWith(
      'blender_exec_python',
      expect.objectContaining({ instanceId: 'blender-1' }),
      expect.objectContaining({ approved: true })
    );

    // Unreal revert fails loudly instead of faking success.
    await expect(
      action.revert({
        instanceId: 'ue-1',
        app: 'unreal',
        projectPath: '/studio/Game.uproject',
        checkpointRef: 'baseline-1',
        requestedBy: 'designer-b',
        approvedBy: 'tech-art-lead',
        summary: 'Discard',
        artifacts: [],
      })
    ).rejects.toThrow(/not supported/i);
  });

  it('enforces platform visual size limits', async () => {
    const dir = await mkdtemp(join(tmpdir(), 'switch-media-'));
    dirs.push(dir);
    const small = join(dir, 'small.png');
    await writeFile(small, Buffer.alloc(1024));
    const check = await validateVisualArtifactSize(small, 'image/png');
    expect(check.ok).toBe(true);
    expect(VISUAL_SIZE_LIMITS['image/png']).toBe(5 * 1024 * 1024);
    expect(VISUAL_SIZE_LIMITS['video/mp4']).toBe(16 * 1024 * 1024);
  });
});
