import { copyFile } from 'node:fs/promises';
import type { LocalAppBroker, ToolCallContext } from './broker';
import type { LocalAppKind, ToolArtifact } from './protocol';

export interface CommitContext {
  instanceId: string;
  app: LocalAppKind;
  projectPath: string;
  checkpointRef: string;
  requestedBy: string;
  approvedBy: string;
  summary: string;
  artifacts: ToolArtifact[];
  /** Optional pipeline export path (Blender) executed alongside save. */
  exportPath?: string;
  exportFormat?: 'GLB' | 'FBX' | 'USD';
  agentId?: string;
  workingDir?: string;
}

export interface CommitResult {
  savedPaths: string[];
  ref?: string;
}

export interface RevertResult {
  revertedTo: string;
}

/**
 * Persistence seam invoked only after reviewer approval.
 * v1 ships `DiskSaveCommit`; future Git LFS and Perforce changelist
 * implementations drop in behind the same interface.
 */
export interface CommitAction {
  commit(ctx: CommitContext): Promise<CommitResult>;
  revert(ctx: CommitContext): Promise<RevertResult>;
}

/**
 * v1 persistence implementation: saves approved edits to host disk via the
 * active Blender/Unreal bridge and reverts by restoring the pre-turn
 * checkpoint copy or reloading the clean level.
 */
export class DiskSaveCommit implements CommitAction {
  constructor(private readonly broker: LocalAppBroker) {}

  async commit(ctx: CommitContext): Promise<CommitResult> {
    const callCtx: ToolCallContext = {
      agentId: ctx.agentId,
      workingDir: ctx.workingDir,
      requester: ctx.requestedBy,
      approved: true,
    };
    const savedPaths: string[] = [];

    if (ctx.app === 'blender') {
      const saveRes = await this.broker.callTool(
        'blender_save_or_checkpoint',
        { mode: 'save', instanceId: ctx.instanceId },
        callCtx
      );
      if (!saveRes.ok) {
        throw new Error(
          `DiskSaveCommit failed saving Blender project: [${saveRes.errorCode ?? 'EXECUTION_ERROR'}] ${saveRes.errorMessage ?? 'unknown error'}`
        );
      }
      savedPaths.push(ctx.projectPath);

      if (ctx.exportPath) {
        const exportRes = await this.broker.callTool(
          'blender_export_asset',
          {
            outputPath: ctx.exportPath,
            format: ctx.exportFormat ?? 'GLB',
            instanceId: ctx.instanceId,
          },
          callCtx
        );
        if (!exportRes.ok) {
          throw new Error(
            `DiskSaveCommit failed exporting Blender asset: [${exportRes.errorCode ?? 'EXECUTION_ERROR'}] ${exportRes.errorMessage ?? 'unknown error'}`
          );
        }
        savedPaths.push(ctx.exportPath);
      }
      return { savedPaths };
    }

    const saveAllRes = await this.broker.callTool(
      'unreal_run_build_or_compile',
      { target: 'save_all', instanceId: ctx.instanceId },
      callCtx
    );
    if (!saveAllRes.ok) {
      throw new Error(
        `DiskSaveCommit failed saving Unreal packages: [${saveAllRes.errorCode ?? 'EXECUTION_ERROR'}] ${saveAllRes.errorMessage ?? 'unknown error'}`
      );
    }
    savedPaths.push(ctx.projectPath);
    return { savedPaths };
  }

  async revert(ctx: CommitContext): Promise<RevertResult> {
    if (!ctx.checkpointRef) {
      throw new Error('Cannot revert without a checkpointRef.');
    }
    if (ctx.app === 'blender') {
      await copyFile(ctx.checkpointRef, ctx.projectPath);
      const reloadRes = await this.broker.callTool(
        'blender_exec_python',
        {
          instanceId: ctx.instanceId,
          code: `import bpy; bpy.ops.wm.open_mainfile(filepath=${JSON.stringify(ctx.projectPath)})`,
        },
        {
          agentId: ctx.agentId,
          workingDir: ctx.workingDir,
          requester: ctx.requestedBy,
          approved: true,
        }
      );
      if (!reloadRes.ok) {
        throw new Error(
          `Restored ${ctx.projectPath} on disk, but failed reloading in Blender: [${reloadRes.errorCode ?? 'EXECUTION_ERROR'}] ${reloadRes.errorMessage ?? 'unknown error'}`
        );
      }
      return { revertedTo: ctx.checkpointRef };
    }
    throw new Error(
      'Automatic revert is not supported for Unreal Editor instances yet; discard dirty packages or reload the level in Unreal Editor.'
    );
  }
}
